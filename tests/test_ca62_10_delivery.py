"""CA62-10 delivery: call-event identity, pre-write providers, chained
contracts, builtin/numeric frontend distinctions and bounded abstention."""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from codeatlas import conditions as C
from codeatlas.condition_audit import validate_snapshot_conditions
from codeatlas.pipeline import build_snapshot
from codeatlas.search import search_snapshot
from codeatlas.store import Store
from scripts import ca62_09_collector as collector

HEAD = """from dataclasses import dataclass
@dataclass
class Tank:
    fuel: int
"""
CALL_HEAD = HEAD + '''def need(n: int) -> int:
    """@pre n >= 0"""
    return n
def charge(t: Tank, d: int) -> int:
'''
WRITE = "t.fuel=max(0,t.fuel-d)\nreturn t.fuel"


def row(source: str, *, entry: str = "charge", before=None, params=None, enabled: bool = True):
    return {"id": "r", "path": "calc.py", "entry": entry, "assertions_enabled": enabled,
            "before": {"t.fuel": 10} if before is None else before,
            "params": {"a": False, "d": 1} if params is None else params, "source": source}


def build(source: str, *, extra=None, path: str = "calc.py", enabled: bool = True):
    with tempfile.TemporaryDirectory(prefix="ca6210-test-") as td:
        root = Path(td)
        (root / path).write_text(source, encoding="utf-8")
        for name, text in (extra or {}).items():
            (root / name).write_text(text, encoding="utf-8")
        snap = build_snapshot(root, snapshot_id="ca6210", seq=1, assertions_enabled=enabled)
        Store(root / "audit.sqlite", root).save_snapshot(snap)
        reopened = Store(root / "audit.sqlite", root).get_snapshot_raw()
        return snap, reopened


def collect_rows(rows):
    with tempfile.TemporaryDirectory(prefix="ca6210-collect-") as td:
        p = Path(td) / "in.jsonl"
        unique = []
        for idx, r in enumerate(rows):
            item = dict(r)
            item["id"] = "%s-%d" % (r.get("id", "r"), idx)
            unique.append(item)
        p.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in unique), encoding="utf-8")
        answers, evidence = collector.collect(p)
        return answers, evidence


