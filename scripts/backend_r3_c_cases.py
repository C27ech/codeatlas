#!/usr/bin/env python3
"""R3-C frozen inputs and independent standard-library reference scanner.

This module deliberately does **not** import ``codeatlas``.  All expected
answers are derived from raw workspace bytes with the standard library:

* :func:`split_lines_bytes` splits logical lines on LF, CRLF and lone CR only
  (CRLF once, no U+2028/U+2029 splitting, UTF-8 decoded with replacement so
  invalid bytes follow the published source text).
* :func:`reference_search` scans scoped files line by line and reproduces the
  documented public result contract, including UTF-8 byte columns, 512-char
  display clipping, non-overlapping literal matches, ``re`` regexes, offset
  pagination and the production 8 MiB literal / 8+16 MiB regex long-line
  windows and continuation cursors.
* :func:`freeze_c` materialises a deterministic frozen corpus:

  - ``c/inputs.jsonl``: controlled matrix (>=240 inputs across the seven C3
    primary categories) plus >=40 real-repository inputs.
  - ``c/workspaces.jsonl``: workspace descriptors.  Small synthetic files are
    inline JSON strings (re-encoded as UTF-8 bytes, preserving CR/LF exactly);
    large/long files use compact generators; real repositories are external
    corpus descriptors with per-file SHA-256/byte manifests (no source copied).
  - ``c/differential-inputs.jsonl``: >=1000 fixed-seed lightweight random
    differential inputs (all seeds 621301-621303, ~20% hash-based holdout).
  - ``c/meta.json``: counts, split rules, digests and corpus manifests.

``freeze_c`` writes only frozen inputs/expectations and necessary metadata;
no unexecuted PASS result is stored.  The gate derives and writes deliverables
such as ``c/differential.jsonl``, ``c/cursors.jsonl``, ``c/faults.jsonl`` and
``c/real-corpus.jsonl`` from actual executions.

Seed and holdout rules: controlled synthetic rows carry
``SEEDS[case-suffix % len(SEEDS)]`` so every primary category spans all fixed
seeds; real repositories are generated for one group per seed; differential
inputs use 360 rows per seed.  ``split`` is the stable SHA-256 holdout decision
(~20% threshold) over the family (or ID), so same-source version pairs move
together while differential inputs use their stable ID as requested.

Schema for a normal input row::

    {"id","category","workspace_id","query","expected","expected_status":
     "result","tags","seed","split","family", optional "followups", ...}

``query`` is ``{pattern, mode, scope, limit, offset}`` plus optional
``cursor``.  ``expected`` is the normalized public result with
``snapshot: null``; use :func:`bind_snapshot` before comparing or
:func:`compare_search_result` (which ignores a null expected snapshot).
``followups`` (when present) is a list of ``{kind, query, expected}`` pages
for offset or cursor continuation; each expected page also has
``snapshot: null``.

Invalid argument rows have ``expected_status == "rejected"``,
``expected_exception == "ValueError"`` and
``expected == {"raised": "ValueError"}``; the gate must require ValueError.
Fault-injection rows never carry a fabricated PASS result:
``expected == null``, ``expected_status`` is ``"error_or_incomplete"`` or
``"timeout"``, and ``fault_kind`` / ``injection`` / ``baseline_expected`` /
``expected_invariants`` describe the contract.  Timeout rows carry a
``recovery_query`` and its frozen ``recovery_expected``.

How the gate should run a case:

1. Materialise the workspace with :func:`materialize_workspace` (bytes exact;
   write with ``Path.write_bytes`` or ``open(..., "wb")`` and ``newline=''``)
   or, for an external corpus, point at ``workspace["root"]`` under
   ``work_dir`` after verifying the manifest.  Synthetic workspaces use only
   C#/JavaScript (stream-compatible).  External corpus descriptors carry
   ``build_mode``: ``orchard_large`` is ``stream`` (``publish_workspace``),
   while ``frappe_crosslang`` is ``full`` and requires the full
   ``build_snapshot`` + ``save_snapshot`` path because Python sources are not
   accepted by the stream publisher.
2. Publish it into a scratch DB with ``Store(...).publish_workspace(...)`` and
   open a read-only Store; bind the actual snapshot id with
   :func:`bind_snapshot` (or call :func:`compare_search_result`, which ignores
   the expected ``snapshot: null``).
3. Call ``search_indexed_text(**query, snapshot_id=sid)`` and compare the
   normalized public fields with the frozen expected result.
4. For rows with ``followups``, run each followup query on the same DB and
   snapshot and compare page-by-page.  Cursor followups are deterministic
   from the frozen initial continuations.
5. Rows with ``fixture`` describe optional richer preparations:
   ``read_only`` (open read-only), ``version_pair`` (publish old snapshot,
   update workspace files, publish new snapshot and query the selected
   snapshot), ``two_projects`` (two project stores; check each project and
   cross-project isolation), ``legacy_blob`` (single-blob source path) and
   ``transaction_interrupt`` (interrupt an in-flight write transaction and
   verify the committed snapshot is unchanged).  The plain query expectation
   is valid even when the gate executes only the basic single-snapshot path.
6. For ``expected_status == "rejected"`` require ``ValueError``.  For faults
   apply ``injection`` (see ``fault_kind``) then use
   :func:`evaluate_fault_outcome` or the documented invariants.

Fault injection contract (``fault_kind`` / ``injection.kind``)
-------------------------------------------------------------

* ``invalid_query`` / ``invalid_cursor``: no DB mutation; call the frozen
  query and require ``ValueError`` (``expected == {"raised": "ValueError"}``).
* ``missing_block``: delete ``ca_source_block(part, block)`` for the target
  path.  Locate ``part`` by joining ``ca_files``/``ca_partition``/``ca_string``
  on the relative path.  A core source fault must raise an allowed exception
  or return an incomplete result; a complete result is rejected.
* ``wrong_block``: replace the decompressed block payload with different
  bytes (same length or flip bytes), recompress it, and keep the stored
  digest/start/end unchanged.  Core source fault: error or incomplete only.
* ``digest_mismatch``: replace ``ca_source_block.digest`` with the SHA-256 of
  different bytes; keep payload and range.  Core source fault.
* ``missing_source_meta``: delete ``ca_source_meta(part)`` for a chunked
  (>1 MiB) file whose source blob is NULL.  Core source fault: must error or
  be incomplete, never silently complete with missing data.
* ``corrupt_source_meta_json``: replace ``ca_source_meta.meta`` with
  ``zlib.compress(b"{bad json")``.  Core source fault.
* ``legacy_source_missing`` / ``legacy_source_corrupt``: for a small blob file
  set ``ca_partition.source`` to NULL / non-zlib bytes.  Core source fault.
* ``invalid_acceleration``: corrupt or delete only optional search-
  acceleration records if such tables/rows exist; with no optional extension
  this is a no-op.  ``expected_status == "fallback_complete"`` requires the
  exact complete baseline result from layer 1.  This is the only fallback
  case; the core source faults above never accept a complete result.
* ``regex_timeout``: run the frozen regex through the product's real isolated
  budget (2000 ms) on ``patho.js`` (line 1 is 200000 ``x`` followed by a
  non-matching ``y`` for ``(x+)+y``).  Required invariants: ``complete=False``,
  ``timed_out=True``, ``regex_timeout`` in ``reason_codes``, ``total=None``,
  ``hits=[]``, ``more=False``, ``next_offset=None``, elapsed near the 2 s
  budget, no residual worker process; ``recovery_query`` must still return
  its frozen expected result after the timeout.

``evaluate_fault_outcome(spec, result=None, exc=None)`` implements these
rules and returns ``{ok, status, reason}``.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import random
import re
import zlib
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

SEEDS = (621301, 621302, 621303)
REFERENCE_VERSION = "r3-c-ref-v1"

# Production window constants mirrored from the published C contract, not
# imported from the product.
LITERAL_LINE_LIMIT = 8 << 20          # per-line literal window
REGEX_LINE_LIMIT = 8 << 20            # regex first-window split
REGEX_WINDOW_LIMIT = 16 << 20         # regex read/continuation window
CLIP_LIMIT = 512

SOURCE_SUFFIXES = (".py", ".c", ".cs", ".js", ".mjs", ".cjs", ".jsx", ".gd")
EXCLUDED_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv",
                 "dist", "data", "web", "codeatlas", "tests", "scripts",
                 "docs", "工程框架", "fixtures"}

PRIMARY_CATEGORIES = ("literal", "unicode_line", "boundary", "pagination",
                      "scope_version", "regex", "invalid_fault")
CATEGORY_MINIMUMS = {
    "literal": 36, "unicode_line": 32, "boundary": 40, "pagination": 40,
    "scope_version": 32, "regex": 32, "invalid_fault": 28,
}
REAL_REPO_MIN = 40
REAL_LITERAL_PER_REPO_MIN = 30
DIFFERENTIAL_MIN = 1000

BASE_KEYS = (
    "snapshot", "pattern", "mode", "scope", "case_sensitive", "hits",
    "limit", "offset", "more", "complete", "next_offset", "total",
    "examined_parts", "examined_lines", "reason_codes",
)
CURSOR_KEYS = ("continuations", "next_cursor")

_LINE_SPLIT_RE = re.compile(b"\r\n|\r|\n")
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{11,}")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]{2,6}")
_NONASCII_RE = re.compile(r"[^\x00-\x7f]+")
_UNSET = object()


# ---------------------------------------------------------------------------
# Independent line splitting and text helpers
# ---------------------------------------------------------------------------

def split_lines_bytes(data: bytes) -> List[str]:
    """Split raw file bytes into logical lines on LF, CRLF and lone CR.

    CRLF counts once.  A final terminator does not create an extra empty line.
    An empty file has zero lines; a file containing only a terminator has one
    empty line.  U+2028/U+2029 and other Unicode separators are ordinary text.
    Invalid UTF-8 bytes are replaced with U+FFFD per line; line boundaries are
    ASCII bytes and can never occur inside a multi-byte UTF-8 sequence.
    """
    if isinstance(data, memoryview):
        raw = data.tobytes()
    elif isinstance(data, bytearray):
        raw = bytes(data)
    elif isinstance(data, bytes):
        raw = data
    else:
        raise TypeError("data must be bytes")
    if not raw:
        return []
    parts = _LINE_SPLIT_RE.split(raw)
    if raw.endswith((b"\r", b"\n")):
        parts.pop()
    return [part.decode("utf-8", errors="replace") for part in parts]


def _trim_incomplete_utf8(raw: bytes) -> bytes:
    """Drop up to three trailing bytes of an incomplete UTF-8 sequence.

    Internal invalid sequences earlier in the buffer are left in place so the
    subsequent ``errors='replace'`` decode mirrors the published-source text.
    """
    if not raw:
        return raw
    for drop in range(4):
        if drop > len(raw):
            break
        cand = raw[:len(raw) - drop] if drop else raw
        try:
            cand.decode("utf-8")
            return cand
        except UnicodeDecodeError as exc:
            if exc.end == len(cand):
                continue
            return raw
    return raw


def _line_byte_limit_info(line: str, window: Optional[int]):
    """Return (segment_text, truncated, cut_bytes or None, next_byte or None).

    ``window`` is a maximum byte count; ``None`` means unbounded.  Short lines
    avoid encoding entirely; long/multibyte-boundary lines are encoded once.
    """
    if window is None:
        return line, False, None, None
    if len(line) > window:
        raw = line.encode("utf-8")
    elif len(line) * 4 <= window:
        return line, False, None, None
    else:
        raw = line.encode("utf-8")
        if len(raw) <= window:
            return line, False, raw, None
    if len(raw) <= window:
        return line, False, raw, None
    cut = _trim_incomplete_utf8(raw[:window])
    return cut.decode("utf-8", errors="replace"), True, cut, len(cut)


def _bytes_window_info(raw: bytes, window: Optional[int]):
    """Same as :func:`_line_byte_limit_info` for a raw byte tail."""
    if window is None or len(raw) <= window:
        return raw.decode("utf-8", errors="replace"), False, raw, len(raw)
    cut = _trim_incomplete_utf8(raw[:window])
    return cut.decode("utf-8", errors="replace"), True, cut, len(cut)


def _clip_line(line: str, start: int, limit: int = CLIP_LIMIT) -> str:
    if len(line) <= limit:
        return line
    lo = max(0, start - limit // 3)
    hi = min(len(line), lo + limit)
    return line[lo:hi]


def normalize_scope(scope: Any) -> str:
    if not isinstance(scope, str):
        raise ValueError("scope must be text")
    norm = scope.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.strip("/")


def scope_matches(path: str, scope: Any) -> bool:
    norm = normalize_scope(scope)
    if not norm:
        return True
    return path == norm or path.startswith(norm + "/")


def _validate_limit(limit: Any) -> None:
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be an integer in 1..100")


def _validate_offset(offset: Any) -> None:
    if type(offset) is not int or offset < 0 or offset >= 2 ** 63:
        raise ValueError("offset must be a nonnegative SQLite integer")


def validate_cursor(cursor: Any) -> Optional[Dict[str, Any]]:
    if cursor is None:
        return None
    if (not isinstance(cursor, dict)
            or set(cursor) - {"path", "line", "byte", "char"}
            or "path" not in cursor):
        raise ValueError("cursor must be an object with path, line and byte (optional char)")
    path = cursor.get("path")
    line = cursor.get("line", 1)
    byte = cursor.get("byte", 0)
    char = cursor.get("char", 0)
    if not isinstance(path, str) or not path:
        raise ValueError("cursor.path must be nonempty text")
    if type(line) is not int or line < 1:
        raise ValueError("cursor.line must be an integer >= 1")
    if type(byte) is not int or byte < 0:
        raise ValueError("cursor.byte must be a nonnegative integer")
    if type(char) is not int or char < 0:
        raise ValueError("cursor.char must be a nonnegative integer")
    return {"path": path, "line": line, "byte": byte, "char": char}


def validate_query(pattern: Any, mode: Any, scope: Any, limit: Any,
                   offset: Any, cursor: Any = None) -> None:
    if not isinstance(pattern, str) or not pattern:
        raise ValueError("pattern must be a nonempty string")
    if mode not in ("literal", "regex"):
        raise ValueError("mode must be 'literal' or 'regex'")
    _validate_limit(limit)
    _validate_offset(offset)
    if not isinstance(scope, str):
        raise ValueError("scope must be text")
    validate_cursor(cursor)
    if mode == "regex":
        if len(pattern) > 2048:
            raise ValueError("regular expression is too long")
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ValueError("invalid regular expression: %s" % (exc,)) from exc


# ---------------------------------------------------------------------------
# Independent reference scanner
# ---------------------------------------------------------------------------

def _new_result(pattern: str, mode: str, scope: str, limit: int, offset: int,
                snapshot: Any) -> Dict[str, Any]:
    return {
        "snapshot": snapshot, "pattern": pattern, "mode": mode, "scope": scope,
        "case_sensitive": True, "hits": [], "limit": limit, "offset": offset,
        "more": False, "complete": True, "next_offset": None, "total": None,
        "examined_parts": 0, "examined_lines": 0, "reason_codes": [],
    }


def _make_hit(path: str, line_no: int, seg: str, a: int, b: int, *,
              base_bytes: int, base_char: int, line_truncated: bool,
              cursor_mode: bool) -> Dict[str, Any]:
    hit = {
        "path": path, "line": line_no,
        "col": base_bytes + len(seg[:a].encode("utf-8")) + 1,
        "end_col": base_bytes + len(seg[:b].encode("utf-8")) + 1,
        "match": seg[a:b],
        "text": _clip_line(seg, a),
        "line_text_truncated": bool(line_truncated or base_char or len(seg) > CLIP_LIMIT),
        "match_start": base_char + a,
        "match_end": base_char + b,
    }
    if line_truncated or cursor_mode:
        hit["line_truncated"] = True
    return hit


def _literal_spans(seg: str, pattern: str) -> Iterator[Tuple[int, int]]:
    pos = 0
    plen = len(pattern)
    while True:
        at = seg.find(pattern, pos)
        if at < 0:
            return
        yield at, at + plen
        pos = at + max(1, plen)


def reference_search(files: Mapping[str, bytes], pattern: str, mode: str = "literal",
                     scope: str = "", limit: int = 18, offset: int = 0, *,
                     line_limit: Optional[int] = LITERAL_LINE_LIMIT,
                     regex_split_limit: Optional[int] = None,
                     regex_window_limit: Optional[int] = REGEX_WINDOW_LIMIT,
                     cursor: Any = None,
                     snapshot: Any = None) -> Dict[str, Any]:
    """Scan raw workspace files and return the normalized public result.

    The first six positional parameters mirror the public query arguments.
    ``line_limit`` (default 8 MiB) bounds literal line reads; a line whose
    UTF-8 bytes exceed it is scanned as a prefix, marked ``line_truncated`` and
    reported with ``complete=False``, ``line_too_long`` and a continuation.
    ``regex_split_limit`` (default 8 MiB) defers matches ending past the split
    to the continuation; ``regex_window_limit`` (default 16 MiB) bounds the
    entire regex read and yields ``regex_line_limit`` for longer lines.  Pass
    ``None`` to any limit to get an unbounded full-line reference (useful for
    whole-line truth and for a followup tail comparison).

    ``cursor`` follows the documented continuation protocol: a literal cursor
    resumes at ``byte``/``char`` within the line and scans only that tail; a
    regex cursor must start at the line start (``byte=0,char=0``), covers the
    16 MiB window and returns matches ending after the 8 MiB split.  Cursor
    requests apply ``limit``/``offset`` to that continuation segment and stop
    after the line.  Invalid shapes/paths/coordinates raise ``ValueError``.
    """
    validate_query(pattern, mode, scope, limit, offset, cursor)
    cursor = validate_cursor(cursor)
    if not isinstance(files, Mapping):
        raise TypeError("files must be a mapping of path to bytes")
    if regex_split_limit is None and line_limit is not None:
        regex_split_limit = line_limit
    if mode == "literal":
        window = None if line_limit is None else max(line_limit, 4 * len(pattern))
    else:
        window = regex_window_limit
    norm_scope = normalize_scope(scope)
    scoped: Dict[str, List[str]] = {}
    for path in sorted(files):
        if not isinstance(path, str) or not isinstance(files[path], (bytes, bytearray, memoryview)):
            raise TypeError("files maps path strings to bytes")
        if scope_matches(path, norm_scope):
            scoped[path] = split_lines_bytes(bytes(files[path]))
    if cursor is not None and cursor["path"] not in scoped:
        raise ValueError("cursor path not found in search scope")
    if cursor is not None and mode == "regex" and (cursor["byte"] or cursor["char"]):
        raise ValueError("regex continuation must begin at the start of a line")

    rx = re.compile(pattern) if mode == "regex" else None
    result = _new_result(pattern, mode, scope, limit, offset, snapshot)
    hits: List[Dict[str, Any]] = result["hits"]
    reasons: List[str] = result["reason_codes"]
    continuations: List[Dict[str, Any]] = []
    examined_parts = 0
    examined_lines = 0
    raw_index = 0
    more = False
    incomplete = False
    cursor_mode = cursor is not None
    cursor_byte = cursor["byte"] if cursor else 0
    cursor_char = cursor["char"] if cursor else 0
    cursor_line = cursor["line"] if cursor else 1

    def note_reason(reason: str) -> None:
        if reason not in reasons:
            reasons.append(reason)

    paths = [cursor["path"]] if cursor_mode else list(scoped)
    for path in paths:
        lines = scoped[path]
        stop_file = False
        if cursor_mode:
            if cursor_line > len(lines):
                if cursor_line == 1 and cursor_byte == 0:
                    # Empty file: the production iterator returns quietly.
                    examined_parts += 1
                    continue
                raise ValueError("cursor line exceeds file line count")
            examined_parts += 1
            line_numbers = [cursor_line]
        else:
            examined_parts += 1
            line_numbers = list(range(1, len(lines) + 1))
        for line_no in line_numbers:
            examined_lines += 1
            line = lines[line_no - 1]
            base_bytes = cursor_byte if cursor_mode else 0
            base_char = cursor_char if cursor_mode else 0
            last_match_end = 0
            if mode == "literal":
                if cursor_mode:
                    full_bytes = line.encode("utf-8")
                    if cursor_byte > len(full_bytes):
                        raise ValueError("cursor byte offset exceeds line length")
                    tail = full_bytes[cursor_byte:]
                    seg, truncated, _cut, next_rel = _bytes_window_info(tail, window)
                    next_byte = cursor_byte + next_rel
                else:
                    seg, truncated, _cut, next_byte = _line_byte_limit_info(line, window)
                gap = None
                if truncated:
                    incomplete = True
                    note_reason("line_too_long")
                    gap = {"path": path, "line": line_no, "byte": 0, "char": 0}
                    if cursor_mode:
                        continuations = [gap]
                    else:
                        continuations.append(gap)
                stop = False
                for a, b in _literal_spans(seg, pattern):
                    if raw_index < offset:
                        last_match_end = b
                        raw_index += 1
                        continue
                    if raw_index >= offset + limit:
                        more = True
                        stop = True
                        break
                    last_match_end = b
                    hits.append(_make_hit(
                        path, line_no, seg, a, b, base_bytes=base_bytes,
                        base_char=base_char, line_truncated=truncated,
                        cursor_mode=cursor_mode))
                    raw_index += 1
                if truncated:
                    resume = max(last_match_end, len(seg) - len(pattern) + 1)
                    gap["char"] = base_char + resume
                    gap["byte"] = next_byte - len(seg[resume:].encode("utf-8"))
                if cursor_mode:
                    stop = True
                if stop or more:
                    stop_file = True
                    break
            else:
                assert rx is not None
                if cursor_mode:
                    full_bytes = line.encode("utf-8")
                    if cursor_byte > len(full_bytes):
                        raise ValueError("cursor byte offset exceeds line length")
                    seg, rec_truncated, _cut, _rel = _bytes_window_info(
                        full_bytes[cursor_byte:], regex_window_limit)
                    raw = full_bytes
                else:
                    seg, rec_truncated, raw, _nb = _line_byte_limit_info(line, regex_window_limit)
                regex_split: Optional[int] = None
                if rec_truncated:
                    incomplete = True
                    note_reason("line_too_long")
                    note_reason("regex_line_limit")
                    if cursor_mode:
                        stop_file = True
                        break
                    # A regex read beyond the 16 MiB continuation window is
                    # incomplete and cannot be recovered by a cursor: the
                    # product preserves regex_line_limit without emitting a
                    # continuation cursor for this line.
                    continue
                if regex_split_limit is not None:
                    if raw is None:
                        if len(line) * 4 > regex_split_limit:
                            raw = line.encode("utf-8")
                    if raw is not None and len(raw) > regex_split_limit:
                        regex_split = len(raw[:regex_split_limit].decode("utf-8", "ignore"))
                line_truncated = regex_split is not None and not cursor_mode
                stop = False
                if line_truncated:
                    incomplete = True
                    note_reason("line_too_long")
                    gap = {"path": path, "line": line_no, "byte": 0, "char": 0}
                    continuations.append(gap)
                for match in rx.finditer(seg):
                    a, b = match.start(), match.end()
                    if regex_split is not None:
                        if not cursor_mode and b > regex_split:
                            break
                        if cursor_mode and b <= regex_split:
                            continue
                    if raw_index < offset:
                        raw_index += 1
                        continue
                    if raw_index >= offset + limit:
                        more = True
                        stop = True
                        break
                    hits.append(_make_hit(
                        path, line_no, seg, a, b, base_bytes=base_bytes,
                        base_char=base_char, line_truncated=line_truncated,
                        cursor_mode=cursor_mode))
                    raw_index += 1
                if cursor_mode:
                    stop = True
                if stop or more:
                    stop_file = True
                    break
        if stop_file:
            break
    complete = not (more or incomplete)
    result["more"] = more
    result["complete"] = complete
    result["next_offset"] = offset + limit if more else None
    result["total"] = raw_index if complete else None
    result["examined_parts"] = examined_parts
    result["examined_lines"] = examined_lines
    if continuations:
        result["continuations"] = continuations
        result["next_cursor"] = continuations[0]
    return result


def reference_full_search(files: Mapping[str, bytes], pattern: str,
                          mode: str = "literal", scope: str = "",
                          limit: int = 18, offset: int = 0, *,
                          snapshot: Any = None) -> Dict[str, Any]:
    """Whole-line truth without production window limits."""
    return reference_search(
        files, pattern, mode, scope, limit, offset, line_limit=None,
        regex_split_limit=None, regex_window_limit=None, cursor=None,
        snapshot=snapshot)


def reference_expectation(spec: Mapping[str, Any], files: Mapping[str, bytes],
                          *, snapshot: Any = None,
                          cursor: Any = _UNSET) -> Dict[str, Any]:
    """Compute the expected result for an input spec / query mapping.

    ``spec`` may be a frozen input row (with a ``query`` object) or a query
    mapping itself.  Optional ``reference_options`` on the query/spec override
    window parameters.  A cursor in the query is honoured unless the keyword
    ``cursor`` overrides it.
    """
    if not isinstance(spec, Mapping):
        raise TypeError("spec must be a mapping")
    query = spec.get("query", spec)
    if not isinstance(query, Mapping):
        raise TypeError("spec.query must be a mapping")
    mode = query.get("mode", "literal")
    scope = query.get("scope", "")
    limit = query.get("limit", 18)
    offset = query.get("offset", 0)
    effective_cursor = query.get("cursor") if cursor is _UNSET else cursor
    opts: Dict[str, Any] = {}
    for source in (spec, query):
        if isinstance(source.get("reference_options"), Mapping):
            opts.update(source["reference_options"])
    return reference_search(
        files, query.get("pattern"), mode, scope, limit, offset,
        cursor=effective_cursor, snapshot=snapshot, **opts)


# ---------------------------------------------------------------------------
# Public comparison / snapshot helpers
# ---------------------------------------------------------------------------

def bind_snapshot(expected: Mapping[str, Any], snapshot: Any) -> Dict[str, Any]:
    """Return a copy of an expected result with its snapshot placeholder bound."""
    out = copy.deepcopy(dict(expected))
    if "snapshot" in out:
        out["snapshot"] = snapshot
    return out


def expected_without_snapshot(expected: Mapping[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(dict(expected))
    out.pop("snapshot", None)
    return out


def normalize_public_result(result: Mapping[str, Any], *,
                            include_cursor: Optional[bool] = None) -> Dict[str, Any]:
    """Select the normalized public fields (dropping implementation stats)."""
    out = {key: result.get(key) for key in BASE_KEYS}
    has_cursor = ("continuations" in result or "next_cursor" in result)
    if include_cursor is None:
        include_cursor = has_cursor
    if include_cursor:
        out["continuations"] = list(result.get("continuations") or [])
        out["next_cursor"] = result.get("next_cursor")
    return out


def compare_search_result(actual: Mapping[str, Any],
                          expected: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """Compare a product/page result with an independent expected result.

    Returns a list of ``{"field", "expected", "actual"}`` differences; an empty
    list means exact agreement.  An expected ``snapshot: null`` is treated as a
    placeholder and ignored.  Cursor keys are compared whenever either side
    carries them, so a missing continuation or a spurious one is reported.
    The compared public fields match the old G4 normalized contract.
    """
    diffs: List[Dict[str, Any]] = []
    if not isinstance(actual, Mapping):
        return [{"field": "_result", "expected": expected, "actual": actual}]
    for key in BASE_KEYS:
        if key == "snapshot" and expected.get("snapshot") is None:
            continue
        exp_v = expected.get(key)
        act_v = actual.get(key)
        if exp_v != act_v:
            diffs.append({"field": key, "expected": exp_v, "actual": act_v})
    exp_has_cur = ("continuations" in expected or "next_cursor" in expected)
    act_has_cur = ("continuations" in actual or "next_cursor" in actual)
    if exp_has_cur or act_has_cur:
        exp_c = list(expected.get("continuations") or [])
        act_c = list(actual.get("continuations") or [])
        if exp_c != act_c:
            diffs.append({"field": "continuations", "expected": exp_c,
                          "actual": act_c})
        if expected.get("next_cursor") != actual.get("next_cursor"):
            diffs.append({"field": "next_cursor",
                          "expected": expected.get("next_cursor"),
                          "actual": actual.get("next_cursor")})
    return diffs


def evaluate_fault_outcome(spec: Mapping[str, Any], *,
                           result: Optional[Mapping[str, Any]] = None,
                           exc: Optional[BaseException] = None) -> Dict[str, Any]:
    """Evaluate an injected-fault or invalid-input outcome against its contract.

    Returns ``{"ok", "status", "reason"}``.  For ``rejected`` only ValueError
    is accepted.  For ``error_or_incomplete`` an exception is accepted, an
    incomplete result is accepted, and a ``complete=True`` result is accepted
    only when it matches the frozen unfaulted ``baseline_expected`` (i.e. no
    false complete result).  For ``timeout`` the result must be incomplete,
    ``timed_out`` true, carry ``regex_timeout`` and have ``total is None``.
    """
    status = spec.get("expected_status")
    if status == "rejected":
        if isinstance(exc, ValueError):
            return {"ok": True, "status": "rejected", "reason": "ValueError"}
        if exc is not None:
            return {"ok": False, "status": "wrong_exception", "reason": type(exc).__name__}
        return {"ok": False, "status": "accepted", "reason": "no exception"}
    if exc is not None:
        if status in ("error_or_incomplete", "error"):
            inv = spec.get("expected_invariants") or {}
            allowed = inv.get("allowed_exceptions")
            if isinstance(allowed, list):
                classes = {
                    "ValueError": ValueError, "RuntimeError": RuntimeError,
                    "zlib.error": zlib.error,
                    "JSONDecodeError": json.JSONDecodeError,
                    "EOFError": EOFError, "OSError": OSError,
                    "UnicodeError": UnicodeError,
                }
                if not any(
                        (classes.get(name) is not None
                         and isinstance(exc, classes[name]))
                        or type(exc).__name__ == name
                        for name in allowed):
                    return {"ok": False, "status": "disallowed_exception",
                            "reason": type(exc).__name__}
            return {"ok": True, "status": "error", "reason": type(exc).__name__}
        return {"ok": False, "status": "wrong_exception", "reason": type(exc).__name__}
    if result is None:
        return {"ok": False, "status": "missing_result", "reason": "no result"}
    if status == "error_or_incomplete":
        baseline = spec.get("baseline_expected")
        inv = spec.get("expected_invariants") or {}
        if result.get("complete") is False:
            problems = []
            if result.get("total") is not None:
                problems.append("total_not_none")
            if baseline is not None:
                full_hits = list(baseline.get("hits") or [])
                got_hits = list(result.get("hits") or [])
                if got_hits != full_hits[:len(got_hits)]:
                    problems.append("hits_not_true_prefix")
            offset = result.get("offset", 0)
            limit = result.get("limit")
            if result.get("more"):
                if result.get("next_offset") != offset + limit:
                    problems.append("next_offset_inconsistent")
            elif result.get("next_offset") is not None:
                problems.append("spurious_next_offset")
            if problems:
                return {"ok": False, "status": "incomplete_invariants_failed",
                        "reason": ",".join(problems)}
            return {"ok": True, "status": "incomplete", "reason": "complete=false"}
        if result.get("complete") is True and baseline is not None:
            diffs = compare_search_result(
                result, bind_snapshot(baseline, result.get("snapshot")))
            if not diffs:
                if inv.get("reject_complete_result"):
                    return {"ok": False, "status": "complete_not_allowed",
                            "reason": "fault must error or be incomplete"}
                return {"ok": True, "status": "baseline_complete",
                        "reason": "complete result matches unfaulted truth"}
            return {"ok": False, "status": "false_complete",
                    "reason": "complete result differs from baseline"}
        return {"ok": False, "status": "false_complete",
                "reason": "complete result without baseline match"}
    if status == "fallback_complete":
        baseline = spec.get("baseline_expected")
        if baseline is None:
            return {"ok": False, "status": "missing_baseline",
                    "reason": "fallback case needs baseline_expected"}
        diffs = compare_search_result(
            result, bind_snapshot(baseline, result.get("snapshot")))
        if not diffs:
            return {"ok": True, "status": "fallback_complete",
                    "reason": "falls back to correct complete layer-1 result"}
        return {"ok": False, "status": "fallback_mismatch",
                "reason": "%d field differences" % len(diffs)}
    if status == "timeout":
        checks = {
            "complete_false": result.get("complete") is False,
            "timed_out": result.get("timed_out") is True,
            "reason_timeout": "regex_timeout" in (result.get("reason_codes") or []),
            "total_none": result.get("total") is None,
            "hits_empty": result.get("hits") == [],
            "more_false": result.get("more") is False,
            "next_offset_none": result.get("next_offset") is None,
        }
        if all(checks.values()):
            return {"ok": True, "status": "timeout", "reason": "incomplete timeout"}
        return {"ok": False, "status": "timeout_contract_failed",
                "reason": json.dumps(checks, sort_keys=True)}
    return {"ok": False, "status": "unknown_status", "reason": repr(status)}


# ---------------------------------------------------------------------------
# Deterministic file generators and workspace descriptors
# ---------------------------------------------------------------------------

def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _build_segments_file(parts: Sequence[Any]):
    """Build a compact segment generator plus its exact UTF-8 bytes."""
    segments: List[Dict[str, Any]] = []
    for part in parts:
        if isinstance(part, str):
            segments.append({"text": part})
        elif isinstance(part, (tuple, list)) and part:
            kind = part[0]
            if kind == "char":
                segments.append({"char": part[1], "count": int(part[2])})
            elif kind == "repeat":
                segments.append({"text": part[1], "count": int(part[2])})
            elif kind == "text":
                segments.append({"text": part[1]})
            else:
                raise ValueError("unknown segment kind %r" % (kind,))
        else:
            raise ValueError("bad segment %r" % (part,))
    spec = {"kind": "segments", "segments": segments}
    return spec, _materialize_generator(spec)


def _build_repeat_lines_file(*, line: str, count: int, prefix: str = "",
                             suffix: str = "",
                             overrides: Optional[Dict[int, str]] = None):
    ov = {str(i): text for i, text in (overrides or {}).items()}
    spec = {"kind": "repeat_lines", "prefix": prefix, "line": line,
            "count": int(count), "overrides": ov, "suffix": suffix}
    return spec, _materialize_generator(spec)


def _materialize_generator(gen: Mapping[str, Any]) -> bytes:
    kind = gen.get("kind")
    if kind == "segments":
        chunks: List[str] = []
        for seg in gen.get("segments") or []:
            if "char" in seg:
                chunks.append(str(seg["char"]) * int(seg["count"]))
            elif "text" in seg:
                chunks.append(str(seg["text"]) * int(seg.get("count", 1)))
            else:
                raise ValueError("invalid segment %r" % (seg,))
        return "".join(chunks).encode("utf-8")
    if kind == "repeat_lines":
        ov = {str(k): v for k, v in (gen.get("overrides") or {}).items()}
        chunks = [str(gen.get("prefix") or "")]
        line = str(gen["line"])
        for i in range(int(gen["count"])):
            chunks.append(str(ov.get(str(i), line)))
        chunks.append(str(gen.get("suffix") or ""))
        return "".join(chunks).encode("utf-8")
    raise ValueError("unknown generator kind %r" % (kind,))


def _auto_file_spec(data: bytes) -> Dict[str, Any]:
    if len(data) > 16384:
        raise ValueError("large file must use a compact generator")
    try:
        return {"content": data.decode("utf-8")}
    except UnicodeDecodeError:
        return {"base64": base64.b64encode(data).decode("ascii")}


def materialize_workspace(workspace: Mapping[str, Any],
                          work_dir: Any = None) -> Dict[str, bytes]:
    """Materialise a workspace descriptor into path -> exact bytes.

    Synthetic files use inline content, base64 (invalid UTF-8 / binary) or a
    compact generator.  External corpora are read from
    ``work_dir/<workspace["root"]>/<path>`` and verified against the frozen
    SHA-256/byte manifest.  Callers must write bytes directly (``write_bytes``
    or binary mode); no text newline translation is applied here.
    """
    kind = workspace.get("kind", "synthetic")
    files = workspace.get("files") or {}
    out: Dict[str, bytes] = {}
    if kind == "external_corpus":
        if work_dir is None:
            raise ValueError("external corpus workspace requires work_dir")
        root = Path(work_dir) / str(workspace["root"])
        for rel in sorted(files):
            meta = files[rel]
            data = (root / rel).read_bytes()
            if "bytes" in meta and len(data) != int(meta["bytes"]):
                raise ValueError("external corpus size mismatch for %s" % rel)
            if "sha256" in meta and sha256_bytes(data) != meta["sha256"]:
                raise ValueError("external corpus digest mismatch for %s" % rel)
            out[rel] = data
        return out
    for rel in sorted(files):
        spec = files[rel]
        if not isinstance(spec, Mapping):
            raise ValueError("file spec must be an object for %s" % rel)
        if "content" in spec:
            data = str(spec["content"]).encode("utf-8")
        elif "base64" in spec:
            data = base64.b64decode(spec["base64"])
        elif "generator" in spec:
            data = _materialize_generator(spec["generator"])
        else:
            raise ValueError("file spec has no content/generator for %s" % rel)
        if "bytes" in spec and len(data) != int(spec["bytes"]):
            raise ValueError("frozen size mismatch for %s" % rel)
        if "sha256" in spec and sha256_bytes(data) != spec["sha256"]:
            raise ValueError("frozen digest mismatch for %s" % rel)
        out[rel] = data
    return out


def external_corpus_root(workspace: Mapping[str, Any], work_dir: Any = None) -> Path:
    if workspace.get("kind") != "external_corpus":
        raise ValueError("not an external corpus workspace")
    if work_dir is None:
        raise ValueError("external corpus workspace requires work_dir")
    return Path(work_dir) / str(workspace["root"])


class _WorkspaceSet:
    def __init__(self) -> None:
        self.workspaces: Dict[str, Dict[str, Any]] = {}
        self.materials: Dict[str, Dict[str, bytes]] = {}

    def add_synthetic(self, workspace_id: str, description: str,
                      specs: Mapping[str, Mapping[str, Any]],
                      expected_files: Mapping[str, bytes], *,
                      seed: Optional[int] = None,
                      extra: Optional[Mapping[str, Any]] = None) -> None:
        if workspace_id in self.workspaces:
            raise ValueError("duplicate workspace %s" % workspace_id)
        ws: Dict[str, Any] = {
            "workspace_id": workspace_id, "kind": "synthetic",
            "description": description, "files": dict(specs),
        }
        if seed is not None:
            ws["seed"] = seed
        if extra:
            ws.update(dict(extra))
        materialized = materialize_workspace(ws)
        if materialized != dict(expected_files):
            raise ValueError("generator mismatch for workspace %s" % workspace_id)
        self.workspaces[workspace_id] = ws
        self.materials[workspace_id] = materialized

    def add_inline(self, workspace_id: str, description: str,
                   files: Mapping[str, Any], *, seed: Optional[int] = None,
                   extra: Optional[Mapping[str, Any]] = None) -> None:
        specs = {}
        expected = {}
        for rel, value in files.items():
            data = value.encode("utf-8") if isinstance(value, str) else bytes(value)
            specs[rel] = _auto_file_spec(data)
            expected[rel] = data
        self.add_synthetic(workspace_id, description, specs, expected,
                           seed=seed, extra=extra)

    def add_generated(self, workspace_id: str, description: str,
                      built: Mapping[str, Tuple[Mapping[str, Any], bytes]],
                      *, seed: Optional[int] = None,
                      extra: Optional[Mapping[str, Any]] = None) -> None:
        specs = {rel: {"generator": item[0]} for rel, item in built.items()}
        expected = {rel: item[1] for rel, item in built.items()}
        self.add_synthetic(workspace_id, description, specs, expected,
                           seed=seed, extra=extra)

    def add_external(self, workspace_id: str, description: str,
                     corpus: str, root_rel: str,
                     files: Mapping[str, bytes], *,
                     manifest: Optional[Mapping[str, Mapping[str, Any]]] = None,
                     extra: Optional[Mapping[str, Any]] = None) -> None:
        if workspace_id in self.workspaces:
            raise ValueError("duplicate workspace %s" % workspace_id)
        if manifest is None:
            manifest = {rel: {"sha256": sha256_bytes(data), "bytes": len(data)}
                        for rel, data in files.items()}
        ws: Dict[str, Any] = {
            "workspace_id": workspace_id, "kind": "external_corpus",
            "description": description, "corpus": corpus, "root": root_rel,
            "file_count": len(files),
            "total_bytes": sum(len(v) for v in files.values()),
            "tree_sha256": _tree_digest(manifest),
            "files": {rel: dict(manifest[rel]) for rel in sorted(manifest)},
            "source_filter": {"suffixes": list(SOURCE_SUFFIXES),
                              "excluded_dirs": sorted(EXCLUDED_DIRS)},
        }
        if extra:
            ws.update(dict(extra))
        self.workspaces[workspace_id] = ws
        self.materials[workspace_id] = dict(files)


def _tree_digest(manifest: Mapping[str, Mapping[str, Any]]) -> str:
    h = hashlib.sha256()
    for rel in sorted(manifest):
        meta = manifest[rel]
        h.update(rel.encode("utf-8") + b"\0" +
                 str(meta["sha256"]).encode("ascii") + b"\0" +
                 str(int(meta["bytes"])).encode("ascii") + b"\n")
    return h.hexdigest()


def _holdout_fraction(identifier: str) -> float:
    digest = hashlib.sha256(("r3-c-holdout:" + identifier).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") / float(1 << 64)


def assign_split(identifier: str, family: Optional[str] = None) -> str:
    """Stable ~20% holdout by ID/family hash (independent of run order)."""
    return "holdout" if _holdout_fraction(family or identifier) < 0.20 else "dev"


# ---------------------------------------------------------------------------
# Synthetic workspaces
# ---------------------------------------------------------------------------

def _fit_line(label: str, total_len: int, ending: str = "\n") -> str:
    """Return a line with ``label`` prefix, spaces and filler of exact length."""
    head = "// " + label
    if len(head) + len(ending) > total_len:
        raise ValueError("label too long for line")
    pad = total_len - len(head) - len(ending)
    return head + (" " if pad else "") + ("x" * max(0, pad - 1)) + ending


def _build_literal_workspace(ws: _WorkspaceSet) -> None:
    alpha_lines = [
        "// alpha at line start",
        'const middle_alpha = "alpha in middle";',
        'function tail_alpha() { return "alpha at end"; } // alpha',
        "// case: Alpha ALPHA aLpHa",
        "// underscore: alpha_beta beta_alpha _alpha_ alpha__beta",
        "// punctuation: (alpha), [alpha], {alpha}, alpha; alpha: alpha!",
        "// metachar literal: a.b[c]*\\ +? ^$ | { } ( )",
        "// chars: a aa aaa aaaa aaaaa abababa",
        "// repeats: alpha alpha alpha beta alpha beta",
        "// spaces: alpha  alpha  alpha   beta",
        "// tabs:\talpha\tbeta\talpha",
    ]
    clip_lines = [
        "x" * 400 + " TARGET_MID " + "y" * 200,
        "x" * 100 + " TARGET_START " + "y" * 600,
        "z" * 600 + " TARGET_END",
        "w" * 490 + "TOKEN512" + "w" * 14,
        "v" * 491 + "TOKEN513" + "v" * 14,
    ]
    assert len(clip_lines[3]) == 512
    assert len(clip_lines[4]) == 513
    files = {
        "alpha.js": "\n".join(alpha_lines) + "\n",
        "multi_a.js": "// multi alpha one\n// multi alpha two\n",
        "multi_b.js": "// multi alpha three\n",
        "dir/alpha.js": "// dir alpha one\n// dir alpha two\n",
        "empty.js": "",
        "no_trail.js": "// no trailing alpha",
        "clip.js": "\n".join(clip_lines) + "\n",
        "special.js": (
            "// regex . [ ] * \\ + ( ) ? ^ $ | { }\n"
            "// literal a.b[c]*\\ here\n"
            "// underscores and-dash\n"
        ),
    }
    ws.add_inline("ws_literal", "literal/unicode-text baseline corpus", files)


def _build_unicode_workspace(ws: _WorkspaceSet) -> None:
    homoglyph = (
        "// Latin a b c o e\n"
        "// Cyrillic а б с о е\n"
        "// mixed Latin a and Cyrillic а\n"
    )
    cjk_clip_512 = "中" * 100 + " TARGET_CJK512 " + "中" * 397
    cjk_clip_513 = "中" * 101 + " TARGET_CJK513 " + "中" * 397
    assert len(cjk_clip_512) == 512
    assert len(cjk_clip_513) == 513
    unicode_lines = [
        "// 你好 世界 你好世界 中aé中 café CAFÉ Élan",
        "// emoji 😀😀 🚀 end 👨‍👩‍👧‍👦 family 👍🏽",
        "// combining cafe\u0301 vs café and e\u0301; homoglyph: a vs а and o vs о",
        "// tabs\tand  spaces\t\tend",
        "// prefix: 中中中中中 TOKEN_AFTER_CJK end",
        "// " + "中" * 520 + " LONG_CJK_MIDDLE " + "y" * 20,
        "// U+2028 line\u2028separator still same line",
        "// U+2029 para\u2029graph and NEL\u0085still",
        "// long_unicode: " + "中" * 600 + " LONG_CJK_END " + "é" * 20,
        "// end",
    ]
    mixed = (
        "// mixed line1 alpha\n"
        "// mixed line2 你好\r\n"
        "// mixed line3 alpha\r"
        "// mixed line4 beta"
    )
    files = {
        "unicode.js": "\n".join(unicode_lines) + "\n",
        "cols.js": "中aé中",
        "bom.js": "\ufeff// BOM_PREFIX_TOKEN alpha\r\n// second BOM_PREFIX_TOKEN\r\n",
        "crlf.js": "// crlf alpha\r\n// crlf beta\r\n// 你好 crlf\r\n",
        "cr.js": "// cr alpha\r// cr beta\r// cr 你好",
        "mixed.js": mixed,
        "empty.js": "",
        "only_newlines.js": "\n\n",
        "only_crlf.js": "\r\n",
        "only_cr.js": "\r",
        "no_trail_unicode.js": "// first line é\n// 最后一行没有换行 é",
        "invalid_utf8.js": b"// bad \xff byte " + "中aé中".encode("utf-8") + b"\n// tail\n",
        "homoglyph.js": homoglyph,
        "clip512.js": cjk_clip_512 + "\n" + cjk_clip_513 + "\n",
        "utf8_prefix.js": (
            "// PREFIX_ASCII TOKEN_SHARED end\n"
            "// 中中中中 TOKEN_SHARED end\n"
        ),
    }
    ws.add_inline("ws_unicode", "Unicode, byte columns, CRLF/CR and clipping", files)


def _build_scope_workspace(ws: _WorkspaceSet) -> None:
    files = {
        "alpha.js": "// root alpha GRID_TOKEN\n// root only\n",
        "dir/alpha.js": "// dir alpha GRID_TOKEN\n",
        "dir/alpha.jsx": "// dir jsx alpha GRID_TOKEN\n",
        "dir/alpha_extra.js": "// alpha extra GRID_TOKEN\n",
        "dir/alphabeta/alpha.js": "// alphabeta alpha GRID_TOKEN\n",
        "dir/sub/beta.cs": "// sub beta GRID_TOKEN\n",
        "dir/sub/deep/gamma.js": "// deep gamma GRID_TOKEN\n",
        "dir/sub2/beta.cs": "// sub2 beta GRID_TOKEN\n",
        "other/alpha.js": "// other alpha GRID_TOKEN\n",
        "目录/alpha.js": "// unicode dir alpha GRID_TOKEN\n",
    }
    ws.add_inline("ws_scope", "scope normalization and prefix-boundary corpus", files)
    ws.add_inline("ws_scope_readonly", "read-only scope corpus", {
        "alpha.js": "// readonly alpha GRID_TOKEN\n// second\n",
        "dir/sub/beta.cs": "// readonly beta GRID_TOKEN\n",
    })
    ws.add_inline("ws_scope_legacy", "small single-blob legacy corpus", {
        "legacy.js": "// legacy GRID_TOKEN single blob\n// legacy tail GRID_TOKEN\n",
    })


def _build_version_workspaces(ws: _WorkspaceSet) -> None:
    v1 = {
        "keep/old.js": "// OLD_TOKEN stays then changes\n// MOVE_NEIGHBOR\n",
        "drops/gone.js": "// GONE_TOKEN will be deleted\n",
        "move/a.js": "// MOVED_TOKEN moved away\n",
    }
    v2 = {
        "keep/old.js": "// NEW_TOKEN after modification\n// MOVE_NEIGHBOR\n",
        "move/b.js": "// MOVED_TOKEN moved away\n",
        "added/new.js": "// ADDED_TOKEN newly added\n",
    }
    ws.add_inline("ws_version_v1", "version pair v1 (before delete/modify/move/add)", v1)
    ws.add_inline("ws_version_v2", "version pair v2 (after delete/modify/move/add)", v2)
    ws.add_inline("ws_proj_alpha", "project alpha corpus", {
        "app/config.js": "// PROJECT_COMMON shared path\n// PROJECT_ALPHA_TOKEN only alpha\n",
    })
    ws.add_inline("ws_proj_beta", "project beta corpus", {
        "app/config.js": "// PROJECT_COMMON shared path\n// PROJECT_BETA_TOKEN only beta\n",
    })
    ws.add_inline("ws_tx_base", "transaction-interrupt baseline corpus", {
        "tx.js": "// TX_BASE_TOKEN committed\n// second TX_BASE_TOKEN line\n",
    })


def _build_fault_workspace(ws: _WorkspaceSet) -> None:
    chunked_spec, chunked_data = _build_segments_file([
        "// FAULT_HEAD_TOKEN alpha\n",
        ("char", "x", 400000),
        "\n// FAULT_MID_TOKEN beta\n",
        ("char", "y", 400000),
        "\n// FAULT_TAIL_TOKEN gamma\n",
        ("char", "z", 400000),
        "\n",
    ])
    assert len(chunked_data) > (1 << 20)
    patho_spec, patho_data = _build_segments_file([
        "//", ("char", "x", 200000), "\n// ok\n",
    ])
    small_data = b"// SMALL_TOKEN here\n// second line\n"
    files = {
        "chunked.js": {"generator": chunked_spec},
        "patho.js": {"generator": patho_spec},
    }
    expected = {"chunked.js": chunked_data, "patho.js": patho_data}
    small_spec = _auto_file_spec(small_data)
    files["small.js"] = small_spec
    expected["small.js"] = small_data
    ws.add_synthetic("ws_fault", "fault-injection corpus (chunked + blob + timeout)",
                     files, expected)


def _long_file(target_bytes: int, prefix: str, suffix: str, filler: str,
               trailing: str) -> Tuple[Dict[str, Any], bytes]:
    """One exact-size long line plus a trailing short line."""
    n = target_bytes - len(prefix.encode("utf-8")) - len(suffix.encode("utf-8"))
    if n < 0:
        raise ValueError("long line target too small")
    spec, data = _build_segments_file([
        prefix, ("char", filler, n), suffix, "\n", trailing,
    ])
    assert len(data.split(b"\n", 1)[0]) == target_bytes
    return spec, data


def _build_long_workspaces(ws: _WorkspaceSet) -> None:
    eight = 8 << 20
    sixteen = 16 << 20
    built8: Dict[str, Tuple[Mapping[str, Any], bytes]] = {}
    built8["eight_minus.js"] = _long_file(
        eight - 1, "// EIGHT_MINUS_PREFIX ", " EIGHT_MINUS_END", "a",
        "// EIGHT_MINUS_AFTER\n")
    built8["eight_exact.js"] = _long_file(
        eight, "// EIGHT_EXACT_PREFIX ", " EIGHT_EXACT_END", "b",
        "// EIGHT_EXACT_AFTER\n")
    built8["eight_plus.js"] = _long_file(
        eight + 1, "// EIGHT_PLUS_PREFIX ", " EIGHT_PLUS_END", "c",
        "// EIGHT_PLUS_AFTER\n")

    def two_line_file() -> Tuple[Dict[str, Any], bytes]:
        line1_target = eight + 4096
        line2_target = eight + 8192
        p1 = "// TWO_FIRST_HEAD "
        s1 = " TWO_FIRST_TAIL"
        p2 = "// TWO_SECOND_HEAD "
        s2 = " TWO_SECOND_TAIL"
        n1 = line1_target - len(p1) - len(s1)
        n2 = line2_target - len(p2) - len(s2)
        spec, data = _build_segments_file([
            p1, ("char", "d", n1), s1, "\n",
            p2, ("char", "e", n2), s2, "\n",
            "// TWO_AFTER\n",
        ])
        return spec, data

    built8["two_long.js"] = two_line_file()
    ws.add_generated("ws_long_8m", "8 MiB line boundaries and two long lines", built8)

    built16: Dict[str, Tuple[Mapping[str, Any], bytes]] = {}
    built16["sixteen_minus.js"] = _long_file(
        sixteen - 1, "// SIXTEEN_MINUS_PREFIX ", " SIXTEEN_MINUS_END", "f",
        "// SIXTEEN_MINUS_AFTER\n")
    built16["sixteen_exact.js"] = _long_file(
        sixteen, "// SIXTEEN_EXACT_PREFIX ", " SIXTEEN_EXACT_END", "g",
        "// SIXTEEN_EXACT_AFTER\n")
    built16["sixteen_plus.js"] = _long_file(
        sixteen + 1, "// SIXTEEN_PLUS_PREFIX ", " SIXTEEN_PLUS_END", "h",
        "// SIXTEEN_PLUS_AFTER\n")
    ws.add_generated("ws_long_16m", "16 MiB regex window and literal cursor boundaries",
                     built16)


def _threshold_file(total_bytes: int, head: str, tail: str):
    prefix = "// %s\n" % head
    suffix = "// %s\n" % tail
    n = total_bytes - len(prefix.encode("utf-8")) - 1 - len(suffix.encode("utf-8"))
    if n < 1:
        raise ValueError("threshold file too small")
    spec, data = _build_segments_file([
        prefix, ("char", "x", n), "\n", suffix,
    ])
    if len(data) != total_bytes:
        raise AssertionError((total_bytes, len(data)))
    return spec, data


def _checkpoint_file(tag: str, ending: str):
    """Build a >1 MiB line-structured file with tokens around 256 KiB."""
    total_len = 78
    base_line = "// cp filler " + "x" * (total_len - len("// cp filler ") - len(ending)) + ending
    if len(base_line.encode("utf-8")) != total_len:
        raise AssertionError("checkpoint line length")
    count = 16000
    target = 256 << 10
    at_idx = target // total_len + 1
    labels = {
        0: "CKPT_%s_FIRST_LINE" % tag,
        at_idx - 1: "CKPT_%s_BEFORE" % tag,
        at_idx: "CKPT_%s_AT" % tag,
        at_idx + 1: "CKPT_%s_AFTER" % tag,
        at_idx + 2: "CKPT_%s_AFTER2" % tag,
        count - 1: "CKPT_%s_LAST" % tag,
    }
    overrides = {idx: _fit_line(label, total_len, ending)
                 for idx, label in labels.items()}
    spec, data = _build_repeat_lines_file(
        line=base_line, count=count, overrides=overrides)
    if len(data) != count * total_len:
        raise AssertionError("checkpoint file size")
    return spec, data, {label: idx + 1 for idx, label in labels.items()}, at_idx + 1


def _pattern_file(fill_before: str, token_char: str, token_count: int,
                  label: str):
    spec, data = _build_segments_file([
        ("char", fill_before, 600000), "\n",
        ("char", "j", 1000), ("char", token_char, token_count),
        ("char", "k", 1000), "\n",
        ("char", "m", 600000), "\n// PATTERN_%s_AFTER\n" % label,
    ])
    if token_char in (fill_before, "j", "k", "m"):
        raise AssertionError("token filler collision")
    return spec, data


def _build_boundary_workspace(ws: _WorkspaceSet) -> None:
    built: Dict[str, Tuple[Mapping[str, Any], bytes]] = {}
    mib = 1 << 20
    for total, suffix_name, head, tail in (
            (mib - 1, "minus", "B_MINUS_HEAD", "B_MINUS_TAIL"),
            (mib, "exact", "B_EXACT_HEAD", "B_EXACT_TAIL"),
            (mib + 1, "plus", "B_PLUS_HEAD", "B_PLUS_TAIL")):
        spec, data = _threshold_file(total, head, tail)
        built["threshold_%s.js" % suffix_name] = (spec, data)

    block = 128 << 10
    def add_block(name, parts):
        spec, data = _build_segments_file(parts)
        if len(data) <= mib:
            raise AssertionError("block boundary file must be chunked: %s" % name)
        built[name] = (spec, data)

    add_block("block_span.js", [
        ("char", "q", block - 4), "BLOCK_SPAN_TOKEN",
        ("char", "r", 1200000), "\n// BLOCK_AFTER_LINE\n"])
    add_block("block_at_start.js", [
        ("char", "a", block), "BLOCK_AT_START",
        ("char", "b", 1200000), "\n// BLOCK_AT_AFTER\n"])
    add_block("block_end_at.js", [
        ("char", "c", block - len("BLOCK_END_AT")), "BLOCK_END_AT",
        ("char", "d", 1200000), "\n// BLOCK_END_AFTER\n"])
    add_block("block_crlf.js", [
        ("char", "e", block - 1),
        "\r\n// BLOCK_CRLF_AFTER\n",
        ("char", "f", 1200000), "\n"])
    add_block("block_utf8.js", [
        ("char", "u", block - 2), "中", "BLOCK_UTF8_AFTER",
        ("char", "v", 1200000), "\n// BLOCK_UTF8_LINE\n"])
    add_block("block_newline_anti.js", [
        ("char", "k", block - 1 - len("CROSS_LEFT")), "CROSS_LEFT",
        "\nCROSS_RIGHT", ("char", "m", 1200000),
        "\n// BLOCK_NEWLINE_TAIL\n"])
    add_block("block_after.js", [
        ("char", "n", block + 5), "BLOCK_AFTER_BOUNDARY",
        ("char", "o", 1200000), "\n// BLOCK_AFTER_TAIL\n"])

    for tag, ending in (("LF", "\n"), ("CRLF", "\r\n"), ("CR", "\r")):
        spec, data, label_lines, checkpoint_line = _checkpoint_file(tag, ending)
        built["checkpoint_%s.js" % tag.lower()] = (spec, data)

    built["pattern_64k_exact.js"] = _pattern_file("h", "F", 65536, "64K_EXACT")
    built["pattern_64k_plus.js"] = _pattern_file("h", "G", 65537, "64K_PLUS")
    built["pattern_block_eq.js"] = _pattern_file("h", "B", block, "BLOCK_EQ")
    built["pattern_block_plus.js"] = _pattern_file(
        "h", "C", block + 17, "BLOCK_PLUS")
    ws.add_generated("ws_boundary", "1 MiB/128 KiB/256 KiB boundary corpus", built)


# ---------------------------------------------------------------------------
# Real repositories (read-only external corpora)
# ---------------------------------------------------------------------------

REAL_CORPORA = ("orchard_large", "frappe_crosslang")
COMMON_TOKENS = (
    "return", "function", "const", "class", "import", "public", "using",
    "the", "self", "def", "frappe", "OrchardCore", "ContentItem",
    "get_context", "docstatus", "async", "await", "export", "module",
    "console", "var", "new", "this", "null", "true", "false", "if", "for",
)


def _iter_indexed_source(root: Path) -> List[str]:
    """Independent source discovery mirroring the public workspace rules.

    Only the stable suffix set and documented excluded directories are used;
    no product module is imported.  Real corpora contain no IR JSON files, so
    the source suffix set is sufficient (``.json`` would need IR sniffing).
    """
    out: List[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames
                             if d not in EXCLUDED_DIRS and not d.startswith("."))
        base = Path(dirpath)
        for fn in sorted(filenames):
            suffix = Path(fn).suffix.lower()
            if suffix not in SOURCE_SUFFIXES:
                continue
            full = base / fn
            if not full.is_file():
                continue
            out.append(full.relative_to(root).as_posix())
    return sorted(out)


def _find_corpus_root(work_dir: Path, corpus: str) -> Path:
    direct = Path(work_dir) / corpus / "workspace"
    if direct.is_dir():
        return direct
    # Also tolerate being given the corpus directory itself or its parent.
    alt = Path(work_dir) / "workspace"
    if Path(work_dir).name == corpus and alt.is_dir():
        return alt
    raise FileNotFoundError(
        "real corpus workspace not found for %s under %s (expected %s)"
        % (corpus, work_dir, direct))


def _load_real_corpus(work_dir: Path, corpus: str) -> Dict[str, Any]:
    root = _find_corpus_root(work_dir, corpus)
    paths = _iter_indexed_source(root)
    if not paths:
        raise ValueError("real corpus %s has no indexed source files" % corpus)
    files: Dict[str, bytes] = {}
    manifest: Dict[str, Dict[str, Any]] = {}
    for rel in paths:
        data = (root / rel).read_bytes()
        files[rel] = data
        manifest[rel] = {"sha256": sha256_bytes(data), "bytes": len(data)}
    return {"corpus": corpus, "root": root, "files": files,
            "manifest": manifest, "tree_sha256": _tree_digest(manifest),
            "file_count": len(files),
            "total_bytes": sum(len(v) for v in files.values())}


def _stable_key(seed: Any, corpus: str, slot: str, item: str) -> str:
    return hashlib.sha256(
        ("%s|%s|%s|%s" % (seed, corpus, slot, item)).encode("utf-8")).hexdigest()


def _pick(items: Sequence[Any], seed: Any, corpus: str, slot: str,
          offset: int = 0) -> Any:
    if not items:
        return None
    ordered = sorted(items, key=lambda x: _stable_key(seed, corpus, slot, str(x)))
    return ordered[offset % len(ordered)]


def _real_corpus_tokens(files: Mapping[str, bytes]):
    texts = {rel: files[rel].decode("utf-8", errors="replace") for rel in sorted(files)}
    common: List[str] = []
    for tok in COMMON_TOKENS:
        if any(tok in text for text in texts.values()):
            common.append(tok)
    common.sort(key=lambda tok: (-sum(text.count(tok) for text in texts.values()), tok))
    ident_total: Counter = Counter()
    ident_first: Dict[str, str] = {}
    for rel, text in texts.items():
        for tok in _IDENT_RE.findall(text):
            ident_total[tok] += 1
            ident_first.setdefault(tok, rel)
    rare = [tok for tok, count in ident_total.items()
            if 1 <= count <= 3 and len(tok) <= 24]
    rare.sort(key=lambda tok: (tok.lower(), tok))
    nonascii: List[Tuple[str, str]] = []
    seen_na = set()
    for rel, text in texts.items():
        for match in _CJK_RE.finditer(text):
            tok = match.group(0)
            if "\n" not in tok and "\r" not in tok and tok not in seen_na:
                seen_na.add(tok)
                nonascii.append((tok, rel))
        for match in _NONASCII_RE.finditer(text):
            tok = match.group(0).strip()
            if not tok or len(tok) > 4 or "\n" in tok or "\r" in tok:
                continue
            if tok not in seen_na:
                seen_na.add(tok)
                nonascii.append((tok, rel))
    # Prefer CJK for Orchard-like corpora, then other non-ASCII punctuation.
    nonascii.sort(key=lambda item: (0 if _CJK_RE.fullmatch(item[0]) else 1,
                                    -len(item[0]), item[0]))
    return {"texts": texts, "common": common, "rare": rare,
            "ident_first": ident_first, "nonascii": nonascii}


def _file_tokens(text: str) -> List[str]:
    words = re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", text)
    uniq = sorted(set(words))
    return uniq


def _make_real_queries(corpus: str, files: Mapping[str, bytes],
                       manifest: Mapping[str, Mapping[str, Any]],
                       seeds: Sequence[int]) -> List[Dict[str, Any]]:
    tokens = _real_corpus_tokens(files)
    texts = tokens["texts"]
    paths = sorted(files)
    # Subdirectories with at least two indexed source files (stable paths).
    dir_counts: Counter = Counter()
    for rel in paths:
        parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
        if parent:
            dir_counts[parent] += 1
    dirs = [d for d, n in dir_counts.items() if n >= 2]
    if not dirs:
        dirs = [d for d in dir_counts]
    missing_counter = 0
    rows: List[Dict[str, Any]] = []
    short = "orchard" if "orchard" in corpus else "frappe"
    for seed in seeds:
        common = tokens["common"] or ["__R3C_ABSENT_COMMON_%s_%d__" % (short, seed)]
        rare = tokens["rare"]
        common_picks = [_pick(common, seed, corpus, "common", i) for i in range(3)]
        # Ensure distinct common picks when the corpus has enough tokens.
        for i in range(1, 3):
            if len(common) > i and common_picks[i] in common_picks[:i]:
                common_picks[i] = _pick(common, seed, corpus, "common", i + 3)
        rare_picks = [_pick(rare, seed, corpus, "rare", i) for i in range(4)] if rare else []
        while len(rare_picks) < 4:
            rare_picks.append("__R3C_ABSENT_RARE_%s_%d_%d__" % (short, seed, len(rare_picks)))
        file_scope = _pick(paths, seed, corpus, "file_scope")
        subdir_scope = _pick(dirs, seed, corpus, "subdir") if dirs else ""
        # Select a rare token that actually occurs in a chosen file for the
        # exact full-path scope request; otherwise use a token from that file.
        rare_file_candidates = [tok for tok in rare
                                if tokens["ident_first"].get(tok)]
        if rare_file_candidates:
            rare_file_tok = _pick(rare_file_candidates, seed, corpus, "rare_file")
            exact_scope = tokens["ident_first"][rare_file_tok]
        else:
            exact_scope = file_scope
            file_words = _file_tokens(texts.get(exact_scope, ""))
            rare_file_tok = _pick(file_words or common, seed, corpus, "file_word")
        # Non-ASCII token (prefer CJK present in the corpus, else punctuation).
        na_list = [tok for tok, _rel in tokens["nonascii"]]
        if na_list:
            nonascii_tok = _pick(na_list, seed, corpus, "nonascii")
        else:
            nonascii_tok = "__R3C_NONASCII_缺失_%s_%d__" % (short, seed)
        missing1 = "__R3C_ABSENT_%s_%d_A__" % (short.upper(), seed)
        missing2 = "__R3C_ABSENT_%s_%d_B__" % (short.upper(), seed)
        while missing1 in texts or missing2 in texts:
            missing_counter += 1
            missing1 += "_%d" % missing_counter
        scope_missing = (subdir_scope.replace("/", "\\") if (subdir_scope and seed % 2)
                         else subdir_scope)
        subdir_query_scope = subdir_scope + ("/" if subdir_scope and seed % 3 == 0 else "")
        if seed % 3 == 1 and subdir_scope:
            subdir_query_scope = subdir_scope.replace("/", "\\")

        queries = [
            ("lit", common_picks[0], "", 18, 0, "high_frequency", "pagination"),
            ("lit", common_picks[1], "", 5, 0, "high_frequency", "pagination"),
            ("lit", common_picks[2], "", 18, 2, "high_frequency", "pagination"),
            ("lit", rare_picks[0], "", 18, 0, "rare", "literal"),
            ("lit", rare_picks[1], "", 18, 0, "rare", "literal"),
            ("lit", rare_picks[2], "", 18, 0, "rare", "literal"),
            ("lit", rare_file_tok, exact_scope, 18, 0, "rare,full_path", "scope_version"),
            ("lit", common_picks[0], subdir_query_scope, 18, 0,
             "high_frequency,subdir", "scope_version"),
            ("lit", missing1, "", 18, 0, "missing", "literal"),
            ("lit", missing2, scope_missing, 18, 0, "missing,subdir", "scope_version"),
            ("lit", nonascii_tok, "", 18, 0, "non_ascii", "unicode_line"),
            ("regex", None, subdir_query_scope, 8, 0, "regex", "regex"),
        ]
        regex_patterns = (r"[A-Za-z_][A-Za-z0-9_]{7,}",
                          r"\b(?:return|import|class|function|public)\b",
                          r"[\w.-]+\.(?:js|py|cs)")
        for idx, (kind, pattern, scope, limit, offset, tags, category) in enumerate(queries):
            if kind == "regex":
                pattern = regex_patterns[seeds.index(seed) % len(regex_patterns)]
                mode = "regex"
            else:
                mode = "literal"
            q = {"pattern": pattern, "mode": mode, "scope": scope,
                 "limit": limit, "offset": offset}
            entry = exact_scope if scope == exact_scope else (
                _pick(paths, seed, corpus, "entry_%d" % idx))
            if scope and scope not in ("", exact_scope):
                norm_scope = scope.replace("\\", "/").strip("/")
                if norm_scope in files:
                    entry = norm_scope
                elif norm_scope and any(p.startswith(norm_scope + "/") for p in paths):
                    entry = _pick([p for p in paths if p.startswith(norm_scope + "/")],
                                  seed, corpus, "entry_%d" % idx)
            row_id = "c-real-%s-%d-%s-%02d" % (short, seed, kind, idx + 1)
            # Expected comes only from raw corpus bytes read above.
            expected = reference_search(files, pattern, mode, scope, limit, offset)
            hit_paths = []
            for hit in expected.get("hits") or []:
                if hit["path"] not in hit_paths:
                    hit_paths.append(hit["path"])
            source_paths = hit_paths[:12] if hit_paths else [entry]
            if entry not in source_paths and len(source_paths) < 12:
                source_paths.append(entry)
            source_files = [
                {"path": rel, "sha256": manifest[rel]["sha256"],
                 "bytes": manifest[rel]["bytes"]}
                for rel in source_paths if rel in manifest
            ]
            if not source_files:
                rel = paths[0]
                source_files = [{"path": rel, "sha256": manifest[rel]["sha256"],
                                 "bytes": manifest[rel]["bytes"]}]
                entry = rel
            row = {
                "id": row_id, "category": category, "workspace_id": None,
                "query": q, "expected": expected,
                "expected_status": "result",
                "tags": ["real_repo", short, "real_corpus"] + tags.split(","),
                "seed": seed, "split": assign_split(row_id),
                "family": row_id,
                "real_repo": {
                    "repo": corpus, "short": short,
                    "entry": entry, "scope": scope,
                    "corpus_tree_sha256": None,  # filled by caller
                },
                "source_files": source_files,
            }
            rows.append(row)
    return rows


# ---------------------------------------------------------------------------
# Frozen input assembly (matrix, real corpus, differential)
# ---------------------------------------------------------------------------

def _query_dict(pattern: Any, mode: Any = "literal", scope: Any = "",
                limit: Any = 18, offset: Any = 0,
                cursor: Any = _UNSET) -> Dict[str, Any]:
    q: Dict[str, Any] = {"pattern": pattern, "mode": mode, "scope": scope,
                         "limit": limit, "offset": offset}
    if cursor is not _UNSET:
        q["cursor"] = cursor
    return q


def _run_ref(files: Mapping[str, bytes], query: Mapping[str, Any]) -> Dict[str, Any]:
    return reference_search(
        files, query.get("pattern"), query.get("mode", "literal"),
        query.get("scope", ""), query.get("limit", 18), query.get("offset", 0),
        cursor=query.get("cursor"))


def _full_truth(files: Mapping[str, bytes], query: Mapping[str, Any], *,
                max_pages: int = 30) -> Dict[str, Any]:
    """Unbounded whole-line truth (all hits in independent scan order)."""
    full = reference_search(
        files, query["pattern"], query.get("mode", "literal"),
        query.get("scope", ""), 100, 0, line_limit=None,
        regex_split_limit=None, regex_window_limit=None)
    hits = list(full["hits"])
    pages = 1
    while full.get("more") and pages < max_pages:
        full = reference_search(
            files, query["pattern"], query.get("mode", "literal"),
            query.get("scope", ""), 100, full["next_offset"],
            line_limit=None, regex_split_limit=None, regex_window_limit=None)
        hits.extend(full["hits"])
        pages += 1
    complete = not full.get("more")
    return {
        "snapshot": None, "pattern": query["pattern"],
        "mode": query.get("mode", "literal"), "scope": query.get("scope", ""),
        "case_sensitive": True, "hits": hits, "limit": 100,
        "offset": 0, "more": False, "complete": complete,
        "next_offset": None, "total": len(hits) if complete else None,
        "examined_parts": None, "examined_lines": None,
        "reason_codes": full.get("reason_codes") or [],
        "unbounded_truth": True,
    }


def _plan_followups(files: Mapping[str, bytes], main_query: Mapping[str, Any],
                    main_expected: Mapping[str, Any], *,
                    max_pages: int = 200) -> List[Dict[str, Any]]:
    """Plan deterministic offset and cursor followups.

    If the initial page has ``more=True``, offset pages are followed until the
    independent scan reports no remaining page.  Continuation cursors are
    taken from the final page of that offset chain (or from the initial page
    when it was already complete): each fresh scan recomputes gaps relative to
    its last processed match, so this avoids replaying an earlier gap that
    would duplicate hits.  Cursor chains then follow each new gap until the
    tail completes.  A regex line beyond the 16 MiB window is reported
    incomplete with ``regex_line_limit`` and has no continuation cursor.
    """
    followups: List[Dict[str, Any]] = []
    base = dict(main_query)
    base.pop("cursor", None)
    final_expected: Mapping[str, Any] = main_expected
    if main_expected.get("more"):
        offset = main_expected.get("next_offset")
        pages = 0
        while offset is not None and pages < max_pages:
            q = dict(base)
            q["offset"] = offset
            exp = _run_ref(files, q)
            followups.append({"kind": "offset", "query": q, "expected": exp})
            final_expected = exp
            pages += 1
            if not exp.get("more"):
                break
            offset = exp.get("next_offset")

    seen = set()
    def add_cursor_pages(page_expected: Mapping[str, Any], depth: int = 0) -> None:
        if depth > 8:
            return
        for gap in page_expected.get("continuations") or []:
            key = json.dumps(gap, sort_keys=True, ensure_ascii=False)
            if key in seen:
                continue
            seen.add(key)
            q = dict(base)
            # Continuation offsets are page-local: after the caller has
            # followed offset pages, gap tails always start at offset 0.
            q["offset"] = 0
            q["cursor"] = gap
            exp = _run_ref(files, q)
            item = {"kind": "cursor", "cursor": gap, "query": q, "expected": exp}
            followups.append(item)
            if exp.get("continuations"):
                if exp.get("next_cursor") == gap:
                    item["non_recoverable"] = True
                    item["note"] = (
                        "cursor repeated; the continuation is not recoverable")
                    continue
                add_cursor_pages(exp, depth + 1)

    add_cursor_pages(final_expected)
    return followups


def _add_query_case(rows: List[Dict[str, Any]], ws: _WorkspaceSet,
                    case_id: str, category: str, workspace_id: str,
                    pattern: Any, mode: Any = "literal", scope: Any = "",
                    limit: Any = 18, offset: Any = 0, *,
                    tags: Sequence[str] = (),
                    family: Optional[str] = None,
                    seed: Optional[int] = None,
                    fixture: Optional[Mapping[str, Any]] = None,
                    plan: bool = False,
                    full_truth: bool = False,
                    auto_plan: Optional[bool] = None,
                    recoverable: bool = True,
                    extra: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    if workspace_id not in ws.materials:
        raise ValueError("unknown workspace %s" % workspace_id)
    files = ws.materials[workspace_id]
    q = _query_dict(pattern, mode, scope, limit, offset)
    expected = _run_ref(files, q)
    if seed is None:
        # Deterministic synthetic seed assignment from the sequential case
        # suffix, so every controlled group spans all fixed seeds.
        match = re.search(r"(\d+)$", case_id)
        if match:
            seed = SEEDS[int(match.group(1)) % len(SEEDS)]
        else:
            seed = SEEDS[int(hashlib.sha256(case_id.encode()).hexdigest()[:8],
                             16) % len(SEEDS)]
    row: Dict[str, Any] = {
        "id": case_id, "category": category,
        "workspace_id": workspace_id, "query": q, "expected": expected,
        "expected_status": "result",
        "tags": list(tags), "seed": seed,
        "split": assign_split(case_id, family),
        "family": family or case_id,
    }
    if fixture:
        row["fixture"] = dict(fixture)
    if extra:
        row.update(dict(extra))
    should_plan = (plan or expected.get("more") or expected.get("continuations")
                   if auto_plan is None else auto_plan)
    if should_plan:
        followups = _plan_followups(files, q, expected)
        if followups:
            row["followups"] = followups
    if full_truth or row.get("followups"):
        row["full_expected"] = _full_truth(files, q)
        any_cursor = bool(expected.get("continuations")) or any(
            f["expected"].get("continuations") for f in row.get("followups", []))
        if not recoverable:
            row["stitch"] = "identity_subset_nonrecoverable"
        else:
            row["stitch"] = "identity_multiset" if any_cursor else "concat"
        row["stitch_truth_slice"] = {"start": q.get("offset", 0), "end": None,
                                     "note": "compare the stitched page chain with full_expected.hits[start:end]"}
    if not recoverable:
        row["recoverable"] = False
        row["recovery_note"] = (
            "Matching regex line exceeds the 16 MiB continuation window; the "
            "protocol keeps line_too_long/regex_line_limit and emits no cursor, "
            "so only a true subset of full_expected can be returned.")
    rows.append(row)
    return row


# ---------------------------------------------------------------------------
# C3 controlled matrices
# ---------------------------------------------------------------------------

def _build_literal_inputs(ws: _WorkspaceSet) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    n = 0
    def add(pattern, scope="", limit=100, offset=0, tags=(), workspace="ws_literal"):
        nonlocal n
        n += 1
        return _add_query_case(
            rows, ws, "c-lit-%03d" % n, "literal", workspace, pattern,
            "literal", scope, limit, offset, tags=list(tags), auto_plan=False)

    add("alpha", "alpha.js", 100, 0, ("first_middle_tail",))
    add("lph", "alpha.js", 100, 0, ("middle",))
    add("pha", "alpha.js", 100, 0, ("middle",))
    add("zzz_not_present", "", 100, 0, ("missing",))
    add("ALPHA", "alpha.js", 100, 0, ("case_sensitive",))
    add("Alpha", "alpha.js", 100, 0, ("case_sensitive",))
    add("aLpHa", "alpha.js", 100, 0, ("case_sensitive",))
    add("alpha_beta", "alpha.js", 100, 0, ("underscore",))
    add("beta_alpha", "alpha.js", 100, 0, ("underscore",))
    add("__", "alpha.js", 100, 0, ("underscore",))
    add("_alpha_", "alpha.js", 100, 0, ("underscore",))
    add("//", "alpha.js", 50, 0, ("punctuation",))
    add("(alpha)", "alpha.js", 100, 0, ("punctuation",))
    add("alpha;", "alpha.js", 100, 0, ("punctuation",))
    add(".", "alpha.js", 100, 0, ("metachar_literal",))
    add("[c]", "alpha.js", 100, 0, ("metachar_literal",))
    add("*", "alpha.js", 100, 0, ("metachar_literal",))
    add("\\", "alpha.js", 100, 0, ("metachar_literal",))
    add("+", "alpha.js", 100, 0, ("metachar_literal",))
    add("?", "alpha.js", 100, 0, ("metachar_literal",))
    add("^", "alpha.js", 100, 0, ("metachar_literal",))
    add("$", "alpha.js", 100, 0, ("metachar_literal",))
    add("|", "alpha.js", 100, 0, ("metachar_literal",))
    add("{", "alpha.js", 100, 0, ("metachar_literal",))
    add("a", "alpha.js", 100, 0, ("one_char",))
    add("aa", "alpha.js", 100, 0, ("two_char", "non_overlap"))
    add("aaa", "alpha.js", 100, 0, ("three_char", "non_overlap"))
    add("aba", "alpha.js", 100, 0, ("non_overlap",))
    add("aaaa", "alpha.js", 100, 0, ("non_overlap",))
    add("alpha alpha", "alpha.js", 100, 0, ("repeated_word",))
    add("alpha  alpha", "alpha.js", 100, 0, ("repeated_word",))
    add(" ", "alpha.js", 100, 0, ("whitespace",))
    add("\t", "alpha.js", 100, 0, ("whitespace",))
    add("alpha\nbeta", "alpha.js", 100, 0, ("newline_pattern",))
    add("alpha\r\nbeta", "alpha.js", 100, 0, ("newline_pattern",))
    add("no trailing alpha", "no_trail.js", 100, 0, ("no_trailing_newline",))
    add("alpha", "dir", 100, 0, ("scope_dir",))
    add("alpha", "", 100, 0, ("multi_file",))
    add("a.b[c]*\\", "alpha.js", 100, 0, ("metachar_literal",))
    add("TARGET_MID", "clip.js", 100, 0, ("clip",))
    add("TARGET_START", "clip.js", 100, 0, ("clip",))
    add("TARGET_END", "clip.js", 100, 0, ("clip",))
    add("TOKEN512", "clip.js", 100, 0, ("clip_boundary_512",))
    add("TOKEN513", "clip.js", 100, 0, ("clip_boundary_513",))
    add("target_mid", "clip.js", 100, 0, ("case_sensitive_miss",))
    return rows


def _build_unicode_line_inputs(ws: _WorkspaceSet) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    n = 0
    def add(pattern, scope, limit=18, offset=0, tags=()):
        nonlocal n
        n += 1
        return _add_query_case(
            rows, ws, "c-uni-%03d" % n, "unicode_line", "ws_unicode",
            pattern, "literal", scope, limit, offset, tags=list(tags),
            auto_plan=False)

    add("你好", "unicode.js", 100, 0, ("cjk",))
    add("世界", "unicode.js", 100, 0, ("cjk",))
    add("你好世界", "unicode.js", 100, 0, ("cjk",))
    add("é", "cols.js", 18, 0, ("byte_columns", "char_cols_2_3"))
    add("é", "unicode.js", 100, 0, ("byte_columns",))
    add("café", "unicode.js", 100, 0, ("precomposed",))
    add("cafe\u0301", "unicode.js", 100, 0, ("combining",))
    add("e\u0301", "unicode.js", 100, 0, ("combining",))
    add("😀", "unicode.js", 100, 0, ("emoji",))
    add("😀😀", "unicode.js", 100, 0, ("emoji",))
    add("🚀", "unicode.js", 100, 0, ("emoji",))
    add("👨‍👩‍👧‍👦", "unicode.js", 100, 0, ("emoji_zwj",))
    add("👍🏽", "unicode.js", 100, 0, ("emoji_modifier",))
    add("中", "unicode.js", 100, 0, ("cjk",))
    add("TOKEN_AFTER_CJK", "unicode.js", 100, 0, ("prefix_byte_column",))
    add("TOKEN_SHARED", "utf8_prefix.js", 100, 0, ("prefix_column_difference",))
    add("\ufeff", "bom.js", 100, 0, ("bom",))
    add("BOM_PREFIX_TOKEN", "bom.js", 100, 0, ("bom", "byte_columns"))
    add("alpha", "crlf.js", 100, 0, ("crlf",))
    add("beta", "crlf.js", 100, 0, ("crlf",))
    add("你好", "cr.js", 100, 0, ("lone_cr",))
    add("alpha", "mixed.js", 100, 0, ("mixed_newlines",))
    add("beta", "mixed.js", 100, 0, ("mixed_newlines", "last_line_no_newline"))
    add("最后一行没有换行", "no_trail_unicode.js", 100, 0, ("no_trailing_newline",))
    add("zzz_absent", "empty.js", 18, 0, ("empty_file",))
    add("zzz_absent", "only_newlines.js", 18, 0, ("two_empty_lines",))
    add("zzz_absent", "only_crlf.js", 18, 0, ("one_empty_line_crlf",))
    add("zzz_absent", "only_cr.js", 18, 0, ("one_empty_line_cr",))
    add("U+2028", "unicode.js", 100, 0, ("u2028_text",))
    add("separator", "unicode.js", 100, 0, ("u2028_not_newline",))
    add("still", "unicode.js", 100, 0, ("u2029_nel_not_newline",))
    add("LONG_CJK_MIDDLE", "unicode.js", 100, 0, ("clip", "byte_columns"))
    add("LONG_CJK_END", "unicode.js", 100, 0, ("clip", "byte_columns"))
    add("\ufffd", "invalid_utf8.js", 100, 0, ("invalid_utf8_replacement",))
    add("é", "invalid_utf8.js", 100, 0, ("invalid_utf8_replacement",))
    add("中", "invalid_utf8.js", 100, 0, ("invalid_utf8_replacement",))
    add("TARGET_CJK512", "clip512.js", 100, 0, ("clip_boundary_512",))
    add("TARGET_CJK513", "clip512.js", 100, 0, ("clip_boundary_513",))
    add("a", "homoglyph.js", 100, 0, ("homoglyph",))
    add("а", "homoglyph.js", 100, 0, ("homoglyph_cyrillic",))
    add("о", "homoglyph.js", 100, 0, ("homoglyph_cyrillic",))
    return rows


def _build_boundary_inputs(ws: _WorkspaceSet) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    n = 0
    def add(pattern, scope, limit=18, offset=0, tags=()):
        nonlocal n
        n += 1
        return _add_query_case(
            rows, ws, "c-bnd-%03d" % n, "boundary", "ws_boundary",
            pattern, "literal", scope, limit, offset, tags=list(tags),
            auto_plan=False)

    mib = 1 << 20
    for name, head, tail, size_tag in (
            ("threshold_minus.js", "B_MINUS_HEAD", "B_MINUS_TAIL", "1mib_minus_1"),
            ("threshold_exact.js", "B_EXACT_HEAD", "B_EXACT_TAIL", "1mib_exact"),
            ("threshold_plus.js", "B_PLUS_HEAD", "B_PLUS_TAIL", "1mib_plus_1")):
        add(head, name, 18, 0, (size_tag, "start"))
        add(tail, name, 18, 0, (size_tag, "end"))
        add("BOUNDARY_ABSENT", name, 18, 0, (size_tag, "missing"))

    add("BLOCK_SPAN_TOKEN", "block_span.js", 18, 0, ("block_span",))
    add("BLOCK_AFTER_LINE", "block_span.js", 18, 0, ("after_span",))
    add("BLOCK_AT_START", "block_at_start.js", 18, 0, ("block_start",))
    add("BLOCK_AT_AFTER", "block_at_start.js", 18, 0, ("after_start",))
    add("BLOCK_END_AT", "block_end_at.js", 18, 0, ("block_end",))
    add("BLOCK_END_AFTER", "block_end_at.js", 18, 0, ("after_end",))
    add("BLOCK_CRLF_AFTER", "block_crlf.js", 18, 0, ("crlf_across_blocks",))
    add("// BLOCK_CRLF_AFTER", "block_crlf.js", 18, 0, ("crlf_across_blocks",))
    add("中BLOCK_UTF8_AFTER", "block_utf8.js", 18, 0, ("utf8_across_blocks",))
    add("BLOCK_UTF8_LINE", "block_utf8.js", 18, 0, ("utf8_across_blocks",))
    add("CROSS_LEFT", "block_newline_anti.js", 18, 0, ("newline_cross",))
    add("CROSS_RIGHT", "block_newline_anti.js", 18, 0, ("newline_cross",))
    add("CROSS_LEFTCROSS_RIGHT", "block_newline_anti.js", 18, 0,
        ("newline_cross_no_match",))
    add("CROSS_LEFT\nCROSS_RIGHT", "block_newline_anti.js", 18, 0,
        ("newline_cross_no_match",))
    add("BLOCK_AFTER_BOUNDARY", "block_after.js", 18, 0, ("after_boundary",))
    add("BLOCK_AFTER_TAIL", "block_after.js", 18, 0, ("after_boundary",))

    for tag in ("LF", "CRLF", "CR"):
        filename = "checkpoint_%s.js" % tag.lower()
        for label in ("FIRST_LINE", "BEFORE", "AT", "AFTER", "AFTER2", "LAST"):
            add("CKPT_%s_%s" % (tag, label), filename, 18, 0,
                ("checkpoint_256k", tag.lower()))
    add("cp filler", "checkpoint_lf.js", 3, 0, ("checkpoint_256k", "filler"))

    block = 128 << 10
    add("F" * 65536, "pattern_64k_exact.js", 18, 0,
        ("pattern_len_64kib", "fast_needle_boundary"))
    add("G" * 65537, "pattern_64k_plus.js", 18, 0,
        ("pattern_len_64kib_plus_1", "fast_needle_fallback"))
    add("B" * block, "pattern_block_eq.js", 18, 0,
        ("pattern_len_block", "long_pattern"))
    add("C" * (block + 17), "pattern_block_plus.js", 18, 0,
        ("pattern_len_block_plus_17", "long_pattern"))
    return rows


def _build_pagination_inputs(ws: _WorkspaceSet) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    n = 0
    def add(pattern, workspace, scope="", limit=18, offset=0, tags=(), *,
            recoverable=True):
        nonlocal n
        n += 1
        return _add_query_case(
            rows, ws, "c-pag-%03d" % n, "pagination", workspace,
            pattern, "literal", scope, limit, offset, tags=list(tags),
            full_truth=True, recoverable=recoverable)

    lit = ws.materials["ws_literal"]
    alpha_probe = reference_full_search(lit, "alpha", "literal", "", 100, 0)
    alpha_total = alpha_probe["total"]
    if alpha_total is None or alpha_total > 90:
        raise AssertionError("ws_literal alpha total unexpected: %r" % alpha_total)
    add("alpha", "ws_literal", "", 1, 0, ("limit_1",))
    add("alpha", "ws_literal", "", 1, 1, ("limit_1", "offset_1"))
    add("alpha", "ws_literal", "", 2, 0, ("limit_2",))
    add("alpha", "ws_literal", "", 2, 1, ("limit_2", "offset_1"))
    add("alpha", "ws_literal", "", 18, 0, ("limit_18",))
    add("alpha", "ws_literal", "", 100, 0, ("limit_100",))
    add("alpha", "ws_literal", "", 3, 3, ("offset_3",))
    add("alpha", "ws_literal", "", 7, 20, ("offset_20",))
    add("alpha", "ws_literal", "", 5, 100, ("offset_beyond_total",))
    add("alpha", "ws_literal", "", alpha_total, 0, ("ends_exactly_at_last",))
    add("alpha", "ws_literal", "", max(1, alpha_total - 1), 0,
        ("page_before_last",))
    add("alpha", "ws_literal", "", 1, alpha_total - 1, ("last_hit_page",))
    add("alpha", "ws_literal", "", 1, alpha_total, ("empty_last_page",))
    add("alpha", "ws_literal", "alpha.js", 2, 1, ("scope_file", "offset_1"))
    add("alpha", "ws_literal", "dir", 1, 1, ("scope_dir", "limit_1"))
    add("aa", "ws_literal", "alpha.js", 1, 0, ("non_overlap", "limit_1"))
    add("aa", "ws_literal", "alpha.js", 1, 1, ("non_overlap", "limit_1"))
    add("aa", "ws_literal", "alpha.js", 1, 2, ("non_overlap", "limit_1"))
    add("beta", "ws_literal", "", 1, 0, ("repeated", "limit_1"))
    add("beta", "ws_literal", "", 1, 1, ("repeated", "limit_1"))
    add("beta", "ws_literal", "", 1, 2, ("repeated", "limit_1"))
    add("TARGET_START", "ws_literal", "clip.js", 1, 0, ("clip",))
    add("TARGET_END", "ws_literal", "clip.js", 1, 0, ("clip",))
    add("multi alpha", "ws_literal", "", 1, 0, ("cross_file",))
    add("alpha beta", "ws_literal", "", 1, 0, ("page_boundary",))

    add("EIGHT_MINUS_PREFIX", "ws_long_8m", "eight_minus.js", 18, 0,
        ("8mib_minus_1", "complete_line"))
    add("EIGHT_MINUS_END", "ws_long_8m", "eight_minus.js", 18, 0,
        ("8mib_minus_1", "tail"))
    add("EIGHT_EXACT_PREFIX", "ws_long_8m", "eight_exact.js", 18, 0,
        ("8mib_exact", "complete_line"))
    add("EIGHT_EXACT_END", "ws_long_8m", "eight_exact.js", 18, 0,
        ("8mib_exact", "tail"))
    add("EIGHT_PLUS_PREFIX", "ws_long_8m", "eight_plus.js", 18, 0,
        ("8mib_plus_1", "continuation", "first_segment_hit"))
    add("EIGHT_PLUS_END", "ws_long_8m", "eight_plus.js", 18, 0,
        ("8mib_plus_1", "continuation", "tail"))
    add("EIGHT_PLUS_AFTER", "ws_long_8m", "eight_plus.js", 18, 0,
        ("8mib_plus_1", "continuation", "following_line_hit"))
    add("ABSENT_EIGHT", "ws_long_8m", "eight_plus.js", 18, 0,
        ("8mib_plus_1", "continuation", "missing"))
    add("TWO_FIRST_HEAD", "ws_long_8m", "two_long.js", 18, 0,
        ("two_long_lines", "first_segment_hit"))
    add("TWO_FIRST_TAIL", "ws_long_8m", "two_long.js", 18, 0,
        ("two_long_lines", "tail", "two_continuations"))
    add("TWO_SECOND_HEAD", "ws_long_8m", "two_long.js", 18, 0,
        ("two_long_lines", "first_segment_hit"))
    add("TWO_SECOND_TAIL", "ws_long_8m", "two_long.js", 18, 0,
        ("two_long_lines", "tail", "two_continuations"))
    add("TWO_", "ws_long_8m", "two_long.js", 100, 0,
        ("two_long_lines", "both_segments"))
    add("TWO_", "ws_long_8m", "two_long.js", 1, 0,
        ("two_long_lines", "more_and_cursor"))
    add("TWO_", "ws_long_8m", "two_long.js", 2, 1,
        ("two_long_lines", "more_and_cursor", "offset_1"))

    add("SIXTEEN_MINUS_PREFIX", "ws_long_16m", "sixteen_minus.js", 18, 0,
        ("16mib_minus_1", "literal_cursor_chain"))
    add("SIXTEEN_MINUS_END", "ws_long_16m", "sixteen_minus.js", 18, 0,
        ("16mib_minus_1", "literal_cursor_chain", "tail"))
    add("SIXTEEN_EXACT_PREFIX", "ws_long_16m", "sixteen_exact.js", 18, 0,
        ("16mib_exact", "literal_cursor_chain"))
    add("SIXTEEN_EXACT_END", "ws_long_16m", "sixteen_exact.js", 18, 0,
        ("16mib_exact", "literal_cursor_chain", "tail"))
    add("SIXTEEN_PLUS_PREFIX", "ws_long_16m", "sixteen_plus.js", 18, 0,
        ("16mib_plus_1", "literal_cursor_chain"))
    add("SIXTEEN_PLUS_END", "ws_long_16m", "sixteen_plus.js", 18, 0,
        ("16mib_plus_1", "literal_cursor_chain", "tail"))
    add("SIXTEEN_PLUS_AFTER", "ws_long_16m", "sixteen_plus.js", 18, 0,
        ("16mib_plus_1", "literal_cursor_chain", "following_line_hit"))
    return rows


def _build_scope_version_inputs(ws: _WorkspaceSet) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    n = 0
    def add(pattern, scope="", *, workspace="ws_scope", limit=100, offset=0,
            tags=(), fixture=None):
        nonlocal n
        n += 1
        return _add_query_case(
            rows, ws, "c-scp-%03d" % n, "scope_version", workspace,
            pattern, "literal", scope, limit, offset, tags=list(tags),
            fixture=fixture, auto_plan=False)

    add("GRID_TOKEN", "", tags=("no_scope", "all_files"))
    add("GRID_TOKEN", "alpha.js", tags=("exact_path",))
    add("GRID_TOKEN", "dir/alpha.js", tags=("exact_path", "same_prefix_file"))
    add("GRID_TOKEN", "dir/alpha.jsx", tags=("exact_path",))
    add("GRID_TOKEN", "dir", tags=("directory", "exclusion"))
    add("GRID_TOKEN", "dir/", tags=("directory", "trailing_slash"))
    add("GRID_TOKEN", "./dir", tags=("directory", "dot_prefix"))
    add("GRID_TOKEN", ".\\dir", tags=("directory", "backslash"))
    add("GRID_TOKEN", "dir\\alpha.js", tags=("exact_path", "backslash"))
    add("GRID_TOKEN", "dir\\sub", tags=("directory", "backslash"))
    add("GRID_TOKEN", "dir/sub", tags=("directory", "subdirectory"))
    add("GRID_TOKEN", "dir/sub/", tags=("directory", "trailing_slash"))
    add("GRID_TOKEN", "dir/sub2", tags=("same_prefix_dir", "exclusion"))
    add("GRID_TOKEN", "dir/alph", tags=("same_prefix_dir", "negative"))
    add("GRID_TOKEN", "dir/alpha", tags=("same_prefix_dir", "negative"))
    add("GRID_TOKEN", "dir/alphabeta", tags=("same_prefix_dir",))
    add("GRID_TOKEN", "other", tags=("directory", "exclusion"))
    add("GRID_TOKEN", "目录", tags=("unicode_path", "directory"))
    add("GRID_TOKEN", "目录/alpha.js", tags=("unicode_path", "exact_path"))
    add("GRID_TOKEN", "nonexistent", tags=("missing_scope",))
    add("GRID_TOKEN", "dir/../other", tags=("dotdot", "negative"))
    add("GRID_TOKEN", ".", tags=("dot_scope", "negative"))
    add("GRID_TOKEN", "/dir/", tags=("leading_trailing_slash",))
    add("GRID_TOKEN", "//dir//", tags=("repeated_slash",))
    add("GRID_TOKEN", "dir/sub/deep", tags=("subdirectory", "deep"))
    add("GRID_TOKEN", "dir/sub/deep/gamma.js", tags=("exact_path", "deep"))
    add("beta", "dir/sub", tags=("scope_sub", "same_prefix_dir"))
    add("beta", "dir/sub2", tags=("scope_sub", "same_prefix_dir"))
    add("alpha", "dir", tags=("scope_dir", "exclusion"))
    add("alpha", "", tags=("no_scope", "multi_file"))

    version_fixture = {
        "kind": "version_pair",
        "base_workspace_id": "ws_version_v1",
        "update_workspace_id": "ws_version_v2",
        "state": None,  # filled per row
        "changes": ["delete:drops/gone.js", "modify:keep/old.js",
                    "move:move/a.js->move/b.js", "add:added/new.js"],
    }
    def add_version(pattern, state, scope, tags):
        nonlocal n
        n += 1
        workspace = "ws_version_v1" if state == "old" else "ws_version_v2"
        fixture = dict(version_fixture)
        fixture["state"] = state
        return _add_query_case(
            rows, ws, "c-scp-%03d" % n, "scope_version", workspace,
            pattern, "literal", scope, 100, 0, tags=list(tags),
            fixture=fixture, auto_plan=False, family="version_pair")

    add_version("GONE_TOKEN", "old", "drops/gone.js", ("version_delete", "old_snapshot"))
    add_version("GONE_TOKEN", "new", "", ("version_delete", "new_snapshot", "missing"))
    add_version("OLD_TOKEN", "old", "keep/old.js", ("version_modify", "old_snapshot"))
    add_version("NEW_TOKEN", "new", "keep/old.js", ("version_modify", "new_snapshot"))
    add_version("OLD_TOKEN", "new", "", ("version_modify", "new_snapshot", "missing"))
    add_version("MOVED_TOKEN", "old", "", ("version_move", "old_snapshot"))
    add_version("MOVED_TOKEN", "new", "", ("version_move", "new_snapshot"))
    add_version("MOVED_TOKEN", "old", "move/b.js", ("version_move", "old_snapshot"))
    add_version("MOVED_TOKEN", "new", "move/a.js", ("version_move", "new_snapshot"))
    add_version("ADDED_TOKEN", "old", "", ("version_add", "old_snapshot", "missing"))
    add_version("ADDED_TOKEN", "new", "", ("version_add", "new_snapshot"))
    add_version("ADDED_TOKEN", "new", "added", ("version_add", "new_snapshot"))

    def add_project(workspace, pattern, project_id, other, tags):
        nonlocal n
        n += 1
        return _add_query_case(
            rows, ws, "c-scp-%03d" % n, "scope_version", workspace,
            pattern, "literal", "", 100, 0, tags=list(tags),
            fixture={"kind": "two_projects", "project_id": project_id,
                     "other_workspace_id": other},
            auto_plan=False, family="project_pair_%s_%s" % (project_id, pattern))

    add_project("ws_proj_alpha", "PROJECT_ALPHA_TOKEN", "alpha", "ws_proj_beta",
                ("two_projects", "own_project"))
    add_project("ws_proj_beta", "PROJECT_BETA_TOKEN", "beta", "ws_proj_alpha",
                ("two_projects", "own_project"))
    add_project("ws_proj_alpha", "PROJECT_BETA_TOKEN", "alpha", "ws_proj_beta",
                ("two_projects", "cross_project_isolation"))
    add_project("ws_proj_beta", "PROJECT_ALPHA_TOKEN", "beta", "ws_proj_alpha",
                ("two_projects", "cross_project_isolation"))
    add_project("ws_proj_alpha", "PROJECT_COMMON", "alpha", "ws_proj_beta",
                ("two_projects", "same_path_different_content"))
    add_project("ws_proj_beta", "PROJECT_COMMON", "beta", "ws_proj_alpha",
                ("two_projects", "same_path_different_content"))

    add("GRID_TOKEN", "", workspace="ws_scope_readonly", tags=("read_only",),
        fixture={"kind": "read_only"})
    add("GRID_TOKEN", "", workspace="ws_scope_legacy", tags=("legacy_blob",),
        fixture={"kind": "legacy_blob"})
    add("TX_BASE_TOKEN", "", workspace="ws_tx_base",
        tags=("transaction_interrupt",),
        fixture={"kind": "transaction_interrupt",
                 "note": "interrupt an in-flight write/publish, verify the committed snapshot is unchanged"})
    return rows


def _build_regex_inputs(ws: _WorkspaceSet) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    n = 0
    def add(pattern, workspace="ws_literal", scope="alpha.js", limit=20,
            offset=0, tags=(), *, auto_plan=False, full_truth=False,
            recoverable=True):
        nonlocal n
        n += 1
        return _add_query_case(
            rows, ws, "c-reg-%03d" % n, "regex", workspace, pattern,
            "regex", scope, limit, offset, tags=list(tags),
            auto_plan=auto_plan, full_truth=full_truth,
            recoverable=recoverable)

    add(r"^//", tags=("line_anchor",), full_truth=True)
    add(r"alpha$", tags=("line_anchor_end",))
    add(r"^alpha", tags=("line_anchor_miss",))
    add(r"^.*alpha.*$", limit=50, tags=("line_anchor",))
    add(r"\balpha\b", limit=100, tags=("word_boundary",))
    add(r"alpha\b", limit=100, tags=("word_boundary",))
    add(r"(?i)alpha", limit=100, tags=("case_insensitive",))
    add(r"(?i)élan", workspace="ws_unicode", scope="unicode.js",
        tags=("case_insensitive", "unicode"))
    add(r"(?i)hello", tags=("case_insensitive_miss",))
    add(r"alpha|beta", limit=100, tags=("alternation",))
    add(r"(?:alpha|beta)", limit=100, tags=("alternation", "group"))
    add(r"a(?:lpha)?", limit=20, tags=("optional", "zero_width_adjacent"))
    add(r"a*", limit=20, tags=("empty_match", "zero_width"))
    add(r"(?:)", limit=10, tags=("empty_match", "zero_width"))
    add(r"^", limit=20, tags=("empty_match", "line_anchor"), full_truth=True)
    add(r"$", limit=20, tags=("empty_match", "line_anchor"), full_truth=True)
    add(r"\b", limit=30, tags=("empty_match", "word_boundary"))
    add(r"(?=alpha)", limit=20, tags=("lookahead", "zero_width"))
    add(r"(?<=e)alpha", limit=20, tags=("lookbehind",))
    add(r"(?<!x)alpha", limit=20, tags=("negative_lookbehind",))
    add(r"alpha(?!_)", limit=20, tags=("negative_lookahead",))
    add(r"alpha(?=_)", limit=20, tags=("lookahead",))
    add(r"(\w+)\s+\1", limit=20, tags=("backreference", "group"))
    add(r"(?P<word>alpha)", limit=10, tags=("named_group",))
    add(r"(?i:alpha)", limit=10, tags=("scoped_flags",))
    add(r"\x61lpha", limit=10, tags=("escaped_literal",))
    add(r"[aA]lpha", limit=10, tags=("char_class",))
    add(r"a.*alpha", limit=20, tags=("greedy",))
    add(r"[A-Za-z_]{5,}", limit=30, tags=("char_class",))
    add(r"\b_alpha_\b", limit=20, tags=("word_boundary", "underscore"))
    add(r"alpha\s+beta", limit=20, tags=("whitespace",))
    add(r"中{2,}", workspace="ws_unicode", scope="unicode.js", limit=20,
        tags=("unicode",))
    add(r"[你世]好", workspace="ws_unicode", scope="unicode.js", limit=20,
        tags=("unicode", "char_class"))
    add(r"你好.*你好", workspace="ws_unicode", scope="unicode.js", limit=20,
        tags=("unicode", "greedy"))
    add(r"😀+", workspace="ws_unicode", scope="unicode.js", limit=20,
        tags=("unicode", "emoji"))
    add(r"é", workspace="ws_unicode", scope="cols.js", limit=20,
        tags=("unicode", "byte_columns"))
    add(r"^", workspace="ws_unicode", scope="only_newlines.js", limit=10,
        tags=("empty_match", "empty_lines"), full_truth=True)
    add(r"^", workspace="ws_unicode", scope="empty.js", limit=10,
        tags=("empty_match", "empty_file"), full_truth=True)
    add(r"\r", workspace="ws_unicode", scope="crlf.js", limit=10,
        tags=("no_newline_in_line",))
    add(r"\n", workspace="ws_unicode", scope="mixed.js", limit=10,
        tags=("no_newline_in_line",))
    add(r"alpha$", workspace="ws_unicode", scope="crlf.js", limit=10,
        tags=("line_anchor_end", "crlf"))
    add(r"^//", workspace="ws_unicode", scope="cr.js", limit=20,
        tags=("line_anchor", "lone_cr"))
    add(r"(?i)crlf", workspace="ws_unicode", scope="crlf.js", limit=20,
        tags=("case_insensitive", "crlf"))

    add(r"^// EIGHT_PLUS_PREFIX", workspace="ws_long_8m",
        scope="eight_plus.js", limit=10, tags=("long_line", "line_anchor"),
        auto_plan=True, full_truth=True)
    add(r"EIGHT_PLUS_END$", workspace="ws_long_8m", scope="eight_plus.js",
        limit=10, tags=("long_line", "line_anchor_end"),
        auto_plan=True, full_truth=True)
    add(r"EIGHT_PLUS_(?:PREFIX|END)", workspace="ws_long_8m",
        scope="eight_plus.js", limit=10, tags=("long_line", "alternation"),
        auto_plan=True, full_truth=True)
    add(r"(?<=EIGHT_PLUS_)END", workspace="ws_long_8m",
        scope="eight_plus.js", limit=10, tags=("long_line", "lookbehind"),
        auto_plan=True, full_truth=True)
    add(r"SIXTEEN_MINUS_(?:PREFIX|END)", workspace="ws_long_16m",
        scope="sixteen_minus.js", limit=10,
        tags=("long_line", "16mib_minus_1", "alternation"),
        auto_plan=True, full_truth=True)
    add(r"SIXTEEN_EXACT_(?:PREFIX|END)", workspace="ws_long_16m",
        scope="sixteen_exact.js", limit=10,
        tags=("long_line", "16mib_exact", "alternation"),
        auto_plan=True, full_truth=True)
    add(r"SIXTEEN_PLUS_(?:PREFIX|END)", workspace="ws_long_16m",
        scope="sixteen_plus.js", limit=10,
        tags=("long_line", "16mib_plus_1", "regex_line_limit"),
        auto_plan=True, full_truth=True, recoverable=False)
    add(r"SIXTEEN_PLUS_END$", workspace="ws_long_16m",
        scope="sixteen_plus.js", limit=10,
        tags=("long_line", "16mib_plus_1", "regex_line_limit", "line_anchor_end"),
        auto_plan=True, full_truth=True, recoverable=False)
    return rows


def _build_invalid_fault_inputs(ws: _WorkspaceSet) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    n = 0

    def invalid(pattern, mode="literal", scope="", limit=18, offset=0, *,
                cursor=_UNSET, workspace="ws_literal", tags=(),
                fault_kind="invalid_query", note=""):
        nonlocal n
        n += 1
        q = _query_dict(pattern, mode, scope, limit, offset, cursor=cursor)
        row: Dict[str, Any] = {
            "id": "c-flt-%03d" % n, "category": "invalid_fault",
            "workspace_id": workspace, "query": q,
            "expected": {"raised": "ValueError"},
            "expected_exception": "ValueError",
            "expected_status": "rejected",
            "fault_kind": fault_kind,
            "injection": {"kind": "none",
                          "note": "call the frozen query directly; must raise ValueError"},
            "tags": list(tags) + ["invalid"],
            "seed": SEEDS[n % len(SEEDS)],
            "split": assign_split("c-flt-%03d" % n),
            "family": "invalid_%s" % fault_kind,
        }
        if note:
            row["note"] = note
        rows.append(row)
        return row

    invalid("", tags=("empty_pattern",))
    invalid(None, tags=("non_text_pattern",))
    invalid(123, tags=("non_text_pattern",))
    invalid("alpha", mode="bad", tags=("bad_mode",))
    invalid("alpha", mode=None, tags=("bad_mode",))
    invalid("alpha", mode=123, tags=("bad_mode",))
    invalid("alpha", limit=0, tags=("limit_low",))
    invalid("alpha", limit=101, tags=("limit_high",))
    invalid("alpha", limit=True, tags=("limit_bool",))
    invalid("alpha", limit="3", tags=("limit_text",))
    invalid("alpha", limit=1.5, tags=("limit_float",))
    invalid("alpha", offset=-1, tags=("offset_negative",))
    invalid("alpha", offset=True, tags=("offset_bool",))
    invalid("alpha", offset="0", tags=("offset_text",))
    invalid("alpha", offset=2 ** 63, tags=("offset_too_large",))
    invalid("alpha", scope=123, tags=("scope_non_text",))
    invalid("alpha", scope=None, tags=("scope_none",))
    for pattern in ("(", "[", "a{2,1}", "(?P<", "\\"):
        invalid(pattern, mode="regex", tags=("regex_syntax",))
    invalid("a" * 2049, mode="regex", tags=("regex_too_long",))

    def bad_cursor(cursor, *, pattern="alpha", mode="literal", scope="",
                   workspace="ws_literal", tags=()):
        return invalid(pattern, mode=mode, scope=scope, cursor=cursor,
                       workspace=workspace, tags=("cursor",) + tuple(tags),
                       fault_kind="invalid_cursor")

    bad_cursor("bad", tags=("shape",))
    bad_cursor([], tags=("shape",))
    bad_cursor({}, tags=("shape_missing_path",))
    bad_cursor({"path": "alpha.js", "line": 1, "byte": 0, "extra": 1},
               tags=("shape_extra_key",))
    bad_cursor({"path": "", "line": 1, "byte": 0}, tags=("path_empty",))
    bad_cursor({"path": 1, "line": 1, "byte": 0}, tags=("path_type",))
    bad_cursor({"path": "alpha.js", "line": 0, "byte": 0}, tags=("line_low",))
    bad_cursor({"path": "alpha.js", "line": "1", "byte": 0}, tags=("line_type",))
    bad_cursor({"path": "alpha.js", "line": 1, "byte": -1}, tags=("byte_low",))
    bad_cursor({"path": "alpha.js", "line": 1, "byte": "0"}, tags=("byte_type",))
    bad_cursor({"path": "alpha.js", "line": 1, "byte": 0, "char": -1},
               tags=("char_low",))
    bad_cursor({"path": "alpha.js", "line": 1, "byte": 0, "char": "0"},
               tags=("char_type",))
    bad_cursor({"path": "alpha.js", "line": 1, "byte": 0}, scope="dir",
               tags=("path_outside_scope",))
    bad_cursor({"path": "missing.js", "line": 1, "byte": 0},
               tags=("path_missing",))
    bad_cursor({"path": "alpha.js", "line": 9999, "byte": 0},
               tags=("line_past_eof",))
    bad_cursor({"path": "alpha.js", "line": 1, "byte": 999999},
               tags=("byte_past_line",))
    bad_cursor({"path": "alpha.js", "line": 1, "byte": 5, "char": 5},
               pattern="alpha", mode="regex", tags=("regex_mid_line",))
    bad_cursor({"path": "alpha.js", "line": 1, "byte": 0, "char": 1},
               pattern="alpha", mode="regex", tags=("regex_mid_line",))
    bad_cursor({"path": "empty.js", "line": 1, "byte": 1},
               workspace="ws_unicode", tags=("empty_file_byte",))
    bad_cursor({"path": "empty.js", "line": 2, "byte": 0},
               workspace="ws_unicode", tags=("empty_file_line",))

    # Fault-injection rows never pretend to be an executed PASS result.
    fault_files = ws.materials["ws_fault"]

    def baseline(pattern, scope, mode="literal"):
        return reference_search(fault_files, pattern, mode, scope, 100, 0)

    def fault(case_id, kind, query, injection, *, baseline_expected=None,
              expected_status="error_or_incomplete",
              expected_invariants=None, tags=(), recovery_expected=None,
              recovery_query=None):
        nonlocal n
        n += 1
        row: Dict[str, Any] = {
            "id": "c-flt-%03d" % n, "category": "invalid_fault",
            "workspace_id": "ws_fault", "query": query,
            "expected": (baseline_expected if expected_status == "fallback_complete"
                         else None),
            "expected_status": expected_status,
            "fault_kind": kind, "injection": injection,
            "tags": list(tags) + ["fault", kind],
            "seed": SEEDS[n % len(SEEDS)],
            "split": assign_split("c-flt-%03d" % n),
            "family": "fault_%s" % kind,
            "fault_workspace": "ws_fault",
        }
        if baseline_expected is not None:
            row["baseline_expected"] = baseline_expected
        if expected_invariants is not None:
            row["expected_invariants"] = expected_invariants
        if recovery_expected is not None:
            row["recovery_query"] = recovery_query
            row["recovery_expected"] = recovery_expected
        if kind == "invalid_acceleration":
            row["expected"] = baseline_expected
        rows.append(row)

    chunk_q = _query_dict("FAULT_HEAD_TOKEN", "literal", "chunked.js", 100, 0)
    chunk_base = baseline("FAULT_HEAD_TOKEN", "chunked.js")
    core_inv = {"reject_complete_result": True,
                "allowed_exceptions": ["ValueError", "RuntimeError", "zlib.error",
                                       "JSONDecodeError", "EOFError", "OSError"],
                "or_incomplete_result": {
                    "complete": False, "total": None,
                    "hits": "ordered true prefix of baseline_expected.hits",
                    "next_offset": "offset+limit iff more else null"}}
    fault("missing_block_0", "missing_block", chunk_q,
          {"kind": "delete_source_block", "path": "chunked.js", "block": 0,
           "locate": "join ca_files/ca_partition/ca_string by path; delete ca_source_block(part,block)"},
          baseline_expected=chunk_base, expected_invariants=core_inv,
          tags=("source_corruption",))
    fault("missing_block_1", "missing_block", chunk_q,
          {"kind": "delete_source_block", "path": "chunked.js", "block": 1,
           "locate": "same as missing_block_0; block index 1 lies in the middle line"},
          baseline_expected=chunk_base, expected_invariants=core_inv,
          tags=("source_corruption",))
    fault("wrong_block", "wrong_block", chunk_q,
          {"kind": "corrupt_source_block_payload", "path": "chunked.js", "block": 0,
           "mutation": "decompress payload, replace bytes with same-length different bytes (or flip a byte), recompress; keep stored digest/start/end"},
          baseline_expected=chunk_base, expected_invariants=core_inv,
          tags=("source_corruption",))
    fault("digest_mismatch", "digest_mismatch", chunk_q,
          {"kind": "corrupt_source_block_digest", "path": "chunked.js", "block": 0,
           "mutation": "replace ca_source_block.digest with SHA-256 of different bytes; keep payload/start/end"},
          baseline_expected=chunk_base, expected_invariants=core_inv,
          tags=("source_corruption",))
    fault("corrupt_source_meta_json", "corrupt_source_meta_json", chunk_q,
          {"kind": "corrupt_source_meta_json", "path": "chunked.js",
           "locate": "ca_source_meta(part) for the chunked partition",
           "mutation": "replace meta BLOB with zlib.compress(b'{bad json'); keep blocks intact"},
          baseline_expected=chunk_base, expected_invariants=core_inv,
          tags=("source_corruption", "accelerator_meta"))
    fault("missing_source_meta", "missing_source_meta", chunk_q,
          {"kind": "delete_source_meta_row", "path": "chunked.js",
           "locate": "delete ca_source_meta(part) for the chunked partition; source blob is NULL for >1MiB files"},
          baseline_expected=chunk_base, expected_invariants=core_inv,
          tags=("source_corruption", "accelerator_meta"))
    small_q = _query_dict("SMALL_TOKEN", "literal", "small.js", 100, 0)
    small_base = baseline("SMALL_TOKEN", "small.js")
    fault("legacy_source_missing", "legacy_source_missing", small_q,
          {"kind": "set_partition_source_null", "path": "small.js",
           "locate": "ca_partition.source for the small-file partition"},
          baseline_expected=small_base, expected_invariants=core_inv,
          tags=("source_corruption", "legacy_blob"))
    fault("legacy_source_corrupt", "legacy_source_corrupt", small_q,
          {"kind": "set_partition_source_invalid_zlib", "path": "small.js",
           "locate": "replace ca_partition.source bytes with non-zlib bytes (e.g. b'not-zlib')"},
          baseline_expected=small_base, expected_invariants=core_inv,
          tags=("source_corruption", "legacy_blob"))
    fault("invalid_acceleration", "invalid_acceleration", chunk_q,
          {"kind": "invalidate_optional_acceleration", "path": "chunked.js",
           "mutation": "if optional search-acceleration tables/records exist, delete or corrupt them; with no optional extension this is a no-op",
           "fallback": "first-layer source blocks must still produce the exact complete baseline result"},
          baseline_expected=chunk_base, expected_status="fallback_complete",
          tags=("acceleration_fallback",))
    timeout_query = _query_dict("(x+)+y", "regex", "patho.js", 5, 0)
    recovery_query = _query_dict("ok", "literal", "patho.js", 5, 0)
    recovery_expected = reference_search(fault_files, "ok", "literal", "patho.js", 5, 0)
    fault("regex_timeout", "regex_timeout", timeout_query,
          {"kind": "run_regex_with_real_budget", "budget_ms": 2000,
           "pattern": "(x+)+y", "scope": "patho.js", "line": 1,
           "note": "catastrophic backtracking on 200000 x characters followed by a non-matching y; isolated regex worker must be killed after ~2s"},
          expected_status="timeout",
          expected_invariants={
              "complete": False, "timed_out": True,
              "reason_codes_contains": "regex_timeout", "total": None,
              "hits": [], "more": False, "next_offset": None,
              "elapsed_budget_ms": 2000,
              "no_residual_worker_process": True,
          },
          tags=("timeout", "isolated_worker"),
          recovery_expected=recovery_expected, recovery_query=recovery_query)
    return rows


# ---------------------------------------------------------------------------
# Fixed-seed lightweight differential inputs
# ---------------------------------------------------------------------------

_DIFF_TOKENS = [
    "alpha", "Beta", "GAMMA", "delta_1", "a", "aa", "aaa", "aaaa", "abab",
    "abababa", "return", "value", "TOKEN", "under_score", "alpha_beta",
    "  ", "\t", "你好", "世界", "你好世界", "é", "e\u0301", "café", "CAFÉ",
    "😀", "😀😀", "🚀", "—", "\u2028", "a.b", "[x]", "*", "\\", "{ }",
    "foobar", "x", "12345", "if", "for", "self", "public", "class",
]
_DIFF_REGEXES = [
    r"[A-Za-z_]+", r"\w+", r"\d+", r"^//", r"$", r"a|aa", r"(?i)alpha",
    r"(?=a)", r"(?<=a)b", r"[中你世]", r"😀+", r"a{1,3}", r"\s+", r"\\",
    r"\.", r"[A-Za-z_]+\b", r"(?:foo|bar)", r"x*", r"^.*$", r"\b",
    r"alpha\b", r"e\u0301|é", r"[A-Z]{3,}", r"\bTOKEN\b", r"a.*a",
]
_DIFF_PATHS = [
    ("pkg/a.js", "pkg/b.js", "lib/c.cs", "sub/d.js"),
    ("pkg/one.js", "pkg/two.cs", "sub/deep/e.cs"),
    ("lib/m.js", "sub/n.js", "pkg/o.cs"),
    ("pkg/p.js", "lib/q.js"),
    ("sub/r.cs", "sub/s.js", "pkg/t.cs"),
    ("root.js", "pkg/alpha.js", "sub/beta.cs", "lib/gamma.cs"),
]


def _diff_workspace_files(seed: int, index: int) -> Dict[str, bytes]:
    rng = random.Random(seed * 1000003 + index * 7919 + 13)
    paths = list(rng.choice(_DIFF_PATHS))
    rng.shuffle(paths)
    keep = rng.randint(2, len(paths))
    paths = paths[:keep]
    files: Dict[str, bytes] = {}
    for path in paths:
        if rng.random() < 0.04:
            files[path] = b""
            continue
        style = rng.choice(["lf", "crlf", "cr", "mixed"])
        n_lines = rng.randint(3, 14)
        parts: List[str] = []
        for li in range(n_lines):
            if rng.random() < 0.22:
                target = rng.choice([508, 510, 511, 512, 513, 514, 520])
                tok = rng.choice(["TOKEN512", "é", "你好", "😀", "alpha",
                                  "alpha_beta", "中aé中"])
                if len(tok) > target:
                    tok = tok[:target]
                left = rng.randint(0, target - len(tok))
                line = "x" * left + tok + "y" * (target - len(tok) - left)
            else:
                chunks = []
                if rng.random() < 0.35:
                    chunks.append("// ")
                for _ in range(rng.randint(1, 5)):
                    chunks.append(rng.choice(_DIFF_TOKENS))
                    if rng.random() < 0.6:
                        chunks.append(" ")
                line = "".join(chunks)
            if style == "lf":
                ending = "\n"
            elif style == "crlf":
                ending = "\r\n"
            elif style == "cr":
                ending = "\r"
            else:
                ending = rng.choice(["\n", "\r\n", "\r"])
            last = (li == n_lines - 1)
            if last and rng.random() < 0.22:
                ending = ""
            parts.append(line + ending)
        data = "".join(parts)
        if rng.random() < 0.10:
            data = "\ufeff" + data
        if rng.random() < 0.025:
            data = rng.choice(["\n", "\r\n", "\r", "\n\n"])
        files[path] = data.encode("utf-8")
    return files


def _build_differential_inputs(ws: _WorkspaceSet,
                               seeds: Sequence[int]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    per_seed = 360
    n_ws = 12
    for seed in seeds:
        for widx in range(n_ws):
            wid = "ws_diff_%d_%02d" % (seed, widx)
            ws.add_inline(wid, "fixed-seed differential workspace", 
                          _diff_workspace_files(seed, widx), seed=seed,
                          extra={"differential": True, "index": widx})
        for i in range(per_seed):
            rng = random.Random(seed * 100003 + i * 37 + 5)
            widx = rng.randrange(n_ws)
            wid = "ws_diff_%d_%02d" % (seed, widx)
            files = ws.materials[wid]
            paths = sorted(files)
            nonempty_paths = [p for p in paths if split_lines_bytes(files[p])]
            source_path = rng.choice(nonempty_paths or paths)
            lines = split_lines_bytes(files[source_path])
            line = rng.choice(lines) if lines else ""
            mode = "regex" if rng.random() < 0.04 else "literal"
            parent = (source_path.rsplit("/", 1)[0]
                      if "/" in source_path else "")
            scope_roll = rng.random()
            if scope_roll < 0.38:
                scope = ""
            elif scope_roll < 0.54:
                scope = source_path
            elif scope_roll < 0.68:
                scope = parent
            elif scope_roll < 0.76:
                scope = "./" + parent
            elif scope_roll < 0.84:
                scope = parent.replace("/", "\\")
            elif scope_roll < 0.92:
                scope = "__diff_missing_%d_%d__" % (seed, i)
            elif scope_roll < 0.97:
                scope = source_path
            else:
                scope = "."
            if mode == "regex":
                pattern = rng.choice(_DIFF_REGEXES)
                tags = ["regex", "differential"]
            else:
                op = rng.random()
                if line and op < 0.48:
                    span = rng.randint(1, max(1, min(5, len(line))))
                    at = rng.randint(0, max(0, len(line) - span))
                    pattern = line[at:at + span]
                elif op < 0.64:
                    pattern = rng.choice(_DIFF_TOKENS)
                elif op < 0.75:
                    pattern = "__R3C_DIFF_ABSENT_%d_%d__" % (seed, i)
                elif op < 0.85:
                    pattern = rng.choice(
                        ["\n", "\r\n", "\r", "alpha\nbeta", "\n你好",
                         "x\r\nx", "\t\n"])
                elif op < 0.93 and line:
                    span = rng.randint(1, max(1, min(3, len(line))))
                    at = max(0, len(line) - span - rng.randint(0, 2))
                    pattern = line[at:at + span]
                else:
                    pattern = rng.choice([" ", "  ", "\t", "//", ".", "[", "*",
                                          "\\", "{", "}", "(", ")", ";", ","])
                if not pattern:
                    pattern = "a"
                tags = ["literal", "differential"]
            # Feature tags for review/coverage accounting.
            sample_raw = b"".join(files.values())
            if b"\r\n" in sample_raw:
                tags.append("has_crlf")
            if b"\r" in sample_raw.replace(b"\r\n", b""):
                tags.append("has_lone_cr")
            if b"\n" in sample_raw:
                tags.append("has_lf")
            if any(ord(ch) > 127 for ch in sample_raw.decode("utf-8", "replace")):
                tags.append("has_unicode")
            if any(len(line_) in range(508, 521) for line_ in lines):
                tags.append("clip_boundary")
            if b"" in files.values():
                tags.append("has_empty_file")
            limit = rng.choice([1, 1, 2, 2, 3, 3, 5, 18, 100])
            offset = rng.choice([0, 0, 0, 1, 1, 2, 3, 5, 10])
            q = _query_dict(pattern, mode, scope, limit, offset)
            expected = reference_search(files, pattern, mode, scope, limit, offset)
            case_id = "c-diff-%d-%04d" % (seed, i)
            if expected.get("more"):
                tags.append("more")
            if offset:
                tags.append("offset")
            row: Dict[str, Any] = {
                "id": case_id, "category": "differential",
                "workspace_id": wid, "query": q, "expected": expected,
                "expected_status": "result", "tags": tags, "seed": seed,
                "split": assign_split(case_id), "family": case_id,
                "differential": True,
                "generator": {"seed": seed, "case_index": i,
                              "workspace_index": widx},
            }
            if expected.get("more") and limit <= 5:
                followups = _plan_followups(files, q, expected, max_pages=8)
                if followups:
                    full = _full_truth(files, q)
                    collected = list(expected.get("hits") or [])
                    for follow in followups:
                        collected.extend(follow["expected"].get("hits") or [])
                    def _ident(hit):
                        return (hit["path"], hit["line"], hit["col"],
                                hit["end_col"], hit["match"],
                                hit["match_start"], hit["match_end"])
                    slice_start = q.get("offset", 0)
                    truth = [_ident(h) for h in full["hits"][slice_start:]]
                    if [_ident(h) for h in collected] == truth:
                        row["followups"] = followups
                        row["full_expected"] = full
                        row["stitch"] = "concat"
                        row["stitch_truth_slice"] = {
                            "start": slice_start, "end": None,
                            "note": "compare stitched pages with full_expected.hits[start:end]"}
            rows.append(row)
    return rows


# ---------------------------------------------------------------------------
# Freeze / validation
# ---------------------------------------------------------------------------

def _json_dump_ascii(obj: Any) -> str:
    """Deterministic ASCII JSON (escapes U+2028/U+2029 so splitlines is safe)."""
    return json.dumps(obj, ensure_ascii=True, separators=(",", ":"),
                      sort_keys=True)


def _write_jsonl_ascii(path: Path, rows: Iterable[Mapping[str, Any]]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    chunks: List[str] = []
    for row in rows:
        chunks.append(_json_dump_ascii(row) + "\n")
    payload = "".join(chunks)
    raw = payload.encode("utf-8")
    path.write_bytes(raw)
    return sha256_bytes(raw)


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not Path(path).is_file():
        return []
    out: List[Dict[str, Any]] = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(json.loads(line))
    return out


def _category_counts(rows: Sequence[Mapping[str, Any]]) -> Dict[str, int]:
    counts = {category: 0 for category in PRIMARY_CATEGORIES}
    for row in rows:
        cat = row.get("category")
        counts[cat] = counts.get(cat, 0) + 1
    return counts


def _holdout_summary(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    dev = sum(1 for row in rows if row.get("split") == "dev")
    holdout = sum(1 for row in rows if row.get("split") == "holdout")
    total = len(rows)
    return {"dev": dev, "holdout": holdout, "total": total,
            "holdout_fraction": round(holdout / total, 4) if total else 0.0}


def _real_repo_summary(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for row in rows:
        meta = row.get("real_repo")
        if not isinstance(meta, Mapping):
            continue
        repo = meta.get("repo")
        item = out.setdefault(repo, {"total": 0, "literal": 0, "regex": 0,
                                     "seeds": set(), "modes": {}})
        item["total"] += 1
        mode = row.get("query", {}).get("mode")
        item["modes"][mode] = item["modes"].get(mode, 0) + 1
        if mode == "literal":
            item["literal"] += 1
        elif mode == "regex":
            item["regex"] += 1
        item["seeds"].add(row.get("seed"))
    for item in out.values():
        item["seeds"] = sorted(s for s in item["seeds"] if s is not None)
    return out


def _is_safe_relative_path(value: Any, *, allow_empty: bool = True) -> bool:
    if not isinstance(value, str):
        return False
    if not value:
        return allow_empty
    norm = value.replace("\\", "/")
    if norm.startswith("/") or (len(norm) > 1 and norm[1] == ":"):
        return False
    parts = norm.split("/")
    if any(part in ("..",) for part in parts):
        return False
    return True


def _build_frozen_payload(work_dir: Path, seeds: Sequence[int]):
    ws = _WorkspaceSet()
    _build_literal_workspace(ws)
    _build_unicode_workspace(ws)
    _build_scope_workspace(ws)
    _build_version_workspaces(ws)
    _build_fault_workspace(ws)
    _build_boundary_workspace(ws)
    _build_long_workspaces(ws)

    inputs: List[Dict[str, Any]] = []
    inputs.extend(_build_literal_inputs(ws))
    inputs.extend(_build_unicode_line_inputs(ws))
    inputs.extend(_build_boundary_inputs(ws))
    inputs.extend(_build_pagination_inputs(ws))
    inputs.extend(_build_scope_version_inputs(ws))
    inputs.extend(_build_regex_inputs(ws))
    inputs.extend(_build_invalid_fault_inputs(ws))
    for row in inputs:
        row.setdefault("origin", "synthetic")

    real_corpora: Dict[str, Any] = {}
    for corpus in REAL_CORPORA:
        info = _load_real_corpus(Path(work_dir), corpus)
        short = "orchard" if "orchard" in corpus else "frappe"
        wid = "ws_real_%s" % corpus
        build_mode = "full" if corpus == "frappe_crosslang" else "stream"
        ws.add_external(
            wid, "real repository corpus %s (external, read-only)" % corpus,
            corpus, "%s/workspace" % corpus, info["files"],
            manifest=info["manifest"],
            extra={"tree_sha256": info["tree_sha256"],
                   "file_count": info["file_count"],
                   "total_bytes": info["total_bytes"],
                   "build_mode": build_mode,
                   "requires_full_build": build_mode == "full",
                   "build_hint": ("use full build_snapshot/save_snapshot; "
                                  "Python sources are not accepted by stream()"
                                  if build_mode == "full" else
                                  "stream/publish_workspace is supported")})
        real_rows = _make_real_queries(
            corpus, info["files"], info["manifest"], list(seeds))
        for row in real_rows:
            row["workspace_id"] = wid
            row["origin"] = "real_repo"
            row["real_repo"]["corpus_tree_sha256"] = info["tree_sha256"]
            row["real_repo"]["indexed_files"] = info["file_count"]
            row["real_repo"]["total_bytes"] = info["total_bytes"]
        inputs.extend(real_rows)
        real_corpora[corpus] = {
            "workspace_id": wid, "root": "%s/workspace" % corpus,
            "tree_sha256": info["tree_sha256"],
            "file_count": info["file_count"],
            "total_bytes": info["total_bytes"],
            "short": short,
            "build_mode": build_mode,
        }

    differential = _build_differential_inputs(ws, list(seeds))
    return ws, inputs, differential, real_corpora


def _frozen_counts(inputs: Sequence[Mapping[str, Any]],
                   differential: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    synthetic = [r for r in inputs if r.get("origin") == "synthetic"]
    real = [r for r in inputs if r.get("origin") == "real_repo"]
    cat_syn = _category_counts(synthetic)
    cat_all = _category_counts(inputs)
    cat_real = _category_counts(real)
    hold_inputs = _holdout_summary(inputs)
    hold_diff = _holdout_summary(differential)
    diff_seeds: Dict[str, int] = {}
    for row in differential:
        diff_seeds[str(row.get("seed"))] = diff_seeds.get(str(row.get("seed")), 0) + 1
    real_summary = _real_repo_summary(real)
    literal_per_repo = {repo: item["literal"] for repo, item in real_summary.items()}
    seed_by_category: Dict[str, List[str]] = {}
    for cat in sorted({r.get("category") for r in inputs}):
        seed_by_category[cat] = sorted(
            {str(r.get("seed")) for r in inputs if r.get("category") == cat})
    return {
        "inputs": len(inputs), "synthetic": len(synthetic),
        "real_repo": len(real),
        "categories": cat_all,
        "categories_synthetic": cat_syn,
        "categories_real": cat_real,
        "category_minimums": dict(CATEGORY_MINIMUMS),
        "category_minimums_met": all(
            cat_syn.get(c, 0) >= minimum
            for c, minimum in CATEGORY_MINIMUMS.items()),
        "real_repo_minimum_met": len(real) >= REAL_REPO_MIN,
        "real_literal_per_repo": literal_per_repo,
        "real_literal_minimum_met": all(
            count >= REAL_LITERAL_PER_REPO_MIN
            for count in literal_per_repo.values()) and bool(literal_per_repo),
        "real_repo_detail": real_summary,
        "differential": len(differential),
        "differential_minimum_met": len(differential) >= DIFFERENTIAL_MIN,
        "differential_seeds": diff_seeds,
        "differential_holdout": hold_diff,
        "holdout": hold_inputs,
        "seed_coverage": {"inputs": sorted({str(r.get("seed")) for r in inputs}),
                          "differential": sorted(diff_seeds)},
        "seed_by_category": seed_by_category,
        "seed_assignment": (
            "controlled synthetic rows: seed = SEEDS[case_suffix % len(SEEDS)]; "
            "real rows: one group per fixed seed; differential: 360 rows per seed"),
    }


def freeze_c(frozen_out: Any, work_dir: Any, seeds: Sequence[int] = SEEDS) -> Dict[str, Any]:
    """Freeze C inputs, independent truths and necessary metadata.

    Only ``c/inputs.jsonl``, ``c/workspaces.jsonl``,
    ``c/differential-inputs.jsonl`` and ``c/meta.json`` are written.  No
    product result or unexecuted PASS flag is stored; the gate writes
    ``c/cursors.jsonl``, ``c/faults.jsonl``, ``c/real-corpus.jsonl``,
    ``c/differential.jsonl`` and performance artifacts from actual runs.
    """
    frozen_dir = Path(frozen_out)
    c_dir = frozen_dir / "c"
    c_dir.mkdir(parents=True, exist_ok=True)
    work_path = Path(work_dir)
    ws, inputs, differential, real_corpora = _build_frozen_payload(
        work_path, list(seeds))
    counts = _frozen_counts(inputs, differential)
    problems: List[str] = []
    if not counts["category_minimums_met"]:
        problems.append("category minima not met: %r" % counts["categories_synthetic"])
    if not counts["real_repo_minimum_met"]:
        problems.append("real repo inputs < %d" % REAL_REPO_MIN)
    if not counts["real_literal_minimum_met"]:
        problems.append("real literal queries per repo < %d: %r"
                        % (REAL_LITERAL_PER_REPO_MIN, counts["real_literal_per_repo"]))
    if not counts["differential_minimum_met"]:
        problems.append("differential inputs < %d" % DIFFERENTIAL_MIN)
    if problems:
        raise ValueError("C freeze minima not met: " + "; ".join(problems))

    # Write deterministic ASCII JSONL (U+2028/U+2029 escaped for splitlines).
    inputs_sha = _write_jsonl_ascii(c_dir / "inputs.jsonl", inputs)
    ws_rows = [ws.workspaces[wid] for wid in sorted(ws.workspaces)]
    ws_sha = _write_jsonl_ascii(c_dir / "workspaces.jsonl", ws_rows)
    diff_sha = _write_jsonl_ascii(
        c_dir / "differential-inputs.jsonl", differential)
    meta = {
        "schema": "r3-c-frozen-v1",
        "reference_version": REFERENCE_VERSION,
        "seeds": list(seeds),
        "counts": counts,
        "real_corpora": real_corpora,
        "workspaces": len(ws.workspaces),
        "files": {
            "inputs.jsonl": inputs_sha,
            "workspaces.jsonl": ws_sha,
            "differential-inputs.jsonl": diff_sha,
        },
        "source_filter": {"suffixes": list(SOURCE_SUFFIXES),
                          "excluded_dirs": sorted(EXCLUDED_DIRS)},
        "expected_snapshot": None,
        "notes": [
            "inputs.jsonl contains synthetic controlled matrix and real_repo rows",
            "workspaces.jsonl is byte-exact via content/base64/generators or external manifests",
            "differential-inputs.jsonl is fixed-seed lightweight differential input",
            "gate c writes execution artifacts; no PASS result is frozen here",
        ],
    }
    (c_dir / "meta.json").write_bytes(
        (_json_dump_ascii(meta) + "\n").encode("utf-8"))
    return {
        "state": "FROZEN",
        "reference_version": REFERENCE_VERSION,
        "seeds": list(seeds),
        "counts": counts,
        "files": {
            "inputs": "c/inputs.jsonl",
            "workspaces": "c/workspaces.jsonl",
            "differential": "c/differential-inputs.jsonl",
            "meta": "c/meta.json",
        },
    }


def validate_frozen_c(frozen_out: Any, work_dir: Any = None, *,
                      recompute: bool = False,
                      recompute_ids: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """Validate frozen C inputs/counts/truth/manifests without the product.

    Always checks schemas, unique ids, category minima, real-repo counts,
    holdout fractions, relative paths, snapshot placeholders, file digests and
    workspace descriptors (synthetic files are materialised).  With
    ``recompute=True`` it also recomputes every synthetic expected result and
    followup from raw bytes; when ``work_dir`` is supplied it verifies the
    external corpus manifest and recomputes the real-repository expectations
    as well (and differential followups and fault baselines/recovery).  The
    optional ``recompute_ids`` set restricts recomputation to selected rows
    while still performing all structural checks.
    """
    c_dir = Path(frozen_out) / "c"
    problems: List[str] = []
    inputs_path = c_dir / "inputs.jsonl"
    ws_path = c_dir / "workspaces.jsonl"
    diff_path = c_dir / "differential-inputs.jsonl"
    meta_path = c_dir / "meta.json"
    for path in (inputs_path, ws_path, diff_path, meta_path):
        if not path.is_file():
            problems.append("missing frozen file: %s" % path.name)
    if problems:
        return {"ok": False, "problems": problems, "counts": {},
                "categories": {}, "holdout": {}}
    inputs = _read_jsonl(inputs_path)
    ws_rows = _read_jsonl(ws_path)
    differential = _read_jsonl(diff_path)
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    workspaces = {row.get("workspace_id"): row for row in ws_rows}
    counts = _frozen_counts(inputs, differential)

    # File digest metadata.
    actual_hashes = {
        "inputs.jsonl": sha256_bytes(inputs_path.read_bytes()),
        "workspaces.jsonl": sha256_bytes(ws_path.read_bytes()),
        "differential-inputs.jsonl": sha256_bytes(diff_path.read_bytes()),
    }
    for name, expected_sha in (meta.get("files") or {}).items():
        if actual_hashes.get(name) != expected_sha:
            problems.append("frozen digest mismatch: %s" % name)
    if meta.get("reference_version") != REFERENCE_VERSION:
        problems.append("reference_version mismatch")

    # Counts and minima.
    if not counts["category_minimums_met"]:
        problems.append("category minima not met: %r" % counts["categories_synthetic"])
    if not counts["real_repo_minimum_met"]:
        problems.append("real_repo count %d < %d" % (counts["real_repo"], REAL_REPO_MIN))
    if not counts["real_literal_minimum_met"]:
        problems.append("real literal per repo below %d: %r"
                        % (REAL_LITERAL_PER_REPO_MIN, counts["real_literal_per_repo"]))
    if not counts["differential_minimum_met"]:
        problems.append("differential count %d < %d"
                        % (counts["differential"], DIFFERENTIAL_MIN))
    if len({r.get("seed") for r in differential}) < 2:
        problems.append("differential covers fewer than two seeds")
    for cat, seeds in (counts.get("seed_by_category") or {}).items():
        if len(seeds) < 2:
            problems.append("category %s covers fewer than two seeds: %r"
                            % (cat, seeds))
    hold_diff = counts["differential_holdout"]["holdout_fraction"]
    if not 0.10 <= hold_diff <= 0.30:
        problems.append("differential holdout fraction %.3f outside 0.10..0.30" % hold_diff)
    hold_inputs = counts["holdout"]["holdout_fraction"]
    if not 0.10 <= hold_inputs <= 0.30:
        problems.append("inputs holdout fraction %.3f outside 0.10..0.30" % hold_inputs)

    # Unique IDs across all frozen inputs.
    seen_ids: Dict[str, str] = {}
    for name, rows in (("inputs", inputs), ("differential", differential)):
        for row in rows:
            rid = row.get("id")
            if not isinstance(rid, str) or not rid:
                problems.append("%s row without id" % name)
                continue
            if rid in seen_ids:
                problems.append("duplicate id %s in %s and %s"
                                % (rid, seen_ids[rid], name))
            seen_ids[rid] = name

    # Workspace schema / digest checks.
    for wid, wrow in workspaces.items():
        if not isinstance(wid, str) or not wid:
            problems.append("workspace without id")
            continue
        kind = wrow.get("kind")
        files = wrow.get("files")
        if not isinstance(files, Mapping) or not files:
            problems.append("workspace %s has no files" % wid)
            continue
        if kind == "external_corpus":
            manifest = files
            if wrow.get("file_count") != len(manifest):
                problems.append("workspace %s file_count mismatch" % wid)
            if _tree_digest(manifest) != wrow.get("tree_sha256"):
                problems.append("workspace %s manifest tree digest mismatch" % wid)
            if not _is_safe_relative_path(wrow.get("root"), allow_empty=False):
                problems.append("workspace %s root not relative" % wid)
            for rel, fmeta in manifest.items():
                if not _is_safe_relative_path(rel):
                    problems.append("workspace %s has unsafe path %r" % (wid, rel))
                if not isinstance(fmeta, Mapping) or "sha256" not in fmeta or "bytes" not in fmeta:
                    problems.append("workspace %s manifest incomplete for %s" % (wid, rel))
        elif kind == "synthetic":
            try:
                materialize_workspace(wrow)
            except Exception as exc:
                problems.append("workspace %s cannot materialize: %s" % (wid, exc))
        else:
            problems.append("workspace %s unknown kind %r" % (wid, kind))

    # Row schema + relative real paths + snapshot placeholders.
    for row in inputs:
        rid = row.get("id")
        if row.get("workspace_id") not in workspaces:
            problems.append("input %s references unknown workspace %r"
                            % (rid, row.get("workspace_id")))
            continue
        status = row.get("expected_status")
        if status not in ("result", "rejected", "error_or_incomplete",
                          "fallback_complete", "timeout"):
            problems.append("input %s bad expected_status %r" % (rid, status))
        query = row.get("query")
        if not isinstance(query, Mapping):
            problems.append("input %s missing query mapping" % rid)
            continue
        for key in ("pattern", "mode", "scope", "limit", "offset"):
            if key not in query:
                problems.append("input %s query missing %s" % (rid, key))
        if status == "result":
            expected = row.get("expected")
            if not isinstance(expected, Mapping):
                problems.append("input %s missing expected result" % rid)
            else:
                if "snapshot" not in expected or expected.get("snapshot") is not None:
                    problems.append("input %s expected snapshot must be null" % rid)
                if expected.get("snapshot") is not None:
                    problems.append("input %s snapshot not placeholder" % rid)
            for follow in row.get("followups") or []:
                fexp = follow.get("expected")
                if not isinstance(fexp, Mapping) or fexp.get("snapshot") is not None:
                    problems.append("input %s followup snapshot not placeholder" % rid)
            ftrue = row.get("full_expected")
            if isinstance(ftrue, Mapping) and ftrue.get("snapshot") is not None:
                problems.append("input %s full_expected snapshot not placeholder" % rid)
        elif status == "rejected":
            if row.get("expected") != {"raised": "ValueError"}:
                problems.append("input %s rejected row expected contract wrong" % rid)
            if row.get("expected_exception") != "ValueError":
                problems.append("input %s rejected row missing ValueError" % rid)
            if not row.get("fault_kind") or not isinstance(row.get("injection"), Mapping):
                problems.append("input %s rejected row missing fault_kind/injection" % rid)
        else:
            if row.get("expected") is not None and status != "fallback_complete":
                problems.append("input %s fault row must not fabricate expected" % rid)
            if not row.get("fault_kind") or not isinstance(row.get("injection"), Mapping):
                problems.append("input %s fault row missing fault_kind/injection" % rid)
            if status == "fallback_complete":
                if not isinstance(row.get("expected"), Mapping) or not isinstance(
                        row.get("baseline_expected"), Mapping):
                    problems.append("input %s fallback row missing baseline" % rid)
            if status == "timeout":
                if not isinstance(row.get("recovery_expected"), Mapping):
                    problems.append("input %s timeout row missing recovery_expected" % rid)
        real = row.get("real_repo")
        if isinstance(real, Mapping):
            for field, allow_empty in (("entry", False), ("scope", True)):
                value = real.get(field)
                if not _is_safe_relative_path(value, allow_empty=allow_empty):
                    problems.append("input %s real %s path not stable relative: %r"
                                    % (rid, field, value))
            wrow = workspaces.get(row.get("workspace_id")) or {}
            manifest = wrow.get("files") or {}
            if real.get("entry") not in manifest:
                problems.append("input %s real entry missing from manifest" % rid)
            for src in row.get("source_files") or []:
                path = src.get("path")
                if path not in manifest:
                    problems.append("input %s source file not in manifest: %r" % (rid, path))
                elif (manifest[path].get("sha256") != src.get("sha256")
                      or manifest[path].get("bytes") != src.get("bytes")):
                    problems.append("input %s source digest mismatch: %r" % (rid, path))
            if real.get("corpus_tree_sha256") != wrow.get("tree_sha256"):
                problems.append("input %s corpus digest mismatch" % rid)
        elif row.get("origin") == "real_repo":
            problems.append("input %s marked real_repo without metadata" % rid)

    for row in differential:
        rid = row.get("id")
        if row.get("workspace_id") not in workspaces:
            problems.append("differential %s unknown workspace" % rid)
            continue
        if row.get("expected_status") != "result":
            problems.append("differential %s expected_status not result" % rid)
        expected = row.get("expected")
        if not isinstance(expected, Mapping) or expected.get("snapshot") is not None:
            problems.append("differential %s expected snapshot not null" % rid)
        if row.get("split") not in ("dev", "holdout"):
            problems.append("differential %s bad split" % rid)
        if isinstance(expected, Mapping) and expected.get("snapshot") is not None:
            problems.append("differential %s snapshot not placeholder" % rid)

    # Optional independent recomputation from raw bytes.
    if recompute:
        only_ids = set(recompute_ids) if recompute_ids is not None else None
        cache: Dict[str, Dict[str, bytes]] = {}
        for row in inputs:
            if only_ids is not None and row.get("id") not in only_ids:
                continue
            if row.get("expected_status") != "result":
                continue
            wid = row.get("workspace_id")
            wrow = workspaces.get(wid)
            if not wrow:
                continue
            is_external = wrow.get("kind") == "external_corpus"
            if is_external and work_dir is None:
                continue
            if wid not in cache:
                try:
                    if is_external:
                        manifest_mismatches = []
                        root = external_corpus_root(wrow, work_dir)
                        mat: Dict[str, bytes] = {}
                        for rel, fmeta in (wrow.get("files") or {}).items():
                            data = (root / rel).read_bytes()
                            if (len(data) != fmeta.get("bytes")
                                    or sha256_bytes(data) != fmeta.get("sha256")):
                                manifest_mismatches.append(rel)
                            mat[rel] = data
                        if manifest_mismatches:
                            problems.append("external corpus manifest mismatch for %s: %r"
                                            % (wid, manifest_mismatches[:3]))
                        cache[wid] = mat
                    else:
                        cache[wid] = materialize_workspace(wrow)
                except Exception as exc:
                    problems.append("cannot materialize %s for recompute: %s" % (wid, exc))
                    cache[wid] = {}
            files = cache[wid]
            try:
                computed = reference_expectation(row, files)
            except Exception as exc:
                problems.append("recompute failed for %s: %s" % (row.get("id"), exc))
                continue
            diffs = compare_search_result(computed, row.get("expected") or {})
            if diffs:
                problems.append("expected mismatch for %s: %s"
                                % (row.get("id"), [d.get("field") for d in diffs[:5]]))
            for follow in row.get("followups") or []:
                try:
                    fexp = reference_expectation(follow, files)
                except Exception as exc:
                    problems.append("followup recompute failed for %s: %s"
                                    % (row.get("id"), exc))
                    continue
                fdiffs = compare_search_result(fexp, follow.get("expected") or {})
                if fdiffs:
                    problems.append("followup mismatch for %s: %s"
                                    % (row.get("id"), [d.get("field") for d in fdiffs[:5]]))
        if recompute:
            for row in differential:
                if only_ids is not None and row.get("id") not in only_ids:
                    continue
                wid = row.get("workspace_id")
                wrow = workspaces.get(wid)
                if not wrow:
                    continue
                if wid not in cache:
                    try:
                        cache[wid] = materialize_workspace(wrow)
                    except Exception as exc:
                        problems.append("diff workspace %s materialize failed: %s"
                                        % (wid, exc))
                        cache[wid] = {}
                try:
                    computed = reference_expectation(row, cache[wid])
                except Exception as exc:
                    problems.append("diff recompute failed for %s: %s"
                                    % (row.get("id"), exc))
                    continue
                diffs = compare_search_result(computed, row.get("expected") or {})
                if diffs:
                    problems.append("diff expected mismatch for %s: %s"
                                    % (row.get("id"), [d.get("field") for d in diffs[:5]]))
                for follow in row.get("followups") or []:
                    try:
                        fexp = reference_expectation(follow, cache[wid])
                    except Exception as exc:
                        problems.append("diff followup recompute failed for %s: %s"
                                        % (row.get("id"), exc))
                        continue
                    fdiffs = compare_search_result(fexp, follow.get("expected") or {})
                    if fdiffs:
                        problems.append("diff followup mismatch for %s: %s"
                                        % (row.get("id"), [d.get("field") for d in fdiffs[:5]]))

        # Fault rows: verify their unfaulted baseline / recovery truth from raw
        # bytes.  A fault row never carries a fabricated PASS result.
        for row in inputs:
            if only_ids is not None and row.get("id") not in only_ids:
                continue
            if row.get("expected_status") in (None, "result", "rejected"):
                continue
            wid = row.get("workspace_id")
            wrow = workspaces.get(wid)
            if not wrow:
                continue
            if wrow.get("kind") == "external_corpus" and work_dir is None:
                continue
            if wid not in cache:
                try:
                    if wrow.get("kind") == "external_corpus":
                        cache[wid] = materialize_workspace(wrow, work_dir)
                    else:
                        cache[wid] = materialize_workspace(wrow)
                except Exception as exc:
                    problems.append("cannot materialize %s for fault recompute: %s"
                                    % (wid, exc))
                    cache[wid] = {}
            files = cache[wid]
            if isinstance(row.get("baseline_expected"), Mapping):
                try:
                    computed = reference_expectation(row, files)
                except Exception as exc:
                    problems.append("fault baseline recompute failed for %s: %s"
                                    % (row.get("id"), exc))
                else:
                    bdiffs = compare_search_result(
                        computed, row.get("baseline_expected") or {})
                    if bdiffs:
                        problems.append("fault baseline mismatch for %s: %s"
                                        % (row.get("id"),
                                           [d.get("field") for d in bdiffs[:5]]))
                    if row.get("expected_status") == "fallback_complete":
                        ediffs = compare_search_result(
                            computed, row.get("expected") or {})
                        if ediffs:
                            problems.append("fallback expected mismatch for %s: %s"
                                            % (row.get("id"),
                                               [d.get("field") for d in ediffs[:5]]))
            if isinstance(row.get("recovery_expected"), Mapping):
                try:
                    rquery = row.get("recovery_query") or {}
                    rexp = reference_search(
                        files, rquery.get("pattern"), rquery.get("mode", "literal"),
                        rquery.get("scope", ""), rquery.get("limit", 18),
                        rquery.get("offset", 0))
                except Exception as exc:
                    problems.append("recovery recompute failed for %s: %s"
                                    % (row.get("id"), exc))
                else:
                    rdiffs = compare_search_result(
                        rexp, row.get("recovery_expected") or {})
                    if rdiffs:
                        problems.append("recovery expected mismatch for %s: %s"
                                        % (row.get("id"),
                                           [d.get("field") for d in rdiffs[:5]]))

    return {
        "ok": not problems,
        "problems": problems,
        "counts": counts,
        "categories": counts["categories"],
        "categories_synthetic": counts["categories_synthetic"],
        "categories_real": counts["categories_real"],
        "holdout": {"inputs": counts["holdout"],
                    "differential": counts["differential_holdout"]},
        "real_repo": counts["real_repo_detail"],
        "recomputed": bool(recompute),
        "real_recomputed": bool(recompute and work_dir is not None),
        "reference_version": meta.get("reference_version"),
    }
