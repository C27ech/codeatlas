"""v0.6 B1/B3 acceptance: complete inventory, batched resume, atomic publication,
legacy compatibility, zero-query persisted preprocessing and incremental invalidation."""
from __future__ import annotations

import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codeatlas import engine, pipeline, preprocess
from codeatlas.inventory import build_inventory
from codeatlas.pipeline import build_snapshot
from codeatlas.query_api import execute_query
from codeatlas.store import Store

U_BASE = ('from dataclasses import dataclass\n\n@dataclass\nclass Record:\n    amount: int\n\n'
          '@dataclass\nclass Other:\n    amount: int\n\ndef read_amount(r: Record) -> int:\n'
          '    return r.amount\n\ndef first(r: Record) -> int:\n    return read_amount(r)\n\n'
          'def second(r: Record) -> int:\n    return read_amount(r) * 2\n\n'
          'def update(r: Record, n: int) -> int:\n    r.amount = n\n    return n\n\n'
          'def unrelated(r: Other) -> int:\n    return r.amount\n')
U2_APPEND = '\ndef third(r: Record) -> int:\n    return read_amount(r) + read_amount(r)\n'
U3_APPEND = '\ndef extra(r):\n    for i in (1, 2):\n        read_amount(r)\n'
U4_APPEND = '\ndef extra(r: Record) -> int:\n    return r.amount + 1\n'
U5_APPEND = ('\ndef extra(r: Record) -> int:\n    return proxy(r)\n\n'
             'def proxy(r: Record) -> int:\n    return read_amount(r)\n')
U6_APPEND = '\ndef extra(r: Record) -> int:\n    return unknown(r)\n'


def build_u(append="", snapshot_id="U", **kw):
    with tempfile.TemporaryDirectory(prefix="v06-u-") as tmp:
        base = Path(tmp)
        (base / "sample.py").write_text(U_BASE + append, encoding="utf-8")
        return build_snapshot(base, mode="full", snapshot_id=snapshot_id, **kw)


