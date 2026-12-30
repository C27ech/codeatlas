"""Chunked, checksummed source storage for large files.

Small inputs keep the historical single compressed ``ca_partition.source``
blob.  Inputs above ``LARGE_THRESHOLD`` bytes are stored only once as ~128 KiB
compressed blocks plus a sparse line/byte checkpoint sidecar, so tail reads,
local line windows and streaming text search never decode a whole large file.
"""
from __future__ import annotations

import bisect
import hashlib
import json
import zlib
from typing import Any, Dict, Iterator, List, Optional, Tuple

LARGE_THRESHOLD = 1 << 20
BLOCK_TARGET = 128 << 10
CHECKPOINT_BYTES = 256 << 10
READ_MAX_LINES = 200
READ_MAX_BYTES = 64 << 10
REGEX_LINE_LIMIT = 8 << 20

META_SCHEMA = "ca-source-blocks-v1"


def _split_utf8_blocks(data: bytes) -> List[bytes]:
    n = len(data)
    blocks: List[bytes] = []
    pos = 0
    while pos < n:
        end = min(n, pos + BLOCK_TARGET)
        # Never split a UTF-8 sequence across blocks.
        if end < n:
            while end > pos and (data[end] & 0xC0) == 0x80:
                end -= 1
            if end == pos:
                end = min(n, pos + BLOCK_TARGET)
        blocks.append(data[pos:end])
        pos = end
    return blocks


def _newline_stats(data: bytes) -> Tuple[int, bool]:
    """Return (total logical lines, has_lone_cr) for Python splitlines semantics."""
    if not data:
        return 0, False
    cr = data.count(b"\r")
    crlf = data.count(b"\r\n")
    lone_cr = cr > crlf
    if not lone_cr:
        nl = data.count(b"\n")
        total = nl + (0 if data.endswith(b"\n") else 1)
        return total, False
    # Rare lone-CR files: generic streaming scan (still linear, no line list).
    total = 0
    i = 0
    n = len(data)
    while i < n:
        j = data.find(b"\n", i)
        k = data.find(b"\r", i)
        cand = [x for x in (j, k) if x >= 0]
        if not cand:
            total += 1
            break
        end = min(cand)
        total += 1
        if data[end:end + 2] == b"\r\n":
            i = end + 2
        else:
            i = end + 1
        if i == n:
            break
    return total, True


def _checkpoints_fast(data: bytes) -> List[List[int]]:
    """Sparse checkpoints every ~256 KiB as [line_number, byte_offset]."""
    checkpoints = [[1, 0]]
    if not data:
        return checkpoints
    pos = 0
    line_no = 1
    n = len(data)
    while True:
        target = pos + CHECKPOINT_BYTES
        if target >= n:
            break
        nl = data.find(b"\n", target)
        if nl < 0:
            break
        start = nl + 1
        if start >= n:
            break
        line_no += data.count(b"\n", pos, start)
        checkpoints.append([line_no, start])
        pos = start
    return checkpoints


def _checkpoints_generic(data: bytes) -> List[List[int]]:
    checkpoints = [[1, 0]]
    n = len(data)
    i = 0
    line_no = 1
    next_target = CHECKPOINT_BYTES
    while i < n:
        j = data.find(b"\n", i)
        k = data.find(b"\r", i)
        cand = [x for x in (j, k) if x >= 0]
        if not cand:
            break
        end = min(cand)
        step = 2 if data[end:end + 2] == b"\r\n" else 1
        start = end + step
        if start >= n:
            break
        line_no += 1
        if start >= next_target:
            checkpoints.append([line_no, start])
            next_target = start + CHECKPOINT_BYTES
        i = start
    return checkpoints


def prepare_source(text: str) -> Optional[Dict[str, Any]]:
    """Return block metadata if ``text`` should use chunked storage."""
    data = text.encode("utf8")
    if len(data) <= LARGE_THRESHOLD:
        return None
    total_lines, lone_cr = _newline_stats(data)
    checkpoints = _checkpoints_generic(data) if lone_cr else _checkpoints_fast(data)
    blocks = _split_utf8_blocks(data)
    starts = []
    off = 0
    for b in blocks:
        starts.append(off)
        off += len(b)
    return {"data": data, "blocks": blocks, "starts": starts,
            "meta": {"v": META_SCHEMA, "total_bytes": len(data),
                     "total_lines": total_lines, "block_size": BLOCK_TARGET,
                     "starts": starts, "checkpoints": checkpoints,
                     "lone_cr": bool(lone_cr)}}


