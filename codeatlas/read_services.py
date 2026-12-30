"""Bounded local read services over immutable partitions.

These services never decode the full snapshot, never call get_snapshot_raw and
never touch the current worktree for historical snapshots.
"""
from __future__ import annotations

import bisect
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from . import partitions, source_blocks
from .source_blocks import (READ_MAX_BYTES, READ_MAX_LINES, REGEX_LINE_LIMIT,
                            BlockSource, blocks_present, load_meta)


# ---------------------------------------------------------------------------
# Snapshot and path resolution
# ---------------------------------------------------------------------------

def _validate_limit(value, name="limit", low=1, high=100):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{name} must be an integer in {low}..{high}")


def _validate_offset(value):
    if type(value) is not int or value < 0 or value >= 2**63:
        raise ValueError("offset must be a nonnegative SQLite integer")


def resolve_snapshot(db, store, snapshot_id: Optional[str]) -> str:
    if snapshot_id is None:
        row = db.execute("SELECT current_snapshot_id FROM project_state WHERE project_id=?",
                         (store.project_id,)).fetchone()
        sid = row[0] if row else None
    else:
        if not isinstance(snapshot_id, str) or not snapshot_id:
            raise ValueError("snapshot_id must be nonempty text")
        sid = snapshot_id
    if not sid:
        raise ValueError("snapshot not indexed; rebuild before querying")
    exists = db.execute("SELECT 1 FROM snapshots WHERE id=? AND project_id=?",
                        (sid, store.project_id)).fetchone()
    if not exists:
        raise ValueError("snapshot not found for this project")
    return sid


def _scope_clause(scope: str) -> Tuple[str, List[Any]]:
    if scope is None:
        scope = ""
    if not isinstance(scope, str):
        raise ValueError("scope must be text")
    scope = scope.replace("\\", "/")
    while scope.startswith("./"):
        scope = scope[2:]
    scope = scope.strip("/")
    if not scope:
        return "", []
    prefix = scope + "/"
    return " AND (s.value=? OR (s.value>=? AND s.value<?))", [scope, prefix, prefix + "\U0010ffff"]


def _version_key(db, sid: str) -> Optional[int]:
    return partitions.lookup(db, sid)


def _path_rows_sql(scope: str):
    clause, args = _scope_clause(scope)
    sql = f"""SELECT s.value AS path, p.id AS part
              FROM ca_files f
              JOIN ca_partition p ON p.id=f.part
              JOIN ca_string s ON s.id=p.path
              JOIN ca_node n ON n.part=f.part AND n.kind=?
              WHERE f.sid=?{clause}
              GROUP BY p.id
              ORDER BY s.value"""
    return sql, args


def _all_path_rows(db, sid: str, scope: str):
    version = _version_key(db, sid)
    if version is None:
        return []
    file_kind = partitions.lookup(db, "file")
    if file_kind is None:
        return []
    sql, args = _path_rows_sql(scope)
    return db.execute(sql, (file_kind, version, *args)).fetchall()


def iter_indexed_paths_generator(store, snapshot_id=None, scope=""):
    conn = store._connect()
    cursor = None
    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        sid = resolve_snapshot(conn, store, snapshot_id)
        version = _version_key(conn, sid)
        if version is None:
            return
        file_kind = partitions.lookup(conn, "file")
        if file_kind is None:
            return
        sql, args = _path_rows_sql(scope)
        cursor = conn.execute(sql, (file_kind, version, *args))
        while True:
            rows = cursor.fetchmany(256)
            if not rows:
                break
            for row in rows:
                yield row[0]
        cursor.close()
        cursor = None
        conn.execute("ROLLBACK")
    finally:
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                pass
        try:
            conn.close()
        except Exception:
            pass


def resolve_indexed_part(db, sid: str, path: str) -> Tuple[str, int]:
    """Resolve exact path or unique complete suffix; return (canonical, part)."""
    if not isinstance(path, str) or not path:
        raise ValueError("path must be nonempty text")
    norm = path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if norm.startswith("/") or ".." in norm.split("/"):
        raise ValueError("path must be repository-relative")
    version = _version_key(db, sid)
    if version is None:
        raise ValueError("snapshot not indexed; rebuild before querying")
    file_kind = partitions.lookup(db, "file")
    rows = db.execute("""SELECT s.value, p.id FROM ca_files f
                         JOIN ca_partition p ON p.id=f.part
                         JOIN ca_string s ON s.id=p.path
                         JOIN ca_node n ON n.part=f.part AND n.kind=?
                         WHERE f.sid=? AND s.value=?""", (file_kind, version, norm)).fetchall()
    if len(rows) == 1:
        return rows[0][0], rows[0][1]
    if len(rows) > 1:
        raise ValueError("路径不唯一，候选路径: " + ", ".join(sorted(r[0] for r in rows[:8])))
    suffix = "/" + norm
    matches = []
    sql, args = _path_rows_sql("")
    for row in db.execute(sql, (file_kind, version, *args)):
        value = row[0]
        if value == norm or value.endswith(suffix):
            matches.append(row)
            if len(matches) > 8:
                break
    if len(matches) == 1:
        return matches[0][0], matches[0][1]
    if len(matches) > 1:
        raise ValueError("路径不唯一，候选路径: " + ", ".join(sorted(r[0] for r in matches[:8])))
    raise ValueError(f"路径未找到或不在已索引范围: {path}")


# ---------------------------------------------------------------------------
# Line reading
# ---------------------------------------------------------------------------

