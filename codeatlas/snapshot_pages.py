"""SQLite snapshot pages. Descriptors and pages commit with the current pointer.

Only the storage codec knows the format. Readers get the same snapshot keys
and source locations as for a legacy single JSON document. No pickle or
executable deserialization is used, including for the shared effect views.
"""
from __future__ import annotations

import hashlib
import json
import zlib
from itertools import islice

from .source_pool import SourcePool
from .effect_views import Effects, Frontiers, attach_views, open_call_table

FORMAT = "ca-pages-1"
PAGE_ROWS = 256
PAGE_BYTES = 1 << 20


def _compact(snapshot):
    """Remove derivable views, retaining ordinary lists verbatim."""
    prep = snapshot.get("preprocess") or {}
    if not isinstance(prep.get("frontiers"), Frontiers):
        return snapshot, None
    usage = {}
    shared = {}
    for sid, original in prep["usage"].items():
        view = original.get("open_effects")
        if not isinstance(view, Effects):
            usage[sid] = original
            continue
        shared[sid] = sorted(view.excluded)
        row = {k: v for k, v in original.items()
               if k not in ("open_effects", "effect_refs", "open_effect_lines", "frontiers")}
        row["unresolved"] = {k: v for k, v in original["unresolved"].items() if k != "open_effects"}
        usage[sid] = row
    packed = dict(prep, usage=usage)
    del packed["frontiers"]
    return dict(snapshot, preprocess=packed), shared


def _restore(snapshot, shared):
    if shared is not None:
        table = open_call_table(snapshot["operations"])
        ids = {row[2] for row in table}
        prep = snapshot["preprocess"]
        for sid, excluded in shared.items():
            if not ids.issuperset(excluded):
                raise ValueError("missing open call in shared effect view")
            attach_views(prep["usage"][sid], table, frozenset(excluded), True)
        prep["frontiers"] = Frontiers(prep["usage"], prep["next_actions"])
    return snapshot


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def encode(conn, snapshot):
    prep = snapshot.get("preprocess") or {}
    if (not isinstance(prep.get("frontiers"), Frontiers)
            and len(snapshot.get("operations") or ()) < 1000
            and len(prep.get("checks") or ()) < 2500
            and sum(f.get("size") or 0 for f in snapshot.get("files") or ()) < PAGE_BYTES):
        return json.dumps(snapshot, ensure_ascii=False)

    def page(data):
        digest = hashlib.sha256(data).hexdigest()
        if not conn.execute("SELECT 1 FROM snapshot_pages WHERE digest=?", (digest,)).fetchone():
            conn.execute("INSERT INTO snapshot_pages(digest,payload) VALUES (?,?)",
                         (digest, zlib.compress(data, 1)))
        return digest

    def block(value):
        data = _json(value).encode()
        return [page(data[i:i + PAGE_BYTES]) for i in range(0, len(data), PAGE_BYTES)]

    def pack(value, path=()):
        if isinstance(value, dict) and path in ((), ("preprocess",), ("preprocess", "indexes"),
                                               ("preprocess", "dependencies"), ("proof_graph",),
                                               ("inventory",), ("storage_evidence",)):
            return ["sections", {k: pack(v, path + (k,)) for k, v in value.items()}]
        if isinstance(value, (list, dict)) and (len(value) > PAGE_ROWS or path == ("files",)):
            mapping = isinstance(value, dict)
            it = iter(value.items() if mapping else value)
            pages = []
            # Source bytes can dwarf the syntax index. Limit batches by both
            # file count and size before creating any JSON buffers.
            while True:
                rows = []
                size = 0
                for row in islice(it, PAGE_ROWS):
                    rows.append(row)
                    if path == ("files",):
                        size += row.get("size") or 0
                        if size >= PAGE_BYTES:
                            break
                if not rows:
                    break
                pages.append(block(dict(rows) if mapping else rows))
            return ["sources" if path == ("files",) else "dict" if mapping else "list", pages]
        return ["value", block(value)]

    material, shared = _compact(snapshot)
    manifest = [pack(material), pack(shared, ("shared",))]
    return _json({"storage": FORMAT, "manifest": block(manifest), "id": snapshot["id"]})


def decode(conn, raw, snapshot_id):
    doc = json.loads(raw)
    if doc.get('storage') == 'ca-stream-1':
        from .stream_build import replay
        if doc.get('id') != snapshot_id:
            raise ValueError('snapshot identity mismatch')
        return replay(conn,doc)
    if doc.get("storage") != FORMAT:
        return doc

    def block(keys):
        return read_block(conn,keys)

    def unpack(node):
        kind, data = node
        if kind == "sections":
            return {k: unpack(v) for k, v in data.items()}
        if kind == "value":
            return block(data)
        if kind == "sources":
            pool = SourcePool()
            return [pool.retain(rec) for keys in data for rec in block(keys)]
        if kind not in ("dict", "list"):
            raise ValueError("invalid snapshot page kind")
        value = {} if kind == "dict" else []
        for keys in data:
            if kind == "dict":
                value.update(block(keys))
            else:
                value.extend(block(keys))
        return value

    try:
        material, shared = block(doc["manifest"])
        snapshot = _restore(unpack(material), unpack(shared))
        if snapshot["id"] != snapshot_id or doc["id"] != snapshot_id:
            raise ValueError("snapshot identity mismatch")
        return snapshot
    except (KeyError, TypeError, zlib.error) as exc:
        raise ValueError("invalid snapshot page structure") from exc


def read_block(conn,keys):
    data = bytearray()
    for key in keys:
        row = conn.execute('SELECT payload FROM snapshot_pages WHERE digest=?', (key,)).fetchone()
        if row is None:
            raise ValueError('missing snapshot page ' + key)
        decoder = zlib.decompressobj()
        part = decoder.decompress(row[0], PAGE_BYTES + 1)
        if (len(part) > PAGE_BYTES or not decoder.eof or decoder.unused_data
                or hashlib.sha256(part).hexdigest() != key):
            raise ValueError('invalid snapshot page ' + key)
        data.extend(part)
    return json.loads(data)