def store_source_blocks(db, part: int, text: str) -> bool:
    """Store chunked source for ``part``.  Returns True when chunking was used."""
    prepared = prepare_source(text)
    if prepared is None:
        return False
    meta = json.dumps(prepared["meta"], ensure_ascii=False,
                      separators=(",", ":")).encode("utf8")
    db.execute("INSERT OR REPLACE INTO ca_source_meta(part,meta) VALUES(?,?)",
               (part, zlib.compress(meta, 6)))
    rows = []
    for idx, block in enumerate(prepared["blocks"]):
        start = prepared["starts"][idx]
        end = start + len(block)
        digest = hashlib.sha256(block).digest()
        rows.append((part, idx, start, end, digest, zlib.compress(block, 3)))
    db.executemany(
        "INSERT OR REPLACE INTO ca_source_block(part,block,start_byte,end_byte,digest,payload) "
        "VALUES(?,?,?,?,?,?)", rows)
    return True


def blocks_present(db, part: int) -> bool:
    try:
        return db.execute("SELECT 1 FROM ca_source_meta WHERE part=?", (part,)).fetchone() is not None
    except Exception:
        return False


def load_meta(db, part: int, stats: Optional[Dict[str, int]] = None) -> Optional[Dict[str, Any]]:
    row = db.execute("SELECT meta FROM ca_source_meta WHERE part=?", (part,)).fetchone()
    if row is None:
        return None
    data = row[0]
    if isinstance(data, bytes):
        data = zlib.decompress(data)
        if stats is not None:
            stats["metadata_decompress_bytes"] = int(stats.get("metadata_decompress_bytes") or 0) + len(data)
            stats["metadata_decompress_calls"] = int(stats.get("metadata_decompress_calls") or 0) + 1
    meta = json.loads(data.decode("utf8"))
    _validate_layout(db, part, meta)
    return meta


def _validate_layout(db, part: int, meta: Dict[str, Any]) -> None:
    """Check the sparse directory before trusting it to skip any source."""
    if not isinstance(meta, dict) or meta.get("v") != META_SCHEMA:
        raise ValueError("unsupported source metadata")
    starts = meta.get("starts")
    size, lines = meta.get("total_bytes"), meta.get("total_lines")
    if (type(size) is not int or type(lines) is not int or not 0 < lines <= size
            or not isinstance(starts, list) or not starts or starts[0] != 0):
        raise ValueError("invalid source block metadata")
    # One indexed lookup, even for a tail read. Compare the independent last
    # block, so a shortened directory cannot make a partial scan look complete.
    last = db.execute("SELECT block,end_byte FROM ca_source_block WHERE part=? "
                      "ORDER BY block DESC LIMIT 1", (part,)).fetchone()
    if last is None or last[0] < len(starts) - 1:
        raise ValueError("source block missing")
    if last[0] != len(starts) - 1 or last[1] != size:
        raise ValueError("source block range mismatch")
    prev = -1
    for offset in starts:
        if type(offset) is not int or not prev < offset < size:
            raise ValueError("invalid source block offset")
        prev = offset


def _block_bytes(db, part: int, block: int, expected: Dict[str, Any]) -> bytes:
    row = db.execute(
        "SELECT start_byte,end_byte,digest,payload FROM ca_source_block WHERE part=? AND block=?",
        (part, block)).fetchone()
    if row is None:
        raise ValueError("source block missing")
    start, end, digest, payload = row
    raw = zlib.decompress(payload)
    if start != expected["start_byte"] or end != expected["end_byte"] or len(raw) != end - start:
        raise ValueError("source block range mismatch")
    if hashlib.sha256(raw).digest() != digest:
        raise ValueError("source block checksum mismatch")
    return raw


