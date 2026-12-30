"""G2/G3 C frontend: valid subset, local recovery and structural evidence."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from codeatlas.frontends.c_frontend import analyze_syntax, parse
from codeatlas.pipeline import build_snapshot


def workspace(files):
    td = tempfile.TemporaryDirectory(prefix="backend-c-")
    root = Path(td.name)
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf8")
    return td, root


class CRecoveryTests(unittest.TestCase):
    def test_valid_if_else_pointers_calls_and_syntax_sites(self):
        src = '''struct Node { int value; int *next; };
int helper(int x) { return x + 1; }
unsigned f(unsigned x, struct Node *p) {
  if (x > 0) { x = helper(x); p->value = x; } else { p->value = 0; }
  return p->value;
}
'''
        prog = parse(src, "a.c")
        self.assertEqual(prog.extra.get("syntax_state"), "ok")
        self.assertEqual(set(prog.functions), {"helper", "f"})
        syn = analyze_syntax("a.c", src)
        self.assertEqual(syn["state"], "ok")
        f_sites = syn["sites"]["f"]
        self.assertEqual(sorted({s["category"] for s in f_sites}), ["branch", "call", "read", "write"])
        writes = [s for s in f_sites if s["category"] == "write"]
        self.assertEqual(len(writes), 2)
        for w in writes:
            self.assertEqual(w["display"], "p->value")
            self.assertEqual((w["receiver"], w["field"]), ("p", "value"))
        self.assertEqual(writes[0]["guard_details"], [{"text": "x > 0", "taken": True, "line": 4}])
        self.assertEqual(writes[1]["guard_details"], [{"text": "x > 0", "taken": False, "line": 4}])
        call = next(s for s in f_sites if s["category"] == "call")
        self.assertEqual((call["callee_expr"], call["args"]), ("helper", ["x"]))
        td, root = workspace({"a.c": src})
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        self.assertIn("field:a.c:Node.value", {e["id"] for e in snap["entities"]})
        ops = [o for o in snap["operations"] if o["path"] == "a.c" and o["kind"] == "write"]
        self.assertTrue(ops)
        self.assertTrue(all(o.get("field_entity") == "field:a.c:Node.value" for o in ops))
        # Evidence carries target/value/guard and parameter origin.
        from codeatlas.store import Store
        store = Store(root / "data" / "db.sqlite3", root)
        store.save_snapshot(snap)
        ro = Store(root / "data" / "db.sqlite3", root, read_only=True)
        trace = ro.query_indexed("trace", "a.c::f", limit=100, evidence=True)["rows"][0]
        ev = next(o["evidence"] for o in trace["operations"]
                  if o["kind"] == "write" and o["evidence"]["target"]["text"] == "p->value")
        self.assertEqual(ev["target"]["entity_id"], "field:a.c:Node.value")
        self.assertEqual(ev["value"]["text"], "x")
        self.assertEqual([(c["text"], c["taken"]) for c in ev["conditions"]], [("x > 0", True)])

    def test_100_functions_one_broken_body_recovers_rest_with_absolute_positions(self):
        parts = []
        for i in range(1, 101):
            if i == 50:
                parts.append(f"unsigned f{i}(unsigned x) {{ x = = 1; return x; }}\n")
            else:
                parts.append(f"unsigned f{i}(unsigned x) {{ if (x > {i}) {{ return helper(x); }} return x; }}\n")
        src = "".join(parts)
        prog = parse(src, "many.c")
        self.assertEqual(prog.extra.get("syntax_state"), "partial")
        self.assertEqual(len(prog.functions), 100)
        self.assertTrue(prog.extra.get("syntax_gaps"))
        syn = analyze_syntax("many.c", src)
        self.assertEqual(syn["state"], "partial")
        self.assertEqual(syn["sites"].get("f50"), [])
        for i in (1, 49, 51, 100):
            sites = syn["sites"][f"f{i}"]
            self.assertEqual([s["line"] for s in sites if s["category"] == "branch"], [i])
            self.assertTrue(any(s["category"] == "call" for s in sites))
        # Every good function keeps its exact absolute line.
        lines = src.splitlines()
        for i in (1, 49, 51, 100):
            self.assertIn(f"f{i}(", lines[i - 1])
        td, root = workspace({"many.c": src})
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        row = snapshot_row = snap["coverage"]["rows"][0]
        self.assertEqual(row["state"], "partial")
        self.assertEqual(row["counts"]["function"], 100)
        self.assertEqual([o for o in snap["operations"]
                          if o.get("function") == "f50" and o["kind"] in ("call", "read", "write", "branch")], [])

    def test_unbalanced_local_and_unclosed_string_boundary_are_conservative(self):
        unclosed = 'unsigned good(){ return 1; }\nunsigned bad(){ s = "oops\n}\nunsigned never(){ return 2; }\n'
        prog = parse(unclosed, "u.c")
        self.assertEqual(prog.extra.get("syntax_state"), "partial")
        self.assertEqual(list(prog.functions), ["good"])
        self.assertTrue(prog.extra.get("syntax_gaps"))
        unbalanced = "unsigned first(){ return 1; }\nunsigned bad( {\nunsigned after(){ return 2; }\n"
        p2 = parse(unbalanced, "b.c")
        self.assertEqual(p2.extra.get("syntax_state"), "partial")
        self.assertEqual(list(p2.functions), ["first"])
        self.assertTrue(p2.extra.get("syntax_gaps"))
        # Preprocessor/macros are never executed or guessed at; explicit failure.
        pre = "#define X 1\nunsigned f(){ return X; }\n"
        p3 = parse(pre, "p.c")
        self.assertEqual(p3.extra.get("syntax_state"), "failed")
        self.assertEqual(p3.functions, {})
        self.assertTrue(any(d.get("code") == "c-preprocessor" for d in p3.diagnostics))

    def test_indirect_calls_remain_unresolved_not_guessed(self):
        src = '''typedef unsigned (*Rule)(unsigned);
struct Handler { unsigned (*cb)(unsigned); };
unsigned apply(unsigned x) { return x; }
unsigned run(Rule fp, struct Handler *h, unsigned x) {
  return fp(x) + h->cb(x);
}
'''
        td, root = workspace({"a.c": src})
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        calls = [o for o in snap["operations"] if o["path"] == "a.c" and o["kind"] == "call"]
        self.assertTrue(calls)
        for op in calls:
            self.assertFalse(op.get("targets"), op.get("callee_expr"))
        # Direct call in a similar shape still links to the direct callee entity.
        src2 = "unsigned target(unsigned x){ return x; }\nunsigned run2(unsigned x){ return target(x); }\n"
        td2, root2 = workspace({"b.c": src2})
        self.addCleanup(td2.cleanup)
        snap2 = build_snapshot(root2)
        target_calls = [o for o in snap2["operations"] if o["kind"] == "call" and o.get("callee_expr") == "target"]
        self.assertTrue(target_calls)
        self.assertEqual([t["entity_id"] for t in target_calls[0]["targets"]], ["fn:b.c:target"])


if __name__ == "__main__":
    unittest.main()