class _ByteCursor:
    """Reads logical lines sequentially from chunked blocks with bounded memory."""

    def __init__(self, db, part: int, meta: Dict[str, Any], offset: int,
                 bs: Optional[BlockSource] = None):
        self.db = db
        self.meta = meta
        self.bs = bs if bs is not None else BlockSource(db, part, meta)
        self.starts = self.bs.starts
        self.offset = max(0, min(int(offset), self.bs.total_bytes))
        self.idx = max(0, bisect.bisect_right(self.starts, self.offset) - 1) if self.starts else 0
        self.raw = self._block(self.idx) if self.idx < len(self.starts) else b""

    def _block(self, idx: int) -> bytes:
        return self.bs._block(idx)

    def _reposition(self, offset: int) -> None:
        self.offset = max(0, min(int(offset), self.bs.total_bytes))
        self.idx = max(0, bisect.bisect_right(self.starts, self.offset) - 1) if self.starts else 0
        self.raw = self._block(self.idx) if self.idx < len(self.starts) else b""

    def _ensure(self) -> bool:
        while self.idx < len(self.starts):
            rel = self.offset - self.starts[self.idx]
            if rel < len(self.raw):
                return True
            self.idx += 1
            if self.idx < len(self.starts):
                self.offset = max(self.offset, self.starts[self.idx])
                self.raw = self._block(self.idx)
            else:
                self.offset = self.bs.total_bytes
                self.raw = b""
        return False

    def read_line(self, max_bytes: int) -> Tuple[Optional[bytes], bool, int]:
        """Read one logical line; returns (bytes|None, truncated, consumed)."""
        start_offset = self.offset
        out = bytearray()
        while True:
            if not self._ensure():
                if not out and start_offset == self.offset:
                    return None, False, 0
                return self._trim_utf8(out, start_offset), False, self.offset - start_offset
            raw = self.raw
            rel = self.offset - self.starts[self.idx]
            seg = raw[rel:]
            nl = seg.find(b"\n")
            cr = seg.find(b"\r")
            cands = [x for x in (nl, cr) if x >= 0]
            cut = min(cands) if cands else -1
            take = len(seg) if cut < 0 else cut
            if len(out) + take > max_bytes:
                allowed = max_bytes - len(out)
                if allowed > 0:
                    out.extend(seg[:allowed])
                self.offset += allowed
                return self._trim_utf8(out, start_offset), True, self.offset - start_offset
            out.extend(seg[:take])
            self.offset += take
            if cut >= 0:
                # Consume CR/LF sequence, including a CRLF split across blocks.
                b = seg[cut]
                if b == 13:
                    if cut + 1 < len(seg) and seg[cut + 1] == 10:
                        self.offset += 2
                    elif cut + 1 == len(seg) and self.idx + 1 < len(self.starts):
                        nxt = self._block(self.idx + 1)
                        if nxt.startswith(b"\n"):
                            self.offset += 2
                        else:
                            self.offset += 1
                    else:
                        self.offset += 1
                else:
                    self.offset += 1
                return self._trim_utf8(out, start_offset), False, self.offset - start_offset
            # Advance to the next block on the following _ensure() call.

    def _trim_utf8(self, out: bytearray, start_offset: int) -> bytes:
        raw = bytes(out)
        # Trim an incomplete trailing UTF-8 sequence and rewind the cursor.
        cut = len(raw)
        if cut:
            # Determine how many trailing bytes belong to an incomplete lead.
            i = cut - 1
            while i >= 0 and cut - i < 4 and (raw[i] & 0xC0) == 0x80:
                i -= 1
            if i >= 0:
                lead = raw[i]
                need = 1 if lead < 0x80 else 2 if lead < 0xE0 else 3 if lead < 0xF0 else 4
                available = cut - i
                if available < need:
                    cut = i
        if cut < len(raw):
            self._reposition(start_offset + cut)
            return raw[:cut]
        return raw


def _trim_text_by_bytes(text: str, budget: int) -> Tuple[str, int]:
    """Cut ``text`` to at most ``budget`` UTF-8 bytes; return (text, bytes_used)."""
    if budget <= 0:
        return "", 0
    raw = text.encode("utf8")
    if len(raw) <= budget:
        return text, len(raw)
    return raw[:budget].decode("utf8", errors="ignore"), len(raw[:budget].decode("utf8", errors="ignore").encode("utf8"))


def _decode_texts(db, ids) -> Dict[int, Any]:
    ids = sorted({i for i in ids if isinstance(i, int) and i > 0})
    if not ids:
        return {}
    out = {}
    for start in range(0, len(ids), 512):
        chunk = ids[start:start + 512]
        placeholders = ",".join("?" * len(chunk))
        for row in db.execute(f"SELECT id,value FROM ca_string WHERE id IN ({placeholders})", chunk):
            out[row[0]] = row[1]
    return out


def _line_annotations(db, part: int, lo: int, hi: int) -> Dict[int, List[Dict[str, Any]]]:
    rows = db.execute("""SELECT o.id,o.kind,o.line,o.col,o.label,o.shape,o.guards,o.strength,o.caller
                         FROM ca_operation o
                         WHERE o.part=? AND o.line>=? AND o.line<=?
                         ORDER BY o.line,o.col,o.id LIMIT 4000""", (part, lo, hi)).fetchall()
    ids = []
    for row in rows:
        ids.extend([row[0], row[1], row[4], row[5], row[7], row[8]])
    texts = _decode_texts(db, ids)
    out: Dict[int, List[Dict[str, Any]]] = {}
    for row in rows:
        try:
            guards = json.loads(texts.get(row[6]) or "[]") if row[6] else []
        except (TypeError, ValueError, AttributeError):
            guards = []
        out.setdefault(row[2], []).append({
            "id": texts.get(row[0]), "caller": texts.get(row[8]),
            "kind": texts.get(row[1]), "line": row[2], "col": row[3],
            "label": texts.get(row[4]), "shape": texts.get(row[5]),
            "strength": texts.get(row[7]), "guards": guards,
        })
    return out


