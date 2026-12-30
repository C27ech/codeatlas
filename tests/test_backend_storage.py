"""G4 indexed read services, search correctness, large-file blocks and SQL plans."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from codeatlas import snapshot_pages
from codeatlas.store import Store


def make_workspace(files):
    td = tempfile.TemporaryDirectory(prefix="backend-g4-")
    root = Path(td.name)
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            p.write_bytes(content)
        else:
            p.write_text(content, encoding="utf8")
    return td, root


class ReadServiceTests(unittest.TestCase):
    def setUp(self):
        self.td, self.root = make_workspace({
            "src/a.js": "function a(){\n  hit(1); hit(2);\n}\n",
            "src/empty.js": "",
            "src/three.js": "one\ntwo\nthree\n",
            "other/a.js": "function other(){}\n",
            "b.js": 'const text = "你好 hello HELLO";\n',
        })
        self.addCleanup(self.td.cleanup)
        self.store = Store(self.root / "data" / "db.sqlite3", self.root)
        self.sid = self.store.publish_workspace()["snapshot_id"]
        self.ro = Store(self.root / "data" / "db.sqlite3", self.root, read_only=True)

    def test_iter_paths_sorted_empty_scope_and_generator_close(self):
        paths = list(self.ro.iter_indexed_paths())
        self.assertEqual(paths, ["b.js", "other/a.js", "src/a.js", "src/empty.js", "src/three.js"])
        self.assertEqual(list(self.ro.iter_indexed_paths(scope="src")),
                         ["src/a.js", "src/empty.js", "src/three.js"])
        self.assertEqual(list(self.ro.iter_indexed_paths(scope="src/a.js")), ["src/a.js"])
        self.assertEqual(list(self.ro.iter_indexed_paths(scope="nothing")), [])
        with ExitStack() as guard:
            for obj, name in ((Store, "get_snapshot_raw"), (snapshot_pages, "decode"),
                              (snapshot_pages, "read_block")):
                guard.enter_context(patch.object(obj, name, side_effect=AssertionError(name)))
            it = self.ro.iter_indexed_paths()
            first = next(it)
            self.assertEqual(first, "b.js")
            it.close()
            # A closed generator must release its connection; further rows are gone.
            self.assertEqual(list(it), [])
        # Historical snapshot stays readable after the source disappears.
        (self.root / "src" / "three.js").unlink()
        self.assertEqual(self.ro.read_indexed_lines("src/three.js", 2, 2)["lines"][0]["text"], "two")

    def test_read_lines_validation_window_budget_and_cursor(self):
        for bad in [("src/a.js", 0, 1), ("src/a.js", 2, 1), ("src/a.js", True, 2),
                    ("src/a.js", 1.0, 2), ("src/a.js", 1, None), ("src/a.js", 1, 2.0)]:
            with self.assertRaises(ValueError):
                self.ro.read_indexed_lines(*bad)
        for bad_annotate in (1, 0, "yes", None):
            with self.assertRaises(ValueError):
                self.ro.read_indexed_lines("src/a.js", 1, 1, annotate=bad_annotate)
        with self.assertRaises(ValueError):
            self.ro.read_indexed_lines("src/a.js", {"bad": 1}, 2)
        out = self.ro.read_indexed_lines("src/a.js", 1, 3, annotate=True)
        self.assertEqual(out["path"], "src/a.js")
        self.assertEqual(out["total_lines"], 3)
        self.assertEqual([x["line"] for x in out["lines"]], [1, 2, 3])
        self.assertFalse(out["more"])
        self.assertIsNone(out["next"])
        second = out["lines"][1]
        self.assertEqual(second["text"], "  hit(1); hit(2);")
        self.assertIn("operations", second)
        self.assertTrue(all(o["kind"] and o["id"] for o in second["operations"]))
        self.assertTrue(all("operations" not in x for x in
                            self.ro.read_indexed_lines("src/a.js", 1, 3)["lines"]))
        empty = self.ro.read_indexed_lines("src/empty.js", 1, 100)
        self.assertEqual((empty["total_lines"], empty["lines"], empty["more"], empty["next"]),
                         (0, [], False, None))
        # 200-line cap and continuation cursor.
        many = self.root / "many.js"
        many.write_text("\n".join(f"// line {i} " + "x" * 60 for i in range(1, 301)) + "\n",
                        encoding="utf8")
        self.store.publish_workspace()
        ro = Store(self.root / "data" / "db.sqlite3", self.root, read_only=True)
        page = ro.read_indexed_lines("many.js", 1, 300)
        self.assertEqual(len(page["lines"]), 200)
        self.assertTrue(page["more"])
        self.assertEqual(page["next"], 201)
        rest = ro.read_indexed_lines("many.js", page["next"], 300)
        self.assertEqual([x["line"] for x in rest["lines"]], list(range(201, 301)))
        self.assertFalse(rest["more"])
        # 64 KiB text budget with continuation cursor on a long line.
        long = self.root / "long.js"
        long.write_text("// " + "中" * 30000 + "END\n// tail\n", encoding="utf8")
        self.store.publish_workspace()
        ro = Store(self.root / "data" / "db.sqlite3", self.root, read_only=True)
        first = ro.read_indexed_lines("long.js", 1, 2)
        item = first["lines"][0]
        self.assertTrue(item.get("truncated"))
        self.assertLessEqual(len(item["text"].encode("utf8")), 65536)
        self.assertIsInstance(first["next"], dict)
        self.assertEqual(first["next"]["line"], 1)
        parts = [item["text"]]
        nxt = first["next"]
        while nxt:
            cont = ro.read_indexed_lines("long.js", nxt, 2)
            parts.append(cont["lines"][0]["text"])
            nxt = cont["next"]
            if not cont["more"]:
                break
        self.assertIn("END", "".join(parts))
        self.assertTrue(any("tail" in x["text"] for x in cont["lines"]))
        # Suffix ambiguity returns candidate paths; nonexistent path is rejected.
        with self.assertRaises(ValueError) as err:
            self.ro.read_indexed_lines("a.js", 1, 1)
        self.assertIn("src/a.js", str(err.exception))
        self.assertIn("other/a.js", str(err.exception))
        with self.assertRaises(ValueError):
            self.ro.read_indexed_lines("nope.js", 1, 1)

    def test_annotation_after_2000_operations_and_no_full_reads(self):
        lines = ["function huge(){"]
        lines.extend("  hit(1);" for _ in range(2100))
        lines.append("}")
        lines.extend(f"// tail {i}" for i in range(1, 30))
        lines.append("// TAIL_END")
        (self.root / "huge.js").write_text("\n".join(lines) + "\n", encoding="utf8")
        self.store.publish_workspace()
        ro = Store(self.root / "data" / "db.sqlite3", self.root, read_only=True)
        with ExitStack() as guard:
            for obj, name in ((Store, "get_snapshot_raw"), (snapshot_pages, "decode"),
                              (snapshot_pages, "read_block")):
                guard.enter_context(patch.object(obj, name, side_effect=AssertionError(name)))
            total = 2100 + 30 + 3
            tail = ro.read_indexed_lines("huge.js", total - 1, total, annotate=True)
            self.assertEqual(tail["lines"][-1]["text"], "// TAIL_END")
            annotated = ro.read_indexed_lines("huge.js", 2002, 2002, annotate=True)
            self.assertEqual(annotated["lines"][0]["line"], 2002)
            self.assertTrue(annotated["lines"][0]["operations"])
            self.assertTrue(all(o["kind"] == "call" for o in annotated["lines"][0]["operations"]))

    def test_search_literal_regex_unicode_scope_pagination_and_invalid(self):
        results = self.ro.search_indexed_text("hit")
        self.assertTrue(results["complete"])
        self.assertEqual([(h["path"], h["line"], h["col"]) for h in results["hits"]],
                         [("src/a.js", 2, 3), ("src/a.js", 2, 11)])
        self.assertEqual([h["match"] for h in results["hits"]], ["hit", "hit"])
        unicode = self.ro.search_indexed_text("你好")
        self.assertEqual(unicode["hits"][0]["match"], "你好")
        self.assertEqual(unicode["hits"][0]["path"], "b.js")
        self.assertEqual(unicode["hits"][0]["match_start"], 14)
        self.assertEqual(self.ro.search_indexed_text("hello")["total"], 1)
        self.assertEqual(self.ro.search_indexed_text("HELLO")["total"], 1)
        scoped = self.ro.search_indexed_text("hit", scope="src")
        self.assertEqual({h["path"] for h in scoped["hits"]}, {"src/a.js"})
        self.assertEqual(self.ro.search_indexed_text("no_such_text_here")["total"], 0)
        regex = self.ro.search_indexed_text(r"hit\((\d)\)", mode="regex")
        self.assertEqual([h["match"] for h in regex["hits"]], ["hit(1)", "hit(2)"])
        with self.assertRaises(ValueError):
            self.ro.search_indexed_text("(", mode="regex")
        with self.assertRaises(ValueError):
            self.ro.search_indexed_text("x", mode="bad")
        for kw in (dict(limit=0), dict(limit=True), dict(offset=-1), dict(pattern="")):
            if "pattern" in kw:
                with self.assertRaises(ValueError):
                    self.ro.search_indexed_text(kw["pattern"])
            else:
                with self.assertRaises(ValueError):
                    self.ro.search_indexed_text("hit", **kw)
        # Pagination has no duplicates or omissions across pages.
        page1 = self.ro.search_indexed_text("hit", limit=1, offset=0)
        page2 = self.ro.search_indexed_text("hit", limit=1, offset=1)
        self.assertTrue(page1["more"])
        self.assertEqual(page1["next_offset"], 1)
        self.assertFalse(page2["more"])
        self.assertTrue(page2["complete"])
        self.assertEqual(page2["total"], 2)
        combined = [x["col"] for x in page1["hits"] + page2["hits"]]
        self.assertEqual(combined, [3, 11])

    def test_search_matches_direct_line_scan_on_mixed_corpus(self):
        files = {
            "p1.txt.js": "// alpha_beta alpha_beta\n// Beta ALPHA\n// 你好世界你好\n",
            "p2.js": "// gamma  gamma\n// alphabet\n",
            "nested/p3.js": "// alpha\n// ends with alpha",
        }
        td, root = make_workspace(files)
        self.addCleanup(td.cleanup)
        store = Store(root / "data" / "db.sqlite3", root)
        store.publish_workspace()
        ro = Store(root / "data" / "db.sqlite3", root, read_only=True)
        for pattern, mode in [("alpha", "literal"), ("alpha_beta", "literal"),
                              ("你好", "literal"), ("ALPHA", "literal"),
                              (r"alpha(?: |$)", "regex"), (r"你.世界", "regex"),
                              ("missing", "literal")]:
            got = ro.search_indexed_text(pattern, mode=mode, limit=100)
            expected = []
            for rel in sorted(files):
                text = files[rel]
                for lineno, line in enumerate(text.splitlines(), 1):
                    if mode == "literal":
                        pos = 0
                        while True:
                            at = line.find(pattern, pos)
                            if at < 0:
                                break
                            expected.append((rel, lineno, line[at:at + len(pattern)]))
                            pos = at + max(1, len(pattern))
                    else:
                        import re
                        for m in re.finditer(pattern, line):
                            expected.append((rel, lineno, m.group(0)))
            observed = [(h["path"], h["line"], h["match"]) for h in got["hits"]]
            self.assertEqual(observed, expected, (pattern, mode))
            self.assertTrue(got["complete"])


class LargeFileBlockTests(unittest.TestCase):
    def test_chunked_storage_tail_read_cursor_annotation_and_corruption(self):
        td = tempfile.TemporaryDirectory(prefix="backend-large-")
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        lines = ["function target(){"]
        payload_line = "  call_me(" + "x" * 400 + ");"
        lines.extend(payload_line for _ in range(7500))  # > 2 MiB, one function/ops onward
        lines.append("}")
        lines.append("// TAIL_MARKER")
        text = "\n".join(lines) + "\n"
        (root / "big.js").write_text(text, encoding="utf8")
        self.assertGreater(len(text.encode("utf8")), 1 << 20)
        store = Store(root / "data" / "db.sqlite3", root)
        store.publish_workspace()
        ro = Store(root / "data" / "db.sqlite3", root, read_only=True)
        with ExitStack() as guard:
            for obj, name in ((Store, "get_snapshot_raw"), (snapshot_pages, "decode"),
                              (snapshot_pages, "read_block")):
                guard.enter_context(patch.object(obj, name, side_effect=AssertionError(name)))
            total = len(text.splitlines())
            tail = ro.read_indexed_lines("big.js", total - 1, total, annotate=True)
            self.assertEqual(tail["storage"], "chunked")
            self.assertEqual(tail["lines"][-1]["text"], "// TAIL_MARKER")
            self.assertEqual(tail["total_lines"], total)
            mid = ro.read_indexed_lines("big.js", 4000, 4001, annotate=True)
            self.assertEqual(mid["lines"][0]["text"], payload_line)
            self.assertTrue(mid["lines"][0]["operations"])
            found = ro.search_indexed_text("TAIL_MARKER")
            self.assertEqual(found["hits"][0]["line"], total)
            # Only a bounded number of source blocks is touched for a tail read.
            with ro.read() as db:
                self.assertIsNone(db.execute(
                    "SELECT source FROM ca_partition p JOIN ca_string s ON s.id=p.path "
                    "WHERE s.value='big.js'").fetchone()[0])
        # Corrupting one block is detected, never silently returned as text.
        with store.tx() as db:
            row = db.execute("SELECT part,block,payload FROM ca_source_block ORDER BY block DESC LIMIT 1").fetchone()
            bad = bytearray(row[2])
            bad[0] ^= 0xFF
            db.execute("UPDATE ca_source_block SET payload=? WHERE part=? AND block=?",
                       (bytes(bad), row[0], row[1]))
        with self.assertRaises(Exception):
            ro.read_indexed_lines("big.js", total - 1, total)

    def test_old_single_blob_database_fallback(self):
        td, root = make_workspace({"old.js": "// line one\n// line two\n// line three\n"})
        self.addCleanup(td.cleanup)
        store = Store(root / "data" / "db.sqlite3", root)
        store.publish_workspace()
        # Simulate an old database without the new block tables.
        db_path = root / "data" / "db.sqlite3"
        with sqlite3.connect(db_path) as db:
            db.execute("DROP TABLE ca_source_block")
            db.execute("DROP TABLE ca_source_meta")
            db.commit()
        ro = Store(db_path, root, read_only=True)
        out = ro.read_indexed_lines("old.js", 2, 3)
        self.assertEqual(out["storage"], "single_blob")
        self.assertEqual([x["text"] for x in out["lines"]], ["// line two", "// line three"])


class PlanTests(unittest.TestCase):
    def test_part_position_indexes_and_no_temp_sort(self):
        td, root = make_workspace({"a.cs": "class A { int hp; void Hit(int d){ if(d>0) hp=hp-d; } }\n"})
        self.addCleanup(td.cleanup)
        store = Store(root / "data" / "db.sqlite3", root)
        store.publish_workspace()
        with store.read() as db:
            for table, suffix in (("ca_node", ""), ("ca_operation", " LIMIT 2000")):
                plan = [r[3] for r in db.execute(
                    "EXPLAIN QUERY PLAN SELECT * FROM " + table +
                    " WHERE part=? ORDER BY line,col,id" + suffix, (1,))]
                self.assertTrue(any("SEARCH" in s and "part=?" in s for s in plan), plan)
                self.assertFalse(any("SCAN" in s or "TEMP B-TREE" in s for s in plan), plan)
            # L2001 annotation lookup is bounded by the part-position index.
            plan = [r[3] for r in db.execute(
                "EXPLAIN QUERY PLAN SELECT id,kind FROM ca_operation WHERE part=? AND line>=? AND line<=? "
                "ORDER BY line,col,id LIMIT 4000", (1, 2001, 2001))]
            self.assertTrue(any("SEARCH" in s for s in plan), plan)
            self.assertFalse(any("TEMP B-TREE" in s for s in plan), plan)


if __name__ == "__main__":
    unittest.main()