class CallEventIdentityTests(unittest.TestCase):
    def test_two_call_sites_have_independent_runtime_events_and_slots(self):
        source = CALL_HEAD + ("    need(d)\n    need(-d)\n    " + WRITE.replace("\n", "\n    ") + "\n")
        snap, reopened = build(source)
        self.assertEqual(validate_snapshot_conditions(snap), [])
        self.assertEqual(validate_snapshot_conditions(reopened), [])
        events = snap["call_events"]
        self.assertEqual(len(events), 2)
        self.assertEqual(len({e["id"] for e in events}), 2)
        self.assertEqual(len({e["call_site"]["id"] for e in events}), 2)
        self.assertEqual([e["display_chain"] for e in events], ["charge->need", "charge->need"])
        self.assertTrue(all(e["call_site"]["function_id"] == "fn:calc.py:charge" for e in events))
        expected_lines = [i + 1 for i, line in enumerate(source.splitlines())
                          if ("need(d)" in line or "need(-d)" in line) and "def " not in line]
        self.assertEqual([e["call_site"]["start_line"] for e in events], expected_lines)
        assumptions = [a for a in snap["condition_assumptions"] if a["source"] == "call_pre"]
        self.assertEqual(len(assumptions), 2)
        self.assertEqual({a["call_instance"] for a in assumptions}, {e["id"] for e in events})
        self.assertEqual({a["call_event_id"] for a in assumptions}, {e["id"] for e in events})
        self.assertEqual([a["raw"] for a in assumptions], ["n >= 0", "n >= 0"])
        displays = [a["condition"]["display"] for a in assumptions]
        self.assertIn("参数 d ≥ 0", displays)
        self.assertIn("-参数 d ≥ 0", displays)
        for a in assumptions:
            ev = next(e for e in events if e["id"] == a["call_event_id"])
            self.assertEqual(a["parameter_bindings"], ev["parameter_slots"])
            self.assertEqual(a["target_binding"], ev["target_binding"])
            self.assertEqual(a["call_chain"], ev["call_chain"])
        row0 = row(source, params={"d": 0})
        answers, evidence = collect_rows([row0])
        self.assertEqual(answers[0]["non_increasing"], True)
        self.assertEqual(answers[0]["strict_decrease"], False)
        # Both actually executed calls are reverse-lookupable from the row evidence.
        detail = evidence["row_evaluations"][0]["predicates"]["non_increasing"]
        self.assertEqual(detail["call_instances"], sorted(e["id"] for e in events))
        self.assertEqual(len(detail["call_events"]), 2)
        self.assertEqual(collector.validate_evidence_document(evidence, deep_source=True), [])

    def test_same_line_calls_are_distinct_events_and_bad_slot_is_rejected(self):
        source = CALL_HEAD + "    need(d); need(-d)\n    " + WRITE.replace("\n", "\n    ") + "\n"
        snap, _ = build(source)
        self.assertEqual(validate_snapshot_conditions(snap), [])
        self.assertEqual(len(snap["call_events"]), 2)
        self.assertEqual(len({e["id"] for e in snap["call_events"]}), 2)
        self.assertEqual(len({e["call_site"]["id"] for e in snap["call_events"]}), 2)
        bad = copy.deepcopy(snap)
        bad["call_events"][0]["parameter_slots"][0]["argument_term"] = {
            "node": "const", "value": 99, "type": "int"}
        errs = validate_snapshot_conditions(bad)
        self.assertTrue(any("parameter_slots_mismatch" in e for e in errs), errs)
        bad2 = copy.deepcopy(snap)
        assumptions = [a for a in bad2["condition_assumptions"] if a["source"] == "call_pre"]
        assumptions[0]["call_event_id"] = assumptions[1]["call_event_id"]
        self.assertTrue(validate_snapshot_conditions(bad2))
        _, evidence = collect_rows([row(source)])
        doc = copy.deepcopy(evidence)
        g = next(iter(doc["groups"].values()))
        g["call_events"][0]["parameter_slots"][0]["argument_term"] = {
            "node": "const", "value": 99, "type": "int"}
        self.assertTrue(collector.validate_evidence_document(doc, deep_source=False))
        self.assertTrue(collector.validate_evidence_document(doc, deep_source=True))

    def test_one_syntax_site_has_separate_runtime_occurrences_across_entries(self):
        source = HEAD + '''def need(n: int) -> int:
    """@pre n >= 0"""
    return n
def mid(x: int) -> int:
    return need(x)
def charge_a(t: int) -> int:
    return mid(t)
def charge_b(t: int) -> int:
    return mid(t + 1)
'''
        snap, reopened = build(source)
        self.assertEqual(validate_snapshot_conditions(snap), [])
        need_events = [e for e in snap["call_events"] if e["target_binding"]["name"] == "need"]
        self.assertEqual(len(need_events), 3)
        self.assertEqual(len({e["id"] for e in need_events}), 3)
        self.assertEqual(len({e["call_site"]["id"] for e in need_events}), 1)
        self.assertEqual({e["entry"] for e in need_events}, {"mid", "charge_a", "charge_b"})
        self.assertEqual(len(snap["call_events"]), len(reopened["call_events"]))

    def test_recursive_dispatch_retains_event_and_reason(self):
        snap, _ = build("def rec(x: int) -> int:\n    return rec(x)\n")
        self.assertEqual(validate_snapshot_conditions(snap), [])
        events = snap["call_events"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["outcome"], "recursive_call_opaque")
        self.assertIn("递归", events[0]["outcome_reason"])
        claim = next(c for c in snap["claims"] if c["predicate"] == "normal_return")
        self.assertNotEqual(claim["strength"], "proved")


