"""G1 coverage accounting, indexed path/target reliability and self-compare tests."""
from __future__ import annotations

import copy
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codeatlas import coverage as coverage_mod
from codeatlas.pipeline import build_snapshot
from codeatlas.store import Store


def project(files):
    td = tempfile.TemporaryDirectory(prefix="backend-cov-")
    root = Path(td.name)
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf8")
    return td, root


class CoverageAccountingTests(unittest.TestCase):
    def test_inventory_denominators_excluded_failed_and_pruned(self):
        td, root = project({
            "a.js": "function ok(){ return 1; }\n",
            "empty.js": "",
            "docs/readme_like.js": "function docOnly(){}\n",
            "scripts/tool.py": "def helper():\n    return 1\n",
            "node_modules/pkg/dep.js": "function dep(){}\n",
            "package.json": '{"name":"x"}',
            "recover.js": "function before(){ note(1); }\nfunction broken(){ const bad = ; }\nfunction after(){ note(2); }\n",
            "fail.js": "function neverClosed( {\n",
        })
        self.addCleanup(td.cleanup)
        store = Store(root / "data" / "db.sqlite3", root)
        res = store.publish_workspace(allow_partial=True)
        cov = store.index_coverage(limit=100)
        self.assertEqual(cov["status"], "ok")
        s = cov["summary"]
        self.assertEqual(s["discovered"], s["selected"] + s["excluded"])
        self.assertEqual(s["selected"], s["ok"] + s["partial"] + s["failed"])
        rows = {r["path"]: r for r in cov["rows"]}
        self.assertEqual(rows["a.js"]["state"], "ok")
        self.assertEqual(rows["empty.js"]["state"], "ok")
        self.assertEqual(rows["empty.js"]["counts"], {"function": 0, "operation": 0, "unresolved": 0})
        self.assertEqual(rows["docs/readme_like.js"]["state"], "excluded")
        self.assertIn("excluded_dir:docs", rows["docs/readme_like.js"]["reason_codes"])
        self.assertIn("excluded_dir:scripts", rows["scripts/tool.py"]["reason_codes"])
        self.assertEqual(rows["package.json"]["state"], "excluded")
        self.assertIn("unsupported_language", " ".join(rows["package.json"]["reason_codes"]))
        self.assertFalse(cov["inventory_complete"])
        self.assertTrue(any("node_modules" in p["path"] for p in cov["pruned_roots"]))
        self.assertEqual(rows["recover.js"]["state"], "partial")
        self.assertTrue(rows["recover.js"]["gaps"])
        self.assertEqual(rows["fail.js"]["state"], "failed")
        self.assertTrue(rows["fail.js"]["gaps"])
        # Private helper conservation: selected/excluded rows all carry required fields.
        for r in cov["rows"]:
            self.assertIn(r["state"], coverage_mod.ROW_STATES)
            self.assertIn("parser", r)
            self.assertIn("counts", r)
            self.assertIn("gaps", r)
            self.assertIsInstance(r["more_gaps"], bool)

    def test_index_coverage_pagination_path_filters_and_unknown_legacy(self):
        files = {f"src/f{i}.js": f"function f{i}(){{ return {i}; }}\n" for i in range(12)}
        files["src/part.js"] = "function before(){ note(1); }\nfunction broken(){ const bad = ; }\nfunction after(){ note(2); }\n"
        files["src/fail.js"] = "function neverClosed( {\n"
        files["docs/excluded.js"] = "function docOnly(){}\n"
        td, root = project(files)
        self.addCleanup(td.cleanup)
        store = Store(root / "data" / "db.sqlite3", root)
        store.publish_workspace(allow_partial=True)
        full = store.index_coverage(limit=100)
        paths = [r["path"] for r in full["rows"]]
        self.assertEqual(paths, sorted(paths))
        self.assertEqual(full["page"]["complete"], True)
        for limit in (1, 7, 100):
            collected = []
            offset = 0
            while True:
                page = store.index_coverage(limit=limit, offset=offset)
                collected.extend(r["path"] for r in page["rows"])
                self.assertEqual(page["summary"], full["summary"])  # summary is snapshot-wide
                if page["page"]["complete"]:
                    break
                self.assertEqual(page["page"]["next_offset"], offset + limit)
                offset = page["page"]["next_offset"]
            self.assertEqual(collected, paths)
        # Exact path queries carry scope/reason even with no rows.
        complete = store.index_coverage(path="src/f5.js", limit=1)
        self.assertEqual(complete["rows"][0]["state"], "ok")
        self.assertTrue(complete["page"]["complete"])
        partial = store.index_coverage(path="src/part.js")
        self.assertEqual(partial["rows"][0]["state"], "partial")
        failed = store.index_coverage(path="src/fail.js")
        self.assertEqual(failed["rows"][0]["state"], "failed")
        excluded = store.index_coverage(path="docs/excluded.js")
        self.assertEqual(excluded["rows"][0]["state"], "excluded")
        missing = store.index_coverage(path="src/nope.js")
        self.assertEqual(missing["rows"], [])
        self.assertEqual(missing["reason_codes"], ["path_not_in_inventory"])
        # Offset beyond a single filtered row is an empty complete page.
        past = store.index_coverage(path="src/f5.js", offset=1)
        self.assertEqual(past["rows"], [])
        self.assertTrue(past["page"]["complete"])
        # Validation: non-boolean / out-of-range values rejected.
        for kw in (dict(limit=0), dict(limit=101), dict(limit=True), dict(offset=-1),
                   dict(offset=True), dict(offset=1.0), dict(path=""), dict(path=3)):
            with self.assertRaises(ValueError):
                store.index_coverage(**kw)
        # Simulate a pre-coverage database: drop only coverage tables on a copy.
        legacy = root / "legacy.sqlite3"
        legacy.write_bytes((root / "data" / "db.sqlite3").read_bytes())
        with sqlite3.connect(legacy) as db:
            db.execute("DROP TABLE ca_coverage")
            db.execute("DROP TABLE ca_coverage_meta")
            db.commit()
        before = sorted(r[0] for r in sqlite3.connect(legacy).execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall())
        ro = Store(legacy, root, read_only=True)
        unknown = ro.index_coverage()
        self.assertEqual(unknown["status"], "unknown")
        self.assertIsNone(unknown["summary"]["ok"])
        self.assertEqual(unknown["rows"], [])
        self.assertIn("republish", unknown["message"])
        # Read-only open must not create tables or indexes.
        after = sorted(r[0] for r in sqlite3.connect(legacy).execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall())
        self.assertEqual(before, after)
        # Query still works and carries unknown coverage instead of claiming ok.
        self.assertIn("unknown", json.dumps(ro.query_indexed("locate", "f0")))


