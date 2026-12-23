"""Independent regression tests for the T16/T19 acceptance checks.

These tests pin the two review findings:

* T16 must not pass when label propagation/decoration raises, and the real
  propagation result is checked against the snapshot instead of a boolean.
* T19 must validate locations, entity ids and operation ids against the
  snapshot instead of trusting titles or path strings.

Only public acceptance entry points are exercised; fixtures are either read
from the real snapshot or built as small synthetic replacements in-memory.
"""
from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from codeatlas.acceptance import _Ctx, _t16, _t19
from codeatlas.labels import decorate_snapshot, propagate_annotation
from codeatlas.pipeline import build_snapshot
from codeatlas.server import AppState

ROOT = Path(__file__).resolve().parents[1]
Q_EXACT = "* 2"
Q_DOUBLE = "正常返回结果对所有支持的输入均为 x 的两倍"
Q_CALL = "哪里调用了 twice"
QUERIES = (Q_EXACT, Q_DOUBLE, Q_CALL)
T16_FIELD = "field:examples/health/state.py:PlayerState.field_18"
TWICE_PY = "fn:examples/dispatch.py:twice"
APPLY_PY = "fn:examples/dispatch.py:apply"
CHOICE_PY = "fn:examples/dispatch.py:choice"


class AcceptanceReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="codeatlas-acceptance-review-")
        cls.app = AppState(ROOT, db_path=str(Path(cls._tmp.name) / "review.sqlite3"), seed=True)
        raw, decorated, effective, _ = cls.app._snapshot_side()
        cls.raw = raw
        cls.decorated = decorated
        cls.effective = effective
        cls.ctx = _Ctx(cls.app, raw, decorated, effective)
        cls.acceptance = cls.app.acceptance_view()
        # Same raw fixture the independent review builds for its negative control.
        cls.review_raw = build_snapshot(ROOT)
        cls._result_cache = {}

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    # ------------------------------------------------------------------ helpers
    def entity(self, entity_id):
        for item in self.raw.get("entities") or []:
            if item.get("id") == entity_id:
                return item
        self.fail("entity not found in snapshot: %s" % entity_id)

    def real_result(self, query):
        if query not in self._result_cache:
            self._result_cache[query] = self.app.search_engine.search_snapshot(
                self.decorated, query, limit=12, filters=None)
        return copy.deepcopy(self._result_cache[query])

    def search_for(self, responses):
        """Build a ctx-like object whose search returns fixed responses."""
        table = {query: copy.deepcopy(responses[query]) for query in QUERIES
                 if query in responses}

        def search(query, limit=12):
            return table.get(query, {"results": []})

        return SimpleNamespace(search=search, raw=self.raw)

    def real_responses(self):
        return {query: self.real_result(query) for query in QUERIES}

    # ------------------------------------------------------------- T16 controls
    def test_t16_propagation_exception_is_not_pass(self):
        bad = Mock(side_effect=RuntimeError("intentional review failure"))
        labels = SimpleNamespace(decorate_snapshot=decorate_snapshot, propagate_annotation=bad)
        fixture = SimpleNamespace(app=SimpleNamespace(labels=labels), raw=self.review_raw)
        result = _t16(fixture)
        self.assertIsInstance(result, dict)
        self.assertEqual(result["status"], "fail")
        self.assertIn("intentional review failure", result.get("detail", ""))
        self.assertEqual(bad.call_count, 1)

    def test_t16_requires_complete_and_attributable_propagation(self):
        def empty(annotation, snapshot, *args, **kwargs):
            return {"entity_ids": [], "operations": {}}

        def foreign_annotation(annotation, snapshot, *args, **kwargs):
            out = propagate_annotation(annotation, snapshot, *args, **kwargs)
            out = copy.deepcopy(out)
            for entry in out.get("operations", {}).values():
                entry["annotation_ids"] = ["ann_other"]
            return out

        for name, propagate in (("empty", empty), ("foreign_annotation", foreign_annotation)):
            with self.subTest(case=name):
                labels = SimpleNamespace(decorate_snapshot=decorate_snapshot,
                                         propagate_annotation=propagate)
                fixture = SimpleNamespace(app=SimpleNamespace(labels=labels), raw=self.review_raw)
                result = _t16(fixture)
                self.assertEqual(result["status"], "fail")
                self.assertTrue(result.get("detail"))

    def test_real_snapshot_t16_passes(self):
        result = _t16(self.ctx)
        self.assertEqual(result["status"], "pass", result.get("detail"))
        self.assertIn(T16_FIELD, result.get("detail", ""))

    # ------------------------------------------------------------- T19 controls
    def test_t19_review_negative_control_is_not_pass(self):
        def invalid_result(query):
            return {"results": [{
                "title": "twice add_self fixed apply", "entity_id": "none", "kind": "file",
                "location": {"path": "examples/dispatch.py", "line": 9999},
            }]}

        result = _t19(SimpleNamespace(search=invalid_result))
        self.assertIsInstance(result, dict)
        self.assertEqual(result["status"], "fail")

    def test_t19_rejects_fabricated_location_and_unknown_entity_with_snapshot(self):
        twice = self.entity(TWICE_PY)
        path = twice["path"]
        source_line = twice["span"]["start_line"]
        bad_location = {"results": [{
            "title": "twice add_self fixed apply", "entity_id": TWICE_PY, "kind": "file",
            "location": {"path": path, "line": 9999},
        }]}
        unknown_entity = {"results": [{
            "title": "twice add_self fixed apply", "entity_id": "none", "kind": "function",
            "location": {"path": path, "line": source_line},
        }]}
        for name, response in (("line_9999", bad_location), ("unknown_entity", unknown_entity)):
            with self.subTest(case=name):
                query_results = {query: response for query in QUERIES}
                result = _t19(self.search_for(query_results))
                self.assertEqual(result["status"], "fail")

    def test_t19_rejects_choice_as_double_and_title_only_call(self):
        # 1) A real, otherwise-valid record for choice is not a two-times function.
        choice = self.entity(CHOICE_PY)
        choice_record = {
            "id": "res:fake:choice", "kind": "function", "entity_id": CHOICE_PY,
            "operation_id": None, "claim_id": None, "title": "choice",
            "location": {"path": choice["path"], "line": choice["span"]["start_line"]},
        }
        responses = self.real_responses()
        responses[Q_DOUBLE]["results"].append(choice_record)
        result = _t19(self.search_for(responses))
        self.assertEqual(result["status"], "fail")

        # 2) A title-only "apply twice" result has no real call operation behind it.
        apply_entity = self.entity(APPLY_PY)
        title_only = {
            "id": "res:fake:apply", "kind": "operation", "entity_id": APPLY_PY,
            "operation_id": None, "claim_id": None, "title": "apply twice",
            "location": {"path": apply_entity["path"], "line": apply_entity["span"]["start_line"]},
        }
        responses = self.real_responses()
        responses[Q_CALL] = {"results": [title_only]}
        result = _t19(self.search_for(responses))
        self.assertEqual(result["status"], "fail")

    def test_t19_rejects_real_call_that_does_not_target_twice_and_unknown_operation(self):
        operations = self.raw.get("operations") or []
        entity_ids = {item.get("id") for item in self.raw.get("entities") or []}

        def points_to_twice(op):
            ids = []
            for target in op.get("targets") or []:
                if isinstance(target, dict):
                    ids.append(target.get("entity_id"))
                else:
                    ids.append(target)
            if op.get("callee_entity"):
                ids.append(op.get("callee_entity"))
            return any(str(value or "").endswith(":twice") for value in ids)

        other_call = next(
            op for op in operations
            if op.get("kind") == "call" and op.get("targets") and not points_to_twice(op)
            and op.get("entity_id") in entity_ids
            and isinstance(op.get("path"), str) and isinstance(op.get("line"), int)
        )
        record = {
            "id": "res:fake:other-call", "kind": "operation",
            "entity_id": other_call.get("entity_id"), "operation_id": other_call["id"],
            "title": "apply twice",
            "location": {"path": other_call["path"], "line": other_call["line"]},
        }
        responses = self.real_responses()
        responses[Q_CALL] = {"results": [record]}
        self.assertEqual(_t19(self.search_for(responses))["status"], "fail")

        unknown_op = dict(record, id="res:fake:unknown-op", operation_id="op:does-not-exist")
        responses = self.real_responses()
        responses[Q_CALL] = {"results": [unknown_op]}
        self.assertEqual(_t19(self.search_for(responses))["status"], "fail")

    def test_t19_rejects_invalid_record_even_next_to_real_hits(self):
        responses = self.real_responses()
        responses[Q_CALL]["results"].append({
            "id": "res:fake:extra", "title": "twice", "kind": "file", "entity_id": "none",
            "location": {"path": "examples/dispatch.py", "line": 9999},
        })
        self.assertEqual(_t19(self.search_for(responses))["status"], "fail")

    def test_real_snapshot_t19_passes(self):
        result = _t19(self.ctx)
        self.assertEqual(result["status"], "pass", result.get("detail"))
        self.assertIn("examples/dispatch.py", result.get("detail", ""))

    # --------------------------------------------------------- whole matrix
    def test_real_snapshot_acceptance_matrix_is_25_pass_1_partial_0_fail(self):
        acc = self.acceptance
        items = acc.get("items") or []
        self.assertEqual(acc.get("total"), 26)
        self.assertEqual(len(items), 26)
        self.assertEqual(sorted(item["id"] for item in items),
                         ["T%02d" % number for number in range(1, 27)])
        self.assertEqual(acc.get("passed"), 25)
        self.assertEqual(acc.get("partial"), 1)
        self.assertEqual(acc.get("failed"), 0)
        partial = [item["id"] for item in items if item.get("status") == "partial"]
        self.assertEqual(partial, ["T10"])
        statuses = {item["id"]: item.get("status") for item in items}
        self.assertEqual(statuses.get("T16"), "pass")
        self.assertEqual(statuses.get("T19"), "pass")
        for item in items:
            self.assertTrue(item.get("detail"), "missing detail for %s" % item.get("id"))


if __name__ == "__main__":
    unittest.main()
