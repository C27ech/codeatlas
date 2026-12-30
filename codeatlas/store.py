"""SQLite persistence: published snapshots, annotations, tasks, observations and audit.

Snapshots are immutable JSON documents; the project points at one current
published snapshot. Publishing and rollback only move that pointer, so every
history path remains queryable and no failed rebuild can overwrite a good one.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import ANALYSIS_VERSION, snapshot_pages, relational
from .build_cache import BuildCache


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class Store:
    def __init__(self, path: str | Path, root: str | Path, project_id: str = "default",
                 project_name: Optional[str] = None, *, read_only: bool = False):
        self.path = Path(path)
        self.read_only = read_only
        self.root = Path(root).resolve()
        self.project_id = project_id
        self.lock = threading.RLock()
        if not read_only:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._init_db(project_name)
        elif not self.path.is_file():
            raise FileNotFoundError(self.path)

    def _connect(self) -> sqlite3.Connection:
        if self.read_only:
            conn = sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro', uri=True,
                                   timeout=15.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            return conn
        conn = sqlite3.connect(str(self.path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def tx(self):
        with self.lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    @contextmanager
    def read(self):
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def _init_db(self, project_name: Optional[str]) -> None:
        with self.lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS projects (
                        id TEXT PRIMARY KEY, name TEXT, root_path TEXT, created_at TEXT, updated_at TEXT
                    );
                    CREATE TABLE IF NOT EXISTS snapshots (
                        id TEXT PRIMARY KEY, project_id TEXT NOT NULL, seq INTEGER NOT NULL,
                        label TEXT, status TEXT, parent_id TEXT, created_at TEXT, published_at TEXT,
                        source_hash TEXT, raw_json TEXT NOT NULL,
                        UNIQUE(project_id, seq)
                    );
                    CREATE TABLE IF NOT EXISTS snapshot_pages (
                        digest TEXT PRIMARY KEY, payload BLOB NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS snapshot_headers (
                        snapshot_id TEXT PRIMARY KEY REFERENCES snapshots(id) ON DELETE CASCADE,
                        summary_json TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS project_state (
                        project_id TEXT PRIMARY KEY, current_snapshot_id TEXT, updated_at TEXT
                    );
                    CREATE TABLE IF NOT EXISTS counters (
                        project_id TEXT NOT NULL, name TEXT NOT NULL, value INTEGER NOT NULL,
                        PRIMARY KEY(project_id, name)
                    );
                    CREATE TABLE IF NOT EXISTS settings (
                        project_id TEXT NOT NULL, key TEXT NOT NULL, value_json TEXT NOT NULL,
                        updated_at TEXT, PRIMARY KEY(project_id, key)
                    );
                    CREATE TABLE IF NOT EXISTS annotations (
                        id TEXT PRIMARY KEY, project_id TEXT NOT NULL, target_id TEXT, kind TEXT,
                        display_name TEXT, source TEXT, status TEXT, valid_from_seq INTEGER,
                        revoked_at_seq INTEGER, created_at TEXT, updated_at TEXT, revoked_at TEXT,
                        task_id TEXT, payload_json TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS tasks (
                        id TEXT PRIMARY KEY, project_id TEXT NOT NULL, snapshot_id TEXT NOT NULL,
                        task_key TEXT NOT NULL, kind TEXT, status TEXT, created_at TEXT, updated_at TEXT,
                        payload_json TEXT NOT NULL, UNIQUE(project_id, snapshot_id, task_key)
                    );
                    CREATE TABLE IF NOT EXISTS analysis_cache (
                        cache_key TEXT PRIMARY KEY, analysis_version TEXT, result_json TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS observations (
                        id TEXT PRIMARY KEY, project_id TEXT NOT NULL, snapshot_id TEXT,
                        created_at TEXT, payload_json TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS llm_invocations (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT, snapshot_id TEXT,
                        task_id TEXT, provider TEXT, model TEXT, status TEXT,
                        request_json TEXT, response_json TEXT, tokens_in INTEGER, tokens_out INTEGER,
                        latency_ms INTEGER, created_at TEXT
                    );
                    CREATE TABLE IF NOT EXISTS activity (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT, at TEXT, kind TEXT,
                        title TEXT, detail TEXT, snapshot_id TEXT
                    );
                    """
                )
                relational.initialize(conn)
                now = now_iso()
                conn.execute(
                    "INSERT OR IGNORE INTO projects(id, name, root_path, created_at, updated_at) VALUES (?,?,?,?,?)",
                    (self.project_id, project_name or self.root.name, str(self.root), now, now),
                )
                conn.execute("UPDATE projects SET root_path=?, updated_at=? WHERE id=?",
                             (str(self.root), now, self.project_id))
                conn.execute("INSERT OR IGNORE INTO project_state(project_id, current_snapshot_id, updated_at) VALUES (?,?,?)",
                             (self.project_id, None, now))
                conn.commit()
            finally:
                conn.close()

    # ---------------- counters & settings ----------------
    def _next_counter(self, conn: sqlite3.Connection, name: str) -> int:
        row = conn.execute("SELECT value FROM counters WHERE project_id=? AND name=?",
                           (self.project_id, name)).fetchone()
        value = (int(row["value"]) if row else 0) + 1
        conn.execute("INSERT INTO counters(project_id,name,value) VALUES (?,?,?) ON CONFLICT(project_id,name) DO UPDATE SET value=excluded.value",
                     (self.project_id, name, value))
        return value

    def next_seq(self) -> int:
        with self.read() as conn:
            row = conn.execute("SELECT COALESCE(MAX(seq),0) AS m FROM snapshots WHERE project_id=?",
                               (self.project_id,)).fetchone()
            return int(row["m"]) + 1

    def next_id(self, prefix: str, name: str) -> str:
        with self.tx() as conn:
            n = self._next_counter(conn, name)
            return f"{prefix}_{n:04d}"

    def get_setting(self, key: str, default: Any = None) -> Any:
        with self.read() as conn:
            row = conn.execute("SELECT value_json FROM settings WHERE project_id=? AND key=?",
                               (self.project_id, key)).fetchone()
            if row is None:
                return default
            try:
                return json.loads(row["value_json"])
            except ValueError:
                return default

    def set_setting(self, key: str, value: Any) -> None:
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO settings(project_id,key,value_json,updated_at) VALUES (?,?,?,?) "
                "ON CONFLICT(project_id,key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
                (self.project_id, key, json.dumps(value, ensure_ascii=False), now_iso()),
            )

    # ---------------- snapshots ----------------
    def save_snapshot(self, raw: Dict[str, Any], *, set_current: bool = True) -> None:
        # Validate the candidate proof/binding and derived projections before
        # any transaction or current-pointer move.  Historical snapshots stay
        # readable through the legacy projection; current-version material
        # must recompute cleanly from its source/operations.
        # Lazy local-evidence metadata is publication input only: it is never
        # part of raw_json or the snapshot proof.  Shallow-copy so callers can
        # still reuse/retry the same snapshot dict.
        local_meta = raw.get("_local_flow") if isinstance(raw, dict) else None
        if local_meta is not None:
            raw = dict(raw)
            raw.pop("_local_flow", None)
        from .proof_finalize import proof_snapshot_validation_errors
        proof_errors = proof_snapshot_validation_errors(raw, deep=True)
        if proof_errors:
            raise ValueError("proof validation failed: " + "; ".join(proof_errors[:8]))
        # Validate preprocess evidence endpoints before any transaction/pointer move.
        # Snapshots without preprocess (old format) remain readable; broken new
        # preprocess blocks are rejected while the previous publication stays live.
        from .preprocess import validate_preprocess
        inv = raw.get("inventory") if isinstance(raw.get("inventory"), dict) else {}
        bs = inv.get("batch_state") if isinstance(inv.get("batch_state"), dict) else {}
        if bs.get("mode") == "input_batches" or (isinstance(raw.get("batch_state"), dict)
                                                 and raw["batch_state"].get("analysis_complete") is False):
            raise ValueError("input batch snapshot is a resumable intermediate and cannot be published as a complete version")
        prep = raw.get("preprocess") if isinstance(raw.get("preprocess"), dict) else {}
        man = prep.get("manifest") if isinstance(prep.get("manifest"), dict) else {}
        if man.get("publish_state") == "partial" or man.get("next_cursor") is not None:
            raise ValueError("partial preprocessing checkpoint cannot be published as current; resume to completion first")
        errors = validate_preprocess(raw)
        if errors:
            raise ValueError("preprocess validation failed: " + "; ".join(errors[:8]))
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO snapshots(id,project_id,seq,label,status,parent_id,created_at,published_at,source_hash,raw_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (raw["id"], self.project_id, raw["seq"], raw.get("label"), raw.get("status", "published"),
                 raw.get("parent_id"), raw.get("created_at"), raw.get("published_at"), raw.get("source_hash"),
                 snapshot_pages.encode(conn, raw)),
            )
            relational.publish(conn, raw, local_meta=local_meta)
            summary = {key: raw.get(key) for key in ("stats", "rebuild")}
            conn.execute("INSERT INTO snapshot_headers(snapshot_id,summary_json) VALUES(?,?)",
                         (raw["id"], json.dumps(summary, ensure_ascii=False)))
            if set_current:
                conn.execute("UPDATE project_state SET current_snapshot_id=?, updated_at=? WHERE project_id=?",
                             (raw["id"], now_iso(), self.project_id))
            conn.execute("UPDATE projects SET updated_at=? WHERE id=?", (now_iso(), self.project_id))

    def publish_workspace(self, **options):
        from .stream_build import stream
        return stream(self, **options)

    def index_coverage(self, *, snapshot_id=None, path=None, limit=50, offset=0):
        """Return per-input coverage for a snapshot from indexed tables only."""
        from . import coverage as coverage_mod
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit must be an integer in 1..100")
        if type(offset) is not int or offset < 0 or offset >= 2**63:
            raise ValueError("offset must be a nonnegative SQLite integer")
        if path is not None and (not isinstance(path, str) or not path):
            raise ValueError("path must be a nonempty repository-relative path")
        if snapshot_id is not None and (not isinstance(snapshot_id, str) or not snapshot_id):
            raise ValueError("snapshot_id must be nonempty text")
        with self.read() as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            if snapshot_id is None:
                row = db.execute("SELECT current_snapshot_id FROM project_state WHERE project_id=?",
                                 (self.project_id,)).fetchone()
                sid = row[0] if row else None
            else:
                sid = snapshot_id
            if not sid:
                raise ValueError("snapshot not indexed; rebuild before querying")
            exists = db.execute("SELECT 1 FROM snapshots WHERE id=? AND project_id=?",
                                (sid, self.project_id)).fetchone()
            if not exists:
                raise ValueError("snapshot not found for this project")
            meta = coverage_mod.load_snapshot_meta(db, sid)
            if meta is None:
                null_summary = {k: None for k in
                                ("discovered", "selected", "excluded", "ok", "partial", "failed")}
                out = {
                    "version": coverage_mod.COVERAGE_VERSION, "snapshot": sid,
                    "status": "unknown", "summary": null_summary,
                    "rows": [], "page": {"complete": True, "next_offset": None},
                    "reason_codes": ["coverage_not_recorded"],
                    "message": "此快照未记录覆盖资料，请重新发布以生成覆盖信息（republish required）",
                }
                if path is not None:
                    out["requested_path"] = path
                return out
            rows, more = coverage_mod.coverage_rows_page(db, sid, path=path,
                                                         limit=limit, offset=offset)
            result = {
                "version": coverage_mod.COVERAGE_VERSION,
                "snapshot": sid,
                "status": "ok",
                "summary": meta["summary"],
                "rows": rows,
                "page": {"complete": not more,
                         "next_offset": offset + limit if more else None},
                "inventory_complete": meta["inventory_complete"],
                "pruned_roots": meta["pruned_roots"],
            }
            if path is not None:
                existing = coverage_mod.coverage_row_for_path(db, sid, path)
                if existing is None:
                    result["reason_codes"] = ["path_not_in_inventory"]
                    result["requested_path"] = path
            return result

    def read_indexed_lines(self, path, start, end, *, snapshot_id=None, annotate=False):
        """Read a bounded closed line range from indexed partitions only."""
        from .read_services import read_indexed_lines_impl
        return read_indexed_lines_impl(self, path, start, end,
                                       snapshot_id=snapshot_id, annotate=annotate)

    def iter_indexed_paths(self, *, snapshot_id=None, scope=""):
        """Yield indexed non-directory paths in stable order without reading source."""
        from .read_services import iter_indexed_paths_generator
        return iter_indexed_paths_generator(self, snapshot_id=snapshot_id, scope=scope)

    def search_indexed_text(self, pattern, *, snapshot_id=None, scope="",
                            mode="literal", limit=18, offset=0, cursor=None):
        """Search source lines in indexed partitions without full snapshot reads."""
        from .read_services import search_indexed_text_impl
        return search_indexed_text_impl(self, pattern, snapshot_id=snapshot_id,
                                        scope=scope, mode=mode, limit=limit, offset=offset,
                                        cursor=cursor)

    def query_indexed(self, op, target, *, snapshot_id=None, **options):
        with self.read() as db:
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            if snapshot_id is None:
                snapshot_id = db.execute('SELECT current_snapshot_id FROM project_state WHERE project_id=?',
                                         (self.project_id,)).fetchone()[0]
            return relational.query(db, self.project_id, snapshot_id, op, target, **options)

    def query_request(self, req, envelope=None):
        """Route indexed operations before any legacy snapshot access."""
        from . import query_api
        sid,op=req.get('snapshot'),req.get('op')
        if not isinstance(sid,str) or not sid:
            return query_api._err(None,'invalid_query','需要明确的快照版本',req)
        if req.get('v')==relational.VERSION:
            args=req.get('args')
            if (envelope or set(req)-{'v','op','snapshot','args'} or not isinstance(args,dict)
                    or 'target' not in args or set(args)-{'target','anchor_entity','anchor_path',
                         'expected_type','kind','module','limit','offset','detail_offset','shape','peer_target','context_lines','evidence'}):
                return query_api._err(None,'invalid_query','不支持的范围、权限或参数',req)
            try:
                return self.query_indexed(op,snapshot_id=sid,**args)
            except ValueError as error:
                return query_api._err(None,'invalid_query',str(error),req)
        if op=='inspect':
            with self.read() as db:
                return relational.inspect_v1(db,self.project_id,req,envelope)
        if op in ('locate','trace','compare'):
            return query_api._err(None,'invalid_query','请使用 ca-index-1',req)
        return query_api.execute_query(self.get_snapshot_raw(sid),req,envelope)

    def activate_snapshot(self, snapshot_id: str) -> bool:
        """Validate the target inside the activation transaction, then switch.

        Invalid candidates raise ValueError and the current pointer/old rows
        remain untouched; a corrupt stored candidate cannot be reactivated.
        """
        from .proof_finalize import proof_snapshot_validation_errors
        from .preprocess import validate_preprocess
        with self.tx() as conn:
            row = conn.execute("SELECT raw_json FROM snapshots WHERE id=? AND project_id=?",
                               (snapshot_id, self.project_id)).fetchone()
            if row is None:
                return False
            try:
                raw = snapshot_pages.decode(conn, row["raw_json"], snapshot_id)
            except Exception as exc:
                raise ValueError("stored snapshot JSON unreadable: %s" % type(exc).__name__)
            proof_errors = proof_snapshot_validation_errors(raw, deep=True)
            if proof_errors:
                raise ValueError("cannot activate invalid proof snapshot: " + "; ".join(proof_errors[:8]))
            prep_errors = validate_preprocess(raw)
            if prep_errors:
                raise ValueError("cannot activate invalid preprocess snapshot: " + "; ".join(prep_errors[:8]))
            conn.execute("UPDATE project_state SET current_snapshot_id=?, updated_at=? WHERE project_id=?",
                         (snapshot_id, now_iso(), self.project_id))
            return True

    def current_snapshot_id(self) -> Optional[str]:
        with self.read() as conn:
            row = conn.execute("SELECT current_snapshot_id FROM project_state WHERE project_id=?",
                               (self.project_id,)).fetchone()
            return row["current_snapshot_id"] if row else None

    def get_snapshot_raw(self, snapshot_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        if snapshot_id is None:
            snapshot_id = self.current_snapshot_id()
        if not snapshot_id:
            return None
        with self.read() as conn:
            row = conn.execute("SELECT raw_json FROM snapshots WHERE id=? AND project_id=?",
                               (snapshot_id, self.project_id)).fetchone()
            if row is None:
                return None
            raw = snapshot_pages.decode(conn, row["raw_json"], snapshot_id)
            if isinstance(raw, dict) and str(raw.get("analysis_version") or "") == ANALYSIS_VERSION:
                from .proof_finalize import proof_snapshot_validation_errors
                try:
                    qerrs = proof_snapshot_validation_errors(raw, deep=False)
                except Exception as exc:
                    qerrs = ["quick_validation_exception:" + type(exc).__name__]
                if qerrs:
                    raw = dict(raw)
                    raw["proof_validation_errors"] = qerrs[:12]
            return raw

    def _summaries(self, snapshot_id=None):
        # Legacy rows have no header. Read at most one such document at a time.
        sql = """SELECT s.id,s.seq,s.label,s.status,s.parent_id,s.created_at,
                        s.published_at,s.source_hash,COALESCE(h.summary_json,s.raw_json) AS summary
                 FROM snapshots s LEFT JOIN snapshot_headers h ON s.id=h.snapshot_id
                 WHERE s.project_id=?"""
        args = [self.project_id]
        if snapshot_id is not None:
            sql += " AND s.id=?"
            args.append(snapshot_id)
        with self.read() as conn:
            for row in conn.execute(sql + " ORDER BY s.seq DESC", args):
                item = dict(row)
                raw = json.loads(item.pop("summary"))
                if raw.get("storage") == snapshot_pages.FORMAT:
                    raise ValueError("missing snapshot summary")
                item.update(stats=raw.get("stats"), rebuild=raw.get("rebuild"))
                yield item

    def get_snapshot_row(self, snapshot_id: str) -> Optional[Dict[str, Any]]:
        return next(self._summaries(snapshot_id), None)

    def list_snapshot_summaries(self) -> List[Dict[str, Any]]:
        current = self.current_snapshot_id()
        return [dict(item, is_current=item["id"] == current) for item in self._summaries()]

    # ---------------- analysis cache ----------------
    def get_analysis_cache(self) -> BuildCache:
        return BuildCache(self.path)

    def save_analysis_cache(self, cache: Dict[str, Any], keys: Optional[Iterable[str]] = None) -> None:
        keys = list(cache.keys()) if keys is None else list(keys)
        if not keys:
            return
        from . import ANALYSIS_VERSION
        now = now_iso()
        with self.tx() as conn:
            for key in keys:
                conn.execute(
                    "INSERT INTO analysis_cache(cache_key,analysis_version,result_json,created_at) VALUES (?,?,?,?) "
                    "ON CONFLICT(cache_key) DO UPDATE SET result_json=excluded.result_json, created_at=excluded.created_at",
                    (key, ANALYSIS_VERSION, cache.encoded(key) if isinstance(cache, BuildCache)
                     else json.dumps(cache[key], ensure_ascii=False), now),
                )

    # ---------------- annotations ----------------
    def _annotation_from_row(self, row: sqlite3.Row) -> Dict[str, Any]:
        try:
            data = json.loads(row["payload_json"])
        except ValueError:
            data = {}
        # DB columns are authoritative for lifecycle fields.
        data["id"] = row["id"]
        data.setdefault("target_id", row["target_id"])
        data.setdefault("kind", row["kind"])
        data.setdefault("display_name", row["display_name"])
        data.setdefault("source", row["source"])
        data.setdefault("status", row["status"])
        data["valid_from_seq"] = row["valid_from_seq"]
        data["revoked_at_seq"] = row["revoked_at_seq"]
        data["created_at"] = row["created_at"]
        data["updated_at"] = row["updated_at"]
        data["revoked_at"] = row["revoked_at"]
        data["task_id"] = row["task_id"]
        return data

    def list_annotations(self) -> List[Dict[str, Any]]:
        with self.read() as conn:
            rows = conn.execute(
                "SELECT * FROM annotations WHERE project_id=? ORDER BY created_at, id", (self.project_id,)
            ).fetchall()
        return [self._annotation_from_row(r) for r in rows]

    def get_annotation(self, annotation_id: str) -> Optional[Dict[str, Any]]:
        with self.read() as conn:
            row = conn.execute("SELECT * FROM annotations WHERE id=? AND project_id=?",
                               (annotation_id, self.project_id)).fetchone()
        return self._annotation_from_row(row) if row else None

    def save_annotation(self, annotation: Dict[str, Any]) -> Dict[str, Any]:
        ann = dict(annotation)
        ann.setdefault("created_at", now_iso())
        ann["updated_at"] = now_iso()
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO annotations(id,project_id,target_id,kind,display_name,source,status,valid_from_seq,revoked_at_seq,created_at,updated_at,revoked_at,task_id,payload_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET target_id=excluded.target_id,kind=excluded.kind,display_name=excluded.display_name,source=excluded.source,status=excluded.status,valid_from_seq=excluded.valid_from_seq,revoked_at_seq=excluded.revoked_at_seq,updated_at=excluded.updated_at,revoked_at=excluded.revoked_at,task_id=excluded.task_id,payload_json=excluded.payload_json",
                (ann["id"], self.project_id, ann.get("target_id"), ann.get("kind", "name"),
                 ann.get("display_name"), ann.get("source", "user"), ann.get("status", "active"),
                 ann.get("valid_from_seq", 1), ann.get("revoked_at_seq"), ann.get("created_at"),
                 ann.get("updated_at"), ann.get("revoked_at"), ann.get("task_id"),
                 json.dumps(ann, ensure_ascii=False)),
            )
        return ann

    def revoke_annotation(self, annotation_id: str, at_seq: int, now: Optional[str] = None) -> Optional[Dict[str, Any]]:
        ann = self.get_annotation(annotation_id)
        if ann is None:
            return None
        if ann.get("revoked_at_seq") is not None:
            return ann
        ann["revoked_at_seq"] = at_seq
        ann["revoked_at"] = now or now_iso()
        # Keep payload status active so the annotation can still be effective when
        # viewing a snapshot older than the revocation seq (history preservation).
        return self.save_annotation(ann)

    def confirm_annotation(self, annotation_id: str) -> Optional[Dict[str, Any]]:
        ann = self.get_annotation(annotation_id)
        if ann is None:
            return None
        ann["confirmed"] = True
        evidence = list(ann.get("evidence") or [])
        evidence.append({"kind": "annotation", "ref": "manual-confirm", "label": "人工确认显示偏好（不等于数学证明）"})
        ann["evidence"] = evidence
        return self.save_annotation(ann)

    # ---------------- tasks ----------------
    def _task_from_row(self, row: sqlite3.Row) -> Dict[str, Any]:
        try:
            return json.loads(row["payload_json"])
        except ValueError:
            return {"id": row["id"], "snapshot_id": row["snapshot_id"], "status": row["status"]}

    def list_tasks(self, snapshot_id: Optional[str] = None) -> List[Dict[str, Any]]:
        with self.read() as conn:
            if snapshot_id:
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE project_id=? AND snapshot_id=? ORDER BY created_at, id",
                    (self.project_id, snapshot_id)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM tasks WHERE project_id=? ORDER BY created_at, id",
                                    (self.project_id,)).fetchall()
        return [self._task_from_row(r) for r in rows]

    def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        with self.read() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id=? AND project_id=?",
                               (task_id, self.project_id)).fetchone()
        return self._task_from_row(row) if row else None

    def find_task_by_key(self, snapshot_id: str, task_key: str) -> Optional[Dict[str, Any]]:
        with self.read() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE project_id=? AND snapshot_id=? AND task_key=?",
                               (self.project_id, snapshot_id, task_key)).fetchone()
        return self._task_from_row(row) if row else None

    def save_task(self, task: Dict[str, Any]) -> Dict[str, Any]:
        t = dict(task)
        t.setdefault("created_at", now_iso())
        t["updated_at"] = now_iso()
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO tasks(id,project_id,snapshot_id,task_key,kind,status,created_at,updated_at,payload_json) VALUES (?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET kind=excluded.kind,status=excluded.status,updated_at=excluded.updated_at,payload_json=excluded.payload_json",
                (t["id"], self.project_id, t.get("snapshot_id"), t.get("task_key") or t.get("cache_key") or t["id"],
                 t.get("kind"), t.get("status", "pending"), t["created_at"], t["updated_at"],
                 json.dumps(t, ensure_ascii=False)),
            )
        return t

    def tasks_count(self, snapshot_id: str) -> int:
        with self.read() as conn:
            row = conn.execute("SELECT COUNT(*) AS c FROM tasks WHERE project_id=? AND snapshot_id=?",
                               (self.project_id, snapshot_id)).fetchone()
        return int(row["c"])

    # ---------------- observations & activity & llm records ----------------
    def list_observations(self, snapshot_id: Optional[str] = None) -> List[Dict[str, Any]]:
        with self.read() as conn:
            if snapshot_id:
                rows = conn.execute(
                    "SELECT payload_json FROM observations WHERE project_id=? AND (snapshot_id=? OR snapshot_id IS NULL) ORDER BY created_at, id",
                    (self.project_id, snapshot_id)).fetchall()
            else:
                rows = conn.execute("SELECT payload_json FROM observations WHERE project_id=? ORDER BY created_at, id",
                                    (self.project_id,)).fetchall()
        out = []
        for row in rows:
            try:
                out.append(json.loads(row["payload_json"]))
            except ValueError:
                continue
        return out

    def save_observation(self, obs: Dict[str, Any]) -> Dict[str, Any]:
        o = dict(obs)
        o.setdefault("created_at", now_iso())
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO observations(id,project_id,snapshot_id,created_at,payload_json) VALUES (?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET snapshot_id=excluded.snapshot_id,payload_json=excluded.payload_json",
                (o["id"], self.project_id, o.get("snapshot_id"), o["created_at"],
                 json.dumps(o, ensure_ascii=False)),
            )
        return o

    def delete_observation(self, obs_id: str) -> bool:
        with self.tx() as conn:
            cur = conn.execute("DELETE FROM observations WHERE id=? AND project_id=?", (obs_id, self.project_id))
            return cur.rowcount > 0

    def add_activity(self, kind: str, title: str, detail: str = "", snapshot_id: Optional[str] = None) -> None:
        with self.tx() as conn:
            conn.execute("INSERT INTO activity(project_id,at,kind,title,detail,snapshot_id) VALUES (?,?,?,?,?,?)",
                         (self.project_id, now_iso(), kind, title, detail[:600], snapshot_id))

    def list_activity(self, limit: int = 30) -> List[Dict[str, Any]]:
        with self.read() as conn:
            rows = conn.execute(
                "SELECT id,at,kind,title,detail,snapshot_id FROM activity WHERE project_id=? ORDER BY id DESC LIMIT ?",
                (self.project_id, int(limit))).fetchall()
        return [dict(r) for r in rows]

    def record_llm_invocation(self, *, snapshot_id: Optional[str], task_id: Optional[str], provider: str,
                              model: str, status: str, request_payload: Any = None,
                              response_payload: Any = None, tokens_in: int = 0,
                              tokens_out: int = 0, latency_ms: int = 0) -> int:
        with self.tx() as conn:
            cur = conn.execute(
                "INSERT INTO llm_invocations(project_id,snapshot_id,task_id,provider,model,status,request_json,response_json,tokens_in,tokens_out,latency_ms,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (self.project_id, snapshot_id, task_id, provider, model, status,
                 json.dumps(request_payload, ensure_ascii=False) if request_payload is not None else None,
                 json.dumps(response_payload, ensure_ascii=False) if response_payload is not None else None,
                 int(tokens_in or 0), int(tokens_out or 0), int(latency_ms or 0), now_iso()),
            )
            return int(cur.lastrowid)

    def list_llm_invocations(self, snapshot_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        with self.read() as conn:
            if snapshot_id:
                rows = conn.execute(
                    "SELECT id,created_at,task_id,provider,model,status,tokens_in,tokens_out,latency_ms FROM llm_invocations "
                    "WHERE project_id=? AND snapshot_id=? ORDER BY id DESC LIMIT ?",
                    (self.project_id, snapshot_id, int(limit))).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id,created_at,task_id,provider,model,status,tokens_in,tokens_out,latency_ms FROM llm_invocations "
                    "WHERE project_id=? ORDER BY id DESC LIMIT ?", (self.project_id, int(limit))).fetchall()
        out = []
        for r in rows:
            out.append({
                "id": f"req_{r['id']}", "at": r["created_at"], "task_id": r["task_id"],
                "provider": r["provider"], "model": r["model"], "status": r["status"],
                "tokens_in": r["tokens_in"] or 0, "tokens_out": r["tokens_out"] or 0,
                "duration_ms": r["latency_ms"] or 0,
            })
        return out

    def count_llm_invocations(self, snapshot_id: Optional[str] = None) -> int:
        with self.read() as conn:
            if snapshot_id:
                row = conn.execute("SELECT COUNT(*) AS c FROM llm_invocations WHERE project_id=? AND snapshot_id=?",
                                   (self.project_id, snapshot_id)).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) AS c FROM llm_invocations WHERE project_id=?",
                                   (self.project_id,)).fetchone()
        return int(row["c"])