class BlockSource:
    """Bounded reader over chunked source for one partition."""

    def __init__(self, db, part: int, meta: Optional[Dict[str, Any]] = None,
                 cache: Optional[Dict[int, bytes]] = None,
                 stats: Optional[Dict[str, int]] = None):
        self.db = db
        self.part = part
        self.meta = meta if meta is not None else load_meta(db, part)
        if self.meta is None:
            raise ValueError("chunked source metadata missing")
        self.starts = list(self.meta.get("starts") or [])
        self.total_bytes = int(self.meta.get("total_bytes") or 0)
        self._cache: Dict[int, bytes] = cache if cache is not None else {}
        self.stats = stats

    def _block(self, idx: int) -> bytes:
        if idx not in self._cache:
            if not 0 <= idx < len(self.starts):
                raise ValueError("source block missing")
            end = self.starts[idx + 1] if idx + 1 < len(self.starts) else self.total_bytes
            raw = _block_bytes(self.db, self.part, idx,
                               {"start_byte": self.starts[idx], "end_byte": end})
            if self.stats is not None:
                self.stats["decompressed_bytes"] = int(self.stats.get("decompressed_bytes") or 0) + len(raw)
                self.stats["decompress_calls"] = int(self.stats.get("decompress_calls") or 0) + 1
                self.stats["decompressed_blocks"] = int(self.stats.get("decompressed_blocks") or 0) + 1
            self._cache[idx] = raw
        return self._cache[idx]

    def read_range(self, start: int, end: int, *, max_bytes: int = 1 << 20) -> bytes:
        """Read [start,end) across blocks with an optional safety cap."""
        if end <= start:
            return b""
        start = max(0, start)
        end = min(self.total_bytes, end)
        if end - start > max_bytes:
            end = start + max_bytes
        if not self.starts:
            return b""
        idx = bisect.bisect_right(self.starts, start) - 1
        idx = max(0, min(idx, len(self.starts) - 1))
        out = bytearray()
        cur = self.starts[idx]
        while idx < len(self.starts) and cur < end:
            raw = self._block(idx)
            block_start = self.starts[idx]
            a = max(start, block_start) - block_start
            b = min(end, block_start + len(raw)) - block_start
            if b > a:
                out.extend(raw[a:b])
            idx += 1
            cur = self.starts[idx] if idx < len(self.starts) else self.total_bytes
        return bytes(out)

    def line_start_offset(self, line: int) -> int:
        """Return byte offset of 1-based ``line`` using sparse checkpoints."""
        total = int(self.meta.get("total_lines") or 0)
        if line < 1 or line > total:
            raise IndexError(line)
        checkpoints = self.meta.get("checkpoints") or [[1, 0]]
        lines = [int(c[0]) for c in checkpoints]
        pos = bisect.bisect_right(lines, line) - 1
        pos = max(0, min(pos, len(checkpoints) - 1))
        cp_line, cp_off = int(checkpoints[pos][0]), int(checkpoints[pos][1])
        remaining = line - cp_line
        offset = cp_off
        if remaining == 0:
            return offset
        if not self.starts:
            return offset
        idx = max(0, bisect.bisect_right(self.starts, offset) - 1)
        while idx < len(self.starts):
            raw = self._block(idx)
            base = self.starts[idx]
            rel = max(0, offset - base)
            seg = raw[rel:]
            while remaining > 0:
                nl = seg.find(b"\n")
                cr = seg.find(b"\r")
                cands = [x for x in (nl, cr) if x >= 0]
                if not cands:
                    offset += len(seg)
                    break
                cut = min(cands)
                step = 1
                if seg[cut:cut + 2] == b"\r\n":
                    step = 2
                elif seg[cut] == 13:
                    # CR at block edge: peek next block/byte if any is LF.
                    if cut + 1 == len(seg):
                        nxt = self._block(idx + 1) if idx + 1 < len(self.starts) else b""
                        if nxt.startswith(b"\n"):
                            # Consume the LF in the next block as part of CRLF.
                            offset += cut + 2
                            remaining -= 1
                            seg = seg[cut + 2:]
                            if remaining == 0:
                                return offset
                            idx += 1
                            if idx >= len(self.starts):
                                return offset
                            raw = self._block(idx)
                            base = self.starts[idx]
                            seg = raw[offset - base:]
                            continue
                offset += cut + step
                remaining -= 1
                if remaining == 0:
                    return offset
                seg = seg[cut + step:]
            idx += 1
        raise IndexError(line)

def read_block_range(db, part: int, start: int, end: int) -> bytes:
    return BlockSource(db, part).read_range(start, end)


def _trim_partial_utf8(raw: bytes) -> bytes:
    cut = len(raw)
    if not cut:
        return raw
    i = cut - 1
    while i >= 0 and cut - i < 4 and (raw[i] & 0xC0) == 0x80:
        i -= 1
    if i >= 0:
        lead = raw[i]
        need = 1 if lead < 0x80 else 2 if lead < 0xE0 else 3 if lead < 0xF0 else 4
        if cut - i < need:
            cut = i
    return raw[:cut]


