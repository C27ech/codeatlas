"""Lightweight SQLite read-only browsing helpers for the Web UI and CLI.

Works identically on full snapshots and streamed ``ca-stream-1`` snapshots
without ever calling ``get_snapshot_raw()`` or decoding snapshot pages.
"""
from __future__ import annotations

import json
import zlib
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import ANALYSIS_VERSION, APP_NAME, RULES_VERSION, __version__
from .partitions import lookup
from .relational import VERSION as INDEX_VERSION


def _str(db, key: Optional[int]) -> Optional[str]:
    if not key:
        return None
    row = db.execute("SELECT value FROM ca_string WHERE id=?", (key,)).fetchone()
    return row[0] if row else None


def _has_index(db, project_id: str, sid: Optional[str]) -> bool:
    if not sid:
        return False
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ca_ready'").fetchone():
        return False
    row = db.execute(
        "SELECT r.version FROM ca_ready r JOIN snapshots s ON s.id=r.sid WHERE r.sid=? AND s.project_id=?",
        (sid, project_id),
    ).fetchone()
    return bool(row and row[0] == INDEX_VERSION)


def browse_status(store, snapshot_id: Optional[str] = None) -> Dict[str, Any]:
    current_id = store.current_snapshot_id()
    sid = snapshot_id or current_id
    summaries = store.list_snapshot_summaries()
    current_summary = next((s for s in summaries if s["id"] == sid), None)
    with store.read() as db:
        indexed = _has_index(db, store.project_id, sid)
        proj = db.execute("SELECT name, root_path FROM projects WHERE id=?", (store.project_id,)).fetchone()
    return {
        "app": {
            "name": APP_NAME,
            "version": __version__,
            "analysis_version": ANALYSIS_VERSION,
            "rules_version": RULES_VERSION,
            "index_version": INDEX_VERSION,
        },
        "workspace": {
            "name": (proj["name"] if proj else None) or store.root.name,
            "root": (proj["root_path"] if proj else None) or str(store.root),
            "root_name": store.root.name,
        },
        "current_snapshot_id": current_id,
        "snapshot_id": sid,
        "indexed": indexed,
        "snapshot": current_summary,
        "snapshots": summaries,
    }


def browse_files(
    store,
    snapshot_id: Optional[str] = None,
    *,
    q: str = "",
    limit: int = 200,
    offset: int = 0,
) -> Dict[str, Any]:
    limit = max(1, min(500, int(limit)))
    offset = max(0, int(offset))
    q_norm = (q or "").strip().casefold()
    with store.read() as db:
        sid = snapshot_id or store.current_snapshot_id()
        if not _has_index(db, store.project_id, sid):
            return {"snapshot": sid, "indexed": False, "files": [], "total": 0, "has_more": False}
        sid_key = lookup(db, sid)
        dir_key = lookup(db, "directory")
        file_key = lookup(db, "file")
        rows = db.execute(
            """
            SELECT p.id AS part, s.value AS path, length(p.source) AS compressed_len
            FROM ca_files f
            JOIN ca_partition p ON p.id = f.part
            JOIN ca_string s ON s.id = p.path
            WHERE f.sid = ?
            ORDER BY s.value
            """,
            (sid_key,),
        ).fetchall()

        matched: List[Dict[str, Any]] = []
        for r in rows:
            path = r["path"] or ""
            if not path:
                continue
            part = r["part"]
            # Skip directory-only synthetic partitions (empty source and only directory entity).
            if dir_key is not None:
                non_dir = db.execute(
                    "SELECT 1 FROM ca_node WHERE part=? AND kind!=? LIMIT 1",
                    (part, dir_key),
                ).fetchone()
                if not non_dir:
                    continue
            if q_norm and q_norm not in path.casefold():
                continue
            matched.append({"part": part, "path": path})

        total = len(matched)
        slice_rows = matched[offset : offset + limit]
        files: List[Dict[str, Any]] = []
        for item in slice_rows:
            part = item["part"]
            lang = None
            if file_key is not None:
                fnode = db.execute(
                    "SELECT lang FROM ca_node WHERE part=? AND kind=? LIMIT 1",
                    (part, file_key),
                ).fetchone()
                if fnode:
                    lang = _str(db, fnode[0])
            if not lang:
                any_lang = db.execute(
                    "SELECT lang FROM ca_node WHERE part=? AND lang IS NOT NULL LIMIT 1",
                    (part,),
                ).fetchone()
                if any_lang:
                    lang = _str(db, any_lang[0])
            exclude_kinds = tuple(k for k in (dir_key, file_key) if k is not None)
            if exclude_kinds:
                marks = ",".join("?" for _ in exclude_kinds)
                ent_count = db.execute(
                    f"SELECT count(*) FROM ca_node WHERE part=? AND kind NOT IN ({marks})",
                    (part, *exclude_kinds),
                ).fetchone()[0]
            else:
                ent_count = db.execute("SELECT count(*) FROM ca_node WHERE part=?", (part,)).fetchone()[0]
            op_count = db.execute("SELECT count(*) FROM ca_operation WHERE part=?", (part,)).fetchone()[0]
            files.append({
                "path": item["path"],
                "language": lang or "",
                "entities": ent_count,
                "operations": op_count,
            })
        return {
            "snapshot": sid,
            "indexed": True,
            "files": files,
            "total": total,
            "offset": offset,
            "limit": limit,
            "has_more": offset + limit < total,
        }


