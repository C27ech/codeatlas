"""CA62-08 guard compatibility/entailment adapter regressions.

The 729-pair fixture is an answer-free input copy tracked under tests/fixtures
so a clean archive does not depend on docs/review.  Its expected answers are
recomputed here from the v0.6.2 manual definition (eight assignments over
a,b,c; core patterns over *01; L & R nonempty; L subset R), not read from
audit answer files.  Synthetic cases cover identity/version separation,
ordered overwrite, infeasible antecedents, unknown theory atoms, budgets,
disjunction, constants and the CLI contracts.
"""
from __future__ import annotations

import hashlib
import itertools
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from codeatlas.ca62_guards import (GuardInputError, GuardLimits, analyze_pair,
                                   explain_record, public_row)

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ca62_guard_adapter.py"
FIXTURE = ROOT / "tests" / "fixtures" / "ca62" / "guard-inputs.jsonl"
FIXTURE_SHA256 = "82772a5a6fbb977fbdf31cc4d51a717fe2a210264323e6fc5384ff8c8cd996df"

TRUE = {"op": "literal", "value": True}
FALSE = {"op": "literal", "value": False}


def bound(name, **identity):
    return {"op": "bound_bool", "name": name, **identity}


def neg(expr):
    return {"op": "not", "arg": expr}


def conj(*args):
    return {"op": "and", "args": list(args)}


def disj(*args):
    return {"op": "or", "args": list(args)}


def sequence(*steps):
    return {"op": "sequence", "steps": list(steps)}


def assign(name, value, **identity):
    return {"op": "assign", "name": name, "value": value, **identity}


def guard(condition, expected=True):
    return {"op": "guard", "condition": condition, "expected": expected}


def read_jsonl(path):
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def _allowed(pattern):
    """Independent set model for one 3-character *01 pattern."""
    allowed = set()
    for values in itertools.product((False, True), repeat=3):
        if all(mark == "*" or values[i] == (mark == "1")
               for i, mark in enumerate(pattern)):
            allowed.add(values)
    return allowed


def _oracle(rows):
    """Recompute (compatible, left_implies_right) from the published definition."""
    expected = {}
    for row in rows:
        left, right = _allowed(row["left"]), _allowed(row["right"])
        expected[row["id"]] = (bool(left & right), left <= right)
    return expected


def run_cli(input_path, *extra, cwd=None):
    command = [sys.executable, "-B", str(SCRIPT),
               "--input", str(input_path), *map(str, extra)]
    return subprocess.run(command, cwd=str(cwd or ROOT),
                          capture_output=True, text=True)


class MatrixFixtureRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = read_jsonl(FIXTURE)

    def test_fixture_is_exact_answer_free_input_copy(self):
        self.assertEqual(FIXTURE_SHA256,
                         hashlib.sha256(FIXTURE.read_bytes()).hexdigest())
        self.assertEqual(729, len(self.rows))
        self.assertEqual(729, len({row["id"] for row in self.rows}))
        self.assertEqual(729, len({(row["left"], row["right"]) for row in self.rows}))
        for row in self.rows:
            self.assertEqual({"id", "left", "right"}, set(row))
            self.assertEqual({3}, {len(row["left"]), len(row["right"])})
            self.assertTrue(set(row["left"]) <= set("*01"))
            self.assertTrue(set(row["right"]) <= set("*01"))

    def test_all_729_rows_match_definition_oracle(self):
        expected = _oracle(self.rows)
        results = {row["id"]: analyze_pair(row["left"], row["right"])
                   for row in self.rows}
        mismatches = []
        for row in self.rows:
            decision = results[row["id"]]
            got = (decision.compatible, decision.left_implies_right)
            if got != expected[row["id"]]:
                mismatches.append((row["id"], row["left"], row["right"],
                                   expected[row["id"]], got))
        self.assertEqual([], mismatches)
        self.assertEqual(343, sum(d.compatible for d in results.values()))
        self.assertEqual(125, sum(d.left_implies_right for d in results.values()))
        self.assertTrue(all(d.outcome == "decided" for d in results.values()))
        # All 27 core patterns are satisfiable, so both sides are feasible.
        self.assertTrue(all(d.left_feasible and d.right_feasible
                            for d in results.values()))

        by_pair = {(row["left"], row["right"]): results[row["id"]]
                   for row in self.rows}
        self.assertEqual(729, len(by_pair))
        asymmetric = sum(by_pair[(left, right)].compatible
                         != by_pair[(right, left)].compatible
                         for left, right in by_pair)
        self.assertEqual(0, asymmetric)

    def test_cli_on_fixture_matches_oracle_and_output_contract(self):
        expected = _oracle(self.rows)
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "guards-observed.jsonl"
            proc = run_cli(FIXTURE, "--output", output)
            self.assertEqual(0, proc.returncode, proc.stderr)
            lines = output.read_text(encoding="utf-8").splitlines()
            self.assertEqual(729, len(lines))
            got = {}
            for line, source in zip(lines, self.rows):
                record = json.loads(line)
                self.assertEqual(["id", "compatible", "left_implies_right"],
                                 list(record))
                self.assertEqual(set(record),
                                 {"id", "compatible", "left_implies_right"})
                self.assertEqual(source["id"], record["id"])
                self.assertIs(type(record["compatible"]), bool)
                self.assertIs(type(record["left_implies_right"]), bool)
                got[record["id"]] = (record["compatible"],
                                     record["left_implies_right"])
            self.assertEqual(expected, got)
            self.assertEqual(343, sum(v[0] for v in got.values()))
            self.assertEqual(125, sum(v[1] for v in got.values()))
            by_pair = {}
            for row in self.rows:
                by_pair[(row["left"], row["right"])] = got[row["id"]][0]
            self.assertEqual(0, sum(by_pair[(left, right)]
                                    != by_pair[(right, left)]
                                    for left, right in by_pair))