class _ChunkCursor:
    """Forward bounded reader over logical lines in chunked source."""

    def __init__(self, bs: BlockSource, offset: int):
        self.bs = bs
        self.starts = bs.starts
        self.offset = max(0, min(int(offset), bs.total_bytes))
        self.idx = (bisect.bisect_right(self.starts, self.offset) - 1) if self.starts else 0
        self.raw = self._block(self.idx) if self.idx < len(self.starts) else b""

    def _block(self, idx: int) -> bytes:
        return self.bs._block(idx)

    def _seek_block(self) -> bool:
        if self.idx >= len(self.starts):
            return False
        if self.offset > self.starts[self.idx] + len(self.raw):
            self.idx = bisect.bisect_right(self.starts, self.offset) - 1
            self.raw = self._block(self.idx) if 0 <= self.idx < len(self.starts) else b""
        return self.idx < len(self.starts)

    def read_chunk(self, max_bytes: int):
        """Return (bytes, truncated, next_offset, complete) or None at EOF."""
        start_offset = self.offset
        if self.offset >= self.bs.total_bytes:
            return None
        out = bytearray()
        while True:
            if not self._seek_block() or self.idx >= len(self.starts):
                if not out:
                    return None
                return bytes(out), False, self.offset, True
            raw = self.raw
            rel = self.offset - self.starts[self.idx]
            if rel >= len(raw):
                self.idx += 1
                if self.idx >= len(self.starts):
                    if not out:
                        return None
                    return bytes(out), False, self.offset, True
                self.raw = self._block(self.idx)
                continue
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
                trimmed = _trim_partial_utf8(bytes(out))
                if len(trimmed) < len(out):
                    self.offset -= len(out) - len(trimmed)
                return trimmed, True, self.offset, False
            out.extend(seg[:take])
            self.offset += take
            if cut >= 0:
                if seg[cut] == 13:
                    if cut + 1 < len(seg):
                        self.offset += 2 if seg[cut + 1] == 10 else 1
                    else:
                        # CR at the end of a block: peek the next block for LF.
                        nxt = self._block(self.idx + 1) if self.idx + 1 < len(self.starts) else b""
                        self.offset += 2 if nxt.startswith(b"\n") else 1
                else:
                    self.offset += 1
                return bytes(out), False, self.offset, True
            # No terminator in this block; continue into the next block.
            self.idx += 1
            if self.idx >= len(self.starts):
                return bytes(out), False, self.offset, True
            self.raw = self._block(self.idx)

    def skip_to_next_line(self) -> bool:
        """Discard the remainder of the current line; True when a line ended."""
        while True:
            got = self.read_chunk(8 << 20)
            if got is None:
                return False
            _raw, truncated, _off, complete = got
            if complete and not truncated:
                return True


def _iter_chunked_line_chunks(bs: BlockSource, meta: Dict[str, Any], *,
                              start_line: int, start_byte: int,
                              max_line_bytes: int) -> Iterator[Dict[str, Any]]:
    """Chunked-source implementation shared by the public iterator and search."""
    total = int(meta.get("total_lines") or 0)
    if total <= 0:
        return
    if start_line > total:
        raise ValueError("cursor line exceeds file line count")
    if start_line == 1 and start_byte == 0:
        line_start_off = 0
    else:
        line_start_off = bs.line_start_offset(start_line)
    if start_byte:
        next_start = (bs.line_start_offset(start_line + 1)
                      if start_line < total else bs.total_bytes)
        tail = bs.read_range(max(line_start_off, next_start - 2), next_start) if next_start > line_start_off else b""
        if tail.endswith(b"\r\n"):
            term = 2
        elif tail.endswith((b"\r", b"\n")):
            term = 1
        else:
            term = 0
        content_len = max(0, next_start - line_start_off - term)
        if start_byte > content_len:
            raise ValueError("cursor byte offset exceeds line length")
    cursor = _ChunkCursor(bs, line_start_off + start_byte)
    line_no = start_line
    while line_no <= total:
        chunk_start = cursor.offset
        got = cursor.read_chunk(max_line_bytes)
        if got is None:
            return
        raw, truncated, next_off, complete = got
        rec = {"line": line_no, "text": raw.decode("utf8", errors="replace"),
               "truncated": bool(truncated),
               "start_byte": max(0, chunk_start - line_start_off),
               "next_byte": (next_off - line_start_off) if truncated else None,
               "line_complete": bool(complete and not truncated)}
        yield rec
        if truncated:
            cursor.skip_to_next_line()
            line_no += 1
            line_start_off = cursor.offset
            continue
        line_no += 1
        line_start_off = next_off
    if cursor.offset != bs.total_bytes:
        raise ValueError("source line count mismatch")


