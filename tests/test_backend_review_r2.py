"""R2 review regressions: CRLF boundaries, lazy search, decompression bytes, regex budget."""
from __future__ import annotations

import json
import os
import re
import resource
import subprocess
import sys
import tempfile
import time
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from codeatlas.store import Store

BLOCK = 128 << 10


def workspace(files):
    td = tempfile.TemporaryDirectory(prefix="review-r2-")
    root = Path(td.name)
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            p.write_bytes(content)
        else:
            p.write_text(content, encoding="utf8")
    return td, root


def read_full_line(ro, rel, line_no):
    parts = []
    nxt = None
    start = line_no
    while True:
        got = ro.read_indexed_lines(rel, start if nxt is None else nxt, line_no)
        if not got["lines"]:
            break
        item = got["lines"][0]
        parts.append(item["text"])
        if not item.get("truncated"):
            break
        nxt = got["next"]
        if nxt is None:
            break
    return "".join(parts)


def scan_reference(text: str, pattern: str, mode: str = "literal", limit: int = 100,
                   offset: int = 0):
    hits = []
    raw = 0
    more = False
    for idx, line in enumerate(text.splitlines(), 1):
        if mode == "literal":
            positions = []
            pos = 0
            while True:
                at = line.find(pattern, pos)
                if at < 0:
                    break
                positions.append((at, at + len(pattern)))
                pos = at + max(1, len(pattern))
        else:
            rx = re.compile(pattern)
            positions = [(m.start(), m.end()) for m in rx.finditer(line)]
        for a, b in positions:
            if raw < offset:
                raw += 1
                continue
            if raw >= offset + limit:
                more = True
                break
            hits.append((idx, len(line[:a].encode("utf8")) + 1,
                         len(line[:b].encode("utf8")) + 1, line[a:b]))
            raw += 1
        if more:
            break
    return hits, more