class ValueProviderTests(unittest.TestCase):
    def test_explicit_branch_providers_follow_the_feasible_path(self):
        cases = [
            ("if a:\n    t.fuel=0\n" + WRITE, {True: (True, False), False: (True, True)}),
            ("if a:\n    t.fuel=-1\n" + WRITE, {True: (False, False), False: (True, True)}),
            ("if not a:\n    t.fuel=0\n" + WRITE, {True: (True, True), False: (True, False)}),
            ("if a:\n    z=0\n    t.fuel=z\n" + WRITE, {True: (True, False), False: (True, True)}),
            ("if a:\n    t.fuel=0\n    v=t.fuel\n" + WRITE, {True: (True, False), False: (True, True)}),
        ]
        for body, expected in cases:
            source = HEAD + "def charge(t: Tank, d: int, a: bool) -> int:\n" + \
                "".join("    " + line + "\n" for line in body.splitlines())
            rows = [row(source, params={"a": a, "d": 1}) for a in (True, False)]
            answers, evidence = collect_rows(rows)
            self.assertEqual(collector.validate_evidence_document(evidence, deep_source=True), [])
            for ans, a in zip(answers, (True, False)):
                self.assertEqual((ans["non_increasing"], ans["strict_decrease"]), expected[a], (body, a))
            snap = collector._build_group(collector._group_key(rows[0]))["snapshot"]
            claim = next(c for c in snap["claims"] if c["predicate"] == "non_increasing"
                         and c["scope"].get("comparison_basis") == "pre_store_value")
            models = claim["structured_condition"]["path_models"]
            kinds = [pm["prewrite_provider"].get("kind") for pm in models]
            self.assertEqual(sorted(kinds), ["entry_field", "write"])
            for row_ev, a in zip(evidence["row_evaluations"], (True, False)):
                paths = row_ev["predicates"]["non_increasing"]["paths"]
                self.assertEqual(len(paths), 2)
                resolved = [p for p in paths if p["status"] == "resolved"]
                self.assertEqual(len(resolved), 1)
                self.assertEqual(resolved[0]["value"], expected[a][0])

    def test_unknown_callback_or_unsupported_value_provider_abstains(self):
        source_head = HEAD + "def charge(t: Tank, d: int, a: bool, hook: 'Rule') -> int:\n"
        def src(body):
            return source_head + "".join("    " + x + "\n" for x in body.splitlines())
        cases = [
            ("hook(d)\n" + WRITE, None),
            ("t.fuel=0\nhook(d)\n" + WRITE, None),
            ("t.fuel=t.fuel+1\n" + WRITE, None),
            ("old=t.fuel\nt.fuel=0\nt.fuel=max(0,old-d)\nreturn t.fuel", None),
        ]
        for body, expected in cases:
            source = src(body)
            ans, evidence = collect_rows([row(source)])
            self.assertEqual((ans[0]["non_increasing"], ans[0]["strict_decrease"]), (None, None), body)
            self.assertEqual(collector.validate_evidence_document(evidence, deep_source=True), [])
        # A later explicit constant write overwrites the callback uncertainty.
        source = src("hook(d)\nt.fuel=0\n" + WRITE)
        ans, _ = collect_rows([row(source)])
        self.assertEqual((ans[0]["non_increasing"], ans[0]["strict_decrease"]), (True, False))
        # Captured-read comparison stays distinct from a field's write-pre value.
        snap = collector._build_group(collector._group_key(row(src(
            "old=t.fuel\nt.fuel=0\nt.fuel=max(0,old-d)\nreturn t.fuel"))))["snapshot"]
        bases = {c["scope"].get("comparison_basis") for c in snap["claims"]
                 if c["predicate"] in ("non_increasing", "strict_decrease")}
        self.assertIn("captured_read", bases)
        self.assertNotIn("pre_store_value", bases)