class InventoryAndRecoveryTests(unittest.TestCase):
    def test_v05_all_201_paths_and_cumulative_resume(self):
        with tempfile.TemporaryDirectory(prefix="v06-inv-") as tmp:
            root = Path(tmp)
            for i in range(201):
                (root / ("%03d.s" % i)).write_text("", encoding="utf-8")
            first_inv = build_inventory(root, batch_offset=0, batch_limit=200)
            self.assertEqual(first_inv["counts"]["total"], 201)
            self.assertEqual(first_inv["counts"]["processed"], 200)
            self.assertEqual(first_inv["counts"]["remaining"], 1)
            self.assertEqual(len({e["content_id"] for e in first_inv["entries"]}), 1)
            self.assertEqual(len({e["path_id"] for e in first_inv["entries"]}), 201)
            second_inv = build_inventory(root, batch_offset=200, batch_limit=200)
            self.assertEqual((second_inv["counts"]["processed"], second_inv["counts"]["remaining"]), (201, 0))
            # Same path list/count through build_snapshot's input batch path.
            first = build_snapshot(root, mode="full", snapshot_id="B1", batch_limit=200, batch_offset=0)
            self.assertEqual((first["inventory"]["batch_state"]["processed"],
                              first["inventory"]["batch_state"]["remaining"]), (200, 1))
            self.assertFalse(first["inventory"]["batch_state"]["complete"])
            second = build_snapshot(root, mode="full", snapshot_id="B2", batch_limit=200, batch_offset=200)
            self.assertEqual((second["inventory"]["batch_state"]["processed"],
                              second["inventory"]["batch_state"]["remaining"]), (201, 0))
            self.assertTrue(second["inventory"]["batch_state"]["complete"])
            # Intermediate per-batch analysis is never publishable as a complete snapshot.
            store = Store(Path(tmp) / "batch.sqlite3", root)
            with self.assertRaises(ValueError):
                store.save_snapshot(first, set_current=True)
            self.assertIsNone(store.current_snapshot_id())

    def test_v15_atomic_publish_validation_and_legacy_not_recorded(self):
        with tempfile.TemporaryDirectory(prefix="v06-store-") as tmp:
            root = Path(tmp) / "proj"; root.mkdir()
            (root / "sample.py").write_text(U_BASE, encoding="utf-8")
            good = build_snapshot(root, mode="full", snapshot_id="good", seq=1)
            store = Store(Path(tmp) / "db.sqlite3", root)
            store.save_snapshot(good, set_current=True)
            # Historical-version fixture (pre-R1 contract): a full artifact
            # without preprocess/proof graph is readable only as legacy.
            legacy = copy.deepcopy(good); legacy["id"] = "legacy"; legacy["seq"] = 2
            legacy["analysis_version"] = "ca-2026.12.13"
            for k in ("preprocess", "storage_evidence", "inventory", "proof_graph",
                      "proof_summary", "proof_binding"):
                legacy.pop(k, None)
            store.save_snapshot(legacy, set_current=False)
            legacy_q = execute_query(legacy, {"v": "ca-query-1", "snapshot": "legacy", "op": "inspect",
                                              "args": {"ids": ["field:sample.py:Record.amount"], "parts": ["context"]}})
            self.assertEqual(legacy_q["error"], "not_recorded")
            bad = copy.deepcopy(good); bad["id"] = "bad"; bad["seq"] = 3
            bad["preprocess"]["checks"][0]["supports"] = ["op:missing:endpoint"]
            with self.assertRaises(ValueError):
                store.save_snapshot(bad, set_current=True)
            self.assertEqual(store.current_snapshot_id(), "good")
            self.assertIsNone(store.get_snapshot_raw("bad"))
            self.assertTrue(store.get_snapshot_raw("good"))

    def test_v16_preprocess_checkpoint_resume_equals_full_and_query_does_not_advance(self):
        with tempfile.TemporaryDirectory(prefix="v06-resume-") as tmp:
            root = Path(tmp)
            (root / "sample.py").write_text(U_BASE + U5_APPEND, encoding="utf-8")
            full = build_snapshot(root, mode="full", snapshot_id="U5")
            cursor = 0
            snaps = []
            seen_ids = []
            for _ in range(80):
                snap = build_snapshot(root, mode="full", snapshot_id="U5",
                                      prep_batch_limit=2, prep_cursor=cursor)
                snaps.append(snap)
                prep = snap["preprocess"]
                ids = [c["check_id"] for c in prep["checks"]]
                self.assertEqual(len(ids), len(set(ids)))
                seen_ids = ids
                if prep["manifest"]["publish_state"] == "published":
                    break
                self.assertTrue(prep["checks"])
                cursor = prep["manifest"]["next_cursor"]
            else:
                self.fail("preprocess resume did not finish")
            self.assertEqual(snaps[-1]["preprocess"], full["preprocess"])
            self.assertEqual(len(seen_ids), len(full["preprocess"]["checks"]))
            # A read-only query on a partial published slice changes neither the
            # snapshot nor its work frontier; it simply reports the stored prefix.
            partial = snaps[len(snaps) // 2]
            before = json.dumps(copy.deepcopy(partial), sort_keys=True, ensure_ascii=False)
            count_before = len(partial["preprocess"]["checks"])
            q = execute_query(partial, {"v": "ca-query-1", "snapshot": "U5", "op": "inspect",
                                        "args": {"ids": ["field:sample.py:Record.amount"],
                                                 "parts": ["context", "support", "gaps"]}})
            self.assertEqual(q["status"], "ok")
            self.assertEqual(before, json.dumps(partial, sort_keys=True, ensure_ascii=False))
            self.assertEqual(len(partial["preprocess"]["checks"]), count_before)
            stored_field_checks = [c for c in partial["preprocess"]["checks"]
                                   if c.get("subject_id") == "field:sample.py:Record.amount"]
            self.assertEqual(len(q.get("checks") or []), len(stored_field_checks))

    def test_u1_u2_zero_query_material_is_persisted_and_reopen_needs_no_analysis(self):
        u1 = build_u("", snapshot_id="U1")
        u2 = build_u(U2_APPEND, snapshot_id="U2")
        reopened = json.loads(json.dumps(u1))
        u = reopened["preprocess"]["usage"]["field:sample.py:Record.amount"]
        self.assertEqual(u["raw_projection"], {
            "read_sites": ["12:12"], "write_sites": ["21:5"],
            "read_entries": ["first", "read_amount", "second"], "read_events": 3,
            "proved_call_sites": ["15:12", "18:12"], "candidate_call_sites": []})
        self.assertEqual(reopened["preprocess"]["template_ids"],
                         ["C01", "C02", "C03", "C04", "C05", "C06", "C07"])
        self.assertEqual(reopened["preprocess"]["internal_requests"], 0)
        digest_before = hashlib.sha256(json.dumps(reopened["preprocess"]["packets"],
                                                   sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        # Disable every analysis/preprocess/model-ish entry point; first inspect must still work.
        def boom(*a, **k):
            raise AssertionError("query must not run analysis/preprocessing")
        patches = [patch.object(engine, "analyze_entry", side_effect=boom),
                   patch.object(engine._Analyzer, "run", side_effect=boom),
                   patch.object(pipeline, "load_project_inputs", side_effect=boom),
                   patch.object(pipeline, "build_snapshot", side_effect=boom),
                   patch.object(preprocess, "run_preprocess", side_effect=boom),
                   patch.object(preprocess, "validate_preprocess", side_effect=boom)]
        for p in patches:
            p.start()
        try:
            q1 = execute_query(reopened, {"v": "ca-query-1", "snapshot": "U1", "op": "inspect",
                                          "args": {"ids": ["field:sample.py:Record.amount"],
                                                   "parts": ["context", "support", "effects", "gaps"]}})
            self.assertEqual(q1["status"], "ok")
            self.assertEqual(q1["usage"]["counters"]["read_events"], 3)
            self.assertEqual(q1["usage"]["raw_projection"]["read_entries"],
                             ["first", "read_amount", "second"])
            q2 = execute_query(u2, {"v": "ca-query-1", "snapshot": "U2", "op": "inspect",
                                    "args": {"ids": ["field:sample.py:Record.amount"], "parts": ["context"]}})
            self.assertEqual(q2["usage"]["counters"]["read_entries"], 4)
            self.assertEqual(q2["usage"]["counters"]["read_events"], 5)
            self.assertEqual(q2["usage"]["counters"]["proved_call_sites"], 4)
        finally:
            for p in reversed(patches):
                p.stop()
        digest_after = hashlib.sha256(json.dumps(reopened["preprocess"]["packets"],
                                                  sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        self.assertEqual(digest_before, digest_after)
        self.assertEqual(reopened["preprocess"]["internal_requests"], 0)

    def test_v08_v09_v10_v11_usage_gaps_and_incremental_counterexample(self):
        u3 = build_u(U3_APPEND, snapshot_id="U3")
        u3u = u3["preprocess"]["usage"]["field:sample.py:Record.amount"]
        self.assertEqual(u3u["proved_call_sites"], ["15:12", "18:12"])
        self.assertEqual(u3u["candidate_call_sites"], ["29:9"])
        self.assertFalse(u3u["call_coverage_closed"])
        self.assertEqual(u3u["counters"]["read_entries"], 3)
        # Default checks publish only the observed reader set; uniqueness is an
        # explicit hypothesis registered in a build context (not auto-assumed).
        default_u4 = build_u(U4_APPEND, snapshot_id="U4-default")
        self.assertFalse(any(c.get("observation") == "direct_reader_functions"
                             and "only" in (c.get("requirement") or {})
                             for c in default_u4["preprocess"]["checks"]))
        req = [{"subject_id": "field:sample.py:Record.amount",
                "observation": "direct_reader_functions",
                "only": ["fn:sample.py:read_amount"]}]
        u1 = build_u("", snapshot_id="U1")
        u4 = build_u(U4_APPEND, snapshot_id="U4", check_requirements=req)
        self.assertTrue(any(c.get("observation") == "direct_reader_functions"
                            and c.get("finding") == "counterexample" for c in u4["preprocess"]["checks"]))
        diff_in = preprocess.diff_preprocess(u1["preprocess"], u4["preprocess"], new_snapshot=u4)
        self.assertTrue(diff_in["source_set_invalidated"])
        self.assertEqual(diff_in["counterexample_line"], 28)
        diff_out = preprocess.diff_preprocess(u4["preprocess"], u1["preprocess"], new_snapshot=u1)
        self.assertTrue(diff_out["source_set_invalidated"])
        self.assertFalse(any(c.get("finding") == "counterexample" for c in u1["preprocess"]["checks"]))
        u5 = build_u(U5_APPEND, snapshot_id="U5")
        u5u = u5["preprocess"]["usage"]["field:sample.py:Record.amount"]
        self.assertEqual(u5u["known_chain"], ["extra", "proxy", "read_amount"])
        self.assertEqual(u5u["direct_reader_callers"], ["first", "proxy", "second"])
        # A one-row query page is explicitly truncated and gives a continuation cursor.
        pag = execute_query(u5, {"v": "ca-query-1", "snapshot": "U5", "op": "walk",
                                 "args": {"seeds": ["fn:sample.py:read_amount"], "edge": "CALLS",
                                          "direction": "in", "evidence": "verified"}, "limit": 1})
        self.assertEqual(pag["status"], "ok")
        self.assertFalse(pag["page"]["complete"])
        self.assertIsNotNone(pag["page"]["cursor"])
        self.assertEqual(len(pag["rows"]), 1)
        u6 = build_u(U6_APPEND, snapshot_id="U6")
        u6u = u6["preprocess"]["usage"]["field:sample.py:Record.amount"]
        self.assertEqual(u6u["raw_projection"]["read_sites"], ["12:12"])
        self.assertEqual(u6u["open_effect_lines"], [28])
        self.assertFalse(u6u["call_coverage_closed"])
        self.assertEqual(u6u["raw_projection"]["read_entries"], ["first", "read_amount", "second"])


if __name__ == "__main__":
    unittest.main()