class PatternSemanticsTests(unittest.TestCase):
    def check(self, left, right, compatible, entails):
        decision = analyze_pair(left, right)
        self.assertEqual((compatible, entails),
                         (decision.compatible, decision.left_implies_right),
                         (left, right, decision))
        self.assertEqual("decided", decision.outcome, (left, right))
        return decision

    def test_ordered_a_b_c_positions(self):
        cases = [
            ("100", "1**", True, True),      # a true, b false, c false => a
            ("100", "10*", True, True),      # also b false
            ("100", "1*1", False, False),    # c true conflicts with c false
            ("001", "**1", True, True),      # c is the third position
            ("001", "1**", False, False),    # a is the first position
            ("010", "*1*", True, True),      # b is the second position
            ("010", "101", False, False),    # a=1,b=0,c=1 conflicts
            ("**1", "*0*", True, False),     # G-00034: c vs not b
            ("*10", "**1", False, False),    # G-00137: b and not c vs c
            ("11*", "1**", True, True),      # a and b implies a
            ("1**", "11*", True, False),     # a does not imply a and b
            ("*0*", "**1", True, False),
            ("0**", "*0*", True, False),
            ("0**", "1**", False, False),
            ("000", "000", True, True),
        ]
        for left, right, compatible, entails in cases:
            with self.subTest(left=left, right=right):
                self.check(left, right, compatible, entails)

    def test_model_counts_witnesses_follow_variable_order(self):
        same = self.check("1*0", "1*0", True, True)
        self.assertEqual(("a", "c"), same.atoms)
        self.assertEqual((1, 1, 1, 0), (same.left_models, same.right_models,
                                        same.intersection_models,
                                        same.counterexample_models))
        self.assertEqual({"a": True, "c": False}, same.witness)

        disjoint = self.check("1**", "0**", False, False)
        self.assertEqual(("a",), disjoint.atoms)
        self.assertEqual((1, 1, 0, 1), (disjoint.left_models, disjoint.right_models,
                                        disjoint.intersection_models,
                                        disjoint.counterexample_models))
        self.assertIsNone(disjoint.witness)
        self.assertEqual({"a": True}, disjoint.counterexample)

        all_versus_000 = self.check("***", "000", True, False)
        self.assertEqual(("a", "b", "c"), all_versus_000.atoms)
        self.assertEqual((8, 1, 1, 7), (all_versus_000.left_models,
                                        all_versus_000.right_models,
                                        all_versus_000.intersection_models,
                                        all_versus_000.counterexample_models))
        self.assertEqual({"a": False, "b": False, "c": False},
                         all_versus_000.witness)

    def test_empty_conjunction_and_explicit_constants(self):
        both_empty = self.check([], [], True, True)
        self.assertEqual((), both_empty.atoms)
        self.assertEqual((1, 1, 1, 0), (both_empty.left_models, both_empty.right_models,
                                        both_empty.intersection_models,
                                        both_empty.counterexample_models))

        empty_versus_a = self.check([], ["a"], True, False)
        self.assertEqual((2, 1, 1, 1), (empty_versus_a.left_models,
                                        empty_versus_a.right_models,
                                        empty_versus_a.intersection_models,
                                        empty_versus_a.counterexample_models))
        self.check(["a"], [], True, True)
        self.check(TRUE, ["a"], True, False)
        self.check("", ["a"], True, False)           # empty string = empty conjunction
        self.check(TRUE, TRUE, True, True)
        self.check([], FALSE, False, False)          # true does not imply false
        self.check(TRUE, FALSE, False, False)
        self.check("***", ["a"], True, False)
        self.check("***", "***", True, True)


