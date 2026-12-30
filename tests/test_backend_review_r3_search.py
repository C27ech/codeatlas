"""R3 C: default literal fast path correctness and resource regressions.

These tests are written from the public search contract and an independent
line-oriented reference computed from the stored source bytes.  They do not
import the product's search helpers for expectations.
"""
from __future__ import annotations

import random
import re
import sqlite3
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from codeatlas import read_services, source_blocks
from codeatlas.store import Store

BLOCK = 128 << 10
BASE_KEYS = ("snapshot", "pattern", "mode", "scope", "case_sensitive", "hits",
             "limit", "offset", "more", "complete", "next_offset", "total",
             "examined_parts", "examined_lines", "reason_codes")


def _publish(files):
    td = tempfile.TemporaryDirectory(prefix="review-r3-search-")
    root = Path(td.name) / "src"
    root.mkdir()
    stored = {}
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        data = content.encode("utf8") if isinstance(content, str) else content
        p.write_bytes(data)
        stored[rel] = data.decode("utf8", errors="replace").encode("utf8")
    db = Path(td.name) / "data" / "atlas.sqlite3"
    db.parent.mkdir(parents=True, exist_ok=True)
    store = Store(db, root)
    out = store.publish_workspace(allow_partial=True)
    ro = Store(db, root, read_only=True)
    return td, root, db, ro, out["snapshot_id"], stored


def _lines_of(stored_bytes):
    text = stored_bytes.decode("utf8")
    if not text:
        return []
    parts = re.split(r"\r\n|\r|\n", text)
    if text.endswith(("\r", "\n")):
        parts.pop()
    return parts