def read_indexed_lines_impl(store, path: str, start, end, *, snapshot_id=None,
                            annotate: bool = False) -> Dict[str, Any]:
    if not isinstance(path, str) or not path:
        raise ValueError("path must be nonempty text")
    if type(annotate) is not bool:
        raise ValueError("annotate must be a boolean")
    continue_cursor = None
    if isinstance(start, dict):
        if set(start) - {"line", "byte"} or "line" not in start:
            raise ValueError("invalid line cursor")
        continue_cursor = start
        if type(end) is not int or isinstance(end, bool):
            raise ValueError("end must be an integer line number")
        start_line = start["line"]
        start_byte = start.get("byte", 0)
        if type(start_line) is not int or isinstance(start_line, bool) or start_line < 1:
            raise ValueError("start line must be an integer >= 1")
        if type(start_byte) is not int or isinstance(start_byte, bool) or start_byte < 0:
            raise ValueError("cursor byte offset must be a nonnegative integer")
    else:
        if type(start) is not int or isinstance(start, bool) or start < 1:
            raise ValueError("start must be an integer >= 1")
        if type(end) is not int or isinstance(end, bool) or end < 1:
            raise ValueError("end must be an integer >= 1")
        if end < start:
            raise ValueError("end must be >= start")
        start_line, start_byte = start, 0
    conn = store._connect()
    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        sid = resolve_snapshot(conn, store, snapshot_id)
        canonical, part = resolve_indexed_part(conn, sid, path)
        use_blocks = blocks_present(conn, part)
        meta = load_meta(conn, part) if use_blocks else None
        if use_blocks and meta is not None:
            total_lines = int(meta.get("total_lines") or 0)
            storage = "chunked"
        else:
            row = conn.execute("SELECT source FROM ca_partition WHERE id=?", (part,)).fetchone()
            if row is None or row[0] is None:
                raise ValueError("source is not available for this partition; republish required")
            raw_blob = zlib.decompress(row[0])
            small_lines = [x.decode("utf8", errors="replace") for x in raw_blob.splitlines()]
            # Keep raw byte lines for exact cursor offsets on the single-blob path.
            small_byte_lines = raw_blob.splitlines()
            total_lines = len(small_lines)
            storage = "single_blob"
        if start_line > total_lines:
            if continue_cursor is not None:
                raise ValueError("cursor line exceeds file line count")
            result = {"snapshot": sid, "path": canonical, "total_lines": total_lines,
                      "lines": [], "more": False, "next": None, "storage": storage}
            return result
        if continue_cursor is not None and start_byte:
            if use_blocks and meta is not None:
                _bs = BlockSource(conn, part, meta)
                _ls = _bs.line_start_offset(start_line)
                _ns = (_bs.line_start_offset(start_line + 1)
                       if start_line < total_lines else _bs.total_bytes)
                _tail = _bs.read_range(max(_ls, _ns - 2), _ns) if _ns > _ls else b""
                if _tail.endswith(b"\r\n"):
                    _term = 2
                elif _tail.endswith((b"\r", b"\n")):
                    _term = 1
                else:
                    _term = 0
                _content_len = max(0, _ns - _ls - _term)
            else:
                _content_len = len(small_byte_lines[start_line - 1])
            if start_byte > _content_len:
                raise ValueError("cursor byte offset exceeds line length")
        if end < start_line:
            raise ValueError("end must be >= start line")
        requested_end = end
        max_lines = READ_MAX_LINES
        budget = READ_MAX_BYTES
        items: List[Dict[str, Any]] = []
        more = False
        next_cursor: Any = None
        cursor = None
        if use_blocks and meta is not None:
            try:
                line_off = BlockSource(conn, part, meta).line_start_offset(start_line)
            except IndexError:
                line_off = 0
            cursor = _ByteCursor(conn, part, meta, line_off + start_byte)
        line_no = start_line
        first_item = True
        while (line_no <= total_lines and line_no <= requested_end
               and len(items) < max_lines):
            if budget <= 0:
                more = True
                next_cursor = line_no
                break
            offset_in_line = start_byte if first_item else 0
            if cursor is not None:
                raw, truncated, consumed = cursor.read_line(budget)
                if raw is None:
                    break
                text = raw.decode("utf8", errors="replace")
                used = len(raw)
            else:
                if start_byte and first_item:
                    raw_full = small_byte_lines[line_no - 1]
                    raw = raw_full[start_byte:]
                else:
                    raw = small_byte_lines[line_no - 1]
                text, used = _trim_text_by_bytes(raw.decode("utf8", errors="replace"), budget)
                # Character-accurate truncation: recompute bytes used.
                truncated = used < len(raw)
                if truncated:
                    # Cut at a valid UTF-8 boundary.
                    text, used = _trim_text_by_bytes(raw.decode("utf8", errors="replace"), budget)
            item: Dict[str, Any] = {"line": line_no, "text": text}
            if first_item and start_byte:
                item["continued_from_byte"] = start_byte
            if truncated:
                item["truncated"] = True
                next_byte = offset_in_line + used
                item["truncated_at_byte"] = next_byte
                items.append(item)
                budget -= used
                more = True
                next_cursor = {"line": line_no, "byte": next_byte}
                first_item = False
                break
            items.append(item)
            budget -= used
            line_no += 1
            start_byte = 0
            first_item = False
        # Determine more/next when loop ended normally without a long-line cursor.
        if not more and next_cursor is None:
            if line_no <= total_lines and line_no <= requested_end:
                more = True
                next_cursor = line_no
        if not more:
            # Line-count/range cap: requested end beyond 200-line window or byte budget.
            if items and line_no <= total_lines and line_no <= requested_end:
                more = True
                next_cursor = line_no
        if annotate and items:
            lo = min(i["line"] for i in items)
            hi = max(i["line"] for i in items)
            marks = _line_annotations(conn, part, lo, hi)
            for item in items:
                item["operations"] = marks.get(item["line"], [])
        conn.execute("ROLLBACK")
        return {"snapshot": sid, "path": canonical, "total_lines": total_lines,
                "lines": items, "more": more, "next": next_cursor,
                "storage": storage}
    finally:
        try:
            conn.close()
        except Exception:
            pass


def read_line_window(db, part: int, lo: int, hi: int, *,
                     max_line_bytes: int = 1 << 20,
                     block_cache: Optional[Dict[int, bytes]] = None) -> Dict[int, str]:
    """Return bounded line texts for [lo,hi] from blocks or a legacy blob."""
    if hi < lo:
        return {}
    if blocks_present(db, part):
        meta = load_meta(db, part)
        total = int((meta or {}).get("total_lines") or 0)
        hi = min(hi, total)
        lo = max(1, lo)
        if lo > hi:
            return {}
        bs = BlockSource(db, part, meta, cache=block_cache)
        offset = bs.line_start_offset(lo)
        cursor = _ByteCursor(db, part, meta, offset, bs=bs)
        out: Dict[int, str] = {}
        line_no = lo
        while line_no <= hi:
            raw, truncated, _used = cursor.read_line(max_line_bytes)
            if raw is None:
                break
            out[line_no] = raw.decode("utf8", errors="replace")
            line_no += 1
            if truncated:
                break
        return out
    row = db.execute("SELECT source FROM ca_partition WHERE id=?", (part,)).fetchone()
    if row is None or row[0] is None:
        return {}
    raw_lines = zlib.decompress(row[0]).splitlines()
    return {n: raw_lines[n - 1][:max_line_bytes].decode("utf8", errors="replace")
            for n in range(max(1, lo), min(hi, len(raw_lines)) + 1)}