class BindingIdentityTests(unittest.TestCase):
    def test_same_name_different_definitions_are_independent(self):
        left = bound("flag", definition="param")
        right = neg(bound("flag", definition="local"))
        for a, b, compatible, entails in (
                (left, right, True, False),
                (right, left, True, False)):
            decision = analyze_pair(a, b)
            self.assertEqual((compatible, entails),
                             (decision.compatible, decision.left_implies_right))
            self.assertEqual(2, len(decision.atoms))
        self.assertEqual("decided", decision.outcome)

        same = analyze_pair(bound("flag", definition="param"),
                            neg(bound("flag", definition="param")))
        self.assertFalse(same.compatible)
        self.assertFalse(same.left_implies_right)
        self.assertEqual(1, len(same.atoms))

    def test_explicit_binding_identity(self):
        left = bound("flag", binding="flag#param")
        right = neg(bound("flag", binding="flag#local"))
        diff = analyze_pair(left, right)
        self.assertTrue(diff.compatible)
        self.assertFalse(diff.left_implies_right)
        self.assertEqual(2, len(diff.atoms))

        same = analyze_pair(left, neg(bound("flag", binding="flag#param")))
        self.assertFalse(same.compatible)
        self.assertFalse(same.left_implies_right)

        # binding == name is the same atom as the bare bound name / plain "flag".
        bare = analyze_pair(bound("flag", binding="flag"), "flag")
        self.assertTrue(bare.compatible)
        self.assertTrue(bare.left_implies_right)
        self.assertEqual(1, len(bare.atoms))
        self.assertTrue(analyze_pair("flag", bound("flag", binding="flag")).left_implies_right)

    def test_same_name_different_read_versions_are_independent(self):
        v1 = bound("flag", version=1, read=10)
        v2 = bound("flag", version=2, read=20)
        different = analyze_pair(v1, v2)
        self.assertTrue(different.compatible)
        self.assertFalse(different.left_implies_right)
        self.assertEqual(2, len(different.atoms))

        same_read = analyze_pair(v1, neg(v1))
        self.assertFalse(same_read.compatible)
        self.assertFalse(same_read.left_implies_right)

        # A different read site is not silently folded into the earlier read.
        another_read = analyze_pair(v1, neg(bound("flag", version=1, read=11)))
        self.assertTrue(another_read.compatible)
        self.assertFalse(another_read.left_implies_right)
        self.assertEqual(2, len(another_read.atoms))

    def test_c1_chinese_names_and_repeated_predicates(self):
        c1_vs_c = analyze_pair("c1", "c")
        self.assertTrue(c1_vs_c.compatible)
        self.assertFalse(c1_vs_c.left_implies_right)
        self.assertEqual(2, len(c1_vs_c.atoms))

        c1_contradiction = analyze_pair("c1", "!c1")
        self.assertFalse(c1_contradiction.compatible)
        self.assertFalse(c1_contradiction.left_implies_right)
        self.assertEqual(1, len(c1_contradiction.atoms))

        old_vs_current = analyze_pair("旧值", "当前值")
        self.assertTrue(old_vs_current.compatible)
        self.assertFalse(old_vs_current.left_implies_right)
        self.assertEqual(2, len(old_vs_current.atoms))

        old_contradiction = analyze_pair("旧值", "!旧值")
        self.assertFalse(old_contradiction.compatible)

        named = analyze_pair(bound("旧值", definition="写入前"),
                             bound("旧值", definition="写入后"))
        self.assertTrue(named.compatible)
        self.assertFalse(named.left_implies_right)
        self.assertEqual(2, len(named.atoms))

        repeated = analyze_pair([bound("a"), bound("a")], [bound("a")])
        self.assertTrue(repeated.compatible)
        self.assertTrue(repeated.left_implies_right)
        self.assertEqual(("a",), repeated.atoms)
        self.assertEqual((1, 1), (repeated.left_models, repeated.right_models))