def _clip(line, a):
    if len(line) <= 512:
        return line
    lo = max(0, a - 512 // 3)
    return line[lo:lo + 512]


def _reference_search(stored, pattern, *, scope="", limit=100, offset=0,
                      snapshot=None):
    norm = scope.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.strip("/")

    def in_scope(path):
        return not norm or path == norm or path.startswith(norm + "/")

    hits = []
    raw_index = 0
    more = False
    examined_lines = 0
    examined_parts = 0
    for path in sorted(stored):
        if not in_scope(path):
            continue
        examined_parts += 1
        for line_no, line in enumerate(_lines_of(stored[path]), 1):
            examined_lines += 1
            positions = []
            pos = 0
            while True:
                at = line.find(pattern, pos)
                if at < 0:
                    break
                positions.append((at, at + len(pattern)))
                pos = at + max(1, len(pattern))
            for a, b in positions:
                if raw_index < offset:
                    raw_index += 1
                    continue
                if raw_index >= offset + limit:
                    more = True
                    break
                hits.append({
                    "path": path, "line": line_no,
                    "col": len(line[:a].encode("utf8")) + 1,
                    "end_col": len(line[:b].encode("utf8")) + 1,
                    "match": line[a:b], "text": _clip(line, a),
                    "line_text_truncated": len(line) > 512,
                    "match_start": a, "match_end": b,
                })
                raw_index += 1
            if more:
                break
        if more:
            break
    return {
        "snapshot": snapshot, "pattern": pattern, "mode": "literal",
        "scope": scope, "case_sensitive": True, "hits": hits, "limit": limit,
        "offset": offset, "more": more, "complete": not more,
        "next_offset": offset + limit if more else None,
        "total": None if more else raw_index,
        "examined_parts": examined_parts, "examined_lines": examined_lines,
        "reason_codes": [],
    }


def _view(result):
    return {key: result.get(key) for key in BASE_KEYS}


class ChunkedLiteralFastPathTests(unittest.TestCase):
    def test_fast_path_skips_per_line_decode_and_objects(self):
        lines = ["// filler %05d %s" % (i, "p" * 60) for i in range(15000)]
        lines[799] = "// needle FAST_TOKEN_ALPHA here"
        content = "\n".join(lines) + "\n"
        self.assertGreater(len(content.encode("utf8")), source_blocks.LARGE_THRESHOLD)
        td, root, db, ro, sid, stored = _publish({"big.js": content})
        self.addCleanup(td.cleanup)
        decode = getattr(read_services, "_decode_fast_literal_line", None)
        self.assertIsNotNone(decode, "fast literal decoder is not implemented")
        decoded = []
        original_decode = read_services._decode_fast_literal_line

        def observe(raw):
            decoded.append(len(raw))
            return original_decode(raw)

        with patch.object(source_blocks, "iter_source_line_chunks",
                          side_effect=AssertionError("slow per-line scan used")), \
                patch.object(read_services, "_decode_fast_literal_line", side_effect=observe):
            hit = ro.search_indexed_text("FAST_TOKEN_ALPHA", scope="big.js", limit=100)
            absent = ro.search_indexed_text("ABSENT_TOKEN_OMEGA", scope="big.js", limit=100)
        self.assertEqual(_view(hit), _reference_search(
            stored, "FAST_TOKEN_ALPHA", scope="big.js", snapshot=sid))
        self.assertEqual(_view(absent), _reference_search(
            stored, "ABSENT_TOKEN_OMEGA", scope="big.js", snapshot=sid))
        self.assertTrue(hit["complete"] and absent["complete"])
        self.assertEqual(hit["examined_lines"], len(lines))
        self.assertEqual(absent["examined_lines"], len(lines))
        # Only the candidate line is decoded; the absent request decodes none.
        self.assertEqual(len(decoded), 1)
        self.assertEqual(hit["decompressed_bytes"], len(stored["big.js"]))
        self.assertEqual(hit["metadata_bytes"], len(stored["big.js"]))
        self.assertEqual(hit["metadata_decompress_calls"], 1)

    def test_crlf_block_boundary_fast_path(self):
        first = b"//" + b"q" * (BLOCK - 3) + b"\r\n"
        self.assertEqual(len(first), BLOCK + 1)
        content = (first + b"// rowMarker\r\n" + b"// padding here\r\n" * 70000 +
                   b"// tailMarker\r\n")
        td, root, db, ro, sid, stored = _publish({"cross.js": content})
        self.addCleanup(td.cleanup)
        with patch.object(source_blocks, "iter_source_line_chunks",
                          side_effect=AssertionError("slow per-line scan used")):
            for needle in ("rowMarker", "tailMarker"):
                got = ro.search_indexed_text(needle, scope="cross.js", limit=100)
                self.assertEqual(_view(got), _reference_search(
                    stored, needle, scope="cross.js", limit=100, snapshot=sid))
                self.assertTrue(got["complete"])
                self.assertEqual(got["total"], 1)
        lines = _lines_of(stored["cross.js"])
        self.assertEqual(got["hits"][0]["line"], len(lines))

    def test_early_stop_and_decompression_accounting(self):
        body = "\n".join(
            ["// no hit here"] + ["// first HIT"] + ["// HIT second"] +
            ["// padding %05d %s" % (i, "z" * 60) for i in range(20000)]) + "\n"
        # Chunk size 2 MiB forces multiple blocks while staying small in tests.
        pad = "// pad %s\n" % ("y" * 90)
        while len(body.encode("utf8")) < 2 << 20:
            body += pad
        td, root, db, ro, sid, stored = _publish({"early.js": body})
        self.addCleanup(td.cleanup)
        total_bytes = len(stored["early.js"])
        original = zlib.decompress
        inflated = []

        def observe(*args, **kwargs):
            out = original(*args, **kwargs)
            inflated.append(len(out))
            return out

        with patch.object(source_blocks, "iter_source_line_chunks",
                          side_effect=AssertionError("slow per-line scan used")), \
                patch.object(zlib, "decompress", observe):
            early = ro.search_indexed_text("HIT", scope="early.js", limit=1)
        self.assertTrue(early["more"])
        self.assertFalse(early["complete"])
        self.assertEqual([(h["line"], h["match"]) for h in early["hits"]], [(2, "HIT")])
        self.assertEqual(early["decompressed_bytes"] + early.get("metadata_decompress_bytes", 0),
                         sum(inflated))
        self.assertEqual(early.get("decompress_calls") + early.get("metadata_decompress_calls", 0),
                         len(inflated))
        self.assertLess(early["decompressed_bytes"], total_bytes)
        self.assertEqual(early["metadata_bytes"], total_bytes)
        self.assertEqual(early["metadata_decompress_calls"], 1)
        self.assertEqual(_view(early), _reference_search(
            stored, "HIT", scope="early.js", limit=1, snapshot=sid))
        inflated.clear()
        with patch.object(source_blocks, "iter_source_line_chunks",
                          side_effect=AssertionError("slow per-line scan used")), \
                patch.object(zlib, "decompress", observe):
            full = ro.search_indexed_text("HIT", scope="early.js", limit=2)
        self.assertTrue(full["complete"])
        self.assertEqual(full["total"], 2)
        self.assertEqual(_view(full), _reference_search(
            stored, "HIT", scope="early.js", limit=2, snapshot=sid))
        self.assertEqual(full["decompressed_bytes"], total_bytes)
        self.assertEqual(full["decompressed_bytes"] + full.get("metadata_decompress_bytes", 0),
                         sum(inflated))

    def test_dense_candidates_fall_back_to_line_scanner(self):
        lines = ["// item %05d TOKEN value %s" % (i, "q" * 60) for i in range(14000)]
        content = "\n".join(lines) + "\n"
        td, root, db, ro, sid, stored = _publish({"dense.js": content})
        self.addCleanup(td.cleanup)
        self.assertGreater(len(stored["dense.js"]), source_blocks.LARGE_THRESHOLD)
        decoded = []
        original_decode = read_services._decode_fast_literal_line

        def observe(raw):
            decoded.append(len(raw))
            return original_decode(raw)

        with patch.object(read_services, "_decode_fast_literal_line", side_effect=observe):
            got = ro.search_indexed_text("TOKEN", scope="dense.js", limit=10,
                                         offset=200)
        with patch.object(read_services, "LITERAL_FAST_MAX_BYTES", 0):
            generic = ro.search_indexed_text("TOKEN", scope="dense.js", limit=10,
                                             offset=200)
        self.assertEqual(got, generic)
        self.assertEqual(_view(got), _reference_search(
            stored, "TOKEN", scope="dense.js", limit=10, offset=200, snapshot=sid))
        self.assertEqual(len(got["hits"]), 10)
        self.assertEqual(got["hits"][0]["line"], 201)
        # The fast walker handed over after its small dense prefix.
        self.assertTrue(1 <= len(decoded) <= 64, len(decoded))

    def test_boundary_terminators_and_eof_fast_path(self):
        filler = "".join("// pad %05d %s\n" % (i, "f" * 70)
                         for i in range(14000)).encode("utf8")
        cr = b"//" + b"q" * (BLOCK - 3) + b"\r"
        self.assertEqual(len(cr), BLOCK)
        crlf_content = cr + b"\n// CRLF_BOUNDARY_TOKEN\n" + filler
        lone_content = cr + b"// LONE_CR_BOUNDARY_TOKEN\r" + filler
        # Leading blank lines, CRLF, and an unterminated final line.
        eof_content = (b"\r\n\r\n// EMPTY_HEAD_TOKEN\r\n" + filler +
                       b"// EOF_TAIL_TOKEN")
        # First line token ends at block 0's last content byte; second line
        # token starts at block 1's first byte.
        tok1 = b"BLOCK_END_TOKEN"
        tok2 = b"BLOCK_START_TOKEN"
        first_line = b"// " + b"e" * (BLOCK - 1 - 3 - len(tok1)) + tok1
        self.assertEqual(len(first_line), BLOCK - 1)
        exact_content = first_line + b"\n" + tok2 + b" rest\n" + filler
        td, root, db, ro, sid, stored = _publish({
            "crlf_boundary.js": crlf_content,
            "lone_cr.js": lone_content,
            "leading_empty_eof.js": eof_content,
            "exact_boundary.js": exact_content,
        })
        self.addCleanup(td.cleanup)
        for data in stored.values():
            self.assertGreater(len(data), source_blocks.LARGE_THRESHOLD)
        queries = [
            ("crlf_boundary.js", "CRLF_BOUNDARY_TOKEN", 2),
            ("lone_cr.js", "LONE_CR_BOUNDARY_TOKEN", 2),
            ("leading_empty_eof.js", "EMPTY_HEAD_TOKEN", 3),
            ("leading_empty_eof.js", "EOF_TAIL_TOKEN", len(_lines_of(stored["leading_empty_eof.js"]))),
            ("exact_boundary.js", "BLOCK_END_TOKEN", 1),
            ("exact_boundary.js", "BLOCK_START_TOKEN", 2),
        ]
        with patch.object(source_blocks, "iter_source_line_chunks",
                          side_effect=AssertionError("slow per-line scan used")):
            for rel, pattern, expected_line in queries:
                got = ro.search_indexed_text(pattern, scope=rel, limit=100)
                self.assertEqual(_view(got), _reference_search(
                    stored, pattern, scope=rel, limit=100, snapshot=sid),
                    (rel, pattern, got))
                self.assertTrue(got["complete"], (rel, pattern))
                self.assertEqual(got["hits"][0]["line"], expected_line,
                                 (rel, pattern, got["hits"]))
                # No trailing CR/LF should leak into a matched line's text.
                self.assertNotIn("\r", got["hits"][0]["match"])


class LiteralReferenceMatrixTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Cross-block occurrence: token starts four bytes before the 128 KiB
        # boundary and continues into the next block.
        prefix = "// " + "x" * (BLOCK - 4 - 3)
        cross_line = prefix + "CROSS_BLOCK_TOKEN" + "y" * 10
        a_lines = [cross_line,
                   "// small BOUNDARY_AFTER line",
                   "// repeat aa aaaaa aa",
                   "// 中aé中 emoji 😀😀",
                   "// regex . [ ] * \\ + ( ) ? ^ $ | { }",
                   "// " + "L" * 600 + " clip_target " + "R" * 40,
                   "// REPEAT one REPEAT two",
                   ]
        a_lines.extend("// filler A %05d %s" % (i, "e" * 70) for i in range(14000))
        a_lines[9000] = "// REPEAT late line"
        a_lines[-1] = "// tail BOUNDARY_AFTER end"
        a = "\n".join(a_lines) + "\n"

        b_lines = ["// first"]
        b_lines.extend("// crlf padding %05d %s" % (i, "b" * 70) for i in range(14000))
        b_lines[4000] = "// REPEAT crlf line REPEAT"
        b_lines[-1] = "// tail CRLF_TAIL"
        b = "\r\n".join(b_lines) + "\r\n"

        c_lines = ["// lone cr %05d" % i for i in range(9000)]
        c_lines[123] = "// CR_ONLY_TOKEN one"
        c_lines[5500] = "// second CR_ONLY_TOKEN two"
        c = "\r".join(c_lines)  # no trailing terminator

        d_lines = ["// mixed first line",
                   "// 中aé中 and \u2028 separator",
                   "// REPEAT mixed",
                   "// " + "M" * 1200 + " LONG_DISPLAY_TOKEN",
                   "// tail LAST_MIXED_TOKEN"]
        d_lines.extend("// mixed padding %05d %s" % (i, "d" * 60) for i in range(9000))
        d = d_lines[0] + "\n" + d_lines[1] + "\r\n" + d_lines[2] + "\r" + "\n".join(d_lines[3:]) + "\n"

        e = "// small file scope token SMALL_SCOPE_TOKEN\n// second line\n"

        cls.td, cls.root, cls.db, cls.ro, cls.sid, cls.stored = _publish(
            {"a.js": a, "b.js": b, "c.js": c, "sub/d.js": d, "sub/e.js": e})
        cls.addClassCleanup(cls.td.cleanup)

    def _check(self, pattern, *, scope="", limit=100, offset=0):
        got = self.ro.search_indexed_text(pattern, scope=scope, limit=limit,
                                          offset=offset)
        expected = _reference_search(self.stored, pattern, scope=scope, limit=limit,
                                     offset=offset, snapshot=self.sid)
        self.assertEqual(_view(got), expected,
                         (pattern, scope, limit, offset, got))
        return got

    def test_chunked_hits_and_boundaries(self):
        got = self._check("CROSS_BLOCK_TOKEN", scope="a.js")
        self.assertEqual(got["hits"][0]["line"], 1)
        self.assertEqual(got["hits"][0]["match"], "CROSS_BLOCK_TOKEN")
        got = self._check("BOUNDARY_AFTER", scope="a.js")
        self.assertEqual([h["line"] for h in got["hits"]], [2, len(_lines_of(self.stored["a.js"]))])
        got = self._check("CRLF_TAIL", scope="b.js")
        self.assertEqual(got["hits"][0]["line"], len(_lines_of(self.stored["b.js"])))
        got = self._check("CR_ONLY_TOKEN", scope="c.js")
        self.assertEqual([(h["line"], h["col"]) for h in got["hits"]], [(124, 4), (5501, 11)])
        self.assertEqual(got["examined_lines"], 9000)

    def test_unicode_literal_byte_columns_and_display(self):
        got = self._check("é", scope="sub/d.js")
        self.assertEqual(got["hits"][0]["line"], 2)
        # Line "// 中aé中 ..." -> chars: // (0,1) space(2) 中(3) a(4) é(5)
        self.assertEqual(got["hits"][0]["match_start"], 5)
        self.assertEqual(got["hits"][0]["end_col"] - got["hits"][0]["col"], 2)
        line = _lines_of(self.stored["sub/d.js"])[1]
        at = line.index("é")
        self.assertEqual(got["hits"][0]["col"], len(line[:at].encode("utf8")) + 1)
        self.assertEqual(got["hits"][0]["end_col"], len(line[:at + 1].encode("utf8")) + 1)
        got = self._check("😀", scope="a.js")
        self.assertEqual(got["hits"][0]["match"], "😀")
        got = self._check("LONG_DISPLAY_TOKEN", scope="sub/d.js")
        hit = got["hits"][0]
        self.assertTrue(hit["line_text_truncated"])
        self.assertEqual(hit["text"], _clip(_lines_of(self.stored["sub/d.js"])[3], hit["match_start"]))

    def test_long_fast_pattern_crosses_block_boundary(self):
        # 5 KiB literal: below the 64 KiB fast-path cap, larger than the
        # single-character carry case, and spanning the 128 KiB block edge.
        pattern = "".join(chr(65 + (i % 26)) for i in range(5000))
        line = "// " + "x" * (BLOCK - 3 - 2500) + pattern + " tail"
        filler = ["// pad %05d %s" % (i, "f" * 70) for i in range(15000)]
        content = "\n".join([line] + filler) + "\n"
        td, root, db, ro, sid, stored = _publish({"wide.js": content})
        self.addCleanup(td.cleanup)
        self.assertGreater(len(stored["wide.js"]), source_blocks.LARGE_THRESHOLD)
        got = ro.search_indexed_text(pattern, scope="wide.js", limit=100)
        self.assertEqual(_view(got), _reference_search(
            stored, pattern, scope="wide.js", limit=100, snapshot=sid))
        self.assertEqual(len(got["hits"]), 1)
        self.assertEqual(got["hits"][0]["line"], 1)
        self.assertEqual(got["hits"][0]["col"], BLOCK - 2500 + 1)
        # A one-byte-shorter prefix is absent and still exercises the carry.
        missing = pattern[:-1]
        got2 = ro.search_indexed_text(missing, scope="wide.js", limit=100)
        self.assertEqual(_view(got2), _reference_search(
            stored, missing, scope="wide.js", limit=100, snapshot=sid))
        self.assertEqual(len(got2["hits"]), 1)

    def test_literal_metacharacters_and_non_overlap(self):
        got = self._check("aa", scope="a.js")
        self.assertEqual([(h["line"], h["col"], h["end_col"]) for h in got["hits"]],
                         [(3, 11, 13), (3, 14, 16), (3, 16, 18), (3, 20, 22)])
        for pat in (".", "[", "\\", "*", "+", "?", "^", "$", "|", "{", "}"):
            self._check(pat, scope="a.js", limit=5)
        self._check("a.b[c]*\\", scope="a.js")
        self._check("ALPHA", scope="a.js", limit=10)  # case sensitive miss
        self._check("é", scope="a.js", limit=10)
        self._check("\u2028", scope="sub/d.js")

    def test_pagination_offsets_across_files_and_scopes(self):
        for scope in ("", "a.js", "sub", "sub/", "./sub", "sub/d.js"):
            got = self._check("REPEAT", scope=scope)
            if scope in ("", "a.js"):
                self.assertGreaterEqual(got["total"], 3)
        full = self._check("REPEAT", scope="", limit=100)
        self.assertTrue(full["complete"])
        for limit, offset in ((1, 0), (2, 1), (3, 3), (1, 5)):
            got = self._check("REPEAT", scope="", limit=limit, offset=offset)
            remaining = max(0, full["total"] - offset)
            self.assertEqual(len(got["hits"]), min(limit, remaining))
            if remaining > limit:
                self.assertFalse(got["complete"])
                self.assertIsNone(got["total"])
            else:
                self.assertTrue(got["complete"])
                self.assertEqual(got["total"], full["total"])
        self._check("REPEAT", scope="", limit=100, offset=full["total"])
        self._check("REPEAT", scope="", limit=100, offset=full["total"] + 5)
        self._check("SMALL_SCOPE_TOKEN", scope="sub")
        self._check("SMALL_SCOPE_TOKEN", scope="sub/e.js")
        self._check("notthere", scope="nonexistent")
        self._check("SMALL_SCOPE_TOKEN", scope="sub/e")  # suffix is not a scope
        got = self._check("BOUNDARY_AFTER", scope="", limit=1)
        self.assertEqual(got["hits"][0]["path"], "a.js")
        self.assertIsNotNone(got["next_offset"])
        self.assertFalse(got["complete"])


class LongLineFallbackTests(unittest.TestCase):
    def test_long_lines_fallback_matches_generic_and_continuations(self):
        long2 = "// MATCH " + "a" * 6000 + " TAIL_TOKEN"
        long4 = "// " + "z" * 5200
        filler = ["// pad %05d %s" % (i, "f" * 70) for i in range(15000)]
        lines = ["// before MATCH", long2, "// after MATCH", long4,
                 "// final MATCH TAIL_TOKEN"] + filler
        content = "\n".join(lines) + "\n"
        td, root, db, ro, sid, stored = _publish({"long.js": content})
        self.addCleanup(td.cleanup)
        self.assertGreater(len(stored["long.js"]), source_blocks.LARGE_THRESHOLD)
        with patch.object(read_services, "REGEX_LINE_LIMIT", 4096):
            for pattern, limit, offset in (("MATCH", 100, 0), ("TAIL_TOKEN", 100, 0),
                                           ("ABSENT", 100, 0), ("MATCH", 1, 1),
                                           ("MATCH", 2, 1)):
                got = ro.search_indexed_text(pattern, scope="long.js",
                                             limit=limit, offset=offset)
                with patch.object(read_services, "LITERAL_FAST_MAX_BYTES", 0):
                    generic = ro.search_indexed_text(pattern, scope="long.js",
                                                     limit=limit, offset=offset)
                self.assertEqual(got, generic, (pattern, limit, offset))
                self.assertFalse(got["complete"])
                self.assertIn("line_too_long", got["reason_codes"])
                self.assertIsNone(got["total"])
                self.assertTrue(got.get("continuations"))
                # Every returned hit is a real hit at the reported coordinates.
                full_lines = _lines_of(stored["long.js"])
                for hit in got["hits"]:
                    line = full_lines[hit["line"] - 1]
                    raw = line.encode("utf8")
                    start = hit["col"] - 1
                    end = hit["end_col"] - 1
                    self.assertEqual(raw[start:end].decode("utf8"), hit["match"])
                    self.assertEqual(line[hit["match_start"]:hit["match_end"]], hit["match"])
            # Following all continuations recovers every match across long lines.
            got = ro.search_indexed_text("TAIL_TOKEN", scope="long.js", limit=100)
            collected = list(got["hits"])
            gaps = list(got.get("continuations") or [])
            self.assertEqual(len(gaps), 2)
            for gap in gaps:
                cont = ro.search_indexed_text("TAIL_TOKEN", scope="long.js",
                                              limit=100, cursor=gap)
                collected.extend(cont["hits"])
                self.assertTrue(cont["complete"])
            full = _reference_search(stored, "TAIL_TOKEN", scope="long.js", limit=100,
                                     snapshot=sid)
            key = lambda h: (h["line"], h["col"], h["end_col"], h["match"])
            self.assertEqual(sorted(map(key, collected)), sorted(map(key, full["hits"])))
            # Cursor on a truncated line is still isolated by the old protocol.
            cont = ro.search_indexed_text("TAIL_TOKEN", scope="long.js", limit=100,
                                          cursor=gaps[0])
            self.assertEqual([(h["line"], h["match"]) for h in cont["hits"]],
                             [(2, "TAIL_TOKEN")])
            self.assertEqual(cont["complete"], True)

    def test_long_line_before_first_candidate_and_absent(self):
        long_line = "// " + "q" * 7000
        filler = ["// pad %05d %s" % (i, "f" * 70) for i in range(15000)]
        lines = ["// short one", long_line, "// short TOKEN_FAR", "// tail"] + filler
        td, root, db, ro, sid, stored = _publish({"mix.js": "\n".join(lines) + "\n"})
        self.addCleanup(td.cleanup)
        self.assertGreater(len(stored["mix.js"]), source_blocks.LARGE_THRESHOLD)
        with patch.object(read_services, "REGEX_LINE_LIMIT", 4096):
            for pattern in ("TOKEN_FAR", "NOT_PRESENT"):
                got = ro.search_indexed_text(pattern, scope="mix.js")
                with patch.object(read_services, "LITERAL_FAST_MAX_BYTES", 0):
                    generic = ro.search_indexed_text(pattern, scope="mix.js")
                self.assertEqual(got, generic)
                self.assertFalse(got["complete"])
                self.assertEqual(got["reason_codes"], ["line_too_long"])
                self.assertEqual(len(got.get("continuations") or []), 1)
                self.assertEqual(got["continuations"][0]["line"], 2)
                if pattern == "TOKEN_FAR":
                    self.assertEqual([(h["line"], h["match"]) for h in got["hits"]],
                                     [(3, "TOKEN_FAR")])
                else:
                    self.assertEqual(got["hits"], [])


class SpecialLiteralFallbackTests(unittest.TestCase):
    def test_special_patterns_still_match_through_fallback(self):
        long_pattern = "L" * 70000
        block_pattern = "B" * BLOCK
        filler = ["// pad %05d %s" % (i, "f" * 70) for i in range(15000)]
        lines = ["// head",
                 "// " + long_pattern + " LONG_PATTERN_END",
                 "// " + block_pattern + " BLOCK_PATTERN_END",
                 "// tail"] + filler
        content = "\n".join(lines) + "\n"
        td, root, db, ro, sid, stored = _publish({"special.js": content})
        self.addCleanup(td.cleanup)
        self.assertGreater(len(stored["special.js"]), source_blocks.LARGE_THRESHOLD)
        for pattern in (long_pattern, block_pattern):
            got = ro.search_indexed_text(pattern, scope="special.js", limit=5)
            expected = _reference_search(stored, pattern, scope="special.js",
                                         limit=5, snapshot=sid)
            self.assertEqual(_view(got), expected)
            self.assertEqual(len(got["hits"]), 1)
            self.assertEqual(got["hits"][0]["col"], 4)
        # CR/LF in a literal pattern can never match a single logical line.
        got = ro.search_indexed_text("head\r\ntail", scope="special.js")
        self.assertEqual(got["hits"], [])
        self.assertTrue(got["complete"])
        self.assertEqual(got["total"], 0)
        self.assertEqual(got["examined_lines"], len(lines))

    def test_replacement_character_and_surrogates(self):
        # Invalid UTF-8 bytes are stored as U+FFFD during publication; a
        # pattern containing U+FFFD must still find them.
        content = (b"// ok line\n// bad \xff byte\n" +
                   b"".join(b"// padding %05d %s\n" % (i, b"z" * 70)
                            for i in range(13000)))
        td, root, db, ro, sid, stored = _publish({"bad.js": content})
        self.addCleanup(td.cleanup)
        self.assertGreater(len(stored["bad.js"]), source_blocks.LARGE_THRESHOLD)
        got = ro.search_indexed_text("\ufffd", scope="bad.js", limit=100)
        expected = _reference_search(stored, "\ufffd", scope="bad.js", snapshot=sid)
        self.assertEqual(_view(got), expected)
        self.assertEqual(len(got["hits"]), 1)
        self.assertEqual(got["hits"][0]["line"], 2)
        got = ro.search_indexed_text("\ud800", scope="bad.js")
        self.assertEqual(got["hits"], [])
        self.assertTrue(got["complete"])


class RandomDifferentialTests(unittest.TestCase):
    def test_seeded_diff_fast_vs_generic_vs_reference(self):
        rng = random.Random(621301)
        fragments = ["alpha", "beta", "aa", "a", "TOKEN_X", "中", "é", "😀", ".",
                     "[x]", "\\", "*", " ", "line"]
        stored = {}
        for fi in range(2):
            rows = []
            for i in range(18000):
                if rng.random() < 0.08:
                    rows.append("")
                    continue
                parts = [rng.choice(fragments) for _ in range(rng.randint(1, 5))]
                rows.append("// %05d %s %s" % (i, " ".join(parts), "pad" * 14))
            # Mix terminators deterministically.
            out = []
            for i, row in enumerate(rows):
                term = ["\n", "\r\n", "\r"][(i + fi) % 3]
                out.append(row + term)
            content = "".join(out)
            if fi == 1:
                content = content.rstrip("\r\n")  # no trailing terminator
            stored["r%d.js" % fi] = content
        td, root, db, ro, sid, stored_bytes = _publish(stored)
        self.addCleanup(td.cleanup)
        for path, data in stored_bytes.items():
            self.assertGreater(len(data), source_blocks.LARGE_THRESHOLD, path)
        specs = []
        for pat in ("alpha", "beta", "aa", "TOKEN_X", "中", "é", "😀", ".", "\\",
                    "zzz", "line", "pad"):
            specs.append((pat, "", 100, 0))
        specs.extend([
            ("alpha", "r0.js", 1, 0), ("alpha", "r1.js", 2, 3),
            ("beta", "", 3, 5), ("aa", "r0.js", 7, 9),
            ("TOKEN_X", "", 100, 2), ("zzz", "", 100, 0),
        ])
        for pat, scope, limit, offset in specs:
            got = ro.search_indexed_text(pat, scope=scope, limit=limit, offset=offset)
            expected = _reference_search(stored_bytes, pat, scope=scope, limit=limit,
                                         offset=offset, snapshot=sid)
            self.assertEqual(_view(got), expected, (pat, scope, limit, offset))
            with patch.object(read_services, "LITERAL_FAST_MAX_BYTES", 0):
                generic = ro.search_indexed_text(pat, scope=scope, limit=limit,
                                                 offset=offset)
            self.assertEqual(got, generic, (pat, scope, limit, offset))


class SourceFaultTests(unittest.TestCase):
    def test_missing_source_meta_and_null_legacy_source_raise(self):
        big = "".join("// filler %05d %s\n" % (i, "x" * 70)
                      for i in range(16000))
        td, root, db, ro, sid, stored = _publish({
            "big.js": big,
            "small.js": "// small SMALL_TOKEN\n",
            "empty.js": "",
        })
        self.addCleanup(td.cleanup)
        self.assertGreater(len(stored["big.js"]), source_blocks.LARGE_THRESHOLD)
        # Empty files are compressed empty bytes, not NULL, and the fast path
        # treats them as valid zero-line sources.
        empty = ro.search_indexed_text("anything", scope="empty.js")
        self.assertTrue(empty["complete"])
        self.assertEqual((empty["total"], empty["examined_lines"]), (0, 0))
        with sqlite3.connect(str(db)) as conn:
            part_big = conn.execute(
                "SELECT p.id FROM ca_partition p JOIN ca_string s ON s.id=p.path "
                "WHERE s.value=?", ("big.js",)).fetchone()[0]
            part_small = conn.execute(
                "SELECT p.id FROM ca_partition p JOIN ca_string s ON s.id=p.path "
                "WHERE s.value=?", ("small.js",)).fetchone()[0]
            conn.execute("DELETE FROM ca_source_meta WHERE part=?", (part_big,))
            conn.execute("UPDATE ca_partition SET source=NULL WHERE id=?", (part_small,))
        with self.assertRaises(ValueError):
            ro.search_indexed_text("TOKEN", scope="big.js")
        with self.assertRaises(ValueError):
            ro.search_indexed_text("SMALL_TOKEN", scope="small.js")
        with self.assertRaises(ValueError):
            ro.search_indexed_text("TOKEN", scope="", mode="regex")
        # The unrelated valid empty partition remains queryable.
        again = ro.search_indexed_text("anything", scope="empty.js")
        self.assertTrue(again["complete"])
        self.assertEqual(again["total"], 0)


if __name__ == "__main__":
    unittest.main()
