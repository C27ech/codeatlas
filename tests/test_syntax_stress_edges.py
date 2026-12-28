"""Cross-language syntax edge regressions: isolation, deep callbacks, rename
skeleton invariance, and single-file syntax error containment."""
from __future__ import annotations

from collections import Counter
import tempfile
import unittest
from pathlib import Path

from codeatlas.pipeline import build_snapshot
from codeatlas.skeleton import skeleton


def _project(files: dict[str, str]):
    td = tempfile.TemporaryDirectory(prefix="syntax-stress-")
    root = Path(td.name)
    for name, text in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf8")
    return td, root


def _ops(snapshot, kind=None, function=None):
    return [o for o in snapshot["operations"]
            if (kind is None or o["kind"] == kind)
            and (function is None or o["function"] == function)]


def _shape_counter(snapshot):
    return Counter(skeleton(o)[0] for o in snapshot["operations"] if skeleton(o)[0])


class CrossLanguageIsolationTests(unittest.TestCase):
    def test_same_named_fields_stay_isolated_across_csharp_js_gdscript(self):
        files = {
            "A.cs": "class CsAlpha { int hp; void Hit(){ hp = 1; } }",
            "B.cs": "class CsBeta { int hp; void Hurt(){ this.hp = 2; } }",
            "a.js": "class JsAlpha { constructor(){ this.hp = 0; } hit(){ this.hp = 1; } }",
            "b.js": "class JsBeta { constructor(){ this.hp = 0; } hurt(){ this.hp = 2; } }",
            "alpha.gd": "class_name GdAlpha\nvar hp: int = 1\nfunc hit() -> void:\n    hp = 1\n",
            "beta.gd": "class_name GdBeta\nvar hp: int = 1\nfunc hurt() -> void:\n    self.hp = 2\n",
        }
        td, root = _project(files)
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        hp_fields = {e["id"] for e in snap["entities"]
                     if e["kind"] == "field" and e["name"] == "hp"}
        self.assertEqual(hp_fields, {
            "field:A.cs:CsAlpha.hp", "field:B.cs:CsBeta.hp",
            "field:a.js:JsAlpha.hp", "field:b.js:JsBeta.hp",
            "field:alpha.gd:GdAlpha.hp", "field:beta.gd:GdBeta.hp",
        })
        expected = {
            "CsAlpha.Hit": "field:A.cs:CsAlpha.hp",
            "CsBeta.Hurt": "field:B.cs:CsBeta.hp",
            "JsAlpha.hit": "field:a.js:JsAlpha.hp",
            "JsBeta.hurt": "field:b.js:JsBeta.hp",
            "GdAlpha.hit": "field:alpha.gd:GdAlpha.hp",
            "GdBeta.hurt": "field:beta.gd:GdBeta.hp",
        }
        for function, target in expected.items():
            writes = _ops(snap, "write", function)
            self.assertTrue(writes, function)
            self.assertTrue(all(o["field_entity"] == target for o in writes),
                            (function, [(o["display"], o.get("field_entity")) for o in writes]))
        # No cross-owner field was accidentally merged or attached to a sibling.
        for function in expected:
            for o in _ops(snap, "write", function):
                self.assertIn(o["field_entity"], hp_fields)

    def test_unknown_receivers_do_not_cross_owner_fields_in_any_language(self):
        files = {
            "u.cs": "class CsUnknown { void Run(dynamic obj){ obj.hp = 1; obj.Run(); } }",
            "u.js": "function jsUnknown(obj){ obj.hp = 1; obj.run(); }",
            "u.gd": "func gdUnknown(obj):\n    obj.hp = 1\n    obj.run()\n",
        }
        td, root = _project(files)
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        for o in _ops(snap, "write"):
            self.assertIsNone(o.get("field_entity"), o.get("display"))
        for o in _ops(snap, "call"):
            self.assertEqual(o.get("targets"), [], o.get("callee_expr"))


class DeepCallbackTests(unittest.TestCase):
    def test_deep_nested_callbacks_preserve_all_call_points_and_arg_order(self):
        files = {
            "deep.cs": """class DeepCs {
  void Run(object items) {
    items.Select(a => a.Where(b => b.Select(c => Handle(c, 1))));
  }
}
""",
            "deep.js": """function deepJs(items) {
  return items.map(a => a.filter(b => b.map(c => handle(c, 2))));
}
""",
            "deep.gd": """class_name DeepGd
func deep(items):
    return items.map(func(a): return a.filter(func(b): return handle(b, 3)))
""",
        }
        td, root = _project(files)
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        # C# innermost Handle(c, 1)
        cs_calls = _ops(snap, "call")
        cs_inner = [o for o in cs_calls if o["language"] == "csharp" and o["callee_name"] == "Handle"]
        self.assertEqual(len(cs_inner), 1)
        self.assertEqual(cs_inner[0]["args"], ["c", "1"])
        self.assertNotEqual(cs_inner[0]["function"], "DeepCs.Run")
        self.assertTrue(skeleton(cs_inner[0])[0])
        # JS innermost handle(c, 2)
        js_inner = [o for o in cs_calls if o["language"] == "javascript" and o["callee_name"] == "handle"]
        self.assertEqual(len(js_inner), 1)
        self.assertEqual(js_inner[0]["args"], ["c", "2"])
        self.assertNotEqual(js_inner[0]["function"], "deepJs")
        self.assertTrue(skeleton(js_inner[0])[0])
        # GDScript innermost handle(b, 3), inside two nested lambda scopes
        gd_inner = [o for o in cs_calls if o["language"] == "gdscript" and o["callee_name"] == "handle"]
        self.assertEqual(len(gd_inner), 1)
        self.assertEqual(gd_inner[0]["args"], ["b", "3"])
        self.assertTrue(gd_inner[0]["function"].startswith("DeepGd.deep."))
        self.assertGreaterEqual(gd_inner[0]["function"].count(".lambda@"), 2)
        self.assertTrue(skeleton(gd_inner[0])[0])
        # All outer callback stages are preserved as call points too.
        for language, expected_names in (
            ("csharp", {"items.Select", "a.Where", "b.Select", "Handle"}),
            ("javascript", {"items.map", "a.filter", "b.map", "handle"}),
            ("gdscript", {"items.map", "a.filter", "handle"}),
        ):
            names = {o["callee_name"] for o in cs_calls if o["language"] == language}
            names |= {o["callee_expr"] for o in cs_calls if o["language"] == language}
            self.assertTrue(expected_names <= names, (language, names))
        # GDScript callback body calls are assigned to the lambda scopes, never to __module__.
        self.assertTrue(all(o["function"].startswith("DeepGd.deep") for o in cs_calls
                            if o["language"] == "gdscript"))