class OverwriteSequenceTests(unittest.TestCase):
    def test_later_assignment_overwrites_earlier_value(self):
        left = sequence(assign("x", False), assign("x", True),
                        guard(bound("x")))
        tautology = analyze_pair(left, TRUE)
        self.assertTrue(tautology.compatible)
        self.assertTrue(tautology.left_implies_right)
        self.assertEqual("decided", tautology.outcome)
        self.assertEqual((), tautology.atoms)

        versus_x = analyze_pair(left, ["x"])
        self.assertTrue(versus_x.compatible)
        self.assertFalse(versus_x.left_implies_right)
        self.assertEqual((2, 1, 1, 1), (versus_x.left_models, versus_x.right_models,
                                        versus_x.intersection_models,
                                        versus_x.counterexample_models))

    def test_guard_before_later_overwrite_remains_a_constraint(self):
        left = sequence(assign("x", False), guard(bound("x")),
                        assign("x", True))
        decision = analyze_pair(left, TRUE)
        self.assertFalse(decision.compatible)
        self.assertTrue(decision.left_implies_right)   # vacuous
        self.assertEqual("infeasible", decision.outcome)
        self.assertEqual("infeasible", decision.compatible_status)
        self.assertEqual("vacuous", decision.entailment_status)
        self.assertIs(False, decision.left_feasible)
        self.assertIsNone(decision.witness)
        self.assertTrue(any("vacuously" in note for note in decision.notes))
        self.assertFalse(analyze_pair(left, ["x"]).compatible)

    def test_assignment_order_decides_satisfiability(self):
        good = sequence(assign("x", False), assign("x", True),
                        guard(bound("x")))
        bad = sequence(assign("x", True), assign("x", False),
                       guard(bound("x")))
        self.assertEqual("decided", analyze_pair(good, TRUE).outcome)
        self.assertEqual((True, True),
                         (analyze_pair(good, TRUE).compatible,
                          analyze_pair(good, TRUE).left_implies_right))
        self.assertEqual("infeasible", analyze_pair(bad, TRUE).outcome)
        self.assertEqual((False, True),
                         (analyze_pair(bad, TRUE).compatible,
                          analyze_pair(bad, TRUE).left_implies_right))

    def test_reads_before_and_after_overwrite_are_distinct(self):
        before_only = sequence(guard(bound("x")), assign("x", False))
        decision = analyze_pair(before_only, TRUE)
        # If the pre-write read were replaced by the final local false, this
        # would be infeasible; instead it is exactly the input constraint x.
        self.assertEqual((True, True),
                         (decision.compatible, decision.left_implies_right))
        self.assertEqual((1, 2, 1, 0), (decision.left_models, decision.right_models,
                                        decision.intersection_models,
                                        decision.counterexample_models))

        versus_x = analyze_pair(before_only, bound("x"))
        self.assertTrue(versus_x.compatible)
        self.assertTrue(versus_x.left_implies_right)
        self.assertEqual((1, 1), (versus_x.left_models, versus_x.right_models))

        before_and_after = sequence(guard(bound("x")), assign("x", False),
                                    guard(bound("x")))
        self.assertEqual("infeasible", analyze_pair(before_and_after, TRUE).outcome)

    def test_assignment_rhs_reads_previous_binding(self):
        left = sequence(guard(neg(bound("x"))),
                        assign("x", neg(bound("x"))),
                        guard(bound("x")))
        decision = analyze_pair(left, neg(bound("x")))
        self.assertTrue(decision.compatible)
        self.assertTrue(decision.left_implies_right)
        self.assertEqual("decided", decision.outcome)
        self.assertEqual((1, 1), (decision.left_models, decision.right_models))
        reverse = analyze_pair(neg(bound("x")), left)
        self.assertTrue(reverse.left_implies_right)

    def test_explicit_version_assignment_matches_same_identity_only(self):
        left = sequence(
            assign("x", True, version=2),
            guard(bound("x", version=2)),
            guard(bound("x", version=1)),
        )
        same_version = analyze_pair(left, bound("x", version=1))
        self.assertTrue(same_version.compatible)
        self.assertTrue(same_version.left_implies_right)
        self.assertEqual((1, 1), (same_version.left_models, same_version.right_models))
        self.assertFalse(analyze_pair(left, neg(bound("x", version=1))).compatible)

    def test_local_assignments_do_not_leak_to_the_other_side(self):
        left = sequence(assign("x", True), guard(bound("x")))
        forward = analyze_pair(left, bound("x"))
        self.assertTrue(forward.compatible)
        self.assertFalse(forward.left_implies_right)
        self.assertEqual((2, 1), (forward.left_models, forward.right_models))
        reverse = analyze_pair(bound("x"), left)
        self.assertTrue(reverse.left_implies_right)

    def test_trace_alias_and_expected_false(self):
        trace = {"op": "trace", "steps": [
            {"op": "assign", "name": "x", "value": False},
            {"op": "guard", "condition": bound("x"), "expected": False},
        ]}
        delegated = analyze_pair(trace, TRUE)
        self.assertTrue(delegated.compatible)
        self.assertTrue(delegated.left_implies_right)

        negated_guard = sequence(guard(bound("x"), expected=False))
        decision = analyze_pair(negated_guard, neg(bound("x")))
        self.assertTrue(decision.compatible)
        self.assertTrue(decision.left_implies_right)
        self.assertTrue(analyze_pair(neg(bound("x")), negated_guard).left_implies_right)


