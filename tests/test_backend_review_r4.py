"""R4 review regressions: bounded metadata buffering, history preservation and rollback."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from codeatlas import partitions
from codeatlas.store import Store


class WriterBufferTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(prefix="review-r4-")
        self.addCleanup(self.td.cleanup)
        self.root = Path(self.td.name) / "src"
        self.root.mkdir()
        self.db = Path(self.td.name) / "db.sqlite3"

    def _write_many(self, count, tag="f"):
        for i in range(count):
            (self.root / f"{tag}{i}.js").write_text(
                f"function {tag}{i}(x){{ return helper(x); }}\n", encoding="utf8")

    def test_metadata_blocks_are_flushed_with_bounded_pending_blocks(self):
        self._write_many(200)
        seen = {"max_blocks": 0, "flushes": 0}
        original_store = partitions.Writer._store_meta
        original_flush = partitions.Writer._flush_meta_blocks

        def counted_store(writer, part, ops):
            original_store(writer, part, ops)
            seen["max_blocks"] = max(seen["max_blocks"], len(getattr(writer, "_meta_blocks", {}) or {}))

        def counted_flush(writer, *args, **kwargs):
            seen["flushes"] += 1
            return original_flush(writer, *args, **kwargs)

        with patch.object(partitions.Writer, "_store_meta", counted_store), \
             patch.object(partitions.Writer, "_flush_meta_blocks", counted_flush):
            Store(self.db, self.root).publish_workspace()
        self.assertLessEqual(seen["max_blocks"], 2, seen)
        self.assertGreater(seen["flushes"], 1, seen)
        # All 200 partitions still have metadata readable after reopen.
        ro = Store(self.db, self.root, read_only=True)
        self.assertEqual(len(list(ro.iter_indexed_paths())), 200)

    def test_corrupt_old_block_refuses_overwrite_and_rolls_back(self):
        self._write_many(8, "a")
        store = Store(self.db, self.root)
        sid = store.publish_workspace()["snapshot_id"]
        with sqlite3.connect(self.db) as conn:
            row = conn.execute("SELECT block,payload FROM ca_op_meta_blocks ORDER BY block LIMIT 1").fetchone()
            self.assertIsNotNone(row)
            block, original = row
            conn.execute("UPDATE ca_op_meta_blocks SET payload=? WHERE block=?",
                         (b"not-zlib-payload", block))
            conn.commit()
        self._write_many(8, "b")
        with self.assertRaises(Exception) as caught:
            store.publish_workspace()
        self.assertIn("meta", str(caught.exception).lower())
        self.assertEqual(store.current_snapshot_id(), sid)
        with sqlite3.connect(self.db) as conn:
            after = conn.execute("SELECT payload FROM ca_op_meta_blocks WHERE block=?",
                                 (block,)).fetchone()[0]
        self.assertEqual(after, b"not-zlib-payload")

    def test_same_block_history_survives_updates_delete_restore_and_reopen(self):
        self._write_many(70, "v")
        store = Store(self.db, self.root)
        sid1 = store.publish_workspace()["snapshot_id"]
        (self.root / "v0.js").write_text("function v0(x){ return helper(x + 1); }\n", encoding="utf8")
        sid2 = store.publish_workspace()["snapshot_id"]
        for i in range(1, 60):
            (self.root / f"v{i}.js").unlink()
        sid3 = store.publish_workspace()["snapshot_id"]
        # Restore/changed source again, plus a new file in another block.
        (self.root / "v0.js").write_text("function v0(x){ return helper(x + 100); }\n", encoding="utf8")
        self._write_many(5, "z")
        sid4 = store.publish_workspace()["snapshot_id"]
        ro = Store(self.db, self.root, read_only=True)
        # All four snapshots remain queryable with distinct path sets.
        counts = []
        for sid in (sid1, sid2, sid3, sid4):
            paths = []
            off = 0
            while True:
                page = ro.index_coverage(snapshot_id=sid, limit=100, offset=off)
                paths.extend(r["path"] for r in page["rows"])
                if page["page"]["complete"]:
                    break
                off = page["page"]["next_offset"]
            counts.append(len(paths))
        self.assertEqual(counts[0], 70)
        self.assertEqual(counts[1], 70)
        self.assertEqual(counts[2], 11)
        self.assertEqual(counts[3], 16)
        # Historical trace metadata still resolves evidence on old snapshots.
        for sid in (sid1, sid2, sid3, sid4):
            ev = ro.query_indexed("trace", "fn:v0.js:v0", snapshot_id=sid, evidence=True)["rows"]
            self.assertTrue(ev)
            self.assertIn("evidence", ev[0]["operations"][0])
        # Corrupting blocks after publication still refuses future writes that
        # touch them (new parts are assigned to the highest existing block).
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE ca_op_meta_blocks SET payload=?", (b"bad",))
            conn.commit()
        (self.root / "v0.js").write_text("function v0(x){ return helper(x + 1); }\n", encoding="utf8")
        with self.assertRaises(Exception):
            store.publish_workspace()

    def test_failed_publish_after_mid_flush_keeps_old_pointer_and_history(self):
        self._write_many(140, "a")
        store = Store(self.db, self.root)
        sid = store.publish_workspace()["snapshot_id"]
        self._write_many(140, "b")
        with patch("codeatlas.coverage.persist_coverage",
                   side_effect=RuntimeError("simulated late failure")):
            with self.assertRaises(RuntimeError):
                store.publish_workspace()
        self.assertEqual(store.current_snapshot_id(), sid)
        ro = Store(self.db, self.root, read_only=True)
        self.assertEqual(len(list(ro.iter_indexed_paths())), 140)
        # Repair/retry succeeds and metadata still includes original block entries.
        sid2 = store.publish_workspace()["snapshot_id"]
        self.assertNotEqual(sid, sid2)
        self.assertEqual(len(list(Store(self.db, self.root, read_only=True).iter_indexed_paths())), 280)


if __name__ == "__main__":
    unittest.main()
