"""G2/G3 GDScript recovery, guard evidence and conservative lexical boundaries."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from codeatlas.frontends.gdscript_frontend import parse
from codeatlas.pipeline import build_snapshot
from codeatlas.store import Store


def workspace(files):
    td = tempfile.TemporaryDirectory(prefix="backend-gd-")
    root = Path(td.name)
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf8")
    return td, root


class GdscriptBackendTests(unittest.TestCase):
    def test_100_functions_one_local_body_error_recovers_rest(self):
        parts = ["class_name Many\n"]
        for i in range(1, 101):
            if i == 50:
                parts.append("func f50():\n    var x = = 1\n    helper(999)\n")
            else:
                parts.append(f"func f{i}():\n    helper({i})\n")
        src = "".join(parts)
        prog = parse(src, "many.gd")
        self.assertEqual(prog.extra.get("syntax_state"), "partial")
        self.assertEqual(len(prog.functions), 100)
        self.assertTrue(prog.extra.get("syntax_gaps"))
        self.assertTrue(prog.functions["Many.f50"].span.start_line > 0)
        self.assertEqual(prog.extra["syntax"]["Many.f50"]["sites"], [])
        for i in (1, 49, 51, 100):
            sites = prog.extra["syntax"][f"Many.f{i}"]["sites"]
            self.assertEqual([s["callee_expr"] for s in sites if s["category"] == "call"], ["helper"])
            call = next(s for s in sites if s["category"] == "call")
            self.assertEqual(call["args"], [str(i)])
        td, root = workspace({"many.gd": src})
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        rows = {r["path"]: r for r in snap["coverage"]["rows"]}
        self.assertEqual(rows["many.gd"]["state"], "partial")
        self.assertEqual(rows["many.gd"]["counts"]["function"], 100)
        bad_ops = [o for o in snap["operations"] if o.get("function") == "f50"]
        self.assertEqual(bad_ops, [])
        # Streamed build reports the same partial projection.
        store = Store(root / "data" / "db.sqlite3", root)
        store.publish_workspace(allow_partial=True)
        row = store.index_coverage(path="many.gd")["rows"][0]
        self.assertEqual(row["state"], "partial")
        self.assertEqual(row["counts"]["function"], 100)

    def test_lexical_unclosed_boundaries_stay_fatal_not_guessed(self):
        for src in ("class_name B\nfunc good():\n    return 1\nfunc bad():\n    var s = \"oops\n",
                    "class_name B\nfunc good():\n    return 1\nfunc bad():\n    var a = [1, 2\n"):
            with self.assertRaises(SyntaxError):
                parse(src, "bad.gd")
        td, root = workspace({
            "bad.gd": "class_name B\nfunc good():\n    return 1\nfunc bad():\n    var s = \"oops\n",
            "ok.gd": "class_name Good\nfunc ping():\n    return 1\n",
        })
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        rows = {r["path"]: r for r in snap["coverage"]["rows"]}
        self.assertEqual(rows["bad.gd"]["state"], "failed")
        self.assertEqual(rows["ok.gd"]["state"], "ok")
        self.assertTrue(any(e["name"] == "ping" for e in snap["entities"] if e["kind"] == "function"))

    def test_guard_details_else_ternary_and_early_exit_without_legacy_change(self):
        src = '''class_name GuardHost
var hp: int = 1
func run(a: bool, b: bool) -> int:
    if a:
        hp = 1
    elif b:
        hp = 2
    else:
        hp = 3
    var x = hp if b else 0
    if not a:
        return 0
    hp = 4
    return hp
'''
        prog = parse(src, "guard.gd")
        sites = []
        for info in prog.extra["syntax"].values():
            sites.extend(info["sites"])
        writes = [s for s in sites if s["category"] == "write"]
        by_line = {s["line"]: s for s in writes}
        self.assertEqual(by_line[5]["guards"], ["a"])
        self.assertEqual(by_line[5]["guard_details"], [{"text": "a", "taken": True, "line": 4}])
        self.assertEqual(by_line[7]["guards"], ["!(a)", "b"])
        self.assertEqual(by_line[7]["guard_details"],
                         [{"text": "a", "taken": False, "line": 4},
                          {"text": "b", "taken": True, "line": 6}])
        self.assertEqual(by_line[9]["guards"], ["!(a)", "!(b)"])
        self.assertEqual(by_line[9]["guard_details"],
                         [{"text": "a", "taken": False, "line": 4},
                          {"text": "b", "taken": False, "line": 6}])
        self.assertEqual(by_line[13]["guards"], [])
        self.assertEqual(by_line[13]["guard_details"],
                         [{"text": "not a", "taken": False, "line": 11}])
        # Full build + evidence exposes the implied fall-through condition.
        td, root = workspace({"guard.gd": src})
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        store = Store(root / "data" / "db.sqlite3", root)
        store.save_snapshot(snap)
        ro = Store(root / "data" / "db.sqlite3", root, read_only=True)
        ops = ro.query_indexed("trace", "guard.gd::GuardHost.run", limit=100, evidence=True)["rows"][0]["operations"]
        late = next(o for o in ops if o["kind"] == "write" and o["line"] == 13)
        self.assertEqual([(c["text"], c["taken"], c["line"]) for c in late["evidence"]["conditions"]],
                         [("not a", False, 11)])

    def test_local_error_between_good_functions_keeps_absolute_positions(self):
        src = '''class_name Pos
func first():
    helper(1)

func broken():
    var x = = 1

func last():
    helper(2)
'''
        prog = parse(src, "pos.gd")
        self.assertEqual(prog.extra.get("syntax_state"), "partial")
        self.assertIn("Pos.first", prog.functions)
        self.assertIn("Pos.last", prog.functions)
        self.assertEqual(prog.functions["Pos.first"].span.start_line, 2)
        self.assertEqual(prog.functions["Pos.last"].span.start_line, 8)
        last_sites = prog.extra["syntax"]["Pos.last"]["sites"]
        self.assertEqual([(s["line"], s["category"], s.get("callee_expr")) for s in last_sites],
                         [(9, "call", "helper")])
        self.assertEqual(prog.extra["syntax"]["Pos.broken"]["sites"], [])


if __name__ == "__main__":
    unittest.main()
