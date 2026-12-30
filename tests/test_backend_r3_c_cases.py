"""Self-tests for the independent R3-C frozen inputs and reference scanner.

These tests never import the product frontend or read_services/source_blocks;
all expectations come from standard-library reference code in
``scripts/backend_r3_c_cases.py``.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path

import scripts.backend_r3_c_cases as cases

SEEDS = (621301, 621302, 621303)


def _write_fake_corpora(root: Path) -> None:
    orchard = root / "orchard_large" / "workspace"
    frappe = root / "frappe_crosslang" / "workspace"
    orchard_files = {
        "App/AlphaController.cs": (
            "namespace Demo;\n"
            "public class AlphaController {\n"
            "    public string Run() { return \"你好 AlphaSpecialThing\"; }\n"
            "}\n"
        ),
        "App/Sub/Beta.cs": (
            "public class BetaSpecialThing {\n"
            "    public int Compute() { return 42; }\n"
            "}\n"
        ),
        "Lib/app.js": (
            "// app.js alpha beta gamma\n"
            "function run() { return alpha_beta; }\n"
            "console.log('—');\n"
        ),
        "Lib/view.js": (
            "// view beta alpha\n"
            "const title = \"你好世界\";\n"
            "export function render() { return title; }\n"
        ),
    }
    frappe_files = {
        "app/alpha.py": (
            "def get_context_alpha():\n"
            "    return {'title': '—', 'value': 1}\n\n"
            "class SpecialHelperThing:\n"
            "    def run(self):\n"
            "        return self.value\n"
        ),
        "public/app.js": (
            "// frappe app.js\n"
            "function run() { return ['×', '…', '你好']; }\n"
            "export default run;\n"
        ),
        "sub/beta.py": (
            "import frappe\n\n"
            "def beta_special_helper():\n"
            "    return frappe.get_context()\n"
        ),
        "sub/gamma.py": (
            "class GammaSpecialThing:\n"
            "    def compute(self):\n"
            "        return 'alpha beta'\n"
        ),
    }
    for files, base in ((orchard_files, orchard), (frappe_files, frappe)):
        for rel, text in files.items():
            path = base / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode("utf-8"))


class SplitLinesTests(unittest.TestCase):
    def test_empty_and_terminators(self):
        self.assertEqual(cases.split_lines_bytes(b""), [])
        self.assertEqual(cases.split_lines_bytes(b"\n"), [""])
        self.assertEqual(cases.split_lines_bytes(b"\r\n"), [""])
        self.assertEqual(cases.split_lines_bytes(b"\r"), [""])
        self.assertEqual(cases.split_lines_bytes(b"a"), ["a"])
        self.assertEqual(cases.split_lines_bytes(b"a\n"), ["a"])
        self.assertEqual(cases.split_lines_bytes(b"a\r\n"), ["a"])
        self.assertEqual(cases.split_lines_bytes(b"a\r"), ["a"])

    def test_lf_crlf_lone_cr_and_mixed(self):
        self.assertEqual(cases.split_lines_bytes(b"a\r\nb\rc\nd"), ["a", "b", "c", "d"])
        self.assertEqual(cases.split_lines_bytes(b"a\r\n\r\nb"), ["a", "", "b"])
        self.assertEqual(cases.split_lines_bytes(b"a\n\n"), ["a", ""])
        self.assertEqual(cases.split_lines_bytes(b"a\r\rb"), ["a", "", "b"])
        self.assertEqual(cases.split_lines_bytes(b"a\r\nb\r\n"), ["a", "b"])

    def test_u2028_is_not_a_line_break_and_invalid_utf8_is_replaced(self):
        data = "a\u2028b\nc\u2029d\re\n".encode("utf-8")
        self.assertEqual(cases.split_lines_bytes(data),
                         ["a\u2028b", "c\u2029d", "e"])
        self.assertEqual(cases.split_lines_bytes(b"bad \xff\nok\n"),
                         ["bad \ufffd", "ok"])
        self.assertEqual(cases.split_lines_bytes("a\u0085b\n".encode("utf-8")), ["a\u0085b"])


class ReferenceSearchTests(unittest.TestCase):
    def test_utf8_char_and_byte_columns(self):
        files = {"cols.js": "中aé中".encode("utf-8")}
        result = cases.reference_search(files, "é", "literal", "", 18, 0)
        self.assertEqual(result["snapshot"], None)
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["examined_parts"], 1)
        self.assertEqual(result["examined_lines"], 1)
        self.assertEqual(result["reason_codes"], [])
        hit = result["hits"][0]
        self.assertEqual((hit["match_start"], hit["match_end"]), (2, 3))
        self.assertEqual((hit["col"], hit["end_col"]), (5, 7))
        self.assertEqual(hit["match"], "é")
        self.assertEqual(hit["text"], "中aé中")
        self.assertFalse(hit["line_text_truncated"])
        self.assertNotIn("line_truncated", hit)
        # 3-byte Chinese characters make byte columns differ from code points.
        files2 = {"x.js": "中中TOKEN中".encode("utf-8")}
        r2 = cases.reference_search(files2, "TOKEN", "literal", "", 18, 0)
        h2 = r2["hits"][0]
        self.assertEqual((h2["match_start"], h2["match_end"]), (2, 7))
        self.assertEqual((h2["col"], h2["end_col"]), (7, 12))

    def test_non_overlapping_literal(self):
        files = {"a.js": b"aaaaa\nabababa\naaaa\n"}
        r = cases.reference_search(files, "aa", "literal", "", 100, 0)
        self.assertEqual([(h["line"], h["match_start"]) for h in r["hits"]],
                         [(1, 0), (1, 2), (3, 0), (3, 2)])
        r = cases.reference_search(files, "aba", "literal", "", 100, 0)
        self.assertEqual([(h["line"], h["match_start"]) for h in r["hits"]],
                         [(2, 0), (2, 4)])
        r = cases.reference_search(files, "aaa", "literal", "", 100, 0)
        self.assertEqual([(h["line"], h["match_start"]) for h in r["hits"]],
                         [(1, 0), (3, 0)])

    def test_pagination_offset_more_complete_total(self):
        files = {"a.js": b"a a a a a\na a\n"}
        all_r = cases.reference_search(files, "a", "literal", "", 100, 0)
        self.assertEqual(all_r["total"], 7)
        self.assertTrue(all_r["complete"])
        self.assertFalse(all_r["more"])
        page = cases.reference_search(files, "a", "literal", "", 2, 1)
        self.assertEqual(len(page["hits"]), 2)
        self.assertTrue(page["more"])
        self.assertFalse(page["complete"])
        self.assertEqual(page["next_offset"], 3)
        self.assertIsNone(page["total"])
        self.assertEqual(page["examined_lines"], 1)
        last = cases.reference_search(files, "a", "literal", "", 100, 5)
        self.assertEqual([h["match_start"] for h in last["hits"]], [0, 2])
        self.assertFalse(last["more"])
        self.assertTrue(last["complete"])
        self.assertEqual(last["total"], 7)
        beyond = cases.reference_search(files, "a", "literal", "", 3, 100)
        self.assertEqual(beyond["hits"], [])
        self.assertTrue(beyond["complete"])
        self.assertEqual(beyond["total"], 7)
        exact = cases.reference_search(files, "a", "literal", "", 7, 0)
        self.assertEqual(len(exact["hits"]), 7)
        self.assertFalse(exact["more"])
        self.assertEqual(exact["total"], 7)

    def test_regex_anchors_zero_width_lookaround_and_groups(self):
        files = {"a.js": b"// alpha one\nconst alpha = beta;\nbeta alpha\n"}
        r = cases.reference_search(files, r"^//", "regex", "", 20, 0)
        self.assertEqual([h["line"] for h in r["hits"]], [1])
        r = cases.reference_search(files, r"alpha$", "regex", "", 20, 0)
        self.assertEqual([h["line"] for h in r["hits"]], [3])
        r = cases.reference_search(files, r"^", "regex", "", 20, 0)
        self.assertEqual([(h["line"], h["match_start"], h["match"]) for h in r["hits"]],
                         [(1, 0, ""), (2, 0, ""), (3, 0, "")])
        r = cases.reference_search(files, r"(?<=beta) alpha", "regex", "", 20, 0)
        self.assertEqual([h["match"] for h in r["hits"]], [" alpha"])
        r = cases.reference_search(files, r"alpha(?! =)", "regex", "", 20, 0)
        self.assertEqual([h["line"] for h in r["hits"]], [1, 3])
        r = cases.reference_search(files, r"(alpha)", "regex", "", 20, 0)
        self.assertEqual(len(r["hits"]), 3)
        r = cases.reference_search(files, r"alpha|beta", "regex", "", 20, 0)
        self.assertEqual([(h["line"], h["match"]) for h in r["hits"]],
                         [(1, "alpha"), (2, "alpha"), (2, "beta"), (3, "beta"),
                          (3, "alpha")])

    def test_scope_normalization_exact_and_directory_prefix(self):
        files = {
            "alpha.js": b"T\n",
            "dir/alpha.js": b"T\n",
            "dir/alpha_extra.js": b"T\n",
            "dir/alphabeta/x.js": b"T\n",
            "dir/sub/x.js": b"T\n",
            "dir/sub2/x.js": b"T\n",
        }
        expected_paths = {
            "": ["alpha.js", "dir/alpha.js", "dir/alpha_extra.js",
                 "dir/alphabeta/x.js", "dir/sub/x.js", "dir/sub2/x.js"],
            "alpha.js": ["alpha.js"],
            "dir/alpha.js": ["dir/alpha.js"],
            "dir": ["dir/alpha.js", "dir/alpha_extra.js",
                    "dir/alphabeta/x.js", "dir/sub/x.js", "dir/sub2/x.js"],
            "dir/": ["dir/alpha.js", "dir/alpha_extra.js",
                     "dir/alphabeta/x.js", "dir/sub/x.js", "dir/sub2/x.js"],
            "./dir": ["dir/alpha.js", "dir/alpha_extra.js",
                      "dir/alphabeta/x.js", "dir/sub/x.js", "dir/sub2/x.js"],
            "dir\\sub": ["dir/sub/x.js"],
            "dir/alpha": [],
            "dir/alph": [],
            ".": [],
            "nonexistent": [],
        }
        for scope, paths in expected_paths.items():
            r = cases.reference_search(files, "T", "literal", scope, 100, 0)
            self.assertEqual([h["path"] for h in r["hits"]], paths, scope)
            self.assertEqual(r["examined_parts"], len(paths), scope)
            self.assertEqual(r["examined_lines"], len(paths), scope)
        # Direct scope helper and invalid scope type.
        self.assertTrue(cases.scope_matches("dir/sub/x.js", "dir\\sub"))
        self.assertFalse(cases.scope_matches("dir/sub2/x.js", "dir/sub"))
        with self.assertRaises(ValueError):
            cases.reference_search(files, "T", "literal", 123, 18, 0)

    def test_line_endings_empty_files_and_no_trailing_newline(self):
        files = {
            "crlf.js": b"// crlf alpha\r\n// crlf beta\r\n",
            "cr.js": b"// cr alpha\r// cr beta",
            "mixed.js": b"// m1\n// m2\r\n// m3\r// m4",
            "empty.js": b"",
            "only_lf.js": b"\n\n",
            "only_crlf.js": b"\r\n",
            "only_cr.js": b"\r",
            "no_trail.js": b"// tail alpha",
            "u2028.js": "// one\u2028still one\n// two\n".encode("utf-8"),
        }
        r = cases.reference_search(files, "alpha", "literal", "crlf.js", 20, 0)
        self.assertEqual([(h["line"], h["col"], h["text"]) for h in r["hits"]],
                         [(1, 9, "// crlf alpha")])
        r = cases.reference_search(files, "beta", "literal", "cr.js", 20, 0)
        self.assertEqual([(h["line"], h["match_start"]) for h in r["hits"]], [(2, 6)])
        r = cases.reference_search(files, "m4", "literal", "mixed.js", 20, 0)
        self.assertEqual([h["line"] for h in r["hits"]], [4])
        self.assertEqual(r["examined_lines"], 4)
        r = cases.reference_search(files, "x", "literal", "empty.js", 20, 0)
        self.assertEqual((r["hits"], r["examined_parts"], r["examined_lines"],
                          r["complete"], r["total"]), ([], 1, 0, True, 0))
        r = cases.reference_search(files, "x", "literal", "only_lf.js", 20, 0)
        self.assertEqual((r["examined_lines"], r["total"]), (2, 0))
        r = cases.reference_search(files, "x", "literal", "only_crlf.js", 20, 0)
        self.assertEqual((r["examined_lines"], r["total"]), (1, 0))
        r = cases.reference_search(files, "x", "literal", "only_cr.js", 20, 0)
        self.assertEqual((r["examined_lines"], r["total"]), (1, 0))
        r = cases.reference_search(files, "tail alpha", "literal", "no_trail.js", 20, 0)
        self.assertEqual([(h["line"], h["match_start"]) for h in r["hits"]], [(1, 3)])
        r = cases.reference_search(files, "still one", "literal", "u2028.js", 20, 0)
        self.assertEqual([(h["line"], h["match_start"]) for h in r["hits"]], [(1, 7)])
        self.assertEqual(r["examined_lines"], 2)

    def test_display_clip_and_512_truncation_flag(self):
        line = "x" * 490 + "TOKEN512" + "w" * 14
        self.assertEqual(len(line), 512)
        r = cases.reference_search({"a.js": (line + "\n").encode()}, "TOKEN512",
                                   "literal", "", 20, 0)
        hit = r["hits"][0]
        self.assertFalse(hit["line_text_truncated"])
        self.assertEqual(hit["text"], line)
        line2 = "x" * 491 + "TOKEN513" + "w" * 14
        self.assertEqual(len(line2), 513)
        r = cases.reference_search({"a.js": (line2 + "\n").encode()}, "TOKEN513",
                                   "literal", "", 20, 0)
        hit = r["hits"][0]
        self.assertTrue(hit["line_text_truncated"])
        lo = max(0, hit["match_start"] - 512 // 3)
        self.assertEqual(hit["text"], line2[lo:lo + 512])

    def test_validation_errors_and_cursors(self):
        files = {"a.js": b"alpha beta\nsecond line\n"}
        bad_calls = [
            ("", "literal", "", 18, 0),
            (None, "literal", "", 18, 0),
            ("alpha", "bad", "", 18, 0),
            ("alpha", None, "", 18, 0),
            ("alpha", "literal", "", 0, 0),
            ("alpha", "literal", "", 101, 0),
            ("alpha", "literal", "", True, 0),
            ("alpha", "literal", "", "3", 0),
            ("alpha", "literal", "", 18, -1),
            ("alpha", "literal", "", 18, True),
            ("alpha", "literal", "", 18, 2 ** 63),
            ("alpha", "literal", 123, 18, 0),
            ("(", "regex", "", 18, 0),
            ("[", "regex", "", 18, 0),
            ("\\", "regex", "", 18, 0),
            ("a" * 2049, "regex", "", 18, 0),
        ]
        for args in bad_calls:
            with self.assertRaises(ValueError, msg=repr(args)):
                cases.reference_search(files, *args)
        for cursor in ("bad", [], {}, {"path": "", "line": 1},
                       {"path": "a.js", "line": 1, "extra": 1},
                       {"path": "a.js", "line": 0},
                       {"path": "a.js", "line": True},
                       {"path": "a.js", "byte": -1},
                       {"path": "a.js", "byte": "0"},
                       {"path": "a.js", "char": -1},
                       {"path": "missing.js", "line": 1},
                       {"path": "a.js", "line": 99},
                       {"path": "a.js", "line": 1, "byte": 9999}):
            with self.assertRaises(ValueError, msg=repr(cursor)):
                cases.reference_search(files, "alpha", "literal", "", 18, 0,
                                       cursor=cursor)
        with self.assertRaises(ValueError):
            cases.reference_search(files, "alpha", "literal", "dir", 18, 0,
                                   cursor={"path": "a.js", "line": 1})
        with self.assertRaises(ValueError):
            cases.reference_search(files, "alpha", "regex", "", 18, 0,
                                   cursor={"path": "a.js", "line": 1, "byte": 2})
        # Valid continuation on a normal line scans only that line's tail.
        cur = {"path": "a.js", "line": 2, "byte": 4, "char": 4}
        r = cases.reference_search(files, "line", "literal", "", 18, 0, cursor=cur)
        self.assertEqual([(h["line"], h["match_start"]) for h in r["hits"]], [(2, 7)])
        self.assertTrue(r["complete"])
        self.assertEqual(r["examined_lines"], 1)

    def test_small_limit_cursor_chain_recovers_full_truth(self):
        line = "中" * 10 + "TOKEN" + "x" * 50 + "TAIL"
        files = {"l.js": (line + "\n").encode("utf-8")}
        full = cases.reference_full_search(files, "TAIL", "literal", "", 100, 0)
        self.assertEqual(len(full["hits"]), 1)
        first = cases.reference_search(files, "TAIL", "literal", "", 100, 0,
                                       line_limit=20)
        self.assertEqual(first["hits"], [])
        self.assertFalse(first["complete"])
        self.assertIsNone(first["total"])
        self.assertIn("line_too_long", first["reason_codes"])
        self.assertIsNotNone(first.get("next_cursor"))
        collected = []
        cursor = first.get("next_cursor")
        steps = 0
        while cursor is not None and steps < 30:
            page = cases.reference_search(files, "TAIL", "literal", "", 100, 0,
                                          line_limit=20, cursor=cursor)
            collected.extend(page["hits"])
            steps += 1
            if page.get("complete"):
                break
            cursor = page.get("next_cursor")
        self.assertTrue(page["complete"])
        self.assertEqual([(h["match_start"], h["match"]) for h in collected],
                         [(h["match_start"], h["match"]) for h in full["hits"]])
        self.assertTrue(all(h.get("line_truncated") is True for h in collected))
        # Full-window search of the same line returns the hit directly.
        wide = cases.reference_search(files, "TAIL", "literal", "", 100, 0,
                                      line_limit=None)
        self.assertTrue(wide["complete"])
        self.assertEqual(len(wide["hits"]), 1)
        self.assertNotIn("line_truncated", wide["hits"][0])

    def test_two_long_lines_have_two_continuations(self):
        line1 = "a" * 55 + "ONE" + "b" * 100
        line2 = "c" * 50 + "TWO" + "d" * 100
        files = {"two.js": (line1 + "\n" + line2 + "\n").encode()}
        first = cases.reference_search(files, "TWO", "literal", "", 100, 0,
                                       line_limit=30)
        self.assertEqual(first["hits"], [])
        self.assertFalse(first["complete"])
        self.assertEqual(len(first.get("continuations") or []), 2)
        self.assertEqual([g["line"] for g in first["continuations"]], [1, 2])
        hits = []
        for gap in first["continuations"]:
            cursor = gap
            steps = 0
            while cursor is not None and steps < 30:
                page = cases.reference_search(files, "TWO", "literal", "", 100, 0,
                                              line_limit=30, cursor=cursor)
                hits.extend(page["hits"])
                steps += 1
                if page["complete"]:
                    break
                cursor = page.get("next_cursor")
            self.assertTrue(page["complete"])
        self.assertEqual([(h["line"], h["match"]) for h in hits], [(2, "TWO")])

    def test_regex_split_window_and_no_cursor_beyond_window(self):
        line = "PREFIX_AAA_" + "x" * 20 + "_BBB_END"
        files = {"r.js": (line + "\n").encode()}
        first = cases.reference_search(
            files, r"PREFIX|BBB|END", "regex", "", 18, 0,
            line_limit=10, regex_split_limit=10, regex_window_limit=64)
        self.assertEqual([h["match"] for h in first["hits"]], ["PREFIX"])
        self.assertFalse(first["complete"])
        self.assertIn("line_too_long", first["reason_codes"])
        gap = first.get("next_cursor")
        self.assertEqual(gap, {"path": "r.js", "line": 1, "byte": 0, "char": 0})
        second = cases.reference_search(
            files, r"PREFIX|BBB|END", "regex", "", 18, 0,
            line_limit=10, regex_split_limit=10, regex_window_limit=64,
            cursor=gap)
        self.assertEqual([h["match"] for h in second["hits"]], ["BBB", "END"])
        self.assertTrue(second["complete"])
        self.assertEqual(second["reason_codes"], [])
        # Larger than the whole regex window: incomplete, both reasons, and no
        # continuation cursor (matches the public 16 MiB regex_line_limit).
        long_line = "PREFIX_" + "x" * 80 + "_END"
        files2 = {"r.js": (long_line + "\n").encode()}
        third = cases.reference_search(
            files2, r"PREFIX|END", "regex", "", 18, 0,
            line_limit=10, regex_split_limit=10, regex_window_limit=20)
        self.assertEqual(third["hits"], [])
        self.assertFalse(third["complete"])
        self.assertEqual(third["reason_codes"],
                         ["line_too_long", "regex_line_limit"])
        self.assertIsNone(third.get("next_cursor"))
        self.assertNotIn("continuations", third)

    def test_production_8mib_and_16mib_boundaries(self):
        eight = 8 << 20
        sixteen = 16 << 20
        files8 = {"eight.js": (b"a" * eight + b"Z")}
        first = cases.reference_search(files8, "Z", "literal", "", 18, 0)
        self.assertEqual(first["hits"], [])
        self.assertFalse(first["complete"])
        self.assertEqual(first["reason_codes"], ["line_too_long"])
        cur = first["next_cursor"]
        self.assertEqual((cur["line"], cur["byte"], cur["char"]), (1, eight, eight))
        cont = cases.reference_search(files8, "Z", "literal", "", 18, 0,
                                      cursor=cur)
        self.assertEqual([(h["match_start"], h["match"]) for h in cont["hits"]],
                         [(eight, "Z")])
        self.assertTrue(cont["complete"])
        # Raising the parameter to 16 MiB makes the same 8 MiB+1 line complete.
        wide = cases.reference_search(files8, "Z", "literal", "", 18, 0,
                                      line_limit=sixteen)
        self.assertTrue(wide["complete"])
        self.assertEqual(len(wide["hits"]), 1)
        self.assertNotIn("line_truncated", wide["hits"][0])
        # Regex split at 8 MiB; continuation recovers matches ending past it.
        rfirst = cases.reference_search(files8, "Z$", "regex", "", 18, 0)
        self.assertEqual(rfirst["hits"], [])
        self.assertFalse(rfirst["complete"])
        self.assertEqual(rfirst["reason_codes"], ["line_too_long"])
        rcont = cases.reference_search(files8, "Z$", "regex", "", 18, 0,
                                       cursor=rfirst["next_cursor"])
        self.assertEqual([h["match"] for h in rcont["hits"]], ["Z"])
        self.assertTrue(rcont["complete"])
        # Beyond 16 MiB: regex_line_limit and no continuation cursor.
        files16 = {"sixteen.js": (b"b" * sixteen + b"Q")}
        rlong = cases.reference_search(files16, "Q$", "regex", "", 18, 0)
        self.assertEqual(rlong["hits"], [])
        self.assertFalse(rlong["complete"])
        self.assertEqual(rlong["reason_codes"],
                         ["line_too_long", "regex_line_limit"])
        self.assertIsNone(rlong.get("next_cursor"))

    def test_compare_snapshot_and_view_helpers(self):
        files = {"a.js": b"alpha\n"}
        expected = cases.reference_search(files, "alpha", "literal", "", 18, 0)
        self.assertIsNone(expected["snapshot"])
        bound = cases.bind_snapshot(expected, "snap_x")
        self.assertEqual(bound["snapshot"], "snap_x")
        self.assertIsNone(expected["snapshot"])
        without = cases.expected_without_snapshot(bound)
        self.assertNotIn("snapshot", without)
        self.assertEqual(cases.compare_search_result(bound, expected), [])
        actual = dict(bound)
        actual["hits"] = [dict(bound["hits"][0], col=2)]
        diffs = cases.compare_search_result(actual, expected)
        self.assertTrue(any(d["field"] == "hits" for d in diffs))
        cursor_expected = dict(expected, continuations=[{"path": "a.js",
                                                         "line": 1,
                                                         "byte": 0, "char": 0}],
                               next_cursor={"path": "a.js", "line": 1,
                                            "byte": 0, "char": 0})
        diffs = cases.compare_search_result(bound, cursor_expected)
        self.assertEqual({d["field"] for d in diffs},
                         {"continuations", "next_cursor"})
        view = cases.normalize_public_result(actual, include_cursor=False)
        self.assertNotIn("decompressed_bytes", view)
        self.assertIn("hits", view)

    def test_fault_outcome_evaluator(self):
        invalid = {"expected_status": "rejected", "expected_exception": "ValueError"}
        self.assertTrue(cases.evaluate_fault_outcome(invalid, exc=ValueError("x"))["ok"])
        self.assertFalse(cases.evaluate_fault_outcome(invalid, exc=RuntimeError("x"))["ok"])
        self.assertFalse(cases.evaluate_fault_outcome(invalid, result={})["ok"])
        baseline = cases.reference_search({"a.js": b"alpha\n"}, "alpha",
                                          "literal", "", 100, 0)
        strict = {
            "expected_status": "error_or_incomplete",
            "baseline_expected": baseline,
            "expected_invariants": {
                "reject_complete_result": True,
                "allowed_exceptions": ["ValueError", "RuntimeError"],
            },
        }
        self.assertTrue(cases.evaluate_fault_outcome(strict, exc=ValueError("bad"))["ok"])
        self.assertFalse(
            cases.evaluate_fault_outcome(strict, exc=TypeError("wrong"))["ok"])
        complete_wrong = dict(baseline, hits=[], total=0)
        self.assertFalse(
            cases.evaluate_fault_outcome(strict, result=complete_wrong)["ok"])
        # Even a baseline-identical complete result is rejected for a core
        # source fault: the contract requires an error or incomplete status.
        self.assertFalse(cases.evaluate_fault_outcome(strict, result=baseline)["ok"])
        incomplete = dict(baseline, complete=False, total=None, more=False)
        self.assertTrue(cases.evaluate_fault_outcome(strict, result=incomplete)["ok"])
        fallback = {"expected_status": "fallback_complete",
                    "baseline_expected": baseline}
        self.assertTrue(cases.evaluate_fault_outcome(fallback, result=baseline)["ok"])
        self.assertFalse(cases.evaluate_fault_outcome(
            fallback, result=dict(baseline, hits=[]))["ok"])
        timeout = {
            "expected_status": "timeout",
            "expected_invariants": {"hits": []},
        }
        t_ok = {"complete": False, "timed_out": True,
                "reason_codes": ["regex_timeout"], "total": None,
                "hits": [], "more": False, "next_offset": None}
        self.assertTrue(cases.evaluate_fault_outcome(timeout, result=t_ok)["ok"])
        t_bad = dict(t_ok, complete=True)
        self.assertFalse(cases.evaluate_fault_outcome(timeout, result=t_bad)["ok"])


class FrozenCaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.td = tempfile.TemporaryDirectory(prefix="r3c-cases-test-")
        cls.root = Path(cls.td.name)
        _write_fake_corpora(cls.root / "corpus")
        cls.frozen = cls.root / "frozen"
        cls.info = cases.freeze_c(cls.frozen, cls.root / "corpus", SEEDS)
        cls.inputs = cases._read_jsonl(cls.frozen / "c" / "inputs.jsonl")
        cls.workspaces = {r["workspace_id"]: r for r in
                          cases._read_jsonl(cls.frozen / "c" / "workspaces.jsonl")}
        cls.differential = cases._read_jsonl(
            cls.frozen / "c" / "differential-inputs.jsonl")

    @classmethod
    def tearDownClass(cls):
        cls.td.cleanup()

    def test_freeze_writes_only_inputs_metadata_and_minimums(self):
        files = {p.name for p in (self.frozen / "c").iterdir()}
        self.assertEqual(files, {"inputs.jsonl", "workspaces.jsonl",
                                 "differential-inputs.jsonl", "meta.json"})
        meta = json.loads((self.frozen / "c" / "meta.json").read_text("utf-8"))
        counts = meta["counts"]
        self.assertGreaterEqual(counts["synthetic"], 240)
        self.assertGreaterEqual(counts["real_repo"], 40)
        self.assertGreaterEqual(counts["differential"], 1000)
        for cat, minimum in cases.CATEGORY_MINIMUMS.items():
            self.assertGreaterEqual(counts["categories_synthetic"][cat], minimum, cat)
            self.assertGreaterEqual(counts["categories"][cat], minimum, cat)
        self.assertTrue(counts["category_minimums_met"])
        self.assertTrue(counts["real_literal_minimum_met"])
        for cat in cases.PRIMARY_CATEGORIES:
            self.assertGreaterEqual(len(counts["seed_by_category"][cat]), 2, cat)
        for repo in cases.REAL_CORPORA:
            self.assertGreaterEqual(counts["real_literal_per_repo"][repo], 30)
        self.assertEqual(set(counts["differential_seeds"]), {str(s) for s in SEEDS})
        for split in (counts["holdout"], counts["differential_holdout"]):
            self.assertEqual(split["total"],
                             split["dev"] + split["holdout"])
            self.assertGreater(split["holdout_fraction"], 0.10)
            self.assertLess(split["holdout_fraction"], 0.30)
        # No unexecuted PASS flags in frozen rows.
        for row in self.inputs + self.differential:
            self.assertNotIn("status", row)
            self.assertNotIn("pass", row)
            self.assertNotIn("passed", row)

    def test_ids_workspaces_expected_snapshot_and_real_paths(self):
        ids = [r["id"] for r in self.inputs] + [r["id"] for r in self.differential]
        self.assertEqual(len(ids), len(set(ids)))
        for row in self.inputs:
            self.assertIn(row["workspace_id"], self.workspaces)
            if row["expected_status"] == "result":
                self.assertIsNone(row["expected"]["snapshot"])
                for follow in row.get("followups") or []:
                    self.assertIsNone(follow["expected"]["snapshot"])
            else:
                self.assertIn(row["fault_kind"], {
                    "invalid_query", "invalid_cursor", "missing_block",
                    "wrong_block", "digest_mismatch", "missing_source_meta",
                    "corrupt_source_meta_json", "legacy_source_missing",
                    "legacy_source_corrupt", "invalid_acceleration",
                    "regex_timeout"})
                self.assertIsInstance(row["injection"], dict)
                if row["expected_status"] == "rejected":
                    self.assertEqual(row["expected"], {"raised": "ValueError"})
                elif row["expected_status"] == "fallback_complete":
                    self.assertEqual(row["expected"], row["baseline_expected"])
                elif row["expected_status"] == "timeout":
                    self.assertIsNone(row["expected"])
                    self.assertEqual(
                        set(row["expected_invariants"]),
                        {"complete", "timed_out", "reason_codes_contains",
                         "total", "hits", "more", "next_offset",
                         "elapsed_budget_ms", "no_residual_worker_process"})
                    self.assertEqual(row["recovery_expected"]["hits"][0]["line"], 2)
                else:
                    self.assertIsNone(row["expected"])
                    self.assertIsInstance(row["baseline_expected"], dict)
        real = [r for r in self.inputs if r.get("origin") == "real_repo"]
        self.assertGreaterEqual(len(real), 40)
        for row in real:
            meta = row["real_repo"]
            for key in ("entry", "scope"):
                value = meta[key]
                self.assertFalse(value.startswith("/"))
                self.assertNotIn("..", value.replace("\\", "/").split("/"))
            self.assertIn(meta["entry"], self.workspaces[row["workspace_id"]]["files"])
            self.assertTrue(row["source_files"])
            for src in row["source_files"]:
                self.assertFalse(src["path"].startswith("/"))
                self.assertEqual(
                    self.workspaces[row["workspace_id"]]["files"][src["path"]]["sha256"],
                    src["sha256"])
            self.assertIn("real_repo", row["tags"])
        # External workspaces contain manifests, never copied source text.
        for wid, wrow in self.workspaces.items():
            if wrow["kind"] != "external_corpus":
                continue
            self.assertIn(wrow.get("build_mode"), ("stream", "full"))
            for spec in wrow["files"].values():
                self.assertNotIn("content", spec)
                self.assertNotIn("base64", spec)
                self.assertNotIn("generator", spec)
                self.assertIn("sha256", spec)
                self.assertIn("bytes", spec)
        # Synthetic workspaces stay stream-compatible (C#/JavaScript only).
        for wid, wrow in self.workspaces.items():
            if wrow["kind"] != "synthetic":
                continue
            for rel in wrow["files"]:
                self.assertIn(Path(rel).suffix.lower(), (".js", ".cs", ".cjs",
                                                         ".jsx", ".mjs"),
                              (wid, rel))

    def test_workspace_generators_byte_exact_and_sizes(self):
        # Threshold files are exactly 1 MiB-1, 1 MiB and 1 MiB+1 bytes.
        boundary = cases.materialize_workspace(self.workspaces["ws_boundary"])
        self.assertEqual(len(boundary["threshold_minus.js"]), (1 << 20) - 1)
        self.assertEqual(len(boundary["threshold_exact.js"]), 1 << 20)
        self.assertEqual(len(boundary["threshold_plus.js"]), (1 << 20) + 1)
        # 8/16 MiB line sizes are byte-exact.
        long8 = cases.materialize_workspace(self.workspaces["ws_long_8m"])
        for name, target in (("eight_minus.js", (8 << 20) - 1),
                             ("eight_exact.js", 8 << 20),
                             ("eight_plus.js", (8 << 20) + 1)):
            self.assertEqual(len(long8[name].split(b"\n", 1)[0]), target)
        long16 = cases.materialize_workspace(self.workspaces["ws_long_16m"])
        for name, target in (("sixteen_minus.js", (16 << 20) - 1),
                             ("sixteen_exact.js", 16 << 20),
                             ("sixteen_plus.js", (16 << 20) + 1)):
            self.assertEqual(len(long16[name].split(b"\n", 1)[0]), target)
        # A checkpoint token really sits close to the 256 KiB checkpoint.
        cp_rows = [r for r in self.inputs
                   if r["id"].startswith("c-bnd-") and
                   r["query"]["pattern"] == "CKPT_LF_AT"]
        self.assertEqual(len(cp_rows), 1)
        hit = cp_rows[0]["expected"]["hits"][0]
        self.assertIn(hit["line"], range(3360, 3366))
        # CRLF files keep byte-exact CRLF through JSON decoding.
        unicode_files = cases.materialize_workspace(self.workspaces["ws_unicode"])
        self.assertIn(b"\r\n", unicode_files["crlf.js"])
        self.assertIn(b"\r", unicode_files["cr.js"].replace(b"\r\n", b""))
        self.assertTrue(unicode_files["bom.js"].startswith(b"\xef\xbb\xbf"))
        # Generated long pattern file contains the exact 128 KiB token.
        self.assertIn(b"B" * (128 << 10), boundary["pattern_block_eq.js"])

    def test_expected_followups_stitch_to_full_truth(self):
        def ident(hit):
            return (hit["path"], hit["line"], hit["col"], hit["end_col"],
                    hit["match"], hit["match_start"], hit["match_end"])
        planned = 0
        for row in self.inputs:
            if not row.get("followups") or row.get("recoverable") is False:
                continue
            planned += 1
            self.assertIn(row["stitch"], ("concat", "identity_multiset"))
            start = (row.get("stitch_truth_slice") or {}).get("start", 0)
            collected = list(row["expected"]["hits"])
            for follow in row["followups"]:
                self.assertEqual(follow["expected"]["snapshot"], None)
                collected.extend(follow["expected"]["hits"])
                if follow["kind"] == "cursor":
                    self.assertEqual(follow["query"]["offset"], 0)
                    self.assertEqual(follow["query"]["cursor"], follow["cursor"])
                else:
                    self.assertEqual(follow["kind"], "offset")
                    self.assertNotIn("cursor", follow["query"])
            truth = row["full_expected"]["hits"][start:]
            self.assertEqual(sorted(map(ident, collected)),
                             sorted(map(ident, truth)), row["id"])
            if row["stitch"] == "concat":
                self.assertEqual(list(map(ident, collected)),
                                 list(map(ident, truth)), row["id"])
        self.assertGreater(planned, 20)
        # Non-recoverable >16 MiB regex rows keep regex_line_limit and have no
        # cursor/followups; their full truth is still frozen independently.
        for row in self.inputs:
            if row.get("recoverable") is False:
                self.assertIsNone(row["expected"].get("next_cursor"))
                self.assertIn("regex_line_limit", row["expected"]["reason_codes"])
                self.assertEqual(row.get("followups"), None)
                self.assertGreater(len(row["full_expected"]["hits"]), 0)

    def test_differential_mixed_features_and_holdout(self):
        self.assertGreaterEqual(len(self.differential), 1000)
        self.assertEqual({r["seed"] for r in self.differential}, set(SEEDS))
        tags = {}
        for row in self.differential:
            for tag in row["tags"]:
                tags[tag] = tags.get(tag, 0) + 1
            self.assertEqual(row["category"], "differential")
            self.assertIsNone(row["expected"]["snapshot"])
            self.assertIn(row["split"], ("dev", "holdout"))
            self.assertEqual(row["split"],
                             cases.assign_split(row["id"]))
        for needle in ("has_crlf", "has_lone_cr", "has_lf", "has_unicode",
                       "clip_boundary", "regex", "more", "offset"):
            self.assertGreater(tags.get(needle, 0), 0, needle)
        holdout = sum(1 for r in self.differential if r["split"] == "holdout")
        self.assertGreater(holdout / len(self.differential), 0.10)
        self.assertLess(holdout / len(self.differential), 0.30)

    def test_validate_frozen_c_and_tamper_recompute(self):
        v = cases.validate_frozen_c(self.frozen)
        self.assertTrue(v["ok"], v["problems"])
        self.assertFalse(v["recomputed"])
        vr = cases.validate_frozen_c(self.frozen, self.root / "corpus",
                                     recompute=True)
        self.assertTrue(vr["ok"], vr["problems"])
        self.assertTrue(vr["recomputed"])
        self.assertTrue(vr["real_recomputed"])
        # Tamper a frozen expected value and update the meta digest: the
        # independent recompute still catches it.
        copy_dir = self.root / "tampered"
        shutil.copytree(self.frozen, copy_dir)
        inp = copy_dir / "c" / "inputs.jsonl"
        rows = cases._read_jsonl(inp)
        target = next(r for r in rows
                      if r["category"] == "literal" and
                      r["expected_status"] == "result" and
                      r["expected"]["hits"])
        target["expected"]["hits"][0]["match"] = "TAMPERED"
        payload = "".join(cases._json_dump_ascii(r) + "\n" for r in rows)
        inp.write_bytes(payload.encode("utf-8"))
        meta_path = copy_dir / "c" / "meta.json"
        meta = json.loads(meta_path.read_text("utf-8"))
        meta["files"]["inputs.jsonl"] = hashlib.sha256(
            payload.encode("utf-8")).hexdigest()
        meta_path.write_bytes((cases._json_dump_ascii(meta) + "\n").encode())
        bad = cases.validate_frozen_c(
            copy_dir, recompute=True, recompute_ids={target["id"]})
        self.assertFalse(bad["ok"])
        self.assertTrue(any("mismatch" in p for p in bad["problems"]),
                        bad["problems"][:5])
        # Changing only a file without updating meta is rejected by digest.
        inp.write_bytes(inp.read_bytes() + b"\n")
        bad2 = cases.validate_frozen_c(copy_dir)
        self.assertFalse(bad2["ok"])
        self.assertTrue(any("digest mismatch" in p for p in bad2["problems"]))

    def test_module_never_imports_product_search(self):
        source = Path(cases.__file__).read_text(encoding="utf-8")
        self.assertNotIn("from codeatlas", source)
        self.assertNotIn("import codeatlas", source)
        self.assertNotIn("read_services", source)
        self.assertNotIn("source_blocks", source)


if __name__ == "__main__":
    unittest.main()
