"""Build-local overlay on immutable analysis results. No history-sized JSON load."""
from __future__ import annotations

import json
import sqlite3
import tempfile
from collections.abc import MutableMapping

from . import ANALYSIS_VERSION


class BuildCache(MutableMapping):
    """Read a cached value only on demand. Stage new rows outside the publication DB.

    The builder treats values as immutable. Neither a failed build nor another
    reader sees staged values. Only staged keys occupy memory on the build path.
    """

    def __init__(self, path):
        self.reader = sqlite3.connect(str(path), isolation_level=None, timeout=15)
        self.pending = tempfile.TemporaryFile("w+b")
        self.entries = {}
        self.deleted = set()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def __len__(self):
        return sum(1 for _ in self)

    def __iter__(self):
        yield from self.entries
        for key, in self.reader.execute(
                'SELECT cache_key FROM analysis_cache WHERE analysis_version=?', (ANALYSIS_VERSION,)):
            if key not in self.deleted and key not in self.entries:
                yield key

    def __delitem__(self, key):
        if key not in self:
            raise KeyError(key)
        self.entries.pop(key, None)
        self.deleted.add(key)

    def __setitem__(self, key, value):
        data = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
        offset = self.pending.seek(0, 2)
        self.pending.write(data)
        self.deleted.discard(key)
        self.entries[key] = offset, len(data)

    def encoded(self, key):
        if key in self.deleted:
            raise KeyError(key)
        location = self.entries.get(key)
        if location is None:
            row = self.reader.execute(
                "SELECT result_json FROM analysis_cache WHERE cache_key=? AND analysis_version=?",
                (key, ANALYSIS_VERSION)).fetchone()
            if not row:
                raise KeyError(key)
            return row[0]
        offset, size = location
        self.pending.seek(offset)
        return self.pending.read(size).decode()

    def __getitem__(self, key):
        try:
            return json.loads(self.encoded(key))
        except ValueError as exc:
            raise KeyError(key) from exc

    def close(self):
        self.pending.close()
        self.reader.close()

    def __del__(self):
        if hasattr(self, "pending"):
            self.close()
