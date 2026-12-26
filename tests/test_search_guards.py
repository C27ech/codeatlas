"""Public search and identity regressions beyond the three-flag input table."""
from itertools import product
from pathlib import Path
import tempfile
import unittest

from codeatlas.ca62_guards import analyze_pair
from codeatlas.pipeline import build_snapshot
from codeatlas.search import _conditions_compatible, search_snapshot


class SearchGuardTests(unittest.TestCase):
    def test_all_ordered_conjunctions_against_explicit_assignments(self):
        names = ("a", "b", "c")
        assignments = list(product((False, True), repeat=len(names)))
        cases = []
        for pattern in product((None, False, True), repeat=len(names)):
            literals = [("" if bit else "!") + name for name, bit in zip(names, pattern)
                        if bit is not None]
            allowed = {row for row in assignments
                       if all(b is None or b == x for b, x in zip(pattern, row))}
            cases.append((literals, allowed))
        for a, left in cases:
            for b, right in cases:
                self.assertEqual(bool(left & right), _conditions_compatible(a, b), (a, b))

    def test_names_and_synonyms(self):
        for value in ("!flag", "not flag", "flag 为假", "flag is false", "flag=0"):
            self.assertFalse(_conditions_compatible(["flag"], [value]), value)
        for name in ("Flag", "flag0", "flag1", "flagtrue", "flagfalse", "旧值", "非空"):
            self.assertTrue(_conditions_compatible([name], ["!flag"]), name)
            self.assertFalse(_conditions_compatible([name], ["!" + name]), name)
        self.assertFalse(_conditions_compatible(["a", "!a"], []))
        self.assertFalse(_conditions_compatible(["旧值"], ["not 旧值"]))
        self.assertFalse(_conditions_compatible([], ["a", "!a"]))

    def test_unknown_is_not_an_exclusion(self):
        many = ["x%d" % k for k in range(20)]
        self.assertTrue(_conditions_compatible(many, ["!y"]))
        self.assertFalse(_conditions_compatible(many, ["!x10"]))
        self.assertTrue(_conditions_compatible(["x > 0"], ["!y"]))
        self.assertFalse(_conditions_compatible(["x > 0", "y"], ["!y"]))

    def test_real_call_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "calc.py").write_text(
                "def scale(x: int) -> int:\n    return 2*x\n"
                "def outer(x: int, a: bool, b: bool) -> int:\n"
                "    if a:\n        if not b:\n            return scale(x)\n    return 0\n",
                encoding="utf-8")
            snap = build_snapshot(root, snapshot_id="base", seq=1)
            for condition, ok in [("!a", False), ("b", False), ("!b", True),
                                  ("a", True), ("!c", True), (["a", "!b"], True)]:
                result = search_snapshot(snap, "哪里调用了 scale", filters={"condition": condition})
                self.assertEqual([("outer", "conditional")] if ok else [],
                                 [(r["title"], r["strength"]) for r in result["results"]],
                                 condition)

    def test_json_types_do_not_collide(self):
        for field in ("binding", "scope", "definition", "version", "point", "read"):
            for first, second in ((1, "1"), (True, "true"), ({"a": 1}, '{"a":1}')):
                a = {"op": "bound_bool", "name": "f", field: first}
                b = {"op": "bound_bool", "name": "f", field: second}
                self.assertFalse(analyze_pair(a, b).left_implies_right, (field, first))
                self.assertTrue(analyze_pair(a, {"op": "not", "arg": b}).compatible)
        for field in ("binding", "predicate", "version"):
            a = {"op": "opaque", "name": "p", field: 1}
            b = dict(a, **{field: "1"})
            self.assertEqual("unknown", analyze_pair(a, b).entailment_status)
        self.assertTrue(analyze_pair("f", {"op": "bound_bool", "name": "f", "binding": "f"})
                        .left_implies_right)

    def test_negated_string_uses_the_same_operand_as_not(self):
        for arg in ("true", "false", "!a", "1**"):
            self.assertEqual(analyze_pair({"op": "not", "arg": arg}, "a"),
                             analyze_pair("!" + arg, "a"))
