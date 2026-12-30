"""Unit/smoke tests for the R3 RX verification helpers.

The heavy paired-build measurements (20k/50k/1 GiB/real corpora) are executed
only by ``scripts/check_backend_r3.py --gate all``.  These tests cover the
pure helpers plus the independent SQL-plan, failure-hook and multiversion
verification paths on synthetic temporary fixtures.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from scripts import backend_r3_rx as rx


class RxHelperTests(unittest.TestCase):
    def test_build_kind_normalization_and_order(self):
        self.assertEqual(rx._normalize_build_kind("20001")[0], "20k")
        self.assertEqual(rx._normalize_build_kind("50000")[0], "50k")
        self.assertEqual(rx._normalize_build_kind("70k")[0], "70k")
        self.assertEqual(rx._normalize_build_kind("1GiB")[0], "1gib")
        self.assertEqual(rx._normalize_build_kind("real")[1],
                         list(rx.REAL_CORPORA))
        self.assertEqual(rx._normalize_build_kind("real:orchard_small")[0],
                         "real:orchard_small")
        with self.assertRaises(ValueError):
            rx._normalize_build_kind("not-a-kind")

    def test_sanitization_removes_absolute_paths(self):
        pairs = [("/tmp/private/out", "<OUT>")]
        text = rx._sanitize_text(
            "/tmp/private/out/a /Users/someone/proj /private/var/folders/x/T/y "
            "/opt/homebrew/bin/python3", pairs)
        self.assertNotIn("/tmp/private", text)
        self.assertNotIn("/Users/", text)
        self.assertNotIn("/private/var/folders", text)
        self.assertNotIn("/opt/homebrew", text)
        self.assertIn("<OUT>", text)

    def test_plan_scan_analysis(self):
        bare = rx._plan_scan_analysis(["SCAN ca_node", "SEARCH t USING PRIMARY KEY (id=?)"])
        self.assertEqual(bare["bare_scans"], ["ca_node"])
        indexed = rx._plan_scan_analysis([
            "SCAN ca_node USING COVERING INDEX ca_name (name=?)",
            "SEARCH ca_source_block USING PRIMARY KEY (part=? AND block=?)",
        ])
        self.assertEqual(indexed["bare_scans"], [])
        self.assertFalse(indexed["temp_btree"])

    def test_70k_generator_matches_frozen_layout(self):
        with tempfile.TemporaryDirectory(prefix="rx-test-70k-") as td:
            meta = rx._generate_70k_workspace(Path(td) / "ws")
            self.assertEqual(meta["chars"], 1602561)
            self.assertEqual(meta["bytes"], 1602561)
            self.assertEqual(meta["lines"], 70029)
            self.assertEqual(meta["files"], 1)

    def test_20k_budget_arithmetic(self):
        counts = {"files": 20001, "functions": 40002,
                  "operations": 100005, "relations": 160008}
        order = ["base", "new", "new", "base", "base", "new"]
        rows = []
        for idx, variant in enumerate(order, 1):
            rows.append({
                "run_id": "r%d" % idx, "variant": variant,
                "round": idx, "pair": (idx + 1) // 2,
                "build_seconds": 20.0 if variant == "base" else 21.0,
                "write_peak_mib": 200.0 if variant == "base" else 210.0,
                "persistent_mib": 75.0 if variant == "base" else 78.0,
                "returncode": 0, "timed_out": False,
                "worker_origin_ok": True, "counts": dict(counts),
            })
        checks, summary = rx._build_pair_checks("20k", rows, 3, 3, {})
        self.assertEqual(checks[0]["id"], "RX-20k-budget")
        self.assertEqual(checks[0]["status"], "PASS")
        self.assertEqual(checks[1]["id"], "RX-database-byte-budget")
        self.assertEqual(checks[1]["status"], "PASS")
        self.assertTrue(summary["passed"])
        rows[1]["build_seconds"] = 40.0
        rows[2]["build_seconds"] = 41.0
        rows[5]["build_seconds"] = 42.0
        checks_bad, _ = rx._build_pair_checks("20k", rows, 3, 3, {})
        self.assertEqual(checks_bad[0]["status"], "FAIL")

    def test_literal_and_read_expectations(self):
        with tempfile.TemporaryDirectory(prefix="rx-test-src-") as td:
            path = Path(td) / "a.py"
            path.write_text("one token\nsecond token token\nthird\n", encoding="utf8")
            hits = rx._literal_expected_hits("a.py", path, "token")
            self.assertEqual(hits, [["a.py", 1, 5, "token"],
                                    ["a.py", 2, 8, "token"],
                                    ["a.py", 2, 14, "token"]])
            self.assertEqual(len(rx._read_digest_for_file(path, 2)), 64)

    def test_sql_plan_smoke(self):
        with tempfile.TemporaryDirectory(prefix="rx-test-sql-") as td:
            res = rx.sql_plan_verify(Path(td) / "work", Path(td) / "out")
            self.assertEqual(res["status"], "PASS", res["checks"])
            self.assertTrue((Path(td) / "out" / "plans.jsonl").is_file())

    def test_read_hook_zero_smoke(self):
        with tempfile.TemporaryDirectory(prefix="rx-test-hooks-") as td:
            res = rx.read_hook_zero_verify(Path(td) / "hooks")
            self.assertEqual(res["status"], "PASS", res["checks"])
            self.assertTrue(all(v == 0 for v in
                                res["summary"]["r3_total_hooks"].values()))

    def test_multiversion_smoke(self):
        with tempfile.TemporaryDirectory(prefix="rx-test-mv-") as td:
            res = rx.multiversion_verify(Path(td) / "mv", rounds=1)
            self.assertEqual(res["status"], "PASS", res["checks"])
            self.assertGreaterEqual(
                res["summary"]["round_results"][0]["successful_versions"], 10)
            self.assertEqual(len(res["records"]), 11)


if __name__ == "__main__":
    unittest.main()
