"""Tests for v0.3 value/state version extension (T10, T27, T28)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from codeatlas import acceptance_v03, valuegraph
from codeatlas.acceptance import _t10
from codeatlas.pipeline import build_snapshot
from codeatlas.search import search_snapshot

ROOT = Path(__file__).resolve().parents[1]


class ValueVersionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.snap = build_snapshot(ROOT, mode="full")

    def test_t10_register_and_stack_reuse_passes_on_reopened_snapshot(self):
        item = _t10(None)
        self.assertEqual(item["status"], "pass", item.get("detail"))
        self.assertIn("值版本扩展=recorded", item["detail"])
        self.assertIn("栈槽", item["detail"])

    def test_t27_stack_slot_raw_access_and_ordered_add_inputs(self):
        item = acceptance_v03._t27(SimpleNamespace(raw=self.snap))
        self.assertEqual(item["status"], "pass", item.get("detail"))
        trace = valuegraph.trace_location(self.snap, build_id="arm64-o0", function="sum",
                                          space="stack", offset=-4, size=4)
        self.assertEqual(len(trace["locations"]), 1)
        loc = trace["locations"][0]
        self.assertEqual([w["op"]["line"] for w in loc["writes"]], [153])
        self.assertEqual([r["op"]["line"] for r in loc["reads"]], [154, 155])
        self.assertEqual(len(loc["states"]), 1)
        self.assertTrue(all(r["qualifiers"]["state"].endswith(loc["states"][0]["token"]) for r in loc["reads"]))

    def test_t28_wide_register_preserve_zero_unknown_high_provenance(self):
        item = acceptance_v03._t28(None)
        self.assertEqual(item["status"], "pass", item.get("detail"))
        self.assertIn("高位来源=['v2']", item["detail"])
        self.assertIn("高位来源=['zero']", item["detail"])
        self.assertIn("保留 unknown 高位=True", item["detail"])

    def test_extended_acceptance_reports_implemented_and_not_run_separately(self):
        ext = acceptance_v03.compute_extended(None, self.snap, self.snap, [])
        statuses = {i["id"]: i["status"] for i in ext["items"]}
        self.assertEqual([i["id"] for i in ext["items"]],
                         ["T%02d" % n for n in range(27, 41)])
        self.assertEqual(statuses["T27"], "pass")
        self.assertEqual(statuses["T28"], "pass")
        self.assertEqual(statuses["T32"], "pass")
        self.assertEqual((statuses["T29"], statuses["T30"], statuses["T31"]), ("partial", "pass", "not_run"))
        self.assertEqual(ext["passed"], 4)
        self.assertEqual(ext["partial"], 1)
        self.assertEqual(ext["failed"], 0)
        self.assertEqual(ext["not_run"], 9)
        self.assertEqual(ext["total"], 14)
        self.assertTrue(all(statuses["T%02d" % n] == "not_run" for n in [31] + list(range(33, 41))))

    def test_value_queries_and_missing_extension_is_not_zero_access(self):
        summary = search_snapshot(self.snap, "ARM64 O0 sum 的逻辑摘要", limit=20)
        self.assertEqual(summary["parsed"]["intent"], "value_versions")
        self.assertEqual(summary["total"], 1)
        self.assertEqual(summary["results"][0]["entity_id"], "asm:arm64-o0:sum")
        self.assertIn("(x * 2)", summary["results"][0]["behavior"])

        raw = search_snapshot(self.snap, "ARM64 O0 sum 的栈槽原始访问", limit=20)
        self.assertEqual([r["location"]["line"] for r in raw["results"]], [153, 154, 155])
        self.assertEqual([r["kind"] for r in raw["results"]], ["operation"] * 3)

        vals = search_snapshot(self.snap, "查看 ARM64 O0 sum 的值版本", limit=100)
        self.assertGreaterEqual(vals["total"], 7)
        self.assertTrue(any(r["kind"] == "value_version" and r.get("token") == "v4" for r in vals["results"]))
        v4 = next(r for r in vals["results"] if r.get("token") == "v4")
        used = search_snapshot(self.snap, "ARM64 O0 sum 中哪些操作使用了 v4", limit=20)
        self.assertEqual(used["parsed"]["intent"], "value_versions")
        self.assertTrue(any(r["kind"] == "operation" and r["location"]["line"] == 156 for r in used["results"]))

        # A snapshot from an old Python-only build has no vg-1 block. Queries
        # must say "not recorded" rather than silently presenting zero accesses.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "a.py").write_text("def f(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
            legacy = build_snapshot(base, mode="full")
        self.assertEqual((legacy.get("value_versions") or {}).get("status"), "not_recorded")
        self.assertEqual(valuegraph.extension_status(legacy)["status"], "not_recorded")
        res = search_snapshot(legacy, "ARM64 O0 sum 的值版本", limit=20)
        self.assertEqual(res["total"], 0)
        self.assertIn("未记录", res["parsed"]["explanation"])
        self.assertIn("未记录不是", res["parsed"]["explanation"] + res["coverage"]["note"])

    def test_value_query_on_unknown_token_reports_missing_without_claiming_absence(self):
        res = search_snapshot(self.snap, "ARM64 O0 sum 中哪些操作使用了 v999", limit=20)
        self.assertEqual(res["parsed"]["intent"], "value_versions")
        self.assertEqual(res["total"], 0)
        self.assertIn("没有匹配", res["parsed"]["explanation"])

    def test_trace_value_returns_definitions_uses_and_flow_neighbours(self):
        tr = valuegraph.trace_value(self.snap, "v6", build_id="arm64-o0", function="sum")
        self.assertTrue(tr["found"])
        self.assertEqual([d["op"]["line"] for d in tr["definitions"]], [156])
        self.assertEqual(sorted(u["op"]["line"] for u in tr["uses"]), [158])
        self.assertEqual({u["entity"]["token"] for u in tr["upstream"]}, {"v3", "v4", "v5"})
        segs = tr["segments"]
        self.assertTrue(any(s["start"] == 32 and s["end"] == 64 and s["source"] == "zero" for s in segs))


if __name__ == "__main__":
    unittest.main()