class UnknownBudgetAndInfeasibleTests(unittest.TestCase):
    def test_unknown_atoms_never_claim_compatibility(self):
        p = {"op": "opaque", "predicate": "x > 0"}
        q = {"op": "opaque", "predicate": "y > 0"}
        decision = analyze_pair(p, q)
        self.assertFalse(decision.compatible)
        self.assertFalse(decision.left_implies_right)
        self.assertEqual("unknown", decision.outcome)
        self.assertEqual("unknown", decision.compatible_status)
        self.assertEqual("unknown", decision.entailment_status)
        self.assertIsNone(decision.left_feasible)
        self.assertIsNone(decision.right_feasible)
        self.assertEqual(2, len(decision.opaque_atoms))
        self.assertIsNone(decision.witness)
        self.assertIsNone(decision.counterexample)

    def test_opaque_identity_and_boolean_skeleton_policy(self):
        p = {"op": "opaque", "predicate": "x > 0"}
        same = analyze_pair(p, p)
        self.assertFalse(same.compatible)             # still no concrete witness
        self.assertTrue(same.left_implies_right)      # p => p is skeleton-sound
        self.assertEqual(("unknown", "unknown", "entailed"),
                         (same.outcome, same.compatible_status,
                          same.entailment_status))

        contradiction = analyze_pair(p, neg(p))
        self.assertFalse(contradiction.compatible)
        self.assertFalse(contradiction.left_implies_right)
        self.assertEqual("incompatible", contradiction.compatible_status)
        self.assertEqual("unknown", contradiction.entailment_status)

        implies_true = analyze_pair(p, TRUE)
        self.assertFalse(implies_true.compatible)
        self.assertTrue(implies_true.left_implies_right)
        self.assertEqual("entailed", implies_true.entailment_status)

    def test_compare_atoms_are_not_independent_boolean_witnesses(self):
        gt = {"op": "compare", "left": "x", "cmp": ">", "right": 0}
        lt = {"op": "compare", "left": "x", "cmp": "<", "right": 0}
        decision = analyze_pair(gt, lt)
        self.assertFalse(decision.compatible)         # not "two independent bits"
        self.assertFalse(decision.left_implies_right)
        self.assertEqual("unknown", decision.outcome)
        self.assertEqual(2, len(decision.opaque_atoms))
        self.assertIsNone(decision.witness)

        identical = analyze_pair(gt, gt)
        self.assertFalse(identical.compatible)
        self.assertTrue(identical.left_implies_right)

    def test_bare_unknown_is_distinct_and_not_an_empty_conjunction(self):
        unknown = {"op": "unknown"}
        twice = analyze_pair(unknown, unknown)
        self.assertFalse(twice.compatible)
        self.assertFalse(twice.left_implies_right)    # fresh identity per occurrence
        self.assertEqual("unknown", twice.outcome)

        versus_a = analyze_pair(unknown, ["a"])
        self.assertFalse(versus_a.compatible)
        self.assertFalse(versus_a.left_implies_right)

        empty_conjunction = analyze_pair([], TRUE)
        self.assertEqual("decided", empty_conjunction.outcome)
        self.assertTrue(empty_conjunction.compatible)
        self.assertTrue(empty_conjunction.left_implies_right)

        unknown_versus_true = analyze_pair(unknown, TRUE)
        self.assertEqual("unknown", unknown_versus_true.outcome)
        self.assertFalse(unknown_versus_true.compatible)
        self.assertTrue(unknown_versus_true.left_implies_right)

        missing_left = analyze_pair(None, TRUE)
        self.assertEqual("unknown", missing_left.outcome)
        self.assertFalse(missing_left.compatible)
        self.assertIsNone(missing_left.left_feasible)

    def test_empty_antecedent_is_infeasible_not_executable(self):
        a = bound("a")
        contradictory = conj(a, neg(a))
        vacuous = analyze_pair(contradictory, TRUE)
        self.assertFalse(vacuous.compatible)
        self.assertTrue(vacuous.left_implies_right)
        self.assertEqual("infeasible", vacuous.outcome)
        self.assertEqual("infeasible", vacuous.compatible_status)
        self.assertEqual("vacuous", vacuous.entailment_status)
        self.assertIs(False, vacuous.left_feasible)
        self.assertIsNone(vacuous.witness)
        self.assertIsNone(vacuous.counterexample)
        self.assertTrue(any("vacuously" in note for note in vacuous.notes))

        both_false = analyze_pair(contradictory, contradictory)
        self.assertEqual((False, True),
                         (both_false.compatible, both_false.left_implies_right))
        self.assertEqual("infeasible", both_false.outcome)

        # A satisfiable left does NOT imply an unsatisfiable right.
        denied = analyze_pair(a, contradictory)
        self.assertEqual("decided", denied.outcome)
        self.assertFalse(denied.compatible)
        self.assertFalse(denied.left_implies_right)
        self.assertIs(True, denied.left_feasible)
        self.assertIs(False, denied.right_feasible)
        self.assertEqual("not_entailed", denied.entailment_status)

        literal_false = analyze_pair(FALSE, TRUE)
        self.assertEqual("infeasible", literal_false.outcome)
        self.assertTrue(literal_false.left_implies_right)
        self.assertIs(False, literal_false.left_feasible)

    def test_infeasible_left_overrides_opaque_unknown(self):
        opaque = {"op": "opaque", "predicate": "x > 0"}
        decision = analyze_pair([FALSE, opaque], TRUE)
        self.assertFalse(decision.compatible)
        self.assertTrue(decision.left_implies_right)
        self.assertEqual("infeasible", decision.outcome)
        self.assertEqual("vacuous", decision.entailment_status)
        self.assertIs(False, decision.left_feasible)
        self.assertIn("opaque(x > 0)", decision.opaque_atoms)

    def test_budget_boundaries_and_conservative_fallback(self):
        variables = [bound(f"v{i}") for i in range(12)]
        at_limit = analyze_pair(variables, TRUE)
        self.assertEqual("decided", at_limit.outcome)
        self.assertTrue(at_limit.compatible)
        self.assertTrue(at_limit.left_implies_right)
        self.assertEqual((1, 4096), (at_limit.left_models, at_limit.right_models))

        over = analyze_pair([bound(f"v{i}") for i in range(13)], TRUE)
        self.assertEqual("over_budget", over.outcome)
        self.assertEqual("over_budget", over.compatible_status)
        self.assertEqual("over_budget", over.entailment_status)
        self.assertEqual((False, False), (over.compatible, over.left_implies_right))
        self.assertIsNone(over.left_feasible)
        self.assertIsNone(over.right_feasible)
        self.assertIsNone(over.left_models)
        self.assertIsNone(over.right_models)
        self.assertIsNone(over.intersection_models)
        self.assertIsNone(over.counterexample_models)
        self.assertEqual((), over.atoms)
        self.assertTrue(any("budget" in note for note in over.notes))

        # Each guard is independent; exceeding one must not fall back to a guess.
        atom_budget = analyze_pair([bound("a"), bound("b")], TRUE,
                                   GuardLimits(max_atoms=1))
        self.assertEqual("over_budget", atom_budget.outcome)
        self.assertEqual((False, False),
                         (atom_budget.compatible, atom_budget.left_implies_right))

        node_budget = analyze_pair([TRUE] * 600, TRUE, GuardLimits(max_nodes=50))
        self.assertEqual("over_budget", node_budget.outcome)

        depth_budget = analyze_pair(neg(neg(neg(TRUE))), TRUE,
                                    GuardLimits(max_depth=3))
        self.assertEqual("over_budget", depth_budget.outcome)
        self.assertFalse(depth_budget.left_implies_right)

        step_budget = analyze_pair(
            sequence(*[guard(bound("x")) for _ in range(5)]), TRUE,
            GuardLimits(max_steps=3))
        self.assertEqual("over_budget", step_budget.outcome)