class QueryCoverageAndSelfCompareTests(unittest.TestCase):
    def setUp(self):
        self.td, self.root = project({
            "a.cs": "class A { int hp; void Hit(int d){ if(d>0) hp=hp-d; } void Same(){} }\n",
            "b.cs": "class B { int hp; void Hit(int d){ hp=d; } void Same(){} }\n",
            "part.js": "function before(){ note(1); }\nfunction broken(){ const bad = ; }\nfunction after(){ note(2); }\n",
            "fail.js": "function neverClosed( {\n",
            "docs/excluded.js": "function docOnly(){}\n",
            "empty.js": "",
            "c.cs": "class C {\n  void Only(){}\n}\n",
        })
        self.addCleanup(self.td.cleanup)
        self.store = Store(self.root / "data" / "db.sqlite3", self.root)
        self.sid = self.store.publish_workspace(allow_partial=True)["snapshot_id"]
        self.ro = Store(self.root / "data" / "db.sqlite3", self.root, read_only=True)

    def test_coverage_analysis_for_file_partial_failed_excluded_and_global(self):
        q = self.ro.query_indexed
        complete_miss = q("locate", "a.cs::NoSuch")
        a = complete_miss["coverage"]["analysis"]
        self.assertEqual((a["state"], a["scope"]), ("ok", "file"))
        self.assertIn("target_not_found", a["reason_codes"])
        partial = q("locate", "part.js::NoSuch")["coverage"]["analysis"]
        self.assertEqual((partial["state"], partial["scope"]), ("partial", "file"))
        failed = q("locate", "fail.js::NoSuch")["coverage"]["analysis"]
        self.assertEqual(failed["state"], "failed")
        excluded = q("locate", "docs/excluded.js::NoSuch")["coverage"]["analysis"]
        self.assertEqual(excluded["state"], "excluded")
        missing = q("locate", "nope.js::NoSuch")["coverage"]["analysis"]
        self.assertEqual(missing["state"], "unknown")
        self.assertIn("path_not_in_inventory", missing["reason_codes"])
        # Global target reports snapshot scope and matched-file completeness.
        glob = q("trace", "Hit")["coverage"]["analysis"]
        self.assertEqual(glob["scope"], "snapshot")
        self.assertIn("a.cs", glob["matched_files"])
        self.assertIn("b.cs", glob["matched_files"])
        self.assertEqual(glob["state"], "partial")  # snapshot contains partial/failed inputs
        # A complete file target with rows keeps its own ok state, not the snapshot's.
        ok = q("trace", "a.cs::Hit")["coverage"]["analysis"]
        self.assertEqual((ok["state"], ok["scope"]), ("ok", "file"))

    def test_dual_compare_keeps_independent_left_right_states(self):
        q = self.ro.query_indexed
        pair = q("compare", "a.cs::A.Hit", peer_target="b.cs::B.Hit")["rows"][0]
        an = q("compare", "a.cs::A.Hit", peer_target="b.cs::B.Hit")["coverage"]["analysis"]
        self.assertEqual(an["scope"], "pair")
        self.assertEqual((an["left"]["state"], an["right"]["state"]), ("ok", "ok"))
        mixed = q("compare", "a.cs::A.Hit", peer_target="part.js::before")["coverage"]["analysis"]
        self.assertEqual(mixed["left"]["state"], "ok")
        self.assertEqual(mixed["right"]["state"], "partial")
        self.assertEqual(mixed["state"], "partial")
        # Unresolvable peer keeps the existing recoverable ValueError contract.
        with self.assertRaises(ValueError):
            q("compare", "a.cs::A.Hit", peer_target="nope.js::x")

    def test_self_compare_rejected_for_all_entity_kinds_and_aliases(self):
        q = self.ro.query_indexed
        cases = [
            ("fn:a.cs:A.Hit", "A.Hit"),
            ("A.Hit", "a.cs::A.Hit"),
            ("c.cs::Only", "c.cs:2"),
            ("type:a.cs:A", "A"),
            ("file:a.cs", "a.cs"),
        ]
        for left, right in cases:
            with self.assertRaises(ValueError) as err:
                q("compare", left, peer_target=right)
            self.assertIn("同一实体", str(err.exception))
            self.assertTrue("fn:" in str(err.exception) or "type:" in str(err.exception)
                            or "file:" in str(err.exception))
            self.assertIn("限定路径", str(err.exception))
        # Same-named, distinct-owner entities compare normally.
        row, = q("compare", "A.Hit", peer_target="B.Hit")["rows"]
        self.assertEqual(row["mode"], "function_pair")
        self.assertEqual((row["left"]["path"], row["right"]["path"]), ("a.cs", "b.cs"))

    def test_query_request_rejects_evidence_or_permissions_when_unsupported(self):
        req = {"v": "ca-index-1", "snapshot": self.sid, "op": "travel", "args": {"target": "Hit"}}
        self.assertEqual(self.ro.query_request(req)["status"], "error")
        bad_perm = {"v": "ca-index-1", "snapshot": self.sid, "op": "locate",
                    "args": {"target": "A.Hit", "evidence": True}}
        self.assertEqual(self.ro.query_request(bad_perm, {"permission": {"allow_ids": ["x"]}})["status"],
                         "error")

    def test_cross_project_snapshot_is_denied(self):
        other = Store(self.root / "data" / "db.sqlite3", self.root, "another-project", read_only=True)
        self.assertRaises(ValueError, other.index_coverage, snapshot_id=self.sid)
        self.assertRaises(ValueError, other.query_indexed, "locate", "A.Hit", snapshot_id=self.sid)