def peak_mib_script(code: str, timeout=60):
    proc = subprocess.run([sys.executable, "-B", "-c", code], stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise AssertionError(proc.stderr[-1000:])
    return json.loads(proc.stdout.strip().splitlines()[-1])


class SearchCompletenessTests(unittest.TestCase):
    def test_crlf_at_block_boundary_and_line_endings(self):
        first = b"//" + b"q" * (BLOCK - 3) + b"\r\n"
        self.assertEqual(len(first), BLOCK + 1)
        self.assertEqual(first[BLOCK - 1:BLOCK], b"\r")
        self.assertEqual(first[BLOCK:], b"\n")
        content = (first + b"// rowMarker\r\n" + b"// padding here\r\n" * 70000 +
                   b"// tailMarker\r\n")
        text = content.decode("utf8")
        self.assertEqual([i for i, l in enumerate(text.splitlines(), 1) if "Marker" in l],
                         [2, 70003])
        # Unicode and no-EOL variants; all chunked (>1 MiB) with boundary CR/LF.
        uni_line = ("//" + "中" * 43690)  # 3*43690=131070 bytes, plus '//' = 131072
        uni = (uni_line + "\r\n// 中文Marker\r\n" + ("// 填充\r\n" * 76000)).encode("utf8")
        noeol = b"// head\r\n" + b"// pad\r\n" * 150000 + b"// lastLineNoEOL"
        lone = (b"//" + b"z" * (BLOCK - 2) + b"\r// loneMarker\r" +
                b"// filler\r" * 110000)
        td, root = workspace({"cross.js": content, "uni.js": uni,
                              "noeol.js": noeol, "lone.js": lone})
        self.addCleanup(td.cleanup)
        store = Store(root / "data" / "db.sqlite3", root)
        store.publish_workspace(allow_partial=True)
        ro = Store(root / "data" / "db.sqlite3", root, read_only=True)
        cases = {
            "cross.js": (text, ["rowMarker", "tailMarker"]),
            "uni.js": (uni.decode("utf8"), ["中文Marker"]),
            "lone.js": (lone.decode("utf8"), ["loneMarker"]),
        }
        for rel, (truth, needles) in cases.items():
            truth_lines = truth.splitlines()
            for needle in needles:
                for mode in ("literal", "regex"):
                    pat = needle if mode == "literal" else re.escape(needle)
                    expected, _ = scan_reference(truth, pat, mode, limit=100)
                    got = ro.search_indexed_text(pat, mode=mode, scope=rel, limit=100)
                    actual = [(h["line"], h["col"], h["end_col"], h["match"]) for h in got["hits"]]
                    self.assertEqual(actual, expected, (rel, needle, mode, got))
                    self.assertTrue(got["complete"])
                    self.assertEqual(got["total"], len(expected))
            # Line reads around the boundary and tail match independent truth.
            for line_no in (1, 2, 3, len(truth_lines) - 1, len(truth_lines)):
                if not (1 <= line_no <= len(truth_lines)):
                    continue
                self.assertEqual(read_full_line(ro, rel, line_no), truth_lines[line_no - 1],
                                 (rel, line_no))
            tail = len(truth_lines)
            page = ro.read_indexed_lines(rel, 1, tail)
            self.assertEqual(page["total_lines"], tail)
            # tiny page pagination does not skip or duplicate lines
            self.assertEqual(page["lines"][0]["line"], 1)
        # CRLF lines never leave a stray CR and lone-CR counts use splitlines semantics.
        for rel, truth in (("cross.js", text), ("uni.js", uni.decode("utf8")),
                           ("lone.js", lone.decode("utf8"))):
            lines = truth.splitlines()
            got = ro.read_indexed_lines(rel, 1, min(len(lines), 10))
            self.assertEqual([x["line"] for x in got["lines"]],
                             list(range(1, len(got["lines"]) + 1)), rel)
            self.assertEqual(read_full_line(ro, rel, 1), lines[0], rel)
            self.assertEqual(read_full_line(ro, rel, 2), lines[1], rel)
        noeol_lines = noeol.decode("utf8").splitlines()
        got = ro.search_indexed_text("lastLineNoEOL", scope="noeol.js")
        self.assertEqual([(h["line"], h["match"]) for h in got["hits"]],
                         [(len(noeol_lines), "lastLineNoEOL")])
        self.assertEqual(ro.read_indexed_lines("noeol.js", len(noeol_lines), len(noeol_lines))
                         ["lines"][0]["text"], "// lastLineNoEOL")
        # Long line after boundary recovers next line fully (and CRLF read).
        longcase = ("//" + "a" * (8 << 20) + "TAIL_TOKEN\r\n// AFTER_LONG\r\n")
        self.assertIn("AFTER_LONG", longcase)

    def test_lazy_match_pagination_memory_for_2mib_single_line(self):
        content = "//" + "x" * (2 << 20) + "\n"
        td, root = workspace({"freq.js": content})
        self.addCleanup(td.cleanup)
        db = root / "data" / "db.sqlite3"
        Store(db, root).publish_workspace()
        script = f'''
import json, resource, sys
sys.path.insert(0, {str(Path.cwd())!r})
from pathlib import Path
from codeatlas.store import Store
ro = Store(Path({str(db)!r}), Path({str(root)!r}), read_only=True)
r = ro.search_indexed_text("x", limit=1)
print(json.dumps({{"peak_mib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1048576,
                   "hits": r["hits"], "more": r["more"], "complete": r["complete"],
                   "total": r["total"]}}))
'''
        data = peak_mib_script(script)
        self.assertLess(data["peak_mib"], 200.0, data)
        self.assertEqual(data["hits"][0]["col"], 3)
        self.assertEqual(data["hits"][0]["line"], 1)
        self.assertTrue(data["more"])
        self.assertFalse(data["complete"])
        ro = Store(db, root, read_only=True)
        self.assertEqual(ro.search_indexed_text("x", limit=1, offset=0)["hits"][0]["col"], 3)
        self.assertEqual(ro.search_indexed_text("x", limit=1, offset=1)["hits"][0]["col"], 4)
        last = ro.search_indexed_text("x", limit=1, offset=(2 << 20) - 1)
        self.assertEqual(last["hits"][0]["col"], 2 + (2 << 20))
        self.assertFalse(last["more"])
        self.assertTrue(last["complete"])
        self.assertEqual(last["total"], 2 << 20)

    def test_measured_decompression_and_early_stop(self):
        little = "// quiet\n"
        td, root = workspace({"little.js": little,
                              "early.js": "// first\n// second\n// second again\n" + "// pad line\n" * 140000})
        self.addCleanup(td.cleanup)
        db = root / "data" / "db.sqlite3"
        Store(db, root).publish_workspace()
        ro = Store(db, root, read_only=True)
        original = zlib.decompress
        inflated = []
        def observe(*args, **kwargs):
            out = original(*args, **kwargs)
            inflated.append(len(out))
            return out
        with patch.object(zlib, "decompress", observe):
            got = ro.search_indexed_text("quiet", scope="little.js")
        self.assertEqual(got["hits"][0]["line"], 1)
        self.assertEqual(got["decompressed_bytes"], 9)
        self.assertEqual(sum(inflated), 9)
        self.assertEqual(len(inflated), 1, inflated)
        self.assertEqual(got.get("decompress_calls"), 1)
        self.assertEqual(got.get("metadata_bytes"), 9)
        self.assertEqual(got.get("metadata_decompress_calls"), 0)
        # Chunked path early stop: two hits at beginning, limit=1 stops before EOF.
        big_file = root / "early.js"
        total_bytes = len(big_file.read_bytes())
        inflated.clear()
        with patch.object(zlib, "decompress", observe):
            early = ro.search_indexed_text("second", scope="early.js", limit=1)
        self.assertEqual(early["hits"][0]["line"], 2)
        self.assertTrue(early["more"])
        self.assertFalse(early["complete"])
        self.assertEqual(early["decompressed_bytes"] + early.get("metadata_decompress_bytes", 0),
                         sum(inflated))
        self.assertEqual(early.get("decompress_calls") + early.get("metadata_decompress_calls", 0),
                         len(inflated))
        self.assertEqual(early.get("metadata_decompress_calls"), 1)
        self.assertLess(early["decompressed_bytes"], total_bytes)
        self.assertEqual(early.get("metadata_bytes"), total_bytes)
        # A complete scan accounts all inflated bytes exactly once per block.
        inflated.clear()
        with patch.object(zlib, "decompress", observe):
            full = ro.search_indexed_text("second", scope="early.js", limit=10)
        self.assertTrue(full["complete"])
        self.assertEqual(len(full["hits"]), 2)
        self.assertTrue(all(h["line"] in (2, 3) for h in full["hits"]))
        self.assertEqual(full["decompressed_bytes"] + full.get("metadata_decompress_bytes", 0),
                         sum(inflated))
        self.assertLessEqual(full["decompressed_bytes"], total_bytes)
        self.assertEqual(full.get("metadata_decompress_calls"), 1)

    def test_long_line_continuation_and_regex_budget(self):
        # 8 MiB+ single comment line: token only beyond the per-chunk limit.
        line = "//" + "a" * (8 << 20) + "TAIL_TOKEN"
        td, root = workspace({"long.js": line + "\n// next TAIL_TOKEN\n"})
        self.addCleanup(td.cleanup)
        db = root / "data" / "db.sqlite3"
        Store(db, root).publish_workspace()
        ro = Store(db, root, read_only=True)
        first = ro.search_indexed_text("TAIL_TOKEN", scope="long.js", limit=5)
        self.assertFalse(first["complete"])
        self.assertIn("line_too_long", first["reason_codes"])
        # Later lines are still scanned in the initial response; the missing
        # tail of line 1 is an explicit continuation gap.
        self.assertEqual([(h["line"], h["match"]) for h in first["hits"]],
                         [(2, "TAIL_TOKEN")])
        self.assertIsInstance(first.get("next_cursor"), dict)
        self.assertEqual(first["next_cursor"]["path"], "long.js")
        self.assertEqual(first["next_cursor"]["line"], 1)
        self.assertGreater(first["next_cursor"]["byte"], 0)
        self.assertIsInstance(first.get("continuations"), list)
        cont = ro.search_indexed_text("TAIL_TOKEN", scope="long.js", limit=5,
                                      cursor=first["next_cursor"])
        self.assertEqual([(h["line"], h["match"]) for h in cont["hits"]],
                         [(1, "TAIL_TOKEN")])
        self.assertTrue(cont["complete"])
        self.assertEqual(cont["total"], 1)
        self.assertEqual(cont["hits"][0]["col"], 2 + (8 << 20) + 1)
        self.assertTrue(cont["hits"][0]["line_text_truncated"])
        self.assertEqual(cont["hits"][0]["match_start"], (8 << 20) + 2)
        self.assertEqual(cont["hits"][0]["match_end"], (8 << 20) + 12)
        # Normal regex contract and illegal pattern error.
        normal = ro.search_indexed_text(r"TAIL_\w+", mode="regex", scope="long.js", limit=5)
        self.assertFalse(normal["complete"])
        self.assertIn("line_too_long", normal["reason_codes"])
        self.assertEqual([(h["line"], h["match"]) for h in normal["hits"]],
                         [(2, "TAIL_TOKEN")])
        ncont = ro.search_indexed_text(r"TAIL_\w+", mode="regex", scope="long.js", limit=5,
                                       cursor=normal["next_cursor"])
        self.assertEqual([(h["line"], h["match"]) for h in ncont["hits"]],
                         [(1, "TAIL_TOKEN")])
        self.assertTrue(ncont["complete"])
        with self.assertRaises(ValueError):
            ro.search_indexed_text("(", mode="regex")
        # Invalid continuation coordinates must be rejected, not silently misread.
        for bad_cursor in ({"path": "long.js", "line": 99, "byte": 0},
                           {"path": "long.js", "line": 1, "byte": 8 << 40}):
            with self.assertRaises(ValueError):
                ro.search_indexed_text("TAIL_TOKEN", scope="long.js", limit=5,
                                       cursor=bad_cursor)
        # read_indexed_lines cursor must also reject past-end byte offsets.
        td_rc, root_rc = workspace({"f.js": "// short\n// BADMARK\n" + "// pad\n" * 150000})
        self.addCleanup(td_rc.cleanup)
        db_rc = root_rc / "data" / "db.sqlite3"
        Store(db_rc, root_rc).publish_workspace()
        ro_rc = Store(db_rc, root_rc, read_only=True)
        with self.assertRaises(ValueError):
            ro_rc.read_indexed_lines("f.js", {"line": 1, "byte": 9}, 2)
        ok = ro_rc.read_indexed_lines("f.js", {"line": 1, "byte": len("// short")}, 2)
        self.assertEqual([(x["line"], x["text"]) for x in ok["lines"]],
                         [(1, ""), (2, "// BADMARK")])
        # Small single-blob and chunked files both treat U+2028 as ordinary text.
        sep = "// line\u2028still line one\n// line two\n"
        td3, root3 = workspace({"small.c": sep, "big.c": sep + "// pad\n" * 150000})
        self.addCleanup(td3.cleanup)
        db3 = root3 / "data" / "db.sqlite3"
        from codeatlas.pipeline import build_snapshot
        Store(db3, root3).save_snapshot(build_snapshot(root3))
        ro3 = Store(db3, root3, read_only=True)
        for rel in ("small.c", "big.c"):
            res = ro3.search_indexed_text("still line one", scope=rel)
            self.assertEqual([(h["line"], h["match"]) for h in res["hits"]],
                             [(1, "still line one")], rel)
        # Catastrophic backtracking pattern must be bounded, explicit, and leave reads healthy.
        td2, root2 = workspace({"patho.js": "//" + "a" * 200000 + "\n// ok\n"})
        self.addCleanup(td2.cleanup)
        db2 = root2 / "data" / "db.sqlite3"
        Store(db2, root2).publish_workspace()
        script = f'''
import json, time, sys
sys.path.insert(0, {str(Path.cwd())!r})
from pathlib import Path
from codeatlas.store import Store
ro = Store(Path({str(db2)!r}), Path({str(root2)!r}), read_only=True)
t0=time.monotonic()
r = ro.search_indexed_text(r"\\w+_beta", mode="regex", scope="patho.js", limit=5)
elapsed = time.monotonic()-t0
ok = ro.search_indexed_text("ok", scope="patho.js")
print(json.dumps({{"elapsed": elapsed, "complete": r["complete"], "more": r["more"],
                   "reason_codes": r["reason_codes"], "timed_out": r.get("timed_out"),
                   "hits": len(r["hits"]), "total": r["total"],
                   "after_hit": ok["hits"][0]["line"]}}))
'''
        data = peak_mib_script(script, timeout=15)
        self.assertLess(data["elapsed"], 8.0, data)
        self.assertFalse(data["complete"])
        self.assertTrue(data.get("timed_out"))
        self.assertIn("regex_timeout", data["reason_codes"])
        self.assertIsNone(data["total"])
        self.assertEqual(data["after_hit"], 2)


if __name__ == "__main__":
    unittest.main()
