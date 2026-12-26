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

from . import ANALYSIS_VERSION


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class Store:
    def __init__(self, path: str | Path, root: str | Path, project_id: str = "default",
                 project_name: Optional[str] = None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.root = Path(root).resolve()
        self.project_id = project_id
        self.lock = threading.RLock()
        self._init_db(project_name)

    def _connect(self) -> sqlite3.Connection:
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
                 json.dumps(raw, ensure_ascii=False)),
            )
            if set_current:
                conn.execute("UPDATE project_state SET current_snapshot_id=?, updated_at=? WHERE project_id=?",
                             (raw["id"], now_iso(), self.project_id))
            conn.execute("UPDATE projects SET updated_at=? WHERE id=?", (now_iso(), self.project_id))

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
                raw = json.loads(row["raw_json"])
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
            raw = json.loads(row["raw_json"])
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

    def get_snapshot_row(self, snapshot_id: str) -> Optional[Dict[str, Any]]:
        with self.read() as conn:
            row = conn.execute(
                "SELECT id,seq,label,status,parent_id,created_at,published_at,source_hash,raw_json FROM snapshots WHERE id=? AND project_id=?",
                (snapshot_id, self.project_id)).fetchone()
            if row is None:
                return None
            out = dict(row)
            raw = json.loads(out.pop("raw_json"))
            out["stats"] = raw.get("stats")
            out["rebuild"] = raw.get("rebuild")
            return out

    def list_snapshot_summaries(self) -> List[Dict[str, Any]]:
        current = self.current_snapshot_id()
        with self.read() as conn:
            rows = conn.execute(
                "SELECT id,seq,label,status,parent_id,created_at,published_at,source_hash,raw_json FROM snapshots WHERE project_id=? ORDER BY seq DESC",
                (self.project_id,)).fetchall()
        out = []
        for row in rows:
            raw = json.loads(row["raw_json"])
            out.append({
                "id": row["id"], "seq": row["seq"], "label": row["label"],
                "status": row["status"], "parent_id": row["parent_id"],
                "created_at": row["created_at"], "published_at": row["published_at"],
                "source_hash": row["source_hash"], "is_current": row["id"] == current,
                "stats": raw.get("stats"), "rebuild": raw.get("rebuild"),
            })
        return out

    # ---------------- analysis cache ----------------
    def get_analysis_cache(self) -> Dict[str, Any]:
        with self.read() as conn:
            rows = conn.execute("SELECT cache_key, result_json FROM analysis_cache").fetchall()
        out: Dict[str, Any] = {}
        for row in rows:
            try:
                out[row["cache_key"]] = json.loads(row["result_json"])
            except ValueError:
                continue
        return out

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
                    (key, ANALYSIS_VERSION, json.dumps(cache[key], ensure_ascii=False), now),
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