class CoverageAtomicityAndProjectionTests(unittest.TestCase):
    def test_coverage_write_failure_rolls_back_pointer_and_rows(self):
        td, root = project({"a.js": "function f(){ return 1; }\n"})
        self.addCleanup(td.cleanup)
        store = Store(root / "data" / "db.sqlite3", root)
        sid = store.publish_workspace()["snapshot_id"]
        (root / "b.js").write_text("function g(){ return 2; }\n", encoding="utf8")
        with patch("codeatlas.coverage.persist_coverage", side_effect=RuntimeError("disk full")):
            with self.assertRaises(RuntimeError):
                store.publish_workspace(snapshot_id="failed_cov")
        self.assertEqual(store.current_snapshot_id(), sid)
        with store.read() as db:
            self.assertFalse(db.execute("SELECT 1 FROM snapshots WHERE id='failed_cov'").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM ca_coverage_meta WHERE sid='failed_cov'").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM ca_coverage WHERE sid='failed_cov'").fetchone())
        # Retrying succeeds and publishes complete coverage.
        res = store.publish_workspace(snapshot_id="ok_cov")
        self.assertEqual(res["coverage"]["ok"], 2)
        row = store.index_coverage(path="b.js")["rows"][0]
        self.assertEqual(row["state"], "ok")

    def test_full_and_stream_coverage_projection_agree_for_shared_files(self):
        td, root = project({
            "a.js": "function ok(x){ if(x>0){ return x; } return 0; }\n",
            "b.cs": "class C { int hp; void Hit(int d){ hp = d; } }\n",
            "broken.js": "function before(){ note(1); }\nfunction broken(){ const x = ; }\nfunction after(){ note(2); }\n",
            "empty.js": "",
        })
        self.addCleanup(td.cleanup)
        snap = build_snapshot(root)
        full = {r["path"]: r for r in snap["coverage"]["rows"]}
        store = Store(root / "data" / "db.sqlite3", root)
        store.publish_workspace(allow_partial=True)
        stream_cov = {r["path"]: r for r in store.index_coverage(limit=100)["rows"]}
        for path in ("a.js", "b.cs", "empty.js"):
            self.assertEqual(full[path]["state"], stream_cov[path]["state"], path)
            self.assertEqual(full[path]["counts"], stream_cov[path]["counts"], path)
        self.assertEqual(full["broken.js"]["state"], "partial")
        self.assertEqual(stream_cov["broken.js"]["state"], "partial")
        # Full build preserves per-file normal entities/operations after the bad function.
        funcs = {e["name"] for e in snap["entities"] if e["kind"] == "function"}
        self.assertIn("before", funcs)
        self.assertIn("after", funcs)


if __name__ == "__main__":
    unittest.main()