def browse_entities(
    store,
    snapshot_id: Optional[str] = None,
    *,
    path: Optional[str] = None,
    kind: Optional[str] = None,
    limit: int = 120,
    offset: int = 0,
) -> Dict[str, Any]:
    limit = max(1, min(300, int(limit)))
    offset = max(0, int(offset))
    with store.read() as db:
        sid = snapshot_id or store.current_snapshot_id()
        if not _has_index(db, store.project_id, sid):
            return {"snapshot": sid, "indexed": False, "entities": [], "has_more": False}
        sid_key = lookup(db, sid)
        dir_key = lookup(db, "directory")
        file_key = lookup(db, "file")
        where = ["f.sid = ?"]
        args: List[Any] = [sid_key]
        if path:
            pkey = lookup(db, path)
            if pkey is None:
                return {"snapshot": sid, "indexed": True, "entities": [], "has_more": False}
            pl = db.execute("SELECT part FROM ca_path_lookup WHERE sid=? AND path=?", (sid_key, pkey)).fetchone()
            if not pl:
                return {"snapshot": sid, "indexed": True, "entities": [], "has_more": False}
            where.append("n.part = ?")
            args.append(pl[0])
        if kind:
            kkey = lookup(db, kind)
            if kkey is None:
                return {"snapshot": sid, "indexed": True, "entities": [], "has_more": False}
            where.append("n.kind = ?")
            args.append(kkey)
        else:
            for skip in (dir_key, file_key):
                if skip is not None:
                    where.append("n.kind != ?")
                    args.append(skip)

        sql = (
            "SELECT n.part, n.id, n.name, n.qualified, n.kind, n.owner, n.line, n.col, n.lang, n.summary "
            "FROM ca_files f CROSS JOIN ca_node n ON n.part = f.part "
            "WHERE " + " AND ".join(where) + " "
            "ORDER BY n.part, n.line, n.col, n.id LIMIT ? OFFSET ?"
        )
        rows = db.execute(sql, (*args, limit + 1, offset)).fetchall()
        part_paths: Dict[int, str] = {}

        def _path(part_id: int) -> str:
            if part_id not in part_paths:
                prow = db.execute("SELECT path FROM ca_partition WHERE id=?", (part_id,)).fetchone()
                part_paths[part_id] = _str(db, prow[0]) or "" if prow else ""
            return part_paths[part_id]

        entities = []
        for r in rows[:limit]:
            entities.append({
                "id": _str(db, r["id"]),
                "name": _str(db, r["name"]),
                "qualified": _str(db, r["qualified"]),
                "kind": _str(db, r["kind"]),
                "owner_type": _str(db, r["owner"]),
                "language": _str(db, r["lang"]),
                "path": _path(r["part"]),
                "line": r["line"],
                "col": r["col"],
                "summary": _str(db, r["summary"]) or "",
            })
        return {
            "snapshot": sid,
            "indexed": True,
            "entities": entities,
            "offset": offset,
            "limit": limit,
            "has_more": len(rows) > limit,
        }


def browse_source(
    store,
    path: str,
    snapshot_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    if not path:
        return None
    with store.read() as db:
        sid = snapshot_id or store.current_snapshot_id()
        if not _has_index(db, store.project_id, sid):
            return None
        sid_key = lookup(db, sid)
        pkey = lookup(db, path)
        if pkey is None:
            return None
        pl = db.execute("SELECT part FROM ca_path_lookup WHERE sid=? AND path=?", (sid_key, pkey)).fetchone()
        if not pl:
            return None
        part = pl[0]
        prow = db.execute("SELECT source FROM ca_partition WHERE id=?", (part,)).fetchone()
        content = ""
        if prow and prow[0]:
            content = zlib.decompress(prow[0]).decode("utf-8", errors="replace")
        if not content:
            candidate = (store.root / path).resolve()
            try:
                candidate.relative_to(store.root.resolve())
                if candidate.is_file():
                    content = candidate.read_text(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                content = ""

        dir_key = lookup(db, "directory")
        file_key = lookup(db, "file")
        lang = ""
        entities = []
        for r in db.execute(
            "SELECT id, name, qualified, kind, owner, line, col, lang, summary FROM ca_node WHERE part=? ORDER BY line, col, id",
            (part,),
        ):
            if r["kind"] == dir_key:
                continue
            if r["kind"] == file_key:
                lang = _str(db, r["lang"]) or lang
                continue
            rlang = _str(db, r["lang"]) or ""
            if not lang and rlang:
                lang = rlang
            entities.append({
                "id": _str(db, r["id"]),
                "name": _str(db, r["name"]),
                "qualified": _str(db, r["qualified"]),
                "kind": _str(db, r["kind"]),
                "owner_type": _str(db, r["owner"]),
                "language": rlang,
                "line": r["line"],
                "col": r["col"],
                "summary": _str(db, r["summary"]) or "",
            })

        operations = []
        for op in db.execute(
            "SELECT id, caller, kind, line, col, shape, slots, label, guards, strength FROM ca_operation WHERE part=? ORDER BY line, col, id LIMIT 2000",
            (part,),
        ):
            guards_raw = _str(db, op["guards"])
            slots_raw = _str(db, op["slots"])
            operations.append({
                "id": _str(db, op["id"]),
                "caller": _str(db, op["caller"]),
                "kind": _str(db, op["kind"]),
                "line": op["line"],
                "col": op["col"],
                "shape": _str(db, op["shape"]) or "",
                "label": _str(db, op["label"]) or "",
                "strength": _str(db, op["strength"]) or "",
                "guards": json.loads(guards_raw) if guards_raw else [],
                "slots": json.loads(slots_raw) if slots_raw else {},
            })

        return {
            "snapshot": sid,
            "path": path,
            "language": lang,
            "lines": len(content.splitlines()) if content else 0,
            "content": content,
            "entities": entities,
            "operations": operations,
        }