# ---------------------------------------------------------------------------
# Text search
# ---------------------------------------------------------------------------

def _clip_line(line: str, start_char: int, end_char: int, limit: int = 512) -> str:
    if len(line) <= limit:
        return line
    lo = max(0, start_char - limit // 3)
    hi = min(len(line), lo + limit)
    return line[lo:hi]


REGEX_TIME_BUDGET_MS = 2000
# Match against the full logical line inside the isolated worker. Partition
# the resulting matches, never the regex input, at the first page boundary.
REGEX_CONTINUATION_LIMIT = 2 * REGEX_LINE_LIMIT


def _validate_search_cursor(cursor):
    if cursor is None:
        return None
    if (not isinstance(cursor, dict)
            or set(cursor) - {"path", "line", "byte", "char"} or "path" not in cursor):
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


def _write_progress(path: Optional[str], payload: Dict[str, Any]) -> None:
    if not path:
        return
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf8") as fh:
            json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
    except Exception:
        pass


def _read_progress(path: Optional[str]) -> Dict[str, Any]:
    if not path:
        return {}
    try:
        with open(path, "r", encoding="utf8") as fh:
            value = json.load(fh)
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def _line_matches(line: str, pattern: str, mode: str, rx):
    """Lazily yield match spans for one line; never materialises all matches."""
    if mode == "literal":
        pos = 0
        plen = len(pattern)
        while True:
            at = line.find(pattern, pos)
            if at < 0:
                return
            yield at, at + plen
            pos = at + max(1, plen)
    else:
        for match in rx.finditer(line):
            yield match.start(), match.end()


# ---------------------------------------------------------------------------
# Default first-layer literal acceleration over chunked source
# ---------------------------------------------------------------------------

# Patterns above this many UTF-8 bytes fall back to the historical line
# scanner.  Ordinary literals are far smaller; the cap bounds overlap state
# independently of file size.
LITERAL_FAST_MAX_BYTES = 64 * 1024


def _fast_literal_needle(pattern: str) -> Optional[bytes]:
    """Return UTF-8 bytes only for patterns safe to prefilter in raw bytes."""
    if not pattern or "\r" in pattern or "\n" in pattern or "\ufffd" in pattern:
        return None
    try:
        needle = pattern.encode("utf8")
    except UnicodeEncodeError:
        return None
    if not needle or len(needle) > LITERAL_FAST_MAX_BYTES:
        return None
    return needle


def _decode_fast_literal_line(raw: bytes) -> str:
    return raw.decode("utf8", errors="replace")


def _fast_line_start(bs: BlockSource, starts: List[int], offset: int) -> int:
    """Absolute byte offset of the logical line containing ``offset``."""
    idx = bisect.bisect_right(starts, offset) - 1
    if idx < 0:
        idx = 0
    while idx >= 0:
        block_start = starts[idx]
        raw = bs._block(idx)
        rel = offset - block_start
        if rel > len(raw):
            rel = len(raw)
        if rel > 0:
            pos = max(raw.rfind(b"\r", 0, rel), raw.rfind(b"\n", 0, rel))
            if pos >= 0:
                return block_start + pos + 1
        offset = block_start
        idx -= 1
    return 0


def _fast_line_end(bs: BlockSource, starts: List[int], total: int,
                   line_start: int, search_from: int,
                   window: int) -> Tuple[bool, Optional[int]]:
    """Return (too_long, line_end) for the line starting at ``line_start``."""
    idx = bisect.bisect_right(starts, search_from) - 1
    if idx < 0:
        idx = 0
    pos = search_from
    while pos < total and idx < len(starts):
        block_start = starts[idx]
        raw = bs._block(idx)
        rel = pos - block_start
        if rel < 0:
            rel = 0
        cr = raw.find(b"\r", rel)
        lf = raw.find(b"\n", rel)
        if cr >= 0 and (lf < 0 or cr < lf):
            end = block_start + cr
        elif lf >= 0:
            end = block_start + lf
        else:
            end = -1
        if end >= 0:
            if end - line_start > window:
                return True, None
            return False, end
        block_end = block_start + len(raw)
        if block_end > total:
            block_end = total
        if block_end - line_start > window:
            return True, None
        pos = block_end
        idx += 1
    if total - line_start > window:
        return True, None
    return False, total


def _fast_read_range(bs: BlockSource, start: int, end: int) -> bytes:
    if end <= start:
        return b""
    return bs.read_range(start, end, max_bytes=end - start)


def _fast_next_occurrence(bs: BlockSource, starts: List[int], total: int,
                          start_pos: int, needle: bytes) -> Optional[int]:
    """Find the first raw needle occurrence at or after ``start_pos``."""
    if start_pos >= total or not starts:
        return None
    needle_len = len(needle)
    idx = bisect.bisect_right(starts, start_pos) - 1
    if idx < 0:
        idx = 0
    raw = bs._block(idx)
    block_start = starts[idx]
    rel = start_pos - block_start
    if rel < 0:
        rel = 0
    if rel < len(raw):
        found = raw.find(needle, rel)
        if found >= 0:
            return block_start + found
    if needle_len == 1 or raw.endswith((b"\r", b"\n")):
        carry = b""
    elif len(raw) - rel >= needle_len - 1:
        carry = raw[-(needle_len - 1):]
    else:
        carry = raw[rel:]
    idx += 1
    while idx < len(starts):
        raw = bs._block(idx)
        block_start = starts[idx]
        if needle_len == 1:
            found = raw.find(needle)
            if found >= 0:
                return block_start + found
            idx += 1
            continue
        if carry:
            boundary = carry + raw[:needle_len - 1]
            found = boundary.find(needle)
            if 0 <= found < len(carry):
                return block_start - len(carry) + found
        found = raw.find(needle)
        if found >= 0:
            return block_start + found
        if raw.endswith((b"\r", b"\n")):
            carry = b""
        elif len(raw) >= needle_len - 1:
            carry = raw[-(needle_len - 1):]
        else:
            carry = (carry + raw)[-(needle_len - 1):]
        idx += 1
    return None


def _analyze_plain_span(bs: BlockSource, starts: List[int], total: int,
                        start: int, end: int, window: int):
    """Count logical lines and detect a >window line in [start, end).

    ``start`` and ``end`` are line boundaries (or ``end == total``).  Returns
    ``(complete_lines_before_long_or_all, long_info|None)`` without decoding or
    constructing per-line objects.
    """
    if end <= start:
        return 0, None
    lines = 0
    pending_len = 0
    line_start = start
    skip_lf = False
    pos = start
    idx = bisect.bisect_right(starts, start) - 1
    if idx < 0:
        idx = 0
    while pos < end and idx < len(starts):
        block_start = starts[idx]
        raw = bs._block(idx)
        raw_len = len(raw)
        block_end = block_start + raw_len
        seg_end = end if end < block_end else block_end
        lo = pos - block_start
        if lo < 0:
            lo = 0
        hi = seg_end - block_start
        if hi > raw_len:
            hi = raw_len
        if lo >= hi:
            pos = seg_end
            if seg_end >= block_end:
                idx += 1
            else:
                break
            continue
        if skip_lf:
            skip_lf = False
            if raw[lo] == 10:
                lo += 1
                line_start = block_start + lo
                pending_len = 0
            if lo >= hi:
                pos = seg_end
                if seg_end >= block_end:
                    idx += 1
                else:
                    break
                continue
        cr = raw.find(b"\r", lo, hi)
        lf = raw.find(b"\n", lo, hi)
        if cr < 0 and lf < 0:
            pending_len += hi - lo
            if pending_len > window:
                return lines, {"start": line_start}
        else:
            if cr < 0:
                first = lf
            elif lf < 0:
                first = cr
            else:
                first = cr if cr < lf else lf
            if pending_len + (first - lo) > window:
                return lines, {"start": line_start}
            if window < (hi - lo):
                # Blocks are normally far smaller than the literal window;
                # keep the scanner exact when a caller supplies a smaller
                # window (e.g. reduced-window unit tests).
                pos2 = first
                if raw[pos2] == 13 and pos2 + 1 < hi and raw[pos2 + 1] == 10:
                    pos2 += 2
                else:
                    pos2 += 1
                current_start = block_start + pos2
                internal_done = 0
                while pos2 < hi:
                    cr2 = raw.find(b"\r", pos2, hi)
                    lf2 = raw.find(b"\n", pos2, hi)
                    if cr2 < 0 and lf2 < 0:
                        break
                    if cr2 < 0:
                        term = lf2
                    elif lf2 < 0:
                        term = cr2
                    else:
                        term = cr2 if cr2 < lf2 else lf2
                    if (block_start + term) - current_start > window:
                        return lines + 1 + internal_done, {"start": current_start}
                    if raw[term] == 13 and term + 1 < hi and raw[term + 1] == 10:
                        pos2 = term + 2
                    else:
                        pos2 = term + 1
                    internal_done += 1
                    current_start = block_start + pos2
            ln = raw.rfind(b"\n", lo, hi)
            if cr < 0:
                # Dominant LF-only case: one bulk count and no CR scan.
                lines += raw.count(b"\n", lo, hi)
                last = ln
            else:
                term_count = (raw.count(b"\n", lo, hi) + raw.count(b"\r", lo, hi)
                              - raw.count(b"\r\n", lo, hi))
                lines += term_count
                lr = raw.rfind(b"\r", lo, hi)
                last = lr if lr > ln else ln
            if last == hi - 1 and raw[last] == 13:
                pending_len = 0
                line_start = block_start + last + 1
                skip_lf = True
            else:
                pending_len = hi - (last + 1)
                line_start = block_start + last + 1
        pos = seg_end
        if seg_end >= block_end:
            idx += 1
        else:
            break
    if end == total and pending_len > 0:
        if pending_len > window:
            return lines, {"start": line_start}
        lines += 1
    return lines, None


def _fast_scan_literal_partition(bs: BlockSource, path: str, pattern: str,
                                 needle: bytes, window: int, limit: int,
                                 offset: int, state: Dict[str, Any]):
    """Scan one chunked partition; delegate only on overlong logical lines."""
    starts = bs.starts
    total = bs.total_bytes
    scan_pos = 0
    start_line_no = 1
    examined = state["examined_lines"]
    examined_at_start = examined
    fast_candidates = 0
    hits = state["hits"]
    raw_index = state["raw_index"]
    while True:
        m = _fast_next_occurrence(bs, starts, total, scan_pos, needle)
        if m is None:
            lines, long_info = _analyze_plain_span(
                bs, starts, total, scan_pos, total, window)
            state["examined_lines"] = examined + lines
            if long_info is not None:
                return "fallback", start_line_no + lines, long_info["start"]
            if examined + lines - examined_at_start != bs.meta["total_lines"]:
                raise ValueError("source line count mismatch")
            return "done", None, None
        line_start = _fast_line_start(bs, starts, m)
        if line_start < scan_pos:
            line_start = scan_pos
        lines, long_info = _analyze_plain_span(
            bs, starts, total, scan_pos, line_start, window)
        if long_info is not None:
            state["examined_lines"] = examined + lines
            return "fallback", start_line_no + lines, long_info["start"]
        examined += lines
        line_no = start_line_no + lines
        too_long, line_end = _fast_line_end(bs, starts, total, line_start, m, window)
        if too_long:
            state["examined_lines"] = examined
            return "fallback", line_no, line_start
        line_text = _decode_fast_literal_line(
            _fast_read_range(bs, line_start, line_end))
        examined += 1
        state["examined_lines"] = examined
        for a, b in _line_matches(line_text, pattern, "literal", None):
            if raw_index < offset:
                raw_index += 1
                continue
            if raw_index >= offset + limit:
                state["raw_index"] = raw_index
                state["more"] = True
                return "stop", None, None
            prefix_bytes = len(line_text[:a].encode("utf8"))
            match_bytes = len(line_text[a:b].encode("utf8"))
            hits.append({
                "path": path, "line": line_no,
                "col": prefix_bytes + 1,
                "end_col": prefix_bytes + match_bytes + 1,
                "match": line_text[a:b],
                "text": _clip_line(line_text, a, b),
                "line_text_truncated": len(line_text) > 512,
                "match_start": a, "match_end": b,
            })
            raw_index += 1
        state["raw_index"] = raw_index
        fast_candidates += 1
        if line_end >= total:
            scan_pos = total
            start_line_no = line_no + 1
            continue
        first_term = _fast_read_range(bs, line_end, line_end + 1)
        term_len = 1
        if first_term == b"\r" and line_end + 1 < total:
            if _fast_read_range(bs, line_end + 1, line_end + 2) == b"\n":
                term_len = 2
        scan_pos = line_end + term_len
        start_line_no = line_no + 1
        # Dense candidate lines are cheaper for the historical per-line
        # scanner than for the per-candidate byte walker.  Hand the remainder
        # over at a line boundary; blocks already read stay in the shared
        # cache and counters are preserved.
        if (fast_candidates >= 32
                and fast_candidates * 2 >= examined - examined_at_start
                and scan_pos < total):
            return "fallback", start_line_no, scan_pos


def _search_core(store, pattern: str, *, snapshot_id=None, scope: str = "",
                 mode: str = "literal", limit: int = 18, offset: int = 0,
                 cursor=None, progress_path: Optional[str] = None,
                 budget_deadline: Optional[float] = None) -> Dict[str, Any]:
    rx = re.compile(pattern) if mode == "regex" else None
    stats: Dict[str, int] = {"decompressed_bytes": 0, "decompress_calls": 0,
                             "decompressed_blocks": 0, "metadata_bytes": 0,
                             "metadata_decompress_bytes": 0, "metadata_decompress_calls": 0}
    conn = store._connect()
    cur = None
    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        sid = resolve_snapshot(conn, store, snapshot_id)
        if progress_path:
            _write_progress(progress_path, {"snapshot": sid, "hits": [], "more": False,
                                             "examined_parts": 0, "examined_lines": 0,
                                             "reason_codes": []})
        version = _version_key(conn, sid)
        file_kind = partitions.lookup(conn, "file")
        examined_parts = 0
        examined_lines = 0
        hits: List[Dict[str, Any]] = []
        raw_index = 0
        more = False
        incomplete = False
        timed_out = False
        reasons: List[str] = []
        continuations: List[Dict[str, Any]] = []
        cursor_seen = cursor is None
        cursor_path = cursor["path"] if cursor else None
        cursor_line = cursor["line"] if cursor else 1
        cursor_byte = cursor["byte"] if cursor else 0
        cursor_char = cursor["char"] if cursor else 0
        literal_fast = (mode == "literal" and cursor is None
                        and progress_path is None and budget_deadline is None)
        fast_needle = _fast_literal_needle(pattern) if literal_fast else None
        if version is not None and file_kind is not None:
            sql, args = _path_rows_sql(scope)
            cur = conn.execute(sql, (file_kind, version, *args))
            for path, part in cur:
                if cursor is not None:
                    if path < cursor_path:
                        continue
                    if path > cursor_path and not cursor_seen:
                        raise ValueError("cursor path not found in search scope")
                start_line, start_byte = 1, 0
                cursor_mode = False
                if cursor is not None and path == cursor_path:
                    cursor_seen = True
                    start_line, start_byte = cursor_line, cursor_byte
                    cursor_mode = True
                window = REGEX_LINE_LIMIT
                if mode == "literal":
                    # Leave room for one new character beyond the overlap,
                    # including when the line consists of 4-byte code points.
                    window = max(window, 4 * len(pattern))
                else:
                    if start_byte or cursor_char:
                        raise ValueError("regex continuation must begin at the start of a line")
                    window = REGEX_CONTINUATION_LIMIT
                examined_parts += 1
                stop = False
                chunk_source = None
                fast_skip = False
                has_blocks = None
                if fast_needle is not None:
                    has_blocks = blocks_present(conn, part)
                    if has_blocks:
                        meta = load_meta(conn, part, stats=stats)
                        if meta is not None:
                            bs = BlockSource(conn, part, meta, stats=stats)
                            chunk_source = (bs, meta)
                            if int(meta.get("total_lines") or 0) > 0:
                                stats["metadata_bytes"] = (
                                    int(stats.get("metadata_bytes") or 0)
                                    + int(meta.get("total_bytes") or 0))
                                scan_state = {
                                    "hits": hits, "raw_index": raw_index,
                                    "more": more, "incomplete": incomplete,
                                    "reasons": reasons,
                                    "continuations": continuations,
                                    "examined_lines": examined_lines,
                                }
                                outcome, fb_line, fb_start = _fast_scan_literal_partition(
                                    bs, path, pattern, fast_needle, window,
                                    limit, offset, scan_state)
                                hits = scan_state["hits"]
                                raw_index = scan_state["raw_index"]
                                more = scan_state["more"]
                                incomplete = scan_state["incomplete"]
                                reasons = scan_state["reasons"]
                                continuations = scan_state["continuations"]
                                examined_lines = scan_state["examined_lines"]
                                if outcome == "done":
                                    fast_skip = True
                                elif outcome == "stop":
                                    stop = True
                                    fast_skip = True
                                else:
                                    start_line = fb_line
                                    start_byte = 0
                if fast_skip:
                    rec_iter = ()
                elif chunk_source is not None:
                    rec_iter = source_blocks.iter_source_line_chunks(
                        conn, part, start_line=start_line, start_byte=start_byte,
                        max_line_bytes=window, stats=stats,
                        _bs=chunk_source[0], _meta=chunk_source[1])
                else:
                    extra = {}
                    if has_blocks is not None:
                        extra["_has_blocks"] = has_blocks
                    rec_iter = source_blocks.iter_source_line_chunks(
                        conn, part, start_line=start_line, start_byte=start_byte,
                        max_line_bytes=window, stats=stats, **extra)
                for rec in rec_iter:
                    line_no = rec["line"]
                    line = rec["text"]
                    line_truncated = bool(rec["truncated"])
                    base_bytes = int(rec.get("start_byte") or 0)
                    base_char = cursor_char if cursor_mode else 0
                    examined_lines += 1
                    regex_split = None
                    if mode == "regex":
                        if line_truncated:
                            # Neither page can establish a correct match for
                            # regexes needing the unbounded remainder.
                            incomplete = True
                            for reason in ("line_too_long", "regex_line_limit"):
                                if reason not in reasons:
                                    reasons.append(reason)
                            if cursor_mode:
                                stop = True
                                break
                            continue
                        if len(line) > REGEX_LINE_LIMIT // 4:
                            if line.isascii():
                                if len(line) > REGEX_LINE_LIMIT:
                                    regex_split = REGEX_LINE_LIMIT
                            else:
                                encoded = line.encode("utf8")
                                if len(encoded) > REGEX_LINE_LIMIT:
                                    regex_split = len(encoded[:REGEX_LINE_LIMIT].decode("utf8", "ignore"))
                                del encoded
                        line_truncated = regex_split is not None and not cursor_mode
                    if line_truncated:
                        incomplete = True
                        if "line_too_long" not in reasons:
                            reasons.append("line_too_long")
                        # Regex continuations need the original line start
                        # for anchors and lookbehind. Literal continuations
                        # use the unmatched suffix calculated below.
                        gap = {"path": path, "line": line_no, "byte": 0, "char": 0}
                        if cursor_mode:
                            continuations = [gap]
                        else:
                            continuations.append(gap)
                    if progress_path and (examined_lines == 1 or line_truncated):
                        _write_progress(progress_path, {
                            "snapshot": sid, "hits": hits, "more": more,
                            "examined_parts": examined_parts,
                            "examined_lines": examined_lines,
                            "reason_codes": list(reasons),
                            "next_cursor": continuations[0] if continuations else None,
                            "decompressed_bytes": stats["decompressed_bytes"],
                            "decompress_calls": stats["decompress_calls"],
                            "decompressed_blocks": stats["decompressed_blocks"],
                            "metadata_bytes": stats["metadata_bytes"],
                            "metadata_decompress_bytes": stats["metadata_decompress_bytes"],
                            "metadata_decompress_calls": stats["metadata_decompress_calls"]})
                    last_match_end = 0
                    for a, b in _line_matches(line, pattern, mode, rx):
                        if regex_split is not None:
                            if not cursor_mode and b > regex_split:
                                break
                            if cursor_mode and b <= regex_split:
                                continue
                        if budget_deadline is not None and time.monotonic() > budget_deadline:
                            timed_out = True
                            incomplete = True
                            if "regex_timeout" not in reasons:
                                reasons.append("regex_timeout")
                            stop = True
                            break
                        if raw_index < offset:
                            last_match_end = b
                            raw_index += 1
                            continue
                        if raw_index >= offset + limit:
                            more = True
                            stop = True
                            break
                        last_match_end = b
                        prefix_bytes = base_bytes + len(line[:a].encode("utf8"))
                        match_bytes = len(line[a:b].encode("utf8"))
                        hit = {
                            "path": path, "line": line_no,
                            "col": prefix_bytes + 1, "end_col": prefix_bytes + match_bytes + 1,
                            "match": line[a:b],
                            "text": _clip_line(line, a, b),
                            "line_text_truncated": bool(line_truncated or base_char or len(line) > 512),
                            "match_start": base_char + a, "match_end": base_char + b,
                        }
                        if line_truncated or cursor_mode:
                            hit["line_truncated"] = True
                        hits.append(hit)
                        raw_index += 1
                        if progress_path:
                            _write_progress(progress_path, {
                                "snapshot": sid, "hits": hits, "more": more,
                                "examined_parts": examined_parts,
                                "examined_lines": examined_lines,
                                "reason_codes": list(reasons),
                                "next_cursor": continuations[0] if continuations else None,
                                "decompressed_bytes": stats["decompressed_bytes"],
                                "decompress_calls": stats["decompress_calls"],
                                "decompressed_blocks": stats["decompressed_blocks"],
                                "metadata_bytes": stats["metadata_bytes"],
                                "metadata_decompress_bytes": stats["metadata_decompress_bytes"],
                                "metadata_decompress_calls": stats["metadata_decompress_calls"]})
                    if line_truncated and mode == "literal":
                        resume = max(last_match_end, len(line) - len(pattern) + 1)
                        gap["char"] = base_char + resume
                        gap["byte"] = rec["next_byte"] - len(line[resume:].encode("utf8"))
                    if budget_deadline is not None and time.monotonic() > budget_deadline:
                        timed_out = True
                        incomplete = True
                        if "regex_timeout" not in reasons:
                            reasons.append("regex_timeout")
                        stop = True
                    if cursor_mode:
                        # A continuation scans only the specified line tail; the
                        # initial response already scanned subsequent lines.
                        stop = True
                    if stop or more:
                        break
                if more or stop or timed_out:
                    break
            if cursor is not None and not cursor_seen:
                raise ValueError("cursor path not found in search scope")
        complete = not (more or incomplete or timed_out)
        result: Dict[str, Any] = {
            "snapshot": sid, "pattern": pattern, "mode": mode, "scope": scope,
            "case_sensitive": True, "hits": hits, "limit": limit, "offset": offset,
            "more": more, "complete": complete,
            "next_offset": offset + limit if more else None,
            "total": raw_index if complete else None,
            "examined_parts": examined_parts, "examined_lines": examined_lines,
            "decompressed_bytes": stats["decompressed_bytes"],
            "decompress_calls": stats["decompress_calls"],
            "decompressed_blocks": stats["decompressed_blocks"],
            "metadata_bytes": stats["metadata_bytes"],
            "metadata_decompress_bytes": stats["metadata_decompress_bytes"],
            "metadata_decompress_calls": stats["metadata_decompress_calls"],
            "reason_codes": reasons,
        }
        if continuations:
            result["continuations"] = continuations
            result["next_cursor"] = continuations[0]
        if mode == "regex":
            result["time_budget_ms"] = REGEX_TIME_BUDGET_MS
        if timed_out:
            result["timed_out"] = True
        if progress_path:
            _write_progress(progress_path, result)
        if cur is not None:
            cur.close()
            cur = None
        conn.execute("ROLLBACK")
        return result
    finally:
        if cur is not None:
            try:
                cur.close()
            except Exception:
                pass
        try:
            conn.close()
        except Exception:
            pass

def _regex_worker_entry(payload: Dict[str, Any]) -> None:
    result_path = payload.get("result_path")
    progress_path = payload.get("progress_path")
    try:
        from .store import Store
        store = Store(payload["db"], payload["root"], payload.get("project_id") or "default",
                      read_only=True)
        deadline = time.monotonic() + float(payload.get("budget_ms") or 0) / 1000.0
        result = _search_core(
            store, payload["pattern"], snapshot_id=payload.get("snapshot_id"),
            scope=payload.get("scope") or "", mode="regex", limit=payload["limit"],
            offset=payload["offset"], cursor=payload.get("cursor"),
            progress_path=progress_path, budget_deadline=deadline)
        _write_progress(result_path, result)
    except BaseException as exc:
        _write_progress(result_path, {"__worker_error__": type(exc).__name__,
                                      "message": str(exc)[:500]})


def _regex_timeout_result(progress: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
    hits = list(progress.get("hits") or [])
    limit = int(payload["limit"])
    offset = int(payload["offset"])
    more = bool(progress.get("more") or len(hits) > limit)
    hits = hits[:limit]
    reasons = list(progress.get("reason_codes") or [])
    if "regex_timeout" not in reasons:
        reasons.append("regex_timeout")
    result = {
        "snapshot": progress.get("snapshot") or payload.get("snapshot_id"),
        "pattern": payload["pattern"], "mode": "regex", "scope": payload.get("scope") or "",
        "case_sensitive": True, "hits": hits, "limit": limit, "offset": offset,
        "more": more, "complete": False,
        "next_offset": offset + limit if more else None, "total": None,
        "examined_parts": progress.get("examined_parts", 0),
        "examined_lines": progress.get("examined_lines", 0),
        "decompressed_bytes": progress.get("decompressed_bytes", 0),
        "decompress_calls": progress.get("decompress_calls", 0),
        "decompressed_blocks": progress.get("decompressed_blocks", 0),
        "metadata_bytes": progress.get("metadata_bytes", 0),
        "metadata_decompress_bytes": progress.get("metadata_decompress_bytes", 0),
        "metadata_decompress_calls": progress.get("metadata_decompress_calls", 0),
        "reason_codes": reasons, "time_budget_ms": REGEX_TIME_BUDGET_MS, "timed_out": True,
    }
    if progress.get("next_cursor") is not None:
        result["next_cursor"] = progress["next_cursor"]
        result["continuations"] = [progress["next_cursor"]]
    return result


def _regex_worker_cli(payload_path: str) -> None:
    try:
        with open(payload_path, "r", encoding="utf8") as fh:
            payload = json.load(fh)
    except Exception:
        return
    _regex_worker_entry(payload)


def _search_regex_isolated(store, pattern: str, *, snapshot_id=None, scope: str = "",
                           limit: int = 18, offset: int = 0, cursor=None) -> Dict[str, Any]:
    budget_ms = REGEX_TIME_BUDGET_MS
    with tempfile.TemporaryDirectory(prefix="ca-regex-") as td:
        result_path = str(Path(td) / "result.json")
        progress_path = str(Path(td) / "progress.json")
        payload_path = str(Path(td) / "payload.json")
        payload = {
            "db": str(store.path), "root": str(store.root),
            "project_id": getattr(store, "project_id", "default"),
            "pattern": pattern, "snapshot_id": snapshot_id, "scope": scope,
            "limit": limit, "offset": offset, "cursor": cursor,
            "budget_ms": budget_ms, "result_path": result_path,
            "progress_path": progress_path,
        }
        with open(payload_path, "w", encoding="utf8") as fh:
            json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
        repo_root = str(Path(__file__).resolve().parents[1])
        code = ("import sys; sys.path.insert(0, sys.argv[1]); "
                "from codeatlas.read_services import _regex_worker_cli; "
                "_regex_worker_cli(sys.argv[2])")
        proc = subprocess.Popen([sys.executable, "-B", "-c", code, repo_root, payload_path],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
        try:
            proc.wait(timeout=budget_ms / 1000.0 + 0.6)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass
        finalized = _read_progress(result_path)
        if finalized:
            if "__worker_error__" in finalized:
                cls = ValueError if finalized.get("__worker_error__") == "ValueError" else RuntimeError
                raise cls(finalized.get("message") or "regex search worker failed")
            return finalized
        progress = _read_progress(progress_path)
        if not progress:
            progress = {"snapshot": snapshot_id, "hits": []}
        return _regex_timeout_result(progress, payload)

def search_indexed_text_impl(store, pattern: str, *, snapshot_id=None, scope: str = "",
                             mode: str = "literal", limit: int = 18, offset: int = 0,
                             cursor=None) -> Dict[str, Any]:
    if not isinstance(pattern, str) or not pattern:
        raise ValueError("pattern must be a nonempty string")
    if mode not in ("literal", "regex"):
        raise ValueError("mode must be 'literal' or 'regex'")
    _validate_limit(limit)
    _validate_offset(offset)
    if not isinstance(scope, str):
        raise ValueError("scope must be text")
    cursor = _validate_search_cursor(cursor)
    if mode == "regex":
        if len(pattern) > 2048:
            raise ValueError("regular expression is too long")
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"invalid regular expression: {exc}") from exc
        return _search_regex_isolated(store, pattern, snapshot_id=snapshot_id, scope=scope,
                                      limit=limit, offset=offset, cursor=cursor)
    return _search_core(store, pattern, snapshot_id=snapshot_id, scope=scope,
                        mode=mode, limit=limit, offset=offset, cursor=cursor)