class DisjunctionLogicTests(unittest.TestCase):
    def test_disjunction_and_empty_operands(self):
        a, b = bound("a"), bound("b")
        left_or = analyze_pair(disj(a, b), a)
        self.assertTrue(left_or.compatible)
        self.assertFalse(left_or.left_implies_right)
        self.assertEqual((3, 2, 2, 1), (left_or.left_models, left_or.right_models,
                                        left_or.intersection_models,
                                        left_or.counterexample_models))

        right_or = analyze_pair(a, disj(a, b))
        self.assertTrue(right_or.compatible)
        self.assertTrue(right_or.left_implies_right)

        xor_like = analyze_pair(disj(a, b), disj(neg(a), neg(b)))
        self.assertTrue(xor_like.compatible)
        self.assertFalse(xor_like.left_implies_right)

        false_or = analyze_pair(disj(), TRUE)
        self.assertEqual("infeasible", false_or.outcome)
        self.assertFalse(false_or.compatible)
        self.assertTrue(false_or.left_implies_right)

        empty_and = analyze_pair(conj(), TRUE)
        self.assertEqual("decided", empty_and.outcome)
        self.assertTrue(empty_and.compatible)
        self.assertTrue(empty_and.left_implies_right)

        demorgan = analyze_pair(neg(disj(a, b)), conj(neg(a), neg(b)))
        self.assertTrue(demorgan.compatible)
        self.assertTrue(demorgan.left_implies_right)
        self.assertTrue(analyze_pair(conj(neg(a), neg(b)),
                                     neg(disj(a, b))).left_implies_right)

    def test_negated_pattern_and_repeated_predicates(self):
        negated = analyze_pair(neg("**1"), "**0")
        self.assertTrue(negated.compatible)
        self.assertTrue(negated.left_implies_right)
        self.assertEqual(("c",), negated.atoms)
        self.assertTrue(analyze_pair("**0", neg("**1")).left_implies_right)

        duplicated = analyze_pair(disj(bound("a"), bound("a")), bound("a"))
        self.assertTrue(duplicated.compatible)
        self.assertTrue(duplicated.left_implies_right)
        self.assertEqual(1, len(duplicated.atoms))