def iter_source_line_chunks(db, part: int, *, start_line: int = 1, start_byte: int = 0,
                            max_line_bytes: int = REGEX_LINE_LIMIT,
                            stats: Optional[Dict[str, int]] = None,
                            _bs: Optional[BlockSource] = None,
                            _meta: Optional[Dict[str, Any]] = None,
                            _has_blocks: Optional[bool] = None) -> Iterator[Dict[str, Any]]:
    """Yield bounded first chunks of logical lines, with continuation metadata.

    Each yielded mapping has line, text, truncated, next_byte (offset within the
    line where unscanned bytes begin) and line_complete.  When a chunk is
    truncated the iterator skips the remainder before yielding later lines;
    callers resume the tail by asking for ``start_line``/``start_byte``.

    ``_bs``/``_meta`` let an internal caller continue a chunked partition using
    an already-open reader and shared block cache/stats; metadata accounting is
    then the caller's responsibility.
    """
    if start_line < 1 or start_byte < 0:
        return
    if _bs is not None:
        yield from _iter_chunked_line_chunks(
            _bs, _meta if _meta is not None else _bs.meta,
            start_line=start_line, start_byte=start_byte,
            max_line_bytes=max_line_bytes)
        return
    has_blocks = blocks_present(db, part) if _has_blocks is None else bool(_has_blocks)
    if has_blocks:
        meta = load_meta(db, part, stats=stats)
        if meta is None:
            raise ValueError("source metadata missing for chunked partition; republish required")
        total = int(meta.get("total_lines") or 0)
        if total <= 0:
            return
        if start_line > total:
            raise ValueError("cursor line exceeds file line count")
        bs = BlockSource(db, part, meta, stats=stats)
        if stats is not None:
            stats["metadata_bytes"] = int(stats.get("metadata_bytes") or 0) + int(meta.get("total_bytes") or 0)
        yield from _iter_chunked_line_chunks(
            bs, meta, start_line=start_line, start_byte=start_byte,
            max_line_bytes=max_line_bytes)
        return
    row = db.execute("SELECT source FROM ca_partition WHERE id=?", (part,)).fetchone()
    if row is None or row[0] is None:
        # Chunked partitions keep their bytes only in ca_source_block.  If the
        # metadata row disappeared, this partition is corrupt, not empty; an
        # actual empty file is stored as zlib.compress(b"") and never NULL.
        has_source_rows = False
        try:
            has_source_rows = db.execute(
                "SELECT 1 FROM ca_source_block WHERE part=? LIMIT 1",
                (part,)).fetchone() is not None
        except Exception:
            has_source_rows = False
        if has_source_rows:
            raise ValueError("source metadata missing for chunked partition; republish required")
        raise ValueError("source is not available for this partition; republish required")
    data = zlib.decompress(row[0])
    if stats is not None:
        stats["decompressed_bytes"] = int(stats.get("decompressed_bytes") or 0) + len(data)
        stats["decompress_calls"] = int(stats.get("decompress_calls") or 0) + 1
        stats["metadata_bytes"] = int(stats.get("metadata_bytes") or 0) + len(data)
    lines = data.splitlines()
    if start_line > len(lines):
        if start_line == 1 and not start_byte:
            return
        raise ValueError("cursor line exceeds file line count")
    for line_no in range(start_line, len(lines) + 1):
        raw = lines[line_no - 1]
        if line_no == start_line and start_byte:
            if start_byte > len(raw):
                raise ValueError("cursor byte offset exceeds line length")
            raw = raw[start_byte:]
        truncated = len(raw) > max_line_bytes
        cut = raw[:max_line_bytes]
        trimmed = _trim_partial_utf8(cut) if truncated else cut
        yield {"line": line_no, "text": trimmed.decode("utf8", errors="replace"),
               "truncated": truncated,
               "start_byte": (start_byte if line_no == start_line else 0),
               "next_byte": (len(trimmed) + start_byte) if truncated else None,
               "line_complete": not truncated}


def iter_source_lines(db, part: int, *, max_line_bytes: int = REGEX_LINE_LIMIT,
                      stats: Optional[Dict[str, int]] = None) -> Iterator[Tuple[int, str, bool]]:
    """Yield (line_no, text, truncated) with bounded memory.

    Small files use the existing compressed source blob.  Chunked large files
    stream blocks; a line longer than ``max_line_bytes`` is yielded truncated
    with ``truncated=True`` rather than materialised unboundedly.
    """
    for rec in iter_source_line_chunks(db, part, max_line_bytes=max_line_bytes, stats=stats):
        yield rec["line"], rec["text"], rec["truncated"]

def reconstruct_source(db, part: int) -> str:
    row = db.execute("SELECT source FROM ca_partition WHERE id=?", (part,)).fetchone()
    if row is not None and row[0] is not None:
        return zlib.decompress(row[0]).decode("utf8", errors="replace")
    meta = load_meta(db, part)
    if meta is None:
        return ""
    chunks = []
    bs = BlockSource(db, part, meta)
    for idx in range(len(bs.starts)):
        chunks.append(bs._block(idx))
    return b"".join(chunks).decode("utf8", errors="replace")
