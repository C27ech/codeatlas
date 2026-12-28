"""Lossless views of open calls shared by every field of a snapshot.

There can be F*C logical records, although the data is just C sorted calls
minus the calls already accounted for by each field's direct readers. Keep
that complement until a consumer actually requests individual records.
"""
from __future__ import annotations

import copy
import itertools

# Small snapshots keep the ordinary editable lists used by legacy consumers.
SHARE_AFTER = 4096


def open_call_table(operations):
    rows = [(op.get("line"), op.get("col"), op["id"], op.get("callee_name"))
            for op in operations if op.get("kind") == "call" and
            (not op.get("targets") or op.get("target_closure") == "open")]
    rows.sort(key=lambda r: (r[0] or 0, r[1] or 0, r[2]))
    return tuple(rows)


class _View(list):
    """Read-only JSON array. deepcopy preserves sharing, JSON export expands it."""

    def __deepcopy__(self, memo):
        result = type(self).__new__(type(self))
        memo[id(self)] = result
        if isinstance(self, Effects):
            memo[id(self.table)] = self.table  # immutable rows shared by all fields
        result.__dict__.update(copy.deepcopy(vars(self), memo))
        return result

    def __getitem__(self, key):
        if isinstance(key, slice):
            start, stop, step = key.indices(len(self))
            if step < 0:
                return list(self)[key]
            return list(itertools.islice(self, start, stop, step))
        if key < 0:
            key += len(self)
        if not 0 <= key < len(self):
            raise IndexError(key)
        return next(itertools.islice(self, key, None))

    def __contains__(self, key):
        return any(x == key for x in self)

    def __reversed__(self):
        return reversed(list(self))

    def __eq__(self, other):
        return (isinstance(other, list) and len(self) == len(other)
                and all(a == b for a, b in zip(self, other)))

    def __ne__(self, other):
        return not self == other

    def __repr__(self):
        return f"<{type(self).__name__} length={len(self)}>"

    def copy(self):
        return list(self)

    def count(self, item):
        return sum(x == item for x in self)

    def index(self, item, *args):
        return list(self).index(item, *args)

    def __add__(self, other):
        return list(self) + other

    def __radd__(self, other):
        return other + list(self)

    def __mul__(self, n):
        return list(self) * n

    __rmul__ = __mul__

    def _readonly(self, *args, **kwargs):
        raise TypeError("snapshot view is read-only; use list(view) for a mutable copy")

    __setitem__ = __delitem__ = __iadd__ = __imul__ = _readonly
    append = clear = extend = insert = pop = remove = reverse = sort = _readonly


class Effects(_View):
    def __init__(self, table, excluded, column="effects", before=(), after=()):
        self.table = table
        self.excluded = excluded
        self.column = column
        self.before = before
        self.after = after

    def __len__(self):
        return len(self.table) - len(self.excluded) + len(self.before) + len(self.after)

    def __iter__(self):
        yield from self.before
        for line, col, oid, name in self.table:
            if oid in self.excluded:
                continue
            if self.column == "ids":
                yield oid
            elif self.column == "lines":
                yield line
            elif self.column == "frontiers":
                yield {"kind": "open_effect", "line": line, "op": oid}
            else:
                yield {"line": line, "col": col, "op": oid, "callee": name,
                       "reason": "外部/未解析调用保留未建模效果，不能虚构读取或宣称用途穷尽"}
        yield from self.after


class Frontiers(_View):
    def __init__(self, usage, actions):
        self.parts = [(sid, u["frontiers"]) for sid, u in usage.items() if u.get("frontiers")]
        self.actions = actions

    def __len__(self):
        return sum(len(part) for _, part in self.parts) + len(self.actions)

    def __iter__(self):
        for sid, part in self.parts:
            for record in part:
                yield dict(record, subject=sid)
        yield from self.actions


def attach_views(u, table, excluded, shared):
    def view(*args):
        seq = Effects(table, excluded, *args)
        return seq if shared else list(seq)

    u["open_effects"] = u["unresolved"]["open_effects"] = view("effects")
    u["open_effect_lines"] = view("lines")
    u["effect_refs"] = view("ids")
    before = [{"kind": "candidate_call", "position": pos} for pos in u["candidate_call_sites"]]
    u["frontiers"] = view("frontiers", before, u["path_frontiers"])
