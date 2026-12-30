"""G3 evidence mode, guard/source semantics, limits and compare coverage hints."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from codeatlas.pipeline import build_snapshot
from codeatlas.store import Store


def workspace(files):
    td = tempfile.TemporaryDirectory(prefix="backend-ev-")
    root = Path(td.name)
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf8")
    return td, root


class EvidenceTests(unittest.TestCase):
    def test_acceptance_write_example_unresolved_target_value_conditions(self):
        td, root = workspace({"a.cs": '''class Settings { public bool AllowUpdatePath; }
class ViewModel { public bool UpdatePath; }
class C {
  void Run(object model, Settings settings, ViewModel viewModel) {
    if (!model.Disabled) {
      if (settings.AllowUpdatePath && viewModel.UpdatePath) {
        model.Path = string.Empty;
      }
    }
  }
}
'''})
        self.addCleanup(td.cleanup)
        store = Store(root / "data" / "db.sqlite3", root)
        sid = store.publish_workspace()["snapshot_id"]
        ro = Store(root / "data" / "db.sqlite3", root, read_only=True)
        trace = ro.query_indexed("trace", "a.cs::C.Run", evidence=True)["rows"][0]
        write = next(o for o in trace["operations"] if o["kind"] == "write")
        ev = write["evidence"]
        self.assertEqual(ev["version"], "ca-evidence-1")
        self.assertEqual(ev["site"]["path"], "a.cs")
        self.assertEqual(ev["site"]["line"], 7)
        self.assertGreaterEqual(ev["site"]["end_line"], 7)
        self.assertEqual(ev["target"]["text"], "model.Path")
        self.assertIsNone(ev["target"]["entity_id"])
        self.assertEqual(ev["target"]["binding"], "unresolved")
        self.assertIn("receiver_type_unknown", ev["gaps"])
        self.assertEqual(ev["value"]["text"], "string.Empty")
        self.assertEqual(ev["value"]["kind"], "member")
        self.assertEqual(ev["value"]["node"]["kind"], "member")
        self.assertIsNone(ev["value"]["origin_op"])
        self.assertEqual([(c["text"], c["taken"], c["line"]) for c in ev["conditions"]],
                         [("!model.Disabled", True, 5),
                          ("settings.AllowUpdatePath && viewModel.UpdatePath", True, 6)])
        self.assertEqual(ev["conditions"][1]["node"]["kind"], "binary")
        self.assertEqual(ev["conditions"][1]["node"]["operator"], "&&")
        self.assertEqual(len(ev["conditions"][1]["node"]["children"]), 2)
        self.assertEqual(ev["inputs"], [])
        self.assertFalse(ev["more"])
        # Default calls stay completely free of the new field.
        plain = ro.query_indexed("trace", "a.cs::C.Run")["rows"][0]
        self.assertTrue(all("evidence" not in o for o in plain["operations"]))
        # inspect of the exact operation yields the same evidence.
        one = ro.query_indexed("inspect", write["id"], evidence=True)["rows"][0]
        self.assertEqual(one["evidence"], ev)
        # query_request carries the option without bypassing permission checks.
        req = {"v": "ca-index-1", "snapshot": sid, "op": "trace",
               "args": {"target": "a.cs::C.Run", "evidence": True}}
        self.assertTrue(ro.query_request(req)["rows"][0]["operations"][0].get("evidence"))
        self.assertEqual(ro.query_request(req, {"permission": {"allow_ids": ["x"]}})["status"], "error")

    def test_else_polarity_early_exit_and_nested_guard_caps(self):
        td, root = workspace({"a.cs": '''class C {
  void Run(bool a, bool b, bool c) {
    if (a) { this.x = 1; } else { this.x = 2; }
    if (!b) { return; }
    this.x = 3;
    if (a) { if (b) { if (c) { this.x = 4; } } }
  }
  int x;
}
'''})
        self.addCleanup(td.cleanup)
        store = Store(root / "data" / "db.sqlite3", root)
        store.publish_workspace()
        ro = Store(root / "data" / "db.sqlite3", root, read_only=True)
        ops = ro.query_indexed("trace", "a.cs::C.Run", limit=100, evidence=True)["rows"][0]["operations"]
        writes = [o for o in ops if o["kind"] == "write"]
        branch_writes = [o for o in writes if o["line"] == 3]
        self.assertEqual(len(branch_writes), 2)
        conds = [[(c["text"], c["taken"], c["line"]) for c in o["evidence"]["conditions"]]
                 for o in branch_writes]
        self.assertIn([("a", True, 3)], conds)
        self.assertIn([("a", False, 3)], conds)
        early = next(o["evidence"] for o in writes if o["line"] == 5)
        self.assertEqual([(c["text"], c["taken"], c["line"]) for c in early["conditions"]],
                         [("!b", False, 4)])
        nested = next(o["evidence"] for o in writes if o["line"] == 6)
        self.assertEqual([(c["text"], c["taken"]) for c in nested["conditions"]],
                         [("!b", False), ("a", True), ("b", True), ("c", True)])
        self.assertEqual([c["line"] for c in nested["conditions"]], [4, 6, 6, 6])
        self.assertFalse(nested["more"])

    def test_write_inputs_local_parameter_literal_and_call_parameter_slots(self):
        td, root = workspace({
            "m.py": '''def helper(amount, label):
    return amount

def run(obj, flag):
    tmp = 5
    obj.field = tmp
    if flag:
        helper(tmp, 7)
'''})
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        store = Store(root / "data" / "db.sqlite3", root)
        store.save_snapshot(snap)
        ro = Store(root / "data" / "db.sqlite3", root, read_only=True)
        ops = ro.query_indexed("trace", "m.py::run", limit=100, evidence=True)["rows"][0]["operations"]
        write = next(o for o in ops if o["kind"] == "write")
        ev = write["evidence"]
        self.assertEqual(ev["target"]["text"], "obj.field")
        self.assertEqual(ev["value"]["text"], "tmp")
        self.assertEqual(ev["value"]["kind"], "reference")
        self.assertEqual(len(ev["inputs"]), 1)
        inp = ev["inputs"][0]
        self.assertEqual(inp["text"], "tmp")
        self.assertEqual(inp["origin"]["kind"], "literal")
        self.assertEqual(inp["origin"]["text"], "5")
        self.assertTrue(inp["origin"]["chain"])
        self.assertFalse(inp["multi_source"])
        call = next(o for o in ops if o["kind"] == "call")
        cev = call["evidence"]
        self.assertEqual(cev["target"]["binding"], "resolved")
        self.assertEqual(len(cev["inputs"]), 2)
        a, b = cev["inputs"]
        self.assertEqual((a["slot"], a["parameter"], a["role"], a["text"]), ("amount", "amount", "argument", "tmp"))
        self.assertEqual(a["origin"]["kind"], "literal")
        self.assertEqual(a["origin"]["text"], "5")
        self.assertEqual((b["slot"], b["parameter"], b["text"]), ("label", "label", "7"))
        self.assertEqual(b["origin"]["kind"], "literal")
        self.assertEqual(cev["conditions"][0]["text"], "flag")
        self.assertTrue(cev["conditions"][0]["taken"])

    def test_parameter_origin_direct_and_multisource_conditional_write(self):
        td, root = workspace({"a.cs": '''class C {
  int x;
  void Run(bool flag, int a) {
    if (flag) { this.x = a; } else { this.x = 2; }
    this.x = a;
  }
}
'''})
        self.addCleanup(td.cleanup)
        store = Store(root / "data" / "db.sqlite3", root)
        store.publish_workspace()
        ro = Store(root / "data" / "db.sqlite3", root, read_only=True)
        ops = ro.query_indexed("trace", "a.cs::C.Run", limit=100, evidence=True)["rows"][0]["operations"]
        writes = [o for o in ops if o["kind"] == "write"]
        direct = next(o["evidence"] for o in writes if o["line"] == 5)
        self.assertEqual(direct["inputs"][0]["origin"]["kind"], "parameter")
        self.assertEqual(direct["inputs"][0]["origin"]["name"], "a")
        self.assertEqual(direct["conditions"], [])

    def test_caps_expression_truncation_inputs_conditions_and_budget(self):
        cond = " && ".join("flag%d" % i for i in range(8)) + " && " + " && ".join("longConditionName%02d" % i for i in range(30))
        args = ", ".join("arg%d" % i for i in range(12))
        params = ", ".join("bool flag%d" % i for i in range(8)) + ", " + ", ".join("int arg%d" % i for i in range(12))
        src = ("class A { void Run(" + params + ") {\n"
               "  if (" + cond + ") {\n"
               "    helper(" + args + ");\n"
               "  }\n"
               "} }\n")
        td, root = workspace({"a.cs": src})
        self.addCleanup(td.cleanup)
        store = Store(root / "data" / "db.sqlite3", root)
        store.publish_workspace()
        ro = Store(root / "data" / "db.sqlite3", root, read_only=True)
        ev = next(o for o in ro.query_indexed("trace", "a.cs::A.Run", evidence=True)["rows"][0]["operations"]
                  if o["kind"] == "call")["evidence"]
        self.assertLessEqual(len(ev["inputs"]), 8)
        self.assertTrue(ev["more"])
        self.assertIn("inputs_truncated", ev["gaps"])
        self.assertEqual(ev["inputs"][0]["slot"], "arg0")
        # A long single expression is clipped to 1024 chars per segment.
        long_cond = " && ".join("veryLongFlagName%03d" % i for i in range(100))
        long_src = "class L { void Run(bool flag) { if (" + long_cond + ") { helper(1); } } }\n"
        (root / "long.cs").write_text(long_src, encoding="utf8")
        store.publish_workspace()
        ro = Store(root / "data" / "db.sqlite3", root, read_only=True)
        call = next(o for o in ro.query_indexed("trace", "long.cs::L.Run", evidence=True)["rows"][0]["operations"]
                    if o["kind"] == "call")["evidence"]
        self.assertTrue(any(len(c["text"]) <= 1024 for c in call["conditions"]))
        # Request-level 128 KiB budget marks omissions while retaining all base ops.
        many = "class B { int hp; void Run(bool " + ", bool ".join("f%d" % i for i in range(8)) + ") { if (" + cond + ") {\n" + \
               "".join("  hp = hp + 1;\n" for _ in range(70)) + "} } }\n"
        (root / "many.cs").write_text(many, encoding="utf8")
        store.publish_workspace(allow_partial=True)
        ro = Store(root / "data" / "db.sqlite3", root, read_only=True)
        row = ro.query_indexed("trace", "many.cs::B.Run", limit=100, evidence=True)["rows"][0]
        evs = [o.get("evidence") for o in row["operations"]]
        self.assertEqual(len(evs), len(row["operations"]))
        self.assertTrue(all(e and e.get("version") == "ca-evidence-1" for e in evs))
        total = sum(len(json.dumps(e, ensure_ascii=False, separators=(",", ":")).encode()) for e in evs)
        self.assertLessEqual(total, 128 * 1024)
        omitted = [e for e in evs if e.get("omitted")]
        self.assertTrue(omitted)
        self.assertTrue(all(e.get("reason") == "evidence_budget" and e.get("more") for e in omitted))
        self.assertTrue(all("id" in o and "line" in o for o in row["operations"]))

    def test_option_validation_and_evidence_survives_old_database_with_gap(self):
        td, root = workspace({"a.js": "function f(x){ if(x>0){ this.y = x; } }\n"})
        self.addCleanup(td.cleanup)
        store = Store(root / "data" / "db.sqlite3", root)
        store.publish_workspace()
        for bad in (1, 0, "yes", None):
            with self.assertRaises(ValueError):
                store.query_indexed("trace", "f", evidence=bad)
        with self.assertRaises(ValueError):
            store.query_indexed("locate", "f", evidence=True)
        with self.assertRaises(ValueError):
            store.query_indexed("compare", "f", peer_target="f", evidence=True)
        # Old databases lacking op metadata still produce evidence with a gap.
        db_path = root / "data" / "db.sqlite3"
        ro_path = root / "legacy.sqlite3"
        ro_path.write_bytes(db_path.read_bytes())
        import sqlite3
        with sqlite3.connect(ro_path) as db:
            db.execute("DROP TABLE ca_op_meta_blocks")
            db.execute("DROP TABLE ca_op_meta")
            db.commit()
        ro = Store(ro_path, root, read_only=True)
        ops = ro.query_indexed("trace", "f", evidence=True)["rows"][0]["operations"]
        self.assertTrue(ops)
        self.assertTrue(any("evidence_metadata_unavailable" in (o.get("evidence", {}).get("gaps") or [])
                            for o in ops))
        self.assertTrue(all("site" in o.get("evidence", {}) for o in ops))

    def test_compare_coverage_hints_for_no_operation_and_partial_functions(self):
        td, root = workspace({
            "a.cs": "class A { void Empty(){} void Full(int x){ if(x>0) this.y = x; } int y; }\n",
            "b.cs": "class B { void Empty(){} void Full(int x){ this.y = x; } int y; }\n",
            "part.js": "function broken(){ const invalid = ; }\nfunction before(){ note(1); }\n",
        })
        self.addCleanup(td.cleanup)
        store = Store(root / "data" / "db.sqlite3", root)
        store.publish_workspace(allow_partial=True)
        ro = Store(root / "data" / "db.sqlite3", root, read_only=True)
        pair = ro.query_indexed("compare", "A.Empty", peer_target="B.Empty")["rows"][0]
        self.assertTrue(pair["coverage_hints"])
        self.assertTrue(any(h["reason"] == "both_sides_no_operations" for h in pair["coverage_hints"]))
        self.assertEqual(pair["shared"], [])
        self.assertEqual(pair["counts"]["shared"], 0)
        # A complete pair with operations keeps the legacy top-level key set.
        plain = ro.query_indexed("compare", "A.Full", peer_target="B.Full")["rows"][0]
        self.assertNotIn("coverage_hints", plain)
        container = ro.query_indexed("compare", "A", peer_target="B")["rows"][0]
        self.assertEqual(container["mode"], "container_pair")
        self.assertEqual(container["counts"]["paired"], 2)


if __name__ == "__main__":
    unittest.main()