class CliContractTests(unittest.TestCase):
    def test_cli_mixed_rows_explain_and_metadata(self):
        rows = [
            {"id": "mix-a", "left": "1**", "right": "11*",
             "metadata": {"source": "synthetic"}, "note": "ignored"},
            {"id": "mix-b",
             "left": sequence(assign("x", False), guard(bound("x"))),
             "right": TRUE},
            {"id": "mix-c", "left": {"op": "opaque", "predicate": "x > 0"},
             "right": {"op": "opaque", "predicate": "y > 0"}},
            {"id": "mix-d", "left": [bound(f"v{i}") for i in range(13)],
             "right": TRUE},
            {"id": "mix-e", "left": [], "right": []},
            {"id": "mix-f", "right": "1**"},       # missing left => unknown
        ]
        expected = {
            "mix-a": (True, False),
            "mix-b": (False, True),
            "mix-c": (False, False),
            "mix-d": (False, False),
            "mix-e": (True, True),
            "mix-f": (False, False),
        }
        expected_outcomes = ["decided", "infeasible", "unknown", "over_budget",
                             "decided", "unknown"]
        with tempfile.TemporaryDirectory() as tmp:
            input_path = Path(tmp) / "input.jsonl"
            output_path = Path(tmp) / "observed.jsonl"
            explain_path = Path(tmp) / "explain.jsonl"
            input_path.write_text(
                "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
                encoding="utf-8")
            original = input_path.read_bytes()

            proc = run_cli(input_path, "--output", output_path,
                           "--explain", explain_path)
            self.assertEqual(0, proc.returncode, proc.stderr)
            self.assertEqual(original, input_path.read_bytes())

            output = read_jsonl(output_path)
            self.assertEqual([row["id"] for row in rows],
                             [record["id"] for record in output])
            for record in output:
                self.assertEqual(["id", "compatible", "left_implies_right"],
                                 list(record))
                self.assertIs(type(record["compatible"]), bool)
                self.assertIs(type(record["left_implies_right"]), bool)
                self.assertEqual(expected[record["id"]],
                                 (record["compatible"],
                                  record["left_implies_right"]))

            explained = read_jsonl(explain_path)
            self.assertEqual([row["id"] for row in rows],
                             [record["id"] for record in explained])
            self.assertEqual(expected_outcomes,
                             [record["outcome"] for record in explained])
            by_id = {record["id"]: record for record in explained}
            self.assertTrue(by_id["mix-b"]["entailment_status"] == "vacuous")
            self.assertIs(False, by_id["mix-b"]["left_feasible"])
            self.assertIsNone(by_id["mix-b"]["witness"])
            self.assertEqual(["opaque(x > 0)", "opaque(y > 0)"],
                             by_id["mix-c"]["opaque_atoms"])
            self.assertIsNone(by_id["mix-c"]["witness"])
            self.assertEqual("over_budget", by_id["mix-d"]["compatible_status"])
            self.assertEqual("over_budget", by_id["mix-d"]["entailment_status"])
            self.assertIsNone(by_id["mix-d"]["left_models"])
            self.assertEqual([], by_id["mix-e"]["atoms"])
            self.assertEqual("unknown", by_id["mix-f"]["outcome"])
            self.assertIsNone(by_id["mix-f"]["left_feasible"])

            # Explain and answer files are distinct; public rows never carry details.
            self.assertNotIn("outcome", output[0])
            self.assertNotIn("metadata", output[0])

    def test_cli_stdout_matches_file_and_can_omit_explain(self):
        with tempfile.TemporaryDirectory() as tmp:
            output_path = Path(tmp) / "observed.jsonl"
            proc_file = run_cli(FIXTURE, "--output", output_path)
            proc_stdout = run_cli(FIXTURE)
            self.assertEqual(0, proc_file.returncode, proc_file.stderr)
            self.assertEqual(0, proc_stdout.returncode, proc_stdout.stderr)
            self.assertEqual(output_path.read_text(encoding="utf-8"),
                             proc_stdout.stdout)
            self.assertEqual(729, len(proc_stdout.stdout.splitlines()))

    def test_cli_rejects_malformed_input_and_refuses_to_overwrite_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_path = Path(tmp) / "bad.jsonl"
            bad_path.write_text('{"id":"bad","left":"1*","right":"***"}\n',
                                encoding="utf-8")
            out_path = Path(tmp) / "out.jsonl"
            proc = run_cli(bad_path, "--output", out_path)
            self.assertEqual(2, proc.returncode)
            self.assertIn("pattern", proc.stderr)
            self.assertFalse(out_path.exists())

            dup_path = Path(tmp) / "dup.jsonl"
            dup_path.write_text(
                '{"id":"same","left":"***","right":"***"}\n'
                '{"id":"same","left":"1**","right":"***"}\n',
                encoding="utf-8")
            dup_proc = run_cli(dup_path, "--output", out_path)
            self.assertEqual(2, dup_proc.returncode)
            self.assertIn("duplicate id", dup_proc.stderr)

            original = bad_path.read_bytes()
            same_path = run_cli(bad_path, "--output", bad_path)
            self.assertEqual(2, same_path.returncode)
            self.assertIn("must not overwrite", same_path.stderr)
            self.assertEqual(original, bad_path.read_bytes())

    def test_programmatic_public_and_explain_helpers(self):
        decision = analyze_pair("**1", "*0*")
        self.assertEqual({"id": "x", "compatible": True,
                          "left_implies_right": False},
                         public_row("x", decision))
        detail = explain_record("x", decision)
        self.assertEqual("decided", detail["outcome"])
        self.assertIn("witness", detail)
        self.assertIsNotNone(detail["witness"])

    def test_bad_condition_shapes_raise_guard_input_error(self):
        for bad in ({"op": "no_such_op"}, {"op": "literal", "value": 1},
                    {"op": "not"}, {"op": "and", "args": "a"}, "1*",
                    {"op": "bound_bool", "name": ""}):
            with self.subTest(bad=bad):
                with self.assertRaises(GuardInputError):
                    analyze_pair(bad, TRUE)


if __name__ == "__main__":
    unittest.main()
