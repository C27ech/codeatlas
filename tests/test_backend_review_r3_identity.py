"""R3 snapshot parser identity must be frozen at publish, never re-resolved on read."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codeatlas import coverage as coverage_mod
from codeatlas.frontends import syntax_cache
from codeatlas.store import Store


class ParserIdentityTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(prefix="review-r3-parser-")
        self.addCleanup(self.td.cleanup)
        self.root = Path(self.td.name)
        (self.root / "a.js").write_text("function run(x){ return x + 1; }\n", encoding="utf8")
        self.db = self.root / "data" / "db.sqlite3"

    def _publish(self, source, sid=None, full=False):
        (self.root / "a.js").write_text(source, encoding="utf8")
        store = Store(self.db, self.root)
        if full:
            from codeatlas.pipeline import build_snapshot
            store.save_snapshot(build_snapshot(self.root), set_current=True)
            return store.current_snapshot_id()
        return store.publish_workspace(snapshot_id=sid)["snapshot_id"]

    def _rows(self, sid=None):
        ro = Store(self.db, self.root, read_only=True)
        out = {}
        off = 0
        while True:
            page = ro.index_coverage(snapshot_id=sid, limit=2, offset=off)
            for row in page["rows"]:
                out[row["path"]] = row
            if page["page"]["complete"]:
                break
            off = page["page"]["next_offset"]
        return out

    def test_registry_change_does_not_rewrite_existing_snapshot(self):
        sid = self._publish("function run(x){ return x + 1; }\n", sid="snap-real", full=True)
        before = self._rows(sid)["a.js"]
        self.assertTrue(before.get("parser"))
        self.assertTrue(before.get("parser_version"))
        self.assertTrue(before.get("parser_capability"))
        self.assertEqual(before.get("parser_evidence"), "frozen")
        with patch.object(coverage_mod, "parser_fields", return_value=("changed-parser", "v99")):
            # Same read-only snapshot must remain byte-for-byte identical.
            after = self._rows(sid)["a.js"]
            self.assertEqual((after["parser"], after["parser_version"], after["parser_capability"]),
                             (before["parser"], before["parser_version"], before["parser_capability"]))

    def test_alternating_registry_versions_are_isolated_across_snapshots(self):
        sid_a = self._publish("function run(x){ return 1; }\n", sid="snap-a")
        with patch.object(coverage_mod, "parser_fields", return_value=("fake-parser", "v99")):
            sid_b = self._publish("function run(x){ return 2; }\n", sid="snap-b")
        sid_c = self._publish("function run(x){ return 3; }\n", sid="snap-c")
        a, b, c = (self._rows(sid)[ "a.js"] for sid in (sid_a, sid_b, sid_c))
        self.assertEqual((a["parser"], a["parser_version"]), ("tree-sitter-javascript", "0.23.1"))
        self.assertEqual((b["parser"], b["parser_version"]), ("fake-parser", "v99"))
        self.assertEqual((c["parser"], c["parser_version"]), ("tree-sitter-javascript", "0.23.1"))
        self.assertNotEqual(a["parser_capability"], b["parser_capability"])
        # Reopen read-only in a fresh Store and after registry changes again.
        with patch.object(coverage_mod, "parser_fields", return_value=("another", "v1")):
            ro = Store(self.db, self.root, read_only=True)
            got = ro.index_coverage(snapshot_id=sid_b)["rows"][0]
            self.assertEqual((got["parser"], got["parser_version"]), ("fake-parser", "v99"))
            self.assertEqual(ro.index_coverage(snapshot_id=sid_a)["rows"][0]["parser"], "tree-sitter-javascript")
            self.assertEqual(ro.index_coverage(snapshot_id=sid_c)["rows"][0]["parser"], "tree-sitter-javascript")

    def test_syntax_cache_identity_changes_with_registry(self):
        record = {"language": "javascript", "path": "a.js", "content": "function run(x){ return x; }",
                  "hash": __import__("hashlib").sha256(b"function run(x){ return x; }").hexdigest()}
        cache = {}
        calls = []
        real_parse = syntax_cache.tree_frontend.parse

        def counted(*args, **kwargs):
            calls.append(1)
            return real_parse(*args, **kwargs)

        with patch.object(syntax_cache.tree_frontend, "parse", side_effect=counted):
            first = syntax_cache.for_snapshot(record, cache, True)
            second = syntax_cache.for_snapshot(record, cache, True)
            self.assertEqual(len(calls), 1)
            self.assertEqual(list(first.functions), list(second.functions))
            with patch.object(coverage_mod, "parser_fields", return_value=("changed-parser", "v99")):
                third = syntax_cache.for_snapshot(record, cache, True)
            self.assertEqual(len(calls), 2)
            self.assertEqual(list(third.functions), ["run"])

    def test_legacy_snapshot_without_parser_evidence_is_explicit_unknown(self):
        sid = self._publish("function run(x){ return 1; }\n", sid="snap-legacy")
        legacy = self.root / "legacy.sqlite3"
        legacy.write_bytes(self.db.read_bytes())
        with sqlite3.connect(legacy) as db:
            db.execute("DROP TABLE ca_coverage_parser")
            db.execute("UPDATE ca_coverage SET parser=NULL, parser_version=NULL")
            db.commit()
        before = sorted(r[0] for r in sqlite3.connect(legacy).execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall())
        ro = Store(legacy, self.root, read_only=True)
        row = ro.index_coverage(snapshot_id=sid)["rows"][0]
        self.assertIsNone(row["parser"])
        self.assertIsNone(row["parser_version"])
        self.assertIsNone(row.get("parser_capability"))
        self.assertEqual(row.get("parser_evidence"), "unknown")
        after = sorted(r[0] for r in sqlite3.connect(legacy).execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall())
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