class ChainAndAssumptionTests(unittest.TestCase):
    def _bindings(self):
        d = {"schema": C.BINDING_SCHEMA, "kind": "param", "name": "d", "type": "int",
             "entry": "charge", "function_id": "fn:calc.py:charge", "function": "charge",
             "path": "calc.py", "slot": 0, "definition_span": {}, "call_instance": "entry"}
        d["id"] = "binding:param:" + C._digest({k: v for k, v in d.items() if k != "id"})[:20]
        return d

    def test_chained_comparison_evaluates_adjacent_shared_operand(self):
        b = self._bindings()
        cond = C.parse_condition_text("-10 < d < 0", lambda n: C.term_ref(b, "参数 d") if n == "d" else None)
        self.assertIsNotNone(cond)
        self.assertEqual(cond["node"], "and")
        self.assertEqual(cond["args"][0]["right"]["binding"]["id"], b["id"])
        self.assertEqual(cond["args"][1]["left"]["binding"]["id"], b["id"])
        vals = {-11: False, -10: False, -9: True, -1: True, 0: False, 1: False}
        for v, want in vals.items():
            self.assertEqual(bool(C.evaluate_condition(cond, lambda _: v)), want, v)
        self.assertIsNone(C.parse_condition_text("-10 < abs(d) < 0", lambda n: C.term_ref(b, "参数 d") if n == "d" else None))
        self.assertIsNone(C.parse_condition_text("d is 1", lambda n: C.term_ref(b, "参数 d") if n == "d" else None))
        bounded = C.parse_condition_text("0 <= d <= 10", lambda n: C.term_ref(b, "参数 d") if n == "d" else None)
        goal = C.parse_condition_text("d >= 0", lambda n: C.term_ref(b, "参数 d") if n == "d" else None)
        self.assertTrue(C.condition_feasibility(bounded))
        self.assertTrue(C.condition_entails(bounded, goal))
        bad = C.parse_condition_text("d >= 0 and d < 0", lambda n: C.term_ref(b, "参数 d") if n == "d" else None)
        self.assertIs(C.condition_feasibility(bad), False)
        self.assertFalse(C.condition_entails(bad, goal))

    def test_chained_helper_contract_substitutes_middle_operand(self):
        source = CALL_HEAD.replace('"""@pre n >= 0"""', '"""@pre -10 < n < 0"""') + \
            "    need(-d)\n    " + WRITE.replace("\n", "\n    ") + "\n"
        snap, _ = build(source)
        self.assertEqual(validate_snapshot_conditions(snap), [])
        assumptions = [a for a in snap["condition_assumptions"] if a["source"] == "call_pre"]
        self.assertEqual(len(assumptions), 1)
        self.assertEqual(assumptions[0]["condition"]["display"], "-10 < -参数 d 且 -参数 d < 0")
        self.assertEqual(assumptions[0]["condition"]["node"], "and")
        # d=1 => need(-1) satisfies -10 < -1 < 0 and the write formula is pre-store valid.
        ans_valid, _ = collect_rows([row(source, params={"d": 1})])
        self.assertEqual((ans_valid[0]["non_increasing"], ans_valid[0]["strict_decrease"]), (True, True))
        # d=-1 => need(1) violates the chain contract; no feasible typed path.
        ans_bad, _ = collect_rows([row(source, params={"d": -1})])
        self.assertEqual((ans_bad[0]["non_increasing"], ans_bad[0]["strict_decrease"]), (None, None))

    def test_joint_contradictory_assumptions_block_omission_and_opaque_stays(self):
        head = HEAD + "def charge(t: Tank, d: int) -> int:\n"
        # Two supported premises that are jointly infeasible must not justify
        # omitting d >= 0 from the displayed condition.
        src = head + '    """@pre d >= 0\n    @pre d < 0"""\n    ' + WRITE.replace("\n", "\n    ") + "\n"
        snap, _ = build(src)
        claim = next(c for c in snap["claims"] if c["predicate"] == "non_increasing"
                     and c["scope"].get("comparison_basis") == "pre_store_value")
        reqs = claim["structured_condition"]["requirements"]
        dec = next(r for r in reqs if r["kind"] == "decrement_lower_bound")
        self.assertTrue(dec["shown"])
        self.assertIn("d ≥ 0", claim["value"])
        self.assertEqual(validate_snapshot_conditions(snap), [])
        ans, _ = collect_rows([row(src, params={"d": -1})])
        self.assertIsNone(ans[0]["non_increasing"])
        self.assertIsNone(ans[0]["strict_decrease"])
        # Opaque obligations stay registered and block concrete evaluation even
        # when a separately supported premise allows a valid display omission.
        src = head + '    """@pre d >= 0\n    @pre abs(d) > 10"""\n    ' + WRITE.replace("\n", "\n    ") + "\n"
        snap, _ = build(src)
        opaque = [a for a in snap["condition_assumptions"]
                  if a["source"] == "entry_pre" and a["condition"]["node"] == "opaque"]
        self.assertEqual(len(opaque), 1)
        self.assertEqual(validate_snapshot_conditions(snap), [])
        ans, evidence = collect_rows([row(src, params={"d": 1})])
        self.assertIsNone(ans[0]["non_increasing"])
        self.assertIsNone(ans[0]["strict_decrease"])
        self.assertTrue(evidence["row_evaluations"][0]["predicates"]["non_increasing"].get("error"))


