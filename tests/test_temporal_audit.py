"""Regression tests from the temporal-5653efe audit (45 assertions, T32 P0).

Covers version-validated pre-store claims, exact search binding by operation /
entry / path / predicate / basis, alias and possible-alias exit blocking,
versioned field traces and T32 deliberate-failure controls.
"""
from __future__ import annotations

import copy
import unittest

from codeatlas import acceptance_v03 as acc
from codeatlas import temporal
from codeatlas.pipeline import build_snapshot
from codeatlas.search import search_snapshot

ROOT = __import__("pathlib").Path(__file__).resolve().parents[1]


class TemporalTraceAndBasisTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = acc._t32_build_cases()

    def _claims(self, name):
        return temporal.claims_by_basis(self.cases[name]["snap"], function="charge")

    def _has(self, name, basis, predicate, coverage=None):
        target = self.cases[name]["target_id"]
        return any(c.get("subject") == target and c.get("predicate") == predicate
                   and (coverage is None or c.get("coverage") == coverage)
                   for c in self._claims(name).get(basis, []))

    def test_all_fixed_cases_pass_version_basis_trace_and_search_contract(self):
        result = acc._t32_validate_cases(self.cases)
        self.assertEqual(result["errors"], [])
        self.assertTrue(result["ok"])
        self.assertEqual(len(self.cases), 20)

    def test_explicit_overwrites_keep_captured_history_and_net_but_drop_pre_store(self):
        for name in ("set1", "set8", "set9", "set1_unused", "aug", "alias_mid"):
            with self.subTest(case=name):
                self.assertTrue(self._has(name, "captured_read", "strict_decrease", "partial"))
                self.assertFalse(any(c.get("subject") == self.cases[name]["target_id"]
                                     for c in self._claims(name).get("pre_store_value", [])))
                self.assertTrue(self._has(name, "entry_exit", "entry_exit_strict_decrease", "closed"))
                ev = next(e for e in self.cases[name]["trace"]
                          if e.get("kind") == "write" and e.get("line") == self.cases[name]["target_line"]
                          and e.get("col") == self.cases[name]["target_col"])
                self.assertFalse(ev["version_match"])
                self.assertTrue(ev["intervening_write"])
                self.assertNotEqual(ev["read_version"], ev["pre_write_version"])
                self.assertIsNotNone(ev["source_op"])
        # Historical operator really was old=10: final target write remains 8 (delta -2),
        # while pre-write values were 1/8/9 (deltas +7/0/-1).
        for name, prior in (("set1", "1"), ("set8", "8"), ("set9", "9")):
            overwrites = [e for e in self.cases[name]["trace"]
                          if e.get("kind") == "write" and e.get("line") < self.cases[name]["target_line"]]
            self.assertEqual([e.get("value") for e in overwrites], [prior])

    def test_hook_and_fresh_bases_remain_distinct(self):
        self.assertTrue(self._has("hook", "captured_read", "strict_decrease", "partial"))
        self.assertFalse(any(c.get("subject") == self.cases["hook"]["target_id"]
                             for c in self._claims("hook").get("pre_store_value", [])))
        self.assertTrue(self._has("hook", "entry_exit", "entry_exit_strict_decrease", "closed"))
        self.assertTrue(self._has("fresh", "pre_store_value", "strict_decrease", "closed"))
        self.assertFalse(self._has("fresh", "entry_exit", "entry_exit_strict_decrease"))
        self.assertTrue(self._has("hook_both", "captured_read", "strict_decrease", "partial"))
        self.assertFalse(self._has("hook_both", "entry_exit", "entry_exit_strict_decrease"))

    def test_search_binds_only_exact_operation_entry_predicate_and_basis(self):
        q = "fuel 写入前严格下降"
        for name in ("clean", "fresh", "write_after", "write_before", "same_line", "other_function"):
            with self.subTest(case=name):
                rows = acc._t32_positive_rows(self.cases[name]["snap"], q)
                target = self.cases[name]["target_id"]
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["operation"], target)
                self.assertEqual(rows[0]["subject"], target)
                self.assertEqual(rows[0]["predicate"], "strict_decrease")
                self.assertEqual(rows[0]["basis"], "pre_store_value")
        for name in ("hook", "unused", "hook_both", "set1", "set8"):
            with self.subTest(case=name):
                self.assertEqual(acc._t32_positive_rows(self.cases[name]["snap"], q), [])
        for name in ("hook", "hook_both"):
            self.assertEqual(acc._t32_positive_rows(self.cases[name]["snap"], "fuel 严格下降"), [])
        # Same-line second write and refill (other function) must not inherit claims.
        same = self.cases["same_line"]
        self.assertEqual(len(same["writes"]), 2)
        self.assertEqual({o["line"] for o in same["writes"]}, {same["target_line"]})
        root_snap = self.cases["other_function"]["snap"]
        refill_fn = next(e for e in root_snap["entities"] if e.get("kind") == "function" and e.get("name") == "refill")
        other_f = [o for o in root_snap["operations"] if o.get("entity_id") == refill_fn["id"] and o.get("kind") == "write"]
        self.assertEqual([o["function"] for o in other_f], ["refill"])
        self.assertFalse(any(c.get("subject") == other_f[0]["id"]
                             for c in (self._claims("other_function").get("pre_store_value") or [])))
        # No inherited non-increasing / lower-bound descriptions on plain follow-up writes.
        for name, expect_bound in (("write_after", None), ("negative_after", "0")):
            c = self.cases[name]
            target = c["target_id"]
            other = next(o["id"] for o in c["writes"] if o["id"] != target)
            rows = {}
            for item in search_snapshot(c["snap"], "哪里写入 fuel", limit=50)["results"]:
                op = item.get("operation_id")
                if op:
                    rows[op] = {"bound": (item.get("lower_bound") or {}).get("value"),
                                "behavior": item.get("behavior", "")}
            self.assertIn(other, rows)
            self.assertNotIn("非增结论", rows[other]["behavior"])
            self.assertNotEqual(str(rows[other]["bound"]), "0")
            if expect_bound:
                self.assertEqual(str(rows[target]["bound"]), "0")
            else:
                self.assertEqual(str(rows[target]["bound"]), "0")

    def test_alias_and_possible_alias_writes_block_unqualified_exit_claims(self):
        for name in ("alias_after", "inline_after", "possible_alias"):
            with self.subTest(case=name):
                target = self.cases[name]["target_id"]
                self.assertFalse(any(c.get("subject") == target and c.get("coverage") == "closed"
                                     and str(c.get("predicate")).startswith("entry_exit_")
                                     for c in self._claims(name).get("entry_exit", [])))
                later = [e for e in self.cases[name]["trace"] if e.get("kind") == "write"
                         and e.get("line") != self.cases[name]["target_line"]]
                self.assertTrue(later)
                self.assertTrue(all(e.get("owner_type") == "Tank" and e.get("field") == "fuel" for e in later))
        # Direct alias (`u=t`) and inlined refill share the same object field location.
        for name in ("alias_after", "inline_after"):
            c = self.cases[name]
            writes = [e for e in c["trace"] if e.get("kind") == "write"]
            self.assertEqual(len({e.get("location") for e in writes}), 1)
        # Two-parameter possible alias is a distinct object identity in the trace.
        c = self.cases["possible_alias"]
        writes = [e for e in c["trace"] if e.get("kind") == "write"]
        self.assertGreater(len({e.get("object_id") for e in writes}), 1)
        # Keep the unrelated first-write pre-store proof; do not downgrade whole function.
        self.assertTrue(any(cl.get("subject") == c["target_id"]
                            for cl in self._claims("possible_alias").get("pre_store_value", [])))

    def test_field_traces_are_versioned_and_link_stable_source_operations(self):
        c = self.cases["clean"]
        traces = c["snap"].get("field_traces") or {}
        trace = traces.get(c["function_id"]) or []
        self.assertTrue(trace)
        self.assertEqual(trace[0]["kind"], "read")
        target_ev = next(e for e in trace if e.get("kind") == "write" and e.get("line") == c["target_line"])
        self.assertEqual(target_ev["source_op"], c["target_id"])
        self.assertEqual(target_ev["caller"], "charge")
        self.assertIsInstance(target_ev["read_version"], int)
        self.assertIsInstance(target_ev["pre_write_version"], int)
        self.assertIsInstance(target_ev["post_write_version"], int)
        self.assertEqual(target_ev["comparison_basis"], "pre_store_value")
        self.assertEqual(target_ev["coverage"], "closed")
        self.assertTrue(target_ev["version_match"])
        # Every trace event carrying source_op points to a real operation with same line/col/kind.
        ops = {o["id"]: o for o in c["snap"]["operations"]}
        for ev in trace:
            if ev.get("source_op"):
                op = ops[ev["source_op"]]
                self.assertEqual((op["line"], op["col"], op["kind"]),
                                 (ev["line"], ev["col"], ev["kind"]))
        # Invalid source op must be detectable by acceptance validation.
        bad = copy.deepcopy(c)
        bad["trace"] = [dict(e) for e in bad["trace"]]
        for e in bad["trace"]:
            if e.get("kind") == "write" and e.get("source_op") == c["target_id"]:
                e["source_op"] = "op:nonexistent"
        self.assertTrue(acc._t32_case_errors("clean", bad))

    def test_t32_validation_rejects_deliberately_broken_subject_predicate_and_overwrite(self):
        controls = acc._t32_negative_controls(self.cases)
        self.assertEqual([x["control"] for x in controls],
                         ["swap_subject", "entry_exit_as_pre_store", "drop_overwrite_dependency"])
        for item in controls:
            self.assertTrue(item["rejected"], item)
        # Direct test of the acceptance entry point and hardened built-in matrix.
        root = build_snapshot(ROOT, mode="full")
        item = acc._t32(type("C", (), {"raw": root})())
        self.assertEqual(item["status"], "pass", item["detail"])
        self.assertIn("故意破坏对照", item["detail"])
        ext = acc.compute_extended(None, root, root, [])
        statuses = {i["id"]: i["status"] for i in ext["items"]}
        self.assertEqual(statuses["T32"], "pass")
        self.assertEqual((ext["passed"], ext["partial"], ext["failed"], ext["not_run"]), (3, 0, 0, 11))


if __name__ == "__main__":
    unittest.main()
