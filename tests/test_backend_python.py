"""G2/G3 Python 3.9 production entry: match/case compat, recovery and operations."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from codeatlas import python_structure
from codeatlas.frontends import parse_source
from codeatlas.pipeline import build_snapshot
from codeatlas.python_syntax import analyze_file as analyze_syntax
from codeatlas.store import Store


def workspace(files):
    td = tempfile.TemporaryDirectory(prefix="backend-py-")
    root = Path(td.name)
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf8")
    return td, root


MATCH = '''def first(a):
    return a

def choose(x):
    match x:
        case 1:
            return helper(1)
        case _:
            return helper(0)

def last(a):
    return a
'''


class PythonCompatibilityTests(unittest.TestCase):
    def test_match_case_parses_under_host_39_and_312(self):
        info = python_structure.analyze_file("syntax.py", MATCH)
        self.assertTrue(info["ok"], info.get("error"))
        self.assertEqual([(f["name"], f["line"]) for f in info["functions"]],
                         [("first", 1), ("choose", 4), ("last", 11)])
        # Both case-body calls are present even though Python 3.9's ast cannot parse match.
        calls = sorted((c["line"], c["callee_name"], c["caller_key"]) for c in info["calls"])
        self.assertEqual(calls, [(7, "helper", "choose"), (9, "helper", "choose")])
        program = parse_source(MATCH, "syntax.py", "python")
        self.assertEqual([(k, f.span.start_line) for k, f in program.functions.items()],
                         [("first", 1), ("choose", 4), ("last", 11)])
        # Structural sites include match/case branches and guards inside cases.
        syn = analyze_syntax("syntax.py", MATCH)
        choose_sites = syn["operations"]["choose"]
        branches = [(s["line"], s["kind"], s["test"]) for s in choose_sites if s["category"] == "branch"]
        self.assertEqual(branches[:2], [(5, "match", "x"), (6, "case", "1")])
        call1 = next(s for s in choose_sites if s["category"] == "call" and s["line"] == 7)
        self.assertEqual(call1["guards"], ["1"])
        self.assertEqual(call1["guard_details"][0]["taken"], True)

    def test_decorators_async_methods_nested_duplicates_and_shadowing(self):
        src = '''import os
from .helper import run as run_alias

@decorate
def decorated(x):
    return x

async def fetch(x):
    async def retry(y):
        return y
    return await retry(x)

class Service:
    def __init__(self):
        self.hp: int = 1
    def hit(self, hp: int) -> int:
        if hp > 0:
            self.hp = hp
        hp = 2
        return hp
    async def stop(self):
        return 1

def dup():
    return 1

def dup():
    return 2
'''
        info = python_structure.analyze_file("svc.py", src)
        self.assertTrue(info["ok"], info.get("error"))
        by_key = {f["key"]: f for f in info["functions"]}
        self.assertEqual([f["key"] for f in info["functions"]],
                         ["decorated", "fetch", "fetch.retry", "Service.__init__",
                          "Service.hit", "Service.stop", "dup", "dup#2"])
        self.assertEqual(by_key["decorated"]["decorators"], ["decorate"])
        self.assertTrue(by_key["fetch"]["is_async"])
        self.assertTrue(by_key["fetch.retry"]["is_nested"])
        self.assertTrue(by_key["Service.hit"]["is_method"])
        self.assertEqual(info["duplicate_keys"], ["dup"])
        self.assertEqual({i["module"] for i in info["imports"]}, {"os", "helper"})
        # Structural writes distinguish self.hp (field) from the shadowing local/parameter hp.
        syn = analyze_syntax("svc.py", src)
        writes = [s for s in syn["operations"]["Service.hit"] if s["category"] == "write"]
        self.assertTrue(writes)
        self.assertTrue(all(s["receiver"] == "self" and s["field"] == "hp" for s in writes))
        self.assertTrue(all(s["display"] == "self.hp" for s in writes))
        # Full build links self.hp to the class field entity.
        td, root = workspace({"svc.py": src})
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        field_id = "field:svc.py:Service.hp"
        self.assertIn(field_id, {e["id"] for e in snap["entities"]})
        op_writes = [o for o in snap["operations"] if o["path"] == "svc.py" and o["kind"] == "write"]
        self.assertTrue(any(o.get("field_entity") == field_id for o in op_writes))

    def test_100_functions_one_damaged_body_recovers_99_and_declaration_stub(self):
        parts = []
        for i in range(1, 101):
            if i == 50:
                parts.append("def f50(x: int) -> int:\n    y = = 1\n    return x\n\n")
            else:
                parts.append(f"def f{i}(x: int) -> int:\n    return helper(x, {i})\n\n")
        src = "".join(parts)
        info = python_structure.analyze_file("many.py", src)
        self.assertTrue(info["ok"], info.get("error"))
        self.assertEqual(info.get("syntax_state"), "partial")
        self.assertEqual(len(info["functions"]), 100)
        by_name = {f["name"]: f for f in info["functions"]}
        self.assertTrue(by_name["f50"].get("declaration_only"))
        self.assertTrue(by_name["f50"].get("recovered"))
        self.assertEqual(by_name["f50"]["line"], 148)
        # All 99 good functions keep their calls at their exact source lines.
        calls_by_caller = {}
        for call in info["calls"]:
            calls_by_caller.setdefault(call["caller_key"], []).append(call["line"])
        self.assertNotIn("f50", calls_by_caller)
        for i in range(1, 101):
            if i == 50:
                continue
            expected_line = (i - 1) * 3 + 2 if i < 50 else (i - 1) * 3 + 3
            self.assertIn(expected_line, calls_by_caller[f"f{i}"], i)
        prog = parse_source(src, "many.py", "python")
        self.assertEqual(prog.extra.get("syntax_state"), "partial")
        self.assertEqual(len(prog.functions), 100)
        self.assertIn("f50", prog.functions)
        self.assertIsNotNone(prog.functions["f50"].parse_error)
        # No fabricated operations inside the damaged function in a full build.
        td, root = workspace({"many.py": src})
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        bad_ops = [o for o in snap["operations"] if o.get("function") == "f50"]
        # Only an honest unknown marker is allowed for the damaged body; no
        # fabricated calls/reads/writes or confirmed relations.
        self.assertTrue(all(o["kind"] == "unknown" for o in bad_ops))
        self.assertFalse(any(o["kind"] in ("call", "read", "write", "branch") for o in bad_ops))
        self.assertFalse(any(r.get("source") == "fn:many.py:f50" and r.get("certainty") != "candidate"
                             for r in snap["relations"]))
        self.assertEqual(snap["coverage"]["summary"]["partial"], 1)
        self.assertEqual(snap["coverage"]["rows"][0]["state"], "partial")
        self.assertEqual(snap["coverage"]["rows"][0]["counts"]["function"], 100)

    def test_lexically_unclosed_python_is_failed_not_partially_recovered(self):
        src = "def good():\n    return 1\n\ndef bad():\n    s = 'unterminated\n"
        info = python_structure.analyze_file("unclosed.py", src)
        self.assertFalse(info["ok"])
        self.assertTrue(info["error"])
        prog = parse_source(src, "unclosed.py", "python")
        self.assertEqual(prog.functions, {})
        self.assertTrue(any(d.get("code") == "python-syntax" for d in prog.diagnostics))
        td, root = workspace({"unclosed.py": src, "good.py": "def ok():\n    return 1\n"})
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        rows = {r["path"]: r for r in snap["coverage"]["rows"]}
        self.assertEqual(rows["unclosed.py"]["state"], "failed")
        self.assertEqual(rows["good.py"]["state"], "ok")
        self.assertTrue(any(e["name"] == "ok" for e in snap["entities"] if e["kind"] == "function"))

    def test_early_exit_guards_and_call_argument_slots_with_full_build(self):
        src = '''def helper(a, b):
    return a

def run(obj, flag):
    tmp = 5
    if not flag:
        return 0
    obj.field = tmp
    helper(tmp, 7)
'''
        td, root = workspace({"m.py": src})
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        store = Store(root / "data" / "db.sqlite3", root)
        store.save_snapshot(snap)
        ro = Store(root / "data" / "db.sqlite3", root, read_only=True)
        ops = ro.query_indexed("trace", "m.py::run", limit=100, evidence=True)["rows"][0]["operations"]
        write = next(o for o in ops if o["kind"] == "write")
        ev = write["evidence"]
        # The source condition itself contains `not`; its direction is recorded
        # as false for the fall-through path, distinct from an inverted `flag`.
        self.assertEqual(ev["conditions"][0]["text"], "not flag")
        self.assertEqual(ev["conditions"][0]["taken"], False)
        self.assertEqual(ev["inputs"][0]["origin"]["kind"], "literal")
        self.assertEqual(ev["inputs"][0]["origin"]["text"], "5")
        call = next(o for o in ops if o["kind"] == "call")
        self.assertEqual([i["slot"] for i in call["evidence"]["inputs"]], ["a", "b"])
        self.assertEqual(call["evidence"]["inputs"][0]["parameter"], "a")


if __name__ == "__main__":
    unittest.main()
