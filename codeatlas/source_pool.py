"""Keep a snapshot's source text independent of the mutable checkout.

After a small byte budget, file records share a temporary backing file. Only
the requested source is inflated. Copies share immutable bytes, not mutable
record dictionaries. The last live record closes the temporary file.
"""
from __future__ import annotations

import copy
import hashlib
import tempfile
import threading
import zlib
from collections.abc import ItemsView, ValuesView

MEMORY_BYTES = 8 << 20


class _Source:
    def __init__(self, pool, offset, size, digest):
        self.pool = pool
        self.offset = offset
        self.size = size
        self.digest = digest

    def text(self):
        with self.pool.lock:
            file = self.pool.file
            file.seek(self.offset)
            data = file.read(self.size)
        return zlib.decompress(data).decode("utf-8")

    def __deepcopy__(self, memo):
        return self


class SourceRecord(dict):
    """A source dictionary with a deferred string, including on JSON export."""

    def __getitem__(self, key):
        value = super().__getitem__(key)
        return value.text() if isinstance(value, _Source) else value

    def get(self, key, default=None):
        return self[key] if key in self else default

    def content_digest(self):
        # Only trust the digest of bytes retained by this pool. Replacing the
        # content entry (including on a copy) always bypasses the cached digest.
        value = dict.get(self, 'content')
        if isinstance(value, _Source):
            return value.digest
        return hashlib.sha256(value.encode()).hexdigest() if isinstance(value, str) else None

    def __iter__(self):
        return super().__iter__()

    def items(self):
        return ItemsView(self)

    def values(self):
        return ValuesView(self)

    def copy(self):
        return type(self)(dict.items(self))

    __copy__ = copy

    def __deepcopy__(self, memo):
        obj = type(self)()
        memo[id(self)] = obj
        for k, v in dict.items(self):
            obj[k] = copy.deepcopy(v, memo)
        return obj

    def __eq__(self, other):
        return isinstance(other, dict) and self.keys() == other.keys() and all(
            self[k] == other[k] for k in self)

    def __ne__(self, other):
        return not self == other

    def pop(self, key, *args):
        val = super().pop(key, *args)
        return val.text() if isinstance(val, _Source) else val


class SourcePool:
    def __init__(self):
        self.remaining = MEMORY_BYTES
        self.file = None
        self.lock = threading.Lock()

    def retain(self, record):
        text = record.get("content")
        if not isinstance(text, str):
            return record
        self.remaining -= max(record.get("size") or 0, len(text))
        if self.remaining >= 0:
            return record
        if self.file is None:
            self.file = tempfile.TemporaryFile("w+b")
        raw = text.encode('utf-8')
        data = zlib.compress(raw, 1)
        with self.lock:
            offset = self.file.seek(0, 2)
            self.file.write(data)
        return SourceRecord(record, content=_Source(self, offset, len(data), hashlib.sha256(raw).hexdigest()))

    def __del__(self):
        if self.file is not None:
            self.file.close()