class RenameSkeletonInvarianceTests(unittest.TestCase):
    def test_csharp_rename_keeps_skeleton_shapes(self):
        original = """class Alpha {
  int hp;
  void Run(Alpha target) { target.hp -= 1; target?.Run(target); }
  int Pick(int n) => n;
  int Pick(int n, int m) => n + m;
}
"""
        renamed = """class Beta {
  int hp;
  void Run(Beta target) { target.hp -= 1; target?.Run(target); }
  int Pick(int value) => value;
  int Pick(int value, int other) => value + other;
}
"""
        td1, root1 = _project({"a.cs": original})
        td2, root2 = _project({"a.cs": renamed})
        self.addCleanup(td1.cleanup); self.addCleanup(td2.cleanup)
        before, after = build_snapshot(root1), build_snapshot(root2)
        self.assertEqual(_shape_counter(before), _shape_counter(after))
        shapes = _shape_counter(before)
        self.assertIn("write:-=(.($0,@0),num#0)", shapes)

    def test_js_rename_keeps_skeleton_shapes(self):
        original = """class Alpha { constructor(){ this.hp = 1; } run(){ this.hp -= 1; } }
function start(actor){ const { hp } = actor; actor?.run(); return actor?.hp; }
"""
        renamed = """class Beta { constructor(){ this.hp = 1; } run(){ this.hp -= 1; } }
function start(player){ const { hp } = player; player?.run(); return player?.hp; }
"""
        td1, root1 = _project({"a.js": original})
        td2, root2 = _project({"a.js": renamed})
        self.addCleanup(td1.cleanup); self.addCleanup(td2.cleanup)
        before, after = build_snapshot(root1), build_snapshot(root2)
        self.assertEqual(_shape_counter(before), _shape_counter(after))
        shapes = _shape_counter(before)
        self.assertIn("read:.($0,@0)", shapes)
        self.assertIn("call:call?.run($0)", shapes)

    def test_gdscript_rename_keeps_skeleton_shapes(self):
        original = """class_name Alpha
var hp: int = 1
func run(actor: Alpha) -> void:
    actor.hp -= 1
    self.hp += 1
    actor.inner(1)
func inner(step: int) -> void:
    hp -= step
"""
        renamed = """class_name Beta
var hp: int = 1
func run(target: Beta) -> void:
    target.hp -= 1
    self.hp += 1
    target.inner(1)
func inner(step: int) -> void:
    hp -= step
"""
        td1, root1 = _project({"a.gd": original})
        td2, root2 = _project({"a.gd": renamed})
        self.addCleanup(td1.cleanup); self.addCleanup(td2.cleanup)
        before, after = build_snapshot(root1), build_snapshot(root2)
        self.assertEqual(_shape_counter(before), _shape_counter(after))
        shapes = _shape_counter(before)
        self.assertIn("write:=(.($0,@0),-(.($0,@0),num#0))", shapes)
        self.assertIn("call:call.inner($0,num#0)", shapes)


class SyntaxErrorContainmentTests(unittest.TestCase):
    def test_broken_single_file_does_not_abort_other_languages(self):
        files = {
            "good.cs": "class GoodCs { int hp; void Hit(){ hp = 1; } }",
            "good.js": "function goodJs(x){ return helper(x); }",
            "good.gd": "class_name GoodGd\nvar hp: int = 1\nfunc ping() -> int:\n    hp += 1\n    return hp\n",
            "broken.cs": "class BrokenCs { void Oops( {",
            "broken.js": "function brokenJs( {",
            "broken.gd": "func broken_gd(\n    pass\n",
        }
        td, root = _project(files)
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        errors = {d["path"] for d in snap.get("diagnostics", []) if d.get("code") == "frontend-error"}
        self.assertEqual(errors, {"broken.cs", "broken.js", "broken.gd"})
        ids = {e["id"] for e in snap["entities"] if e["kind"] == "function"}
        self.assertIn("fn:good.cs:GoodCs.Hit", ids)
        self.assertIn("fn:good.js:goodJs", ids)
        self.assertIn("fn:good.gd:GoodGd.ping", ids)
        self.assertTrue(_ops(snap, "write"))
        self.assertTrue(_ops(snap, "call"))
        # No partial artifacts leaked from the broken files.
        self.assertFalse(any("broken" in o.get("path", "") for o in snap["operations"]))
        self.assertTrue(all("broken" not in f for f in ids))


if __name__ == "__main__":
    unittest.main()