class NumericFrontendTests(unittest.TestCase):
    def test_preflight10_gap_norm_zero_reopen_and_search(self):
        source = '''def gap(x: int) -> int:
    return abs(-x) - x
def norm(x: int) -> int:
    return (not not x) - x
def zero(x: int) -> int:
    return x - x
'''
        snap, reopened = build(source, path="maths.py")
        claims = {c["subject"].split(":")[-1]: c for c in snap["claims"]
                  if c["predicate"] == "normal_return"}
        self.assertEqual(claims["gap"]["value"], "(abs(x) - x)")
        self.assertEqual(claims["gap"]["strength"], "proved")
        self.assertEqual(claims["norm"]["value"], "(bool_as_int((!(!x))) - x)")
        self.assertEqual(claims["zero"]["strength"], "proved")
        self.assertEqual(claims["zero"]["value"], "0")
        entities = {e["name"]: e for e in snap["entities"] if e["kind"] == "function"}
        self.assertEqual(entities["gap"]["result"], "(abs(x) - x)")
        self.assertEqual(entities["gap"]["status"], "modeled")
        self.assertEqual(entities["zero"]["behavior_tags"].count("returns_zero"), 1)
        self.assertNotIn("returns_zero", entities["gap"]["behavior_tags"])
        self.assertNotIn("returns_zero", entities["norm"]["behavior_tags"])
        self.assertTrue(any(x["title"] == "zero" and x["strength"] == "proved"
                            for x in search_snapshot(snap, "哪些函数正常返回零")["results"]))
        self.assertFalse(any(x["title"] in ("gap", "norm")
                             for x in search_snapshot(snap, "哪些函数正常返回零")["results"]))
        # Reopened JSON/SQLite projection retains exact expression and claims.
        self.assertEqual(reopened["claims"], snap["claims"])
        # Independent finite witness table for the builtin identity.
        for x in (-5, -3, -1, 0, 1, 2):
            self.assertEqual(abs(-x) - x, abs(x) - x)
            self.assertEqual(int(not not x) - x, (1 if x else 0) - x)
            self.assertEqual(x - x, 0)

    def test_builtin_abs_normalization_and_shadowed_or_unresolved_names(self):
        base_head = "def f(x: int) -> int:\n    return "
        # Unbound builtin: abs(-x) -> abs(x), including nested idempotence.
        snap, _ = build(base_head + "abs(-x)\n")
        self.assertEqual(next(c for c in snap["claims"] if c["predicate"] == "normal_return")["value"], "abs(x)")
        snap, _ = build(base_head + "abs(abs(-x))\n")
        self.assertEqual(next(c for c in snap["claims"] if c["predicate"] == "normal_return")["value"], "abs(x)")
        # Local definition shadows the builtin.
        local = "def abs(x: int) -> int:\n    return 5\n" + base_head + "abs(x)\n"
        snap, _ = build(local)
        self.assertEqual(next(c for c in snap["claims"] if c["predicate"] == "normal_return")["value"], "5")
        # Explicit import resolves to the imported model, not the builtin.
        snap, _ = build("from helpers import abs\n" + base_head + "abs(x)\n",
                        extra={"helpers.py": "def abs(x: int) -> int:\n    return x*x\n"})
        self.assertEqual(next(c for c in snap["claims"] if c["predicate"] == "normal_return")["value"], "(x * x)")
        # Explicit unresolved import is NOT silently treated as builtin abs.
        snap, _ = build("from nowhere import abs\n" + base_head + "abs(x)\n")
        claim = next(c for c in snap["claims"] if c["predicate"] == "normal_return")
        entity = next(e for e in snap["entities"] if e["name"] == "f")
        self.assertEqual(entity["status"], "partial")
        self.assertTrue(entity.get("result", "").startswith("$r"))
        self.assertNotEqual(claim["strength"], "proved")
        self.assertIn("目标实现", " ".join(claim.get("unknowns") or []))

    def test_double_negation_keeps_truth_conversion_and_bool_result(self):
        source = '''def truth(x: int) -> bool:
    return not not x
def norm(x: int) -> int:
    return (not not x) - x
'''
        snap, _ = build(source)
        claims = {c["subject"].split(":")[-1]: c for c in snap["claims"]
                  if c["predicate"] == "normal_return"}
        self.assertEqual(claims["truth"]["value"], "(!(!x))")
        self.assertEqual(claims["norm"]["value"], "(bool_as_int((!(!x))) - x)")
        self.assertNotEqual(claims["norm"]["value"], "0")
        self.assertIn("proof_gap", next(e for e in snap["entities"] if e["name"] == "norm")["behavior_tags"])
        self.assertFalse(any(r["title"] == "norm" for r in search_snapshot(snap, "哪些函数正常返回零")["results"]))
        self.assertEqual(int(not not 2) - 2, -1)

    def test_unbound_local_and_unknown_return_abstain_without_global_fallback(self):
        snap, _ = build("x = 1\ndef f() -> int:\n    y = x\n    x = y + 1\n    return x\n")
        claim = next(c for c in snap["claims"] if c["predicate"] == "normal_return")
        entity = next(e for e in snap["entities"] if e["name"] == "f")
        self.assertEqual(claim["strength"], "unknown")
        self.assertIsNone(entity["result"])
        self.assertEqual(entity["status"], "unknown")
        self.assertTrue(any("未绑定" in str(u) for u in claim.get("unknowns") or []))
        # A missing external call is an explicit partial return, never proved zero.
        snap, _ = build("def f(x: int) -> int:\n    return missing(x)\n")
        claim = next(c for c in snap["claims"] if c["predicate"] == "normal_return")
        self.assertNotEqual(claim["strength"], "proved")
        self.assertFalse(any(r["title"] == "f" for r in search_snapshot(snap, "哪些函数正常返回零")["results"]))


if __name__ == "__main__":
    unittest.main()
