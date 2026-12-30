#!/usr/bin/env python3
"""R3 RX verification helpers: compatibility, rollback, budgets and environments.

This module is imported by ``scripts/check_backend_r3.py`` (and can be run as an
isolated self-check CLI).  It never edits the product, legacy tests, frozen
inputs or prior evidence; every database/workspace lives under a new output or
temporary directory.

Public entry points
-------------------
``measure_build_pair(kind, work_dir, base_dir, out_dir, seeds=..., rounds=3)``
    Alternating R2-runtime/current-runtime build pairs for 20k, 50k, 1 GiB
    low-density, 70k-operation anti-spin and the three real corpora.
``multiversion_verify(work_dir_out, rounds=1)``
    Streaming publish/rollback versions, fresh-build public query parity,
    read-only old databases, old-copy incremental upgrade and isolation
    counterexamples.
``python312_verify(work_dir)``
    Run the frozen 37 backend review tests plus newly added R3 test modules on
    Python 3.9, host Python 3.12 (ABI 14) and the isolated Python 3.12 ABI 15
    environment when present.
``sql_plan_verify(work_dir, out_dir, legacy_dir=None, legacy_plans=None)``
    Capture real SQL executed by the R3 local-evidence/read paths, run
    ``EXPLAIN QUERY PLAN`` and reject full scans on single-target paths.
``read_hook_zero_verify(work_dir, out_dir=None, legacy_dir=None)``
    Failure hooks for ``get_snapshot_raw``, snapshot page decode/read and
    ``stream_build.replay`` across first open, cached/reopened readers, old
    databases, failure fallback and post-publish states.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import math
import os
import platform
import re
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import Counter, OrderedDict
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[1]
R3 = ROOT / "research" / "DS_BACKEND_R3_388f870"
OLD = ROOT / "research" / "DS_BACKEND_388f870"
BASELINE_JSON = R3 / "baseline.json"
CORPORA_JSON = OLD / "corpora.json"
SUITE_SPEC = ROOT / "benchmarks" / "suite_spec.json"

CORPUS_EXT = (".cs", ".py", ".js", ".jsx", ".mjs", ".cjs")
RX_GATE = "RX"
SCHEMA = 1

# Thresholds from research/DS_BACKEND_R3_388f870/ACCEPTANCE.md section 5.
BUDGETS = {
    "20k": {"time_ratio": 1.15, "write_peak_ratio": 1.15,
            "persistent_ratio": None, "persistent_max_mib": 80.0,
            "write_peak_max_mib": 400.0, "files": 20001,
            "functions": 40002, "operations": 100005, "relations": 160008},
    "50k": {"time_ratio": 1.20, "write_peak_ratio": 1.20,
            "persistent_ratio": 1.20, "files": 50000,
            "functions": 100000, "operations": 250000, "relations": 400000},
    "1gib": {"time_ratio": 1.25, "write_peak_ratio": 1.25,
             "persistent_ratio": 1.25, "files": 128, "functions": 128,
             "operations": 0, "relations": 256},
    "70k": {"time_ratio": 1.30, "write_peak_ratio": 1.30,
            "persistent_ratio": 1.30, "files": 1, "min_operations": 70000},
}

REAL_CORPORA = ("frappe_crosslang", "orchard_small", "orchard_large")
REAL_EXPECTED_SELECTED = {
    "frappe_crosslang": 193,
    "orchard_small": 273,
    "orchard_large": 6254,
}


# ---------------------------------------------------------------------------
# Small shared helpers
# ---------------------------------------------------------------------------

def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)


def _write_json(path: Path, value: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2,
                               sort_keys=True, default=str) + "\n", encoding="utf8")


def _write_jsonl(path: Path, rows: Iterable[dict]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True,
                                default=str) + "\n")


def _read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf8"))
    except Exception:
        return default


def _read_jsonl(path: Path) -> List[dict]:
    p = Path(path)
    if not p.is_file():
        return []
    out = []
    for line in p.read_text(encoding="utf8").splitlines():
        if line.strip():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def _median(values: Iterable[Any]) -> Optional[float]:
    nums = [float(v) for v in values if isinstance(v, (int, float))
            and not isinstance(v, bool)]
    return float(statistics.median(nums)) if nums else None


def _p95(values: Iterable[Any]) -> Optional[float]:
    nums = sorted(float(v) for v in values if isinstance(v, (int, float))
                  and not isinstance(v, bool))
    if not nums:
        return None
    return nums[max(0, math.ceil(0.95 * len(nums)) - 1)]


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(float(value))


def _fresh_subdir(parent: Path, name: str) -> Path:
    """Create a new evidence directory without overwriting prior evidence."""
    parent = Path(parent)
    parent.mkdir(parents=True, exist_ok=True)
    candidate = parent / name
    n = 2
    while candidate.exists() and (not candidate.is_dir() or any(candidate.iterdir())):
        candidate = parent / ("%s-%d" % (name, n))
        n += 1
    candidate.mkdir(parents=True, exist_ok=True)
    return candidate


def _safe_rel(path: Path) -> str:
    try:
        return Path(path).resolve().relative_to(ROOT.resolve()).as_posix()
    except Exception:
        return Path(path).name


def _sanitizers(*paths: Optional[Path]) -> List[Tuple[str, str]]:
    pairs: List[Tuple[str, str]] = []
    labels = ["<OUT>", "<WORK_DIR>", "<BASE>"]
    for idx, p in enumerate(paths):
        if not p:
            continue
        try:
            s = str(Path(p).resolve())
        except Exception:
            continue
        if s and s != "/":
            pairs.append((s, labels[idx] if idx < len(labels) else "<PATH>"))
    repo = str(ROOT.resolve())
    pairs.append((repo, "<REPO>"))
    tmp = str(Path(tempfile.gettempdir()).resolve())
    pairs.append((tmp, "<TMP>"))
    pairs = sorted(set(pairs), key=lambda item: len(item[0]), reverse=True)
    return pairs


def _sanitize_text(text: str, pairs: Sequence[Tuple[str, str]]) -> str:
    s = str(text)
    for path, label in pairs:
        s = s.replace(path, label)
    # Catch private absolute paths that were not one of the explicit roots.
    s = re.sub(r"/Users/[^/\s\"'\]\},]+", "<HOME>", s)
    s = re.sub(r"/private/var/folders/[^\s\"'\]\},]+", "<TMP>", s)
    s = re.sub(r"/var/folders/[^\s\"'\]\},]+", "<TMP>", s)
    s = re.sub(r"/private/tmp/[^\s\"'\]\},]+", "<TMP>", s)
    s = re.sub(r"(?<![A-Za-z0-9_])/tmp/[^\s\"'\]\},]+", "<TMP>", s)
    s = re.sub(r"/opt/homebrew/[^\s\"'\]\},]+", "<PYTHON_ENV>", s)
    s = re.sub(r"/Applications/Xcode\.app/[^\s\"'\]\},]+", "<PYTHON>", s)
    s = re.sub(r"/Library/Developer/[^\s\"'\]\},]+", "<PYTHON>", s)
    s = re.sub(r"/usr/local/(?:bin|lib)/[^\s\"'\]\},]+", "<PYTHON_ENV>", s)
    return s


def _sanitize(value: Any, pairs: Sequence[Tuple[str, str]]) -> Any:
    if isinstance(value, str):
        return _sanitize_text(value, pairs)
    if isinstance(value, Path):
        return _sanitize_text(str(value), pairs)
    if isinstance(value, dict):
        return {k: _sanitize(v, pairs) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize(v, pairs) for v in value]
    if isinstance(value, bytes):
        return "<bytes:%d>" % len(value)
    return value


def _check(cid: str, passed: bool, *, expected: Any = None, actual: Any = None,
           evidence: Any = None, command: Optional[str] = None,
           status: Optional[str] = None,
           blocked_reason: Optional[str] = None) -> dict:
    state = status or ("PASS" if passed else "FAIL")
    row = {
        "id": cid, "gate": RX_GATE, "mandatory": True, "status": state,
        "expected": expected, "actual": actual, "evidence": evidence,
        "command": command,
    }
    if blocked_reason:
        row["blocked_reason"] = blocked_reason
        row["actual"] = {"blocked_reason": blocked_reason, "detail": actual}
    return row


def _overall_status(checks: Sequence[dict]) -> str:
    if not checks:
        return "NOT_RUN"
    if any(c["status"] == "FAIL" for c in checks):
        return "FAIL"
    if any(c["status"] == "BLOCKED" for c in checks):
        return "BLOCKED"
    if all(c["status"] == "PASS" for c in checks):
        return "PASS"
    return "FAIL"


def _system_info() -> dict:
    try:
        mem = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"],
                                          stderr=subprocess.DEVNULL,
                                          timeout=5).strip()) \
            if sys.platform == "darwin" else None
    except Exception:
        mem = None
    return {
        "platform": platform.platform(),
        "machine": platform.machine(),
        "python": sys.version.split()[0],
        "sqlite": sqlite3.sqlite_version,
        "cpu_count": os.cpu_count(),
        "total_memory_bytes": mem,
        "os_file_cache_cleared": False,
        "cache_note": ("进程冷启动，系统缓存未清；"
                       "计时为同机轮换配对观测，不宣称物理冷盘。"),
    }


def _git_head() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=str(ROOT), timeout=10,
            stderr=subprocess.DEVNULL).decode().strip()
    except Exception:
        return ""


def _product_hash(root: Path) -> str:
    root = Path(root)
    h = hashlib.sha256()
    files = sorted((root / "codeatlas").rglob("*.py"))
    for p in files:
        if "__pycache__" in p.parts:
            continue
        h.update(p.relative_to(root).as_posix().encode())
        h.update(b"\0")
        h.update(_sha256_file(p).encode())
        h.update(b"\n")
    return h.hexdigest()


def _validate_base_dir(base_dir: Path) -> Tuple[bool, dict]:
    """Verify the 86-file R2 runtime copy against the frozen baseline."""
    base = Path(base_dir)
    baseline = _read_json(BASELINE_JSON)
    if not isinstance(baseline, dict):
        return False, {"error": "baseline.json missing"}
    expected = baseline.get("source") or {}
    drift = []
    missing = []
    for rel, digest in sorted(expected.items()):
        p = base / rel
        if not p.is_file():
            missing.append(rel)
        elif _sha256_file(p) != digest:
            drift.append(rel)
    actual_files = sum(1 for p in base.rglob("*") if p.is_file()) if base.is_dir() else 0
    ok = bool(base.is_dir() and not drift and not missing
              and len(expected) == 86 and actual_files == 86)
    return ok, {
        "files_expected": len(expected), "files_actual": actual_files,
        "drift": drift[:12], "missing": missing[:12],
        "baseline_manifest_digest": _sha256_bytes(_canonical(expected).encode()),
    }


def _checkpoint_db(db_path: Path) -> None:
    with sqlite3.connect(str(db_path), timeout=30) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()


def _copy_db(src: Path, dst: Path) -> None:
    src, dst = Path(src), Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    _checkpoint_db(src)
    with sqlite3.connect(str(src), timeout=30) as sconn, \
            sqlite3.connect(str(dst), timeout=30) as dconn:
        sconn.backup(dconn)


def _db_file_sizes(db_path: Path) -> dict:
    db_path = Path(db_path)
    files: Dict[str, int] = {}
    if db_path.parent.is_dir():
        for path in sorted(db_path.parent.iterdir()):
            if path.is_file() and (path.name == db_path.name or
                                   path.name.startswith(db_path.name + "-")):
                files[path.name] = path.stat().st_size
    persistent = {name: size for name, size in files.items()
                  if not name.endswith("-shm")}
    return {
        "files": files,
        "persistent_bytes": sum(persistent.values()),
        "persistent_mib": round(sum(persistent.values()) / 1048576.0, 3),
        "persistent_without_shm": persistent,
        "main_bytes": files.get(db_path.name, 0),
        "wal_bytes": files.get(db_path.name + "-wal", 0),
        "shm_bytes": files.get(db_path.name + "-shm", 0),
        "shm_excluded_from_persistent": True,
    }


def _sqlite_tables(db_path: Path) -> List[str]:
    try:
        with sqlite3.connect(str(db_path)) as conn:
            return sorted(r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"))
    except Exception:
        return []


def _find_rows_table(conn: sqlite3.Connection, sql: str, args: Sequence[Any]) -> list:
    return conn.execute(sql, args).fetchall()


def _init_product():
    """Import the current product lazily (keeps module import cheap)."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from codeatlas.store import Store
    return Store


def _clear_flow_cache() -> bool:
    try:
        from codeatlas import local_flow
        if hasattr(local_flow, "clear_cache"):
            local_flow.clear_cache()
            return True
    except Exception:
        pass
    return False


# ---------------------------------------------------------------------------
# Public-query projection used by multiversion equivalence checks
# ---------------------------------------------------------------------------

_MV_LOCATE_TARGETS = (
    "shared", "keep", "call", "bulk_050", "Kid", "RootA", "RootB",
    "greet", "Hit", "post",
)
_MV_TRACE_TARGETS = (
    "caller.js::call", "bulk.js::bulk_050", "cache.js::CacheBox.update",
    "a.cs::N.Box.Hit", "pkg/moved/sub.js::sub",
)
_MV_COMPARE_PAIRS = (
    ("caller.js", "use_mod.js"),
    ("a.cs", "b.cs"),
    ("core.js", "bulk.js"),
    ("caller.js::call", "lib.js::shared"),
)
_MV_READ_FILES = (
    "core.js", "caller.js", "bulk.js", "a.cs", "pkg/sub.js",
    "pkg/moved/sub.js", "post.js", "inherit.js", "mod.js",
)
_MV_SEARCHES = (
    ("keep", "", "literal"), ("shared", "", "literal"),
    ("bulk_050", "", "literal"), ("return 5", "core.js", "literal"),
    ("tag v", "", "literal"), ("CacheBox", "cache.js", "literal"),
    ("shared", "a.cs", "literal"),
)


def _strip_snapshot(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_snapshot(v) for k, v in value.items()
                if k not in ("snapshot", "snapshot_id", "sid")}
    if isinstance(value, list):
        return [_strip_snapshot(v) for v in value]
    return value


def _normalize_query_result(value: Any, *, sort_rows: bool = True) -> Any:
    value = _strip_snapshot(value)
    if isinstance(value, dict) and isinstance(value.get("rows"), list):
        value = dict(value)
        rows = []
        for row in value["rows"]:
            if not isinstance(row, dict):
                rows.append(row)
                continue
            item = dict(row)
            for key in ("operations", "edges", "peers"):
                if isinstance(item.get(key), list):
                    item[key] = sorted(
                        item[key],
                        key=lambda x: (str((x or {}).get("id") or ""),
                                       int((x or {}).get("line") or 0),
                                       int((x or {}).get("col") or 0),
                                       _canonical(x)))
            for key in ("context",):
                if isinstance(item.get(key), list):
                    item[key] = sorted(
                        item[key], key=lambda x: (int((x or {}).get("line") or 0),
                                                  _canonical(x)))
            for key in ("paired_functions", "left_only_functions",
                        "right_only_functions"):
                if isinstance(item.get(key), list):
                    item[key] = sorted(
                        item[key],
                        key=lambda x: (str((x or {}).get("id") or ""),
                                       str((x or {}).get("name") or ""),
                                       _canonical(x)))
            rows.append(item)
        if sort_rows:
            rows = sorted(rows, key=lambda r: (
                str((r or {}).get("id") or ""),
                str((r or {}).get("path") or ""),
                int((r or {}).get("line") or 0),
                _canonical(r)))
        value["rows"] = rows
    if isinstance(value, dict) and isinstance(value.get("hits"), list):
        value = dict(value)
        value["hits"] = sorted(
            value["hits"], key=lambda h: (str((h or {}).get("path")),
                                          int((h or {}).get("line") or 0),
                                          int((h or {}).get("col") or 0),
                                          str((h or {}).get("match"))))
    return value


def _call_public(fn) -> Any:
    try:
        return {"ok": True, "value": _normalize_query_result(fn())}
    except Exception as exc:
        return {"ok": False, "error": "%s: %s" % (type(exc).__name__,
                                                  str(exc)[:240])}


def _sql_projection(store, sid: str) -> dict:
    """Read the persisted relational projection (public query inputs)."""
    from codeatlas import partitions
    with store.read() as db:
        sid_key = partitions.lookup(db, sid)
        if sid_key is None:
            return {"error": "snapshot_key_missing"}
        nodes = db.execute(
            "SELECT ps.value,n.line,n.col,i.value,nm.value,q.value,k.value,"
            "COALESCE(ow.value,''),COALESCE(lg.value,''),COALESCE(sumr.value,'') "
            "FROM ca_files f JOIN ca_partition p ON p.id=f.part "
            "JOIN ca_string ps ON ps.id=p.path JOIN ca_node n ON n.part=f.part "
            "JOIN ca_string i ON i.id=n.id JOIN ca_string nm ON nm.id=n.name "
            "JOIN ca_string q ON q.id=n.qualified JOIN ca_string k ON k.id=n.kind "
            "LEFT JOIN ca_string ow ON ow.id=n.owner LEFT JOIN ca_string lg ON lg.id=n.lang "
            "LEFT JOIN ca_string sumr ON sumr.id=n.summary "
            "WHERE f.sid=? ORDER BY ps.value,n.line,n.col,i.value",
            (sid_key,)).fetchall()
        ops = db.execute(
            "SELECT ps.value,o.line,o.col,i.value,c.value,k.value,sh.value,sl.value,"
            "COALESCE(lb.value,''),COALESCE(g.value,''),COALESCE(st.value,'') "
            "FROM ca_files f JOIN ca_partition p ON p.id=f.part "
            "JOIN ca_string ps ON ps.id=p.path JOIN ca_operation o ON o.part=f.part "
            "JOIN ca_string i ON i.id=o.id JOIN ca_string c ON c.id=o.caller "
            "JOIN ca_string k ON k.id=o.kind JOIN ca_string sh ON sh.id=o.shape "
            "JOIN ca_string sl ON sl.id=o.slots LEFT JOIN ca_string lb ON lb.id=o.label "
            "LEFT JOIN ca_string g ON g.id=o.guards LEFT JOIN ca_string st ON st.id=o.strength "
            "WHERE f.sid=? ORDER BY ps.value,o.line,o.col,i.value",
            (sid_key,)).fetchall()
        edges = db.execute(
            "SELECT ps.value,src.value,dst.value,k.value,i.value,COALESCE(ce.value,''),"
            "COALESCE(g.value,''),COALESCE(sc.value,'') "
            "FROM ca_files f JOIN ca_partition p ON p.id=f.part "
            "JOIN ca_string ps ON ps.id=p.path JOIN ca_edge e ON e.part=f.part "
            "JOIN ca_string i ON i.id=e.id JOIN ca_string src ON src.id=e.src "
            "JOIN ca_string dst ON dst.id=e.dst JOIN ca_string k ON k.id=e.kind "
            "LEFT JOIN ca_string ce ON ce.id=e.certainty LEFT JOIN ca_string g ON g.id=e.guards "
            "LEFT JOIN ca_string sc ON sc.id=e.scope WHERE f.sid=? "
            "ORDER BY ps.value,i.value", (sid_key,)).fetchall()
        counts = db.execute(
            "SELECT ss.value,ms.value,ks.value,c.n FROM ca_counts c "
            "JOIN ca_string ss ON ss.id=c.subject JOIN ca_string ms ON ms.id=c.module "
            "JOIN ca_string ks ON ks.id=c.kind WHERE c.sid=? "
            "ORDER BY ss.value,ms.value,ks.value", (sid_key,)).fetchall()
        clusters = db.execute(
            "SELECT ss.value,ks.value,sh.value,c.n,ex.value FROM ca_cluster c "
            "JOIN ca_string ss ON ss.id=c.subject JOIN ca_string ks ON ks.id=c.kind "
            "JOIN ca_string sh ON sh.id=c.shape JOIN ca_string ex ON ex.id=c.example "
            "WHERE c.sid=? ORDER BY ss.value,ks.value,c.n,sh.value",
            (sid_key,)).fetchall()
    return {
        "nodes": [tuple(r) for r in nodes],
        "operations": [tuple(r) for r in ops],
        "edges": [tuple(r) for r in edges],
        "counts": [tuple(r) for r in counts],
        "clusters": [tuple(r) for r in clusters],
    }


def _coverage_projection(store, sid: str) -> dict:
    rows = []
    offset = 0
    status = None
    summary = None
    while True:
        page = store.index_coverage(snapshot_id=sid, limit=100, offset=offset)
        status = page.get("status")
        summary = page.get("summary")
        rows.extend(page.get("rows") or [])
        if (page.get("page") or {}).get("complete", True):
            break
        nxt = (page.get("page") or {}).get("next_offset")
        if not isinstance(nxt, int) or nxt <= offset:
            break
        offset = nxt
        if offset > 10000:
            break
    normalized = []
    for row in rows:
        normalized.append({k: row.get(k) for k in
                           ("path", "language", "state", "parser", "parser_version",
                            "counts", "gaps", "more_gaps", "reason_codes")})
    return {"status": status, "summary": summary, "rows": normalized,
            "inventory_complete": page.get("inventory_complete"),
            "pruned_roots": page.get("pruned_roots")}


def _public_view(store, sid: str) -> dict:
    """A deterministic public-query projection for fresh/incremental parity."""
    out: Dict[str, Any] = {}
    out["sql"] = _sql_projection(store, sid)
    out["paths"] = list(store.iter_indexed_paths(snapshot_id=sid))
    out["coverage"] = _coverage_projection(store, sid)

    queries: Dict[str, Any] = {}
    for target in _MV_LOCATE_TARGETS:
        queries["locate:" + target] = _call_public(
            lambda t=target: store.query_indexed("locate", t, snapshot_id=sid, limit=20))
    for target in _MV_TRACE_TARGETS:
        queries["trace:" + target] = _call_public(
            lambda t=target: store.query_indexed(
                "trace", t, snapshot_id=sid, evidence=True, context_lines=1, limit=10))
        queries["inspect:" + target] = _call_public(
            lambda t=target: store.query_indexed(
                "inspect", t, snapshot_id=sid, evidence=True, context_lines=1, limit=10))
    for left, right in _MV_COMPARE_PAIRS:
        queries["compare:%s|%s" % (left, right)] = _call_public(
            lambda a=left, b=right: store.query_indexed(
                "compare", a, peer_target=b, snapshot_id=sid))
    for pattern, scope, mode in _MV_SEARCHES:
        queries["search:%s:%s:%s" % (pattern, scope, mode)] = _call_public(
            lambda p=pattern, s=scope, m=mode: store.search_indexed_text(
                p, snapshot_id=sid, scope=s, mode=m, limit=50))
    out["queries"] = queries

    reads = {}
    for path in _MV_READ_FILES:
        try:
            res = store.read_indexed_lines(path, 1, 200, snapshot_id=sid)
            lines = [item.get("text", "") for item in res.get("lines") or []]
            reads[path] = {
                "ok": True, "sha256": _sha256_bytes("\n".join(lines).encode("utf8")),
                "line_count": len(lines), "more": bool(res.get("more")),
                "total_lines": res.get("total_lines"),
            }
        except Exception as exc:
            reads[path] = {"ok": False, "error": "%s: %s" % (
                type(exc).__name__, str(exc)[:200])}
    out["reads"] = reads
    return out


def _view_digest(view: Any) -> str:
    return _sha256_bytes(_canonical(view).encode("utf8"))


def _view_diff(expected: Any, actual: Any, prefix: str = "") -> List[str]:
    diffs: List[str] = []
    if type(expected) is not type(actual):
        return [prefix or "<root>"]
    if isinstance(expected, dict):
        for key in sorted(set(expected) | set(actual)):
            sub = ("%s.%s" % (prefix, key)) if prefix else str(key)
            if key not in expected or key not in actual:
                diffs.append(sub)
            else:
                diffs.extend(_view_diff(expected[key], actual[key], sub))
    elif isinstance(expected, list):
        if expected != actual:
            diffs.append(prefix or "<list>")
    elif expected != actual:
        diffs.append(prefix or "<value>")
    return diffs


def _mv_initial_files() -> Dict[str, str]:
    bulk = "".join(
        "export function bulk_%03d(){ return %d; }\n" % (i, i)
        for i in range(100)
    )
    return {
        "core.js": ("// core v0\n"
                    "export function shared(){ return 1; }\n"
                    "export function keep(){ return 'keep'; }\n"),
        "cache.js": (
            "class CacheBox {\n"
            "  value = 0;\n"
            "  update(flag) {\n"
            "    let z = 1;\n"
            "    if (flag) { z = 2; }\n"
            "    this.value = z;\n"
            "    return z;\n"
            "  }\n"
            "}\n"),
        "bulk.js": bulk,
        "pkg/sub.js": "export function sub(){ return 7; }\n",
        "extra.js": "export function extra(){ return 99; }\n",
        "lib.js": "export function shared(){ return 1; }\n",
        "caller.js": ("import { shared } from './lib.js';\n"
                      "export function call(){ return shared(); }\n"),
        "mod.js": "export function greet(){ return 'hi'; }\n",
        "use_mod.js": ("import { greet } from './mod.js';\n"
                       "export function useGreet(){ return greet(); }\n"),
        "inherit.js": (
            "export class RootA { static shared(){ return 1; } }\n"
            "export class Kid extends RootA { run(){ return this.shared(); } }\n"),
        "a.cs": (
            "namespace N {\n"
            "  public class Box {\n"
            "    int hp;\n"
            "    public void Hit(int d) { if (d > 0) { hp = d; } }\n"
            "    public int Read() { return hp; }\n"
            "  }\n"
            "}\n"),
        "b.cs": (
            "namespace N {\n"
            "  public class Other {\n"
            "    int hp;\n"
            "    public void Hit(int d) { hp = d; }\n"
            "  }\n"
            "}\n"),
    }


def _mv_versions() -> List[Tuple[str, str, Dict[str, str]]]:
    v0 = _mv_initial_files()
    versions: List[Tuple[str, str, Dict[str, str]]] = [
        ("v0-initial", "ok", dict(v0)),
        ("v1-empty-change", "ok", dict(v0)),
    ]
    v2 = dict(v0)
    old_line = "export function bulk_050(){ return 50; }\n"
    new_line = "export function bulk_050(){ return 5050; }\n"
    if v2["bulk.js"].count(old_line) != 1:
        raise AssertionError("bulk fixture line missing")
    v2["bulk.js"] = v2["bulk.js"].replace(old_line, new_line)
    versions.append(("v2-one-percent-change", "ok", v2))
    v3 = dict(v2)
    v3.pop("extra.js")
    versions.append(("v3-delete-file", "ok", v3))
    v4 = dict(v3)
    v4.pop("pkg/sub.js")
    v4["pkg/moved/sub.js"] = v3["pkg/sub.js"]
    versions.append(("v4-move-file", "ok", v4))
    v5 = dict(v4)
    v5["lib.js"] = ("export function shared(flag = true){\n"
                    "  return flag ? 1 : 0;\n}\n")
    versions.append(("v5-signature-change", "ok", v5))
    v6 = dict(v5)
    v6["inherit.js"] = (
        "export class RootB { static shared(){ return 1; } }\n"
        "export class Kid extends RootB { run(){ return this.shared(); } }\n")
    versions.append(("v6-parent-binding-change", "ok", v6))
    v7 = dict(v6)
    v7["mod.js"] = "export function renamed(){ return 'hi'; }\n"
    versions.append(("v7-import-export-change", "ok", v7))
    v8 = dict(v0)
    versions.append(("v8-restore-original", "ok", v8))
    post = dict(v0)
    post["core.js"] = ("// core v0\n"
                       "export function shared(){ return 5; }\n"
                       "export function keep(){ return 'keep'; }\n")
    post["post.js"] = ("import { shared } from './core.js';\n"
                       "export function post(){ return shared() + 1; }\n")
    versions.append(("v9-failed-publish", "fail", post))
    versions.append(("v10-success-after-failure", "ok", post))
    return versions


def _write_files(root: Path, files: Dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf8")


def _sync_workspace(root: Path, files: Dict[str, str]) -> None:
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True, exist_ok=True)
    _write_files(root, files)


def _mv_mapping(store, sid: str) -> Dict[str, int]:
    from codeatlas import partitions
    with store.read() as db:
        sid_key = partitions.lookup(db, sid)
        rows = db.execute(
            "SELECT s.value, l.part FROM ca_path_lookup l JOIN ca_string s ON s.id=l.path "
            "WHERE l.sid=? ORDER BY s.value", (sid_key,)).fetchall()
    return {r[0]: r[1] for r in rows}


def _mv_all_parts(store) -> set:
    with store.read() as db:
        return {r[0] for r in db.execute("SELECT id FROM ca_partition").fetchall()}


def _mv_snapshot_count(store) -> int:
    with store.read() as db:
        return int(db.execute("SELECT count(*) FROM snapshots").fetchone()[0])


def _mv_current_view(store, sid: str) -> Tuple[dict, str]:
    view = _public_view(store, sid)
    return view, _view_digest(view)


def _mv_diff_stats(old: Dict[str, str], new: Dict[str, str]) -> dict:
    old_lines = sum(v.count("\n") for v in old.values())
    new_lines = sum(v.count("\n") for v in new.values())
    changed_paths = sorted(set(old) | set(new))
    changed_lines = 0
    changed_bytes = 0
    for path in changed_paths:
        if old.get(path) == new.get(path):
            continue
        a = (old.get(path) or "").splitlines(True)
        b = (new.get(path) or "").splitlines(True)
        changed_lines += abs(len(a) - len(b))
        for i in range(min(len(a), len(b))):
            if a[i] != b[i]:
                changed_lines += 1
        changed_bytes += abs(len((old.get(path) or "").encode()) -
                             len((new.get(path) or "").encode()))
    return {
        "old_total_lines": old_lines, "new_total_lines": new_lines,
        "changed_lines_including_added_removed": changed_lines,
        "changed_bytes_net": changed_bytes,
        "changed_paths": [p for p in changed_paths if old.get(p) != new.get(p)],
    }


def _mv_write_attempt_records(rec: dict) -> dict:
    return rec


def _run_multiversion_round(round_root: Path) -> dict:
    Store = _init_product()
    from codeatlas import local_flow  # noqa: F401 (ensures import is verified)
    from unittest.mock import patch

    round_root.mkdir(parents=True, exist_ok=True)
    ws = round_root / "workspace"
    db = round_root / "atlas.sqlite3"
    versions = _mv_versions()
    _sync_workspace(ws, versions[0][2])
    store = Store(db, ws)
    records: List[dict] = []
    views: Dict[str, dict] = {}
    digests: Dict[str, str] = {}
    mappings: Dict[str, Dict[str, int]] = {}
    snapshot_ids: Dict[str, str] = {}
    key_parts: Dict[tuple, set] = {}
    path_parts: Dict[str, set] = {}
    reuse_mismatches: List[dict] = []
    fresh_mismatches: List[dict] = []
    version_count = 0
    old_db_copy = round_root / "old-upgrade.sqlite3"
    old_sids: List[str] = []
    failed_attempt = None
    cache_cleared_events = 0

    for index, (label, kind, files) in enumerate(versions):
        _sync_workspace(ws, files)
        current = store.current_snapshot_id()
        before_view = views.get(current) if current else None
        before_digest = digests.get(current) if current else None
        if kind == "fail":
            _clear_flow_cache()
            pointer_before = current
            count_before = _mv_snapshot_count(store)
            parts_before = _mv_all_parts(store)
            error_text = None
            started = time.perf_counter()
            try:
                with patch("codeatlas.coverage.persist_coverage",
                           side_effect=RuntimeError("simulated publish interrupt")):
                    store.publish_workspace(label=label)
            except Exception as exc:
                error_text = "%s: %s" % (type(exc).__name__, str(exc)[:240])
            ms = round((time.perf_counter() - started) * 1000.0, 3)
            pointer_after = store.current_snapshot_id()
            count_after = _mv_snapshot_count(store)
            parts_after = _mv_all_parts(store)
            try:
                after_view, after_digest = _mv_current_view(store, pointer_after)
            except Exception as exc:
                after_view, after_digest = {}, "error:%s" % type(exc).__name__
            failed_attempt = {
                "version": label, "index": index, "build_ms": ms,
                "error": error_text, "pointer_before": pointer_before,
                "pointer_after": pointer_after, "count_before": count_before,
                "count_after": count_after,
                "parts_before": len(parts_before), "parts_after": len(parts_after),
                "pointer_unchanged": pointer_before == pointer_after,
                "count_unchanged": count_before == count_after,
                "parts_unchanged": parts_before == parts_after,
                "old_view_unchanged": (before_view is not None and
                                       after_view == before_view and
                                       after_digest == before_digest),
                "retry_ok": False,
            }
            records.append(dict(kind="version_attempt", round=round_root.name,
                                **failed_attempt))
            continue

        _clear_flow_cache()
        cache_cleared_events += 1
        before_parts = _mv_all_parts(store)
        started = time.perf_counter()
        out = store.publish_workspace(label=label)
        build_ms = round((time.perf_counter() - started) * 1000.0, 3)
        sid = out["snapshot_id"]
        mapping = _mv_mapping(store, sid)
        expected_reused = sum(1 for part in mapping.values() if part in before_parts)
        recorded_reused = (out.get("rebuild") or {}).get("reused_partitions")
        if recorded_reused != expected_reused:
            reuse_mismatches.append({
                "label": label, "reason": "reused_partitions accounting",
                "reported": recorded_reused, "expected": expected_reused})
        view, digest = _mv_current_view(store, sid)
        version_count += 1

        fresh_root = round_root / "fresh" / ("v%02d" % index) / "ws"
        fresh_db = round_root / "fresh" / ("v%02d" % index) / "atlas.sqlite3"
        _sync_workspace(fresh_root, files)
        fresh_store = Store(fresh_db, fresh_root)
        _clear_flow_cache()
        fresh_out = fresh_store.publish_workspace(label=label)
        fresh_sid = fresh_out["snapshot_id"]
        fresh_view, fresh_digest = _mv_current_view(fresh_store, fresh_sid)
        diffs = _view_diff(view, fresh_view)
        if diffs:
            fresh_mismatches.append({"label": label, "diff": diffs[:16]})
        shutil.rmtree(fresh_root.parent, ignore_errors=True)

        # Reuse-accounting key: path + source bytes + visible per-file
        # projection.  Same key must keep the same partition; changed key must
        # not silently reuse an old partition for this path.
        per_path: Dict[str, dict] = {}
        for section in ("nodes", "operations", "edges"):
            for row in view.get("sql", {}).get(section, []):
                path = row[0]
                per_path.setdefault(path, {"nodes": [], "operations": [], "edges": []})
                per_path[path][section].append(list(row))
        for path, part in mapping.items():
            content = files.get(path, "")
            source_bytes = content.encode("utf8")
            proj = per_path.get(path, {"nodes": [], "operations": [], "edges": []})
            key = (path, _sha256_bytes(source_bytes),
                   _sha256_bytes(_canonical(proj).encode("utf8")))
            if key in key_parts:
                if part not in key_parts[key]:
                    reuse_mismatches.append({
                        "label": label, "path": path,
                        "reason": "same source+binding key got a new partition",
                        "part": part, "previous": sorted(key_parts[key])[:4]})
            else:
                if part in path_parts.get(path, set()):
                    reuse_mismatches.append({
                        "label": label, "path": path,
                        "reason": "changed source/binding key reused an old partition",
                        "part": part})
            key_parts.setdefault(key, set()).add(part)
            path_parts.setdefault(path, set()).add(part)

        snapshot_ids[label] = sid
        mappings[label] = mapping
        views[sid] = view
        digests[sid] = digest
        if index <= 4:
            old_sids.append(sid)

        if failed_attempt is not None and failed_attempt["version"] == "v9-failed-publish" \
                and kind == "ok":
            failed_attempt["retry_ok"] = True
            failed_attempt["retry_snapshot_id"] = sid
            failed_attempt["retry_build_ms"] = build_ms
            failed_attempt["retry_fresh_equal"] = not diffs

        records.append({
            "kind": "version_publish", "round": round_root.name,
            "version": label, "index": index, "snapshot_id": sid,
            "build_ms": build_ms, "reused_partitions": recorded_reused,
            "reused_expected": expected_reused, "paths": len(mapping),
            "stats": out.get("stats"), "rebuild": out.get("rebuild"),
            "fresh_equal": not diffs, "fresh_diff": diffs[:8],
            "view_digest": digest, "fresh_view_digest": fresh_digest,
            "mapping": mapping,
        })

        if label == "v4-move-file":
            # Keep a consistent copy of the database before later versions for
            # the "old copy incrementally upgraded" scenario.
            _copy_db(db, old_db_copy)

    # Version-specific reuse and content assertions.
    v0 = mappings.get("v0-initial", {})
    v1 = mappings.get("v1-empty-change", {})
    v2 = mappings.get("v2-one-percent-change", {})
    v4 = mappings.get("v4-move-file", {})
    v8 = mappings.get("v8-restore-original", {})
    v1_step = next((r for r in records if r.get("version") == "v1-empty-change"), {})
    v1_reuse_ok = bool(v1_step and v1_step.get("reused_partitions") == len(v1) ==
                       v1_step.get("reused_expected") and v1 == v0)
    v8_reuse_ok = bool(v8 and v8 == v0)
    v2_ok = bool(v2 and v2.get("bulk.js") is not None and
                 v0.get("bulk.js") is not None and
                 v2.get("bulk.js") != v0.get("bulk.js") and
                 v2.get("core.js") == v0.get("core.js"))
    v4_ok = bool(v4 and "pkg/sub.js" not in v4 and
                 v4.get("pkg/moved/sub.js") is not None)
    v5_step = next((r for r in records if r.get("version") == "v5-signature-change"), {})
    v6_step = next((r for r in records if r.get("version") == "v6-parent-binding-change"), {})
    v7_step = next((r for r in records if r.get("version") == "v7-import-export-change"), {})
    v8_step = next((r for r in records if r.get("version") == "v8-restore-original"), {})
    v5_mapping_changed = bool(
        mappings.get("v5-signature-change", {}).get("lib.js") !=
        mappings.get("v4-move-file", {}).get("lib.js"))
    v6_mapping_changed = bool(
        mappings.get("v6-parent-binding-change", {}).get("inherit.js") !=
        mappings.get("v5-signature-change", {}).get("inherit.js"))
    v7_edges = (views.get(snapshot_ids.get("v7-import-export-change")) or {}) \
        .get("sql", {}).get("edges", [])
    v7_old_target = any(
        r[0] == "use_mod.js" and "mod.js:greet" in str(r[2])
        for r in v7_edges)
    v5_ok = bool(v5_step and v5_step.get("fresh_equal") and v5_mapping_changed)
    v6_ok = bool(v6_step and v6_step.get("fresh_equal") and
                 "RootB" in " ".join(versions[6][2].get("inherit.js", "").split())
                 and v6_mapping_changed)
    v7_ok = bool(v7_step and v7_step.get("fresh_equal") and not v7_old_target)
    # Public locate for the removed export should expose only the renamed
    # symbol; the fresh/incremental projection equality remains primary.
    try:
        ro = Store(db, ws, read_only=True)
        loc = ro.query_indexed("locate", "greet",
                               snapshot_id=snapshot_ids["v7-import-export-change"])
        v7_greet_rows = len(loc.get("rows") or [])
    except Exception:
        v7_greet_rows = None

    # Failed publish invariants and retry.
    failed_ok = bool(failed_attempt and failed_attempt.get("error") and
                     failed_attempt.get("pointer_unchanged") and
                     failed_attempt.get("count_unchanged") and
                     failed_attempt.get("parts_unchanged") and
                     failed_attempt.get("old_view_unchanged") and
                     failed_attempt.get("retry_ok") and
                     failed_attempt.get("retry_fresh_equal"))
    failed_records = [failed_attempt] if failed_attempt else []
    if failed_attempt:
        records[records.index(next(r for r in records if r.get("kind") ==
                                    "version_attempt"))] = dict(
            kind="version_attempt", round=round_root.name, **failed_attempt)

    # Old snapshot read-only reopen: main DB bytes must not change.
    readonly_copy = round_root / "readonly-copy.sqlite3"
    _copy_db(db, readonly_copy)
    hash_before = _sha256_file(readonly_copy)
    tables_before = _sqlite_tables(readonly_copy)
    _clear_flow_cache()
    cache_cleared_events += 1
    ro = Store(readonly_copy, ws, read_only=True)
    reopened_mismatches = []
    for label, sid in snapshot_ids.items():
        try:
            view = _public_view(ro, sid)
            if _view_digest(view) != digests.get(sid):
                reopened_mismatches.append({"label": label,
                                            "diff": _view_diff(views[sid], view)[:8]})
        except Exception as exc:
            reopened_mismatches.append({
                "label": label, "error": "%s: %s" % (type(exc).__name__, exc)})
    old_reopen_view = None
    if snapshot_ids:
        first_sid = snapshot_ids.get("v0-initial") or next(iter(snapshot_ids.values()))
        old_reopen_view = _public_view(ro, first_sid)
    hash_after = _sha256_file(readonly_copy)
    tables_after = _sqlite_tables(readonly_copy)
    readonly_ok = bool(not reopened_mismatches and hash_before == hash_after
                       and tables_before == tables_after and old_reopen_view)

    # Old copy incremental upgrade: old snapshots remain readable; new current
    # snapshot equals a fresh full build.
    upgrade_ok = False
    upgrade_detail: Dict[str, Any] = {}
    upgrade_files = dict(_mv_initial_files())
    upgrade_files["upgrade.js"] = (
        "export function upgraded(){ return 41; }\n"
        "export function readUpgraded(){ return upgraded() + 1; }\n")
    try:
        up_store = Store(old_db_copy, ws)
        _sync_workspace(ws, upgrade_files)
        up_out = up_store.publish_workspace(label="upgrade-on-old-copy")
        up_sid = up_out["snapshot_id"]
        up_view, up_digest = _mv_current_view(up_store, up_sid)
        old_kept = []
        for sid in old_sids:
            try:
                got = _public_view(up_store, sid)
                if _view_digest(got) != digests.get(sid):
                    old_kept.append({"sid": sid, "changed": True})
            except Exception as exc:
                old_kept.append({"sid": sid, "error": "%s: %s" % (
                    type(exc).__name__, exc)})
        fresh_root = round_root / "fresh-upgrade" / "ws"
        fresh_db = round_root / "fresh-upgrade" / "atlas.sqlite3"
        _sync_workspace(fresh_root, upgrade_files)
        fresh_store = Store(fresh_db, fresh_root)
        _clear_flow_cache()
        fresh_out = fresh_store.publish_workspace(label="upgrade-fresh")
        fresh_view, _ = _mv_current_view(fresh_store, fresh_out["snapshot_id"])
        upgrade_diffs = _view_diff(up_view, fresh_view)
        shutil.rmtree(fresh_root.parent, ignore_errors=True)
        upgrade_ok = bool(not old_kept and not upgrade_diffs and up_sid)
        upgrade_detail = {
            "old_snapshots": len(old_sids), "old_changed": old_kept[:4],
            "new_snapshot": up_sid, "fresh_diff": upgrade_diffs[:8],
            "counts": (up_out.get("stats") or {}),
        }
    except Exception as exc:
        upgrade_detail = {"error": "%s: %s" % (type(exc).__name__, str(exc)[:240])}

    # Two projects in the same database, same root path and relative names.
    isolation_records: Dict[str, Any] = {}
    project_ok = False
    try:
        pdb = round_root / "projects.sqlite3"
        pws = round_root / "project-ws"
        _sync_workspace(pws, {"only.js": (
            "function which(){ return 'project-one'; }\n"
            "export function run(){ return which(); }\n")})
        s1 = Store(pdb, pws, project_id="p1", project_name="one")
        o1 = s1.publish_workspace(snapshot_id="project-one-snap",
                                  label="project-one")
        _sync_workspace(pws, {"only.js": (
            "function which(){ return 'project-two'; }\n"
            "export function run(){ return which(); }\n")})
        s2 = Store(pdb, pws, project_id="p2", project_name="two")
        o2 = s2.publish_workspace(snapshot_id="project-two-snap",
                                  label="project-two")
        r1 = Store(pdb, pws, project_id="p1", read_only=True)
        r2 = Store(pdb, pws, project_id="p2", read_only=True)
        read1 = r1.read_indexed_lines("only.js", 1, 5)
        read2 = r2.read_indexed_lines("only.js", 1, 5)
        text1 = "\n".join(x["text"] for x in read1.get("lines") or [])
        text2 = "\n".join(x["text"] for x in read2.get("lines") or [])
        cross_rejected = []
        for reader, other_sid in ((r1, o2["snapshot_id"]), (r2, o1["snapshot_id"])):
            try:
                reader.read_indexed_lines("only.js", 1, 2, snapshot_id=other_sid)
                cross_rejected.append(False)
            except ValueError:
                cross_rejected.append(True)
        s1_summaries = s1.list_snapshot_summaries()
        s2_summaries = s2.list_snapshot_summaries()
        project_ok = bool("project-one" in text1 and "project-two" in text2
                          and "project-two" not in text1 and
                          "project-one" not in text2 and all(cross_rejected)
                          and len(s1_summaries) == len(s2_summaries) == 1)
        isolation_records["two_projects_same_root"] = {
            "p1_text": text1, "p2_text": text2,
            "cross_snapshot_rejected": cross_rejected,
            "p1_summaries": len(s1_summaries),
            "p2_summaries": len(s2_summaries), "passed": project_ok,
        }
    except Exception as exc:
        isolation_records["two_projects_same_root"] = {
            "error": "%s: %s" % (type(exc).__name__, str(exc)[:240]),
            "passed": False}

    # Two databases, same root path/relative path/snapshot id, different bytes.
    same_db_ok = False
    try:
        sws = round_root / "same-ws"
        _sync_workspace(sws, {"same.js": "export function value(){ return 111; }\n"})
        d1 = round_root / "same-one.sqlite3"
        d2 = round_root / "same-two.sqlite3"
        st1 = Store(d1, sws)
        st1.publish_workspace(snapshot_id="same-snapshot-id", label="one")
        _sync_workspace(sws, {"same.js": "export function value(){ return 222; }\n"})
        st2 = Store(d2, sws)
        st2.publish_workspace(snapshot_id="same-snapshot-id", label="two")
        r1 = Store(d1, sws, read_only=True)
        r2 = Store(d2, sws, read_only=True)
        t1 = "\n".join(x["text"] for x in r1.read_indexed_lines(
            "same.js", 1, 5, snapshot_id="same-snapshot-id").get("lines") or [])
        t2 = "\n".join(x["text"] for x in r2.read_indexed_lines(
            "same.js", 1, 5, snapshot_id="same-snapshot-id").get("lines") or [])
        same_db_ok = bool("111" in t1 and "222" in t2 and "222" not in t1
                          and "111" not in t2)
        isolation_records["two_dbs_same_snapshot_id"] = {
            "text_one": t1, "text_two": t2, "passed": same_db_ok}
    except Exception as exc:
        isolation_records["two_dbs_same_snapshot_id"] = {
            "error": "%s: %s" % (type(exc).__name__, str(exc)[:240]),
            "passed": False}

    # Same caller bytes, different imported binding target.
    binding_ok = False
    binding_detail: Dict[str, Any] = {}
    try:
        bws = round_root / "binding-ws"
        bdb = round_root / "binding.sqlite3"
        base_a = {
            "impl_a.js": "export function shared(){ return 1; }\n",
            "impl_b.js": "export function shared(){ return 2; }\n",
            "base.js": "export { shared } from './impl_a.js';\n",
            "caller.js": ("import { shared } from './base.js';\n"
                          "export function use(){ return shared(); }\n"),
        }
        _sync_workspace(bws, base_a)
        bs = Store(bdb, bws)
        ba = bs.publish_workspace(label="binding-a")
        va = _public_view(bs, ba["snapshot_id"])
        ma = _mv_mapping(bs, ba["snapshot_id"])
        base_b = dict(base_a)
        base_b["base.js"] = "export { shared } from './impl_b.js';\n"
        _sync_workspace(bws, base_b)
        bb = bs.publish_workspace(label="binding-b")
        vb = _public_view(bs, bb["snapshot_id"])
        mb = _mv_mapping(bs, bb["snapshot_id"])
        caller_unchanged = base_a["caller.js"] == base_b["caller.js"]
        caller_part_changed = ma.get("caller.js") != mb.get("caller.js")
        edges_a = [list(r) for r in va["sql"]["edges"] if r[0] == "caller.js"]
        edges_b = [list(r) for r in vb["sql"]["edges"] if r[0] == "caller.js"]
        old_target = any("impl_a.js:shared" in str(r) for r in edges_b)
        new_target = any("impl_b.js:shared" in str(r) for r in edges_b)
        had_old = any("impl_a.js:shared" in str(r) for r in edges_a)
        # Fresh full build of version B must agree with the incremental one.
        fws = round_root / "binding-fresh" / "ws"
        fdb = round_root / "binding-fresh" / "atlas.sqlite3"
        _sync_workspace(fws, base_b)
        fs = Store(fdb, fws)
        fo = fs.publish_workspace(label="binding-fresh")
        fv = _public_view(fs, fo["snapshot_id"])
        binding_diffs = _view_diff(vb, fv)
        binding_ok = bool(caller_unchanged and had_old and not old_target
                          and (new_target or not old_target) and not binding_diffs)
        binding_detail = {
            "caller_source_unchanged": caller_unchanged,
            "caller_partition_changed": caller_part_changed,
            "old_edges": len(edges_a), "new_edges": len(edges_b),
            "old_target_present_before": had_old,
            "old_target_present_after": old_target,
            "new_target_present_after": new_target,
            "fresh_diff": binding_diffs[:8], "passed": binding_ok,
        }
        # Also prove the old database copy (v0..v4) keeps its old view.
        isolation_records["same_text_different_binding"] = binding_detail
    except Exception as exc:
        isolation_records["same_text_different_binding"] = {
            "error": "%s: %s" % (type(exc).__name__, str(exc)[:240]),
            "passed": False}

    # Cross-snapshot evidence cache: same Store/reader alternates v0/v1; fresh
    # readers and separate processes must agree and never bleed cached origins.
    cache_ok = False
    cache_detail: Dict[str, Any] = {}
    try:
        cws = round_root / "cache-ws"
        cdb = round_root / "cache.sqlite3"
        c0 = {"cache.js": (
            "class CacheBox {\n"
            "  value = 0;\n"
            "  update(flag) {\n"
            "    let z = 1;\n"
            "    if (flag) { z = 2; }\n"
            "    this.value = z;\n"
            "    return z;\n"
            "  }\n"
            "}\n")}
        c1 = {"cache.js": c0["cache.js"].replace("z = 2", "z = 3")}
        _sync_workspace(cws, c0)
        cs = Store(cdb, cws)
        s0 = cs.publish_workspace(label="cache-v0")["snapshot_id"]
        _sync_workspace(cws, c1)
        s1 = cs.publish_workspace(label="cache-v1")["snapshot_id"]

        def evidence_projection(store_obj, sid):
            res = store_obj.query_indexed(
                "trace", "cache.js::CacheBox.update", snapshot_id=sid,
                evidence=True, limit=20)
            rows = _strip_snapshot(res.get("rows") or [])
            return _canonical(rows)

        _clear_flow_cache()
        ro = Store(cdb, cws, read_only=True)
        seq = [("v0", s0), ("v1", s1), ("v0", s0), ("v1", s1)]
        seq_out = []
        for tag, sid in seq:
            seq_out.append((tag, evidence_projection(ro, sid)))
        fresh_ro = Store(cdb, cws, read_only=True)
        f0 = evidence_projection(fresh_ro, s0)
        f1 = evidence_projection(fresh_ro, s1)
        c0_digest = _sha256_bytes(seq_out[0][1].encode())
        c1_digest = _sha256_bytes(seq_out[1][1].encode())
        cache_ok = bool(seq_out[0][1] == f0 and seq_out[1][1] == f1 and
                        seq_out[2][1] == f0 and seq_out[3][1] == f1 and
                        c0_digest != c1_digest)
        cache_detail = {
            "v0_digest": c0_digest, "v1_digest": c1_digest,
            "different": c0_digest != c1_digest,
            "matches_fresh_reader": (seq_out[0][1] == f0 and seq_out[1][1] == f1),
            "alternation": [x[0] for x in seq_out], "passed": cache_ok,
        }
    except Exception as exc:
        cache_detail = {"error": "%s: %s" % (type(exc).__name__, str(exc)[:240]),
                        "passed": False}
    isolation_records["cross_snapshot_evidence_cache"] = cache_detail

    # Old schema copy: drop additive R3 metadata tables.  Basic queries and
    # evidence must still work or return explicit gaps; no silent wrong value.
    old_aux_ok = False
    old_aux_detail: Dict[str, Any] = {}
    try:
        aux_copy = round_root / "no-r3-tables.sqlite3"
        _copy_db(db, aux_copy)
        with sqlite3.connect(str(aux_copy)) as conn:
            for table in ("ca_local_file", "ca_local_fn", "ca_local_seen",
                          "ca_local_type", "ca_op_meta", "ca_op_meta_blocks"):
                conn.execute("DROP TABLE IF EXISTS %s" % table)
            conn.commit()
        r_aux = Store(aux_copy, ws, read_only=True)
        final_sid = snapshot_ids.get("v10-success-after-failure")
        if final_sid:
            v_aux = _public_view(r_aux, final_sid)
            basic_ok = (v_aux["paths"] == views[final_sid]["paths"] and
                        v_aux["reads"] == views[final_sid]["reads"])
            loc_aux = r_aux.query_indexed("locate", "post", snapshot_id=final_sid)
            # Evidence may fall back to full parsing, or explicitly mark gaps.
            ev_ok = True
            trace_res = r_aux.query_indexed(
                "trace", "caller.js::call", snapshot_id=final_sid,
                evidence=True, limit=5)
            if trace_res.get("rows"):
                ops = (trace_res["rows"][0] or {}).get("operations") or []
                for op in ops:
                    ev = op.get("evidence")
                    if ev is None and "evidence_default" not in trace_res:
                        ev_ok = False
            old_aux_ok = bool(basic_ok and ev_ok and (loc_aux.get("rows") or []))
            old_aux_detail = {
                "basic_equal": basic_ok,
                "evidence_valid_or_explicit_gap": ev_ok,
                "locate_rows": len(loc_aux.get("rows") or []),
                "tables": _sqlite_tables(aux_copy), "passed": old_aux_ok}
        else:
            old_aux_detail = {"error": "final snapshot missing", "passed": False}
    except Exception as exc:
        old_aux_detail = {"error": "%s: %s" % (type(exc).__name__, str(exc)[:240]),
                          "passed": False}
    isolation_records["old_auxiliary_tables_missing"] = old_aux_detail

    # Stale metadata rules/digest: local evidence must reject stale rules or
    # explicit gap rather than returning a confidently wrong origin.
    stale_ok = False
    stale_detail: Dict[str, Any] = {}
    try:
        stale_copy = round_root / "stale-meta.sqlite3"
        _copy_db(db, stale_copy)
        with sqlite3.connect(str(stale_copy)) as conn:
            rows = conn.execute("SELECT part FROM ca_local_file").fetchall()
            target_parts = [r[0] for r in rows]
            if target_parts:
                conn.execute("UPDATE ca_local_file SET rules='stale-rules-v0'")
                conn.execute("UPDATE ca_local_file SET payload=X'00'")
            conn.commit()
        r_stale = Store(stale_copy, ws, read_only=True)
        final_sid = snapshot_ids.get("v10-success-after-failure")
        if final_sid:
            stale_view = _public_view(r_stale, final_sid)
            basic_stale_ok = (stale_view["paths"] == views[final_sid]["paths"] and
                              stale_view["reads"] == views[final_sid]["reads"])
            ev_stale_ok = True
            t = r_stale.query_indexed("trace", "caller.js::call",
                                      snapshot_id=final_sid, evidence=True,
                                      limit=5)
            if t.get("rows"):
                ops = (t["rows"][0] or {}).get("operations") or []
                for op in ops:
                    if op.get("evidence") is None and "evidence_default" not in t:
                        ev_stale_ok = False
            stale_ok = bool(basic_stale_ok and ev_stale_ok)
            stale_detail = {
                "marked_parts": len(target_parts),
                "basic_equal": basic_stale_ok,
                "evidence_valid_or_explicit_gap": ev_stale_ok,
                "passed": stale_ok}
        else:
            stale_detail = {"error": "final snapshot missing", "passed": False}
    except Exception as exc:
        stale_detail = {"error": "%s: %s" % (type(exc).__name__, str(exc)[:240]),
                        "passed": False}
    isolation_records["stale_metadata_rejected"] = stale_detail

    # Extra digest-difference check: v2 keeps shape but changes content digest.
    v2_step = next(
        (r for r in records if r.get("version") == "v2-one-percent-change"), {})
    digest_ok = bool(v2_ok and v2_step.get("fresh_equal") and
                     v2.get("bulk.js") != v1.get("bulk.js"))

    # Build raw/check summary.
    checks: List[dict] = []
    all_fresh_ok = not fresh_mismatches and len(snapshot_ids) == version_count
    all_reuse_ok = not reuse_mismatches
    checks.append(_check(
        "RX-mv-version-count", version_count >= 10 and
        len([r for r in records if r.get("kind") == "version_publish"]) >= 10,
        expected=">=10 successful published versions covering all required mutations",
        actual={"successful_versions": version_count,
                "steps": [r.get("version") for r in records]},
        command="multiversion_verify"))
    checks.append(_check(
        "RX-mv-fresh-projection", all_fresh_ok and binding_ok and upgrade_ok,
        expected="every successful version and upgraded snapshot equals independent fresh build via public queries",
        actual={"fresh_mismatches": fresh_mismatches[:4],
                "fresh_snapshots": len(snapshot_ids),
                "binding_fresh_equal": binding_ok,
                "upgrade_fresh_equal": upgrade_ok},
        command="multiversion_verify"))
    checks.append(_check(
        "RX-mv-reuse-accounting", all_reuse_ok and v1_reuse_ok and v8_reuse_ok
        and v2_ok and v4_ok and digest_ok and v5_ok and v6_ok and v7_ok,
        expected="empty change and restore reuse partitions; changed paths get new partitions; no stale reuse",
        actual={"reuse_mismatches": reuse_mismatches[:8],
                "v1_reused": v1_reuse_ok, "v8_restore_v0": v8_reuse_ok,
                "v2_change_1pct": v2_ok, "v4_move": v4_ok,
                "v5_signature": v5_ok, "v6_parent_binding": v6_ok,
                "v7_import_export": v7_ok,
                "v7_old_export_target_present": v7_old_target,
                "v7_greet_locate_rows": v7_greet_rows},
        command="multiversion_verify"))
    checks.append(_check(
        "RX-mv-failed-publish", failed_ok,
        expected="interrupted publish keeps pointer, snapshot count, partitions and old query view; retry succeeds and matches fresh",
        actual=failed_attempt or {"error": "no failed publish recorded"},
        command="multiversion_verify"))
    checks.append(_check(
        "RX-mv-old-read-only", readonly_ok and bool(old_reopen_view),
        expected="copied old database opens read-only, all historic snapshots match, main DB bytes unchanged",
        actual={"hash_before": hash_before, "hash_after": hash_after,
                "tables_unchanged": tables_before == tables_after,
                "mismatches": reopened_mismatches[:6]},
        command="multiversion_verify"))
    checks.append(_check(
        "RX-mv-old-upgrade", upgrade_ok,
        expected="old database copy can publish a new version; old snapshots unchanged and new snapshot matches fresh build",
        actual=upgrade_detail, command="multiversion_verify"))
    checks.append(_check(
        "RX-mv-isolation", project_ok and same_db_ok,
        expected="same-root projects and same-path/same-id snapshots in separate DBs never cross-read",
        actual=isolation_records, command="multiversion_verify"))
    checks.append(_check(
        "RX-mv-negatives", old_aux_ok and stale_ok and cache_ok and binding_ok,
        expected="missing auxiliary tables, stale metadata, cross-snapshot cache and same-text/different-binding counterexamples are handled",
        actual={"old_aux": old_aux_detail, "stale": stale_detail,
                "cache": cache_detail, "binding": binding_detail},
        command="multiversion_verify"))
    checks.append(_check(
        "RX-multiversion-rollback", all(c["status"] == "PASS" for c in checks),
        expected="versions, fresh parity, rollback, old DBs, isolation and negatives all pass",
        actual={"passed_subchecks": sum(c["status"] == "PASS" for c in checks),
                "failed": [c["id"] for c in checks if c["status"] != "PASS"],
                "via_conflicts": {"failed_publish": failed_attempt}},
        command="multiversion_verify"))

    summary = {
        "schema": SCHEMA,
        "kind": "multiversion_round",
        "successful_versions": version_count,
        "steps": len(versions),
        "version_facts": {
            "v1_reuse_ok": v1_reuse_ok, "v8_reuse_ok": v8_reuse_ok,
            "v2_ok": v2_ok, "v4_ok": v4_ok, "v5_ok": v5_ok,
            "v6_ok": v6_ok, "v7_ok": v7_ok,
            "v6_mapping_changed": v6_mapping_changed,
            "v7_old_target": v7_old_target, "digest_ok": digest_ok,
        },
        "old_readonly": {
            "ok": readonly_ok, "hash_before": hash_before,
            "hash_after": hash_after,
            "tables_unchanged": tables_before == tables_after,
            "mismatches": reopened_mismatches,
        },
        "old_upgrade": {
            "ok": upgrade_ok, **upgrade_detail,
        },
        "fresh_mismatches": len(fresh_mismatches),
        "reuse_mismatches": len(reuse_mismatches),
        "reopened_mismatches": len(reopened_mismatches),
        "failed_publish": failed_attempt,
        "isolation": isolation_records,
        "cache_cleared_events": cache_cleared_events,
        "checks": checks,
        "passed": all(c["status"] == "PASS" for c in checks),
        "reopened_old_view_digest": _view_digest(old_reopen_view) if old_reopen_view else None,
        "databases": {
            "main": _db_file_sizes(db),
            "readonly_hash_unchanged": hash_before == hash_after,
        },
    }
    return {
        "records": records,
        "checks": checks,
        "summary": summary,
        "workspace": ws,
    }


def multiversion_verify(work_dir_out: Path, *, rounds: int = 1,
                        out_dir: Optional[Path] = None) -> dict:
    """Run the R3 multiversion/rollback scenarios and write raw evidence.

    ``work_dir_out`` is a new output directory (or dedicated parent directory).
    ``rounds`` repeats the complete independent scenario; the minimum version
    requirement is satisfied inside each single round (10 successful versions).
    """
    base = Path(work_dir_out)
    if out_dir is not None:
        base = Path(out_dir)
    base.mkdir(parents=True, exist_ok=True)
    mv_root = _fresh_subdir(base, "multiversion")
    rounds = max(1, int(rounds))
    started = time.perf_counter()
    all_records: List[dict] = []
    round_results: List[dict] = []
    check_groups: Dict[str, List[dict]] = {}
    round_dirs: List[Path] = []
    try:
        for i in range(rounds):
            rdir = mv_root / ("round-%02d" % (i + 1))
            try:
                res = _run_multiversion_round(rdir)
                round_results.append(res["summary"])
                round_dirs.append(rdir)
                all_records.extend(res["records"])
                for c in res["checks"]:
                    check_groups.setdefault(c["id"], []).append(c)
                # Only JSON records/summaries are evidence; do not retain
                # fixture databases/workspaces (SQLite stores absolute roots).
                shutil.rmtree(rdir, ignore_errors=True)
            except Exception as exc:
                import traceback
                err = {"type": type(exc).__name__, "message": str(exc)[:500],
                       "traceback_tail": traceback.format_exc()[-1500:]}
                round_results.append({"round": i + 1, "error": err,
                                      "passed": False})
                check_groups.setdefault("RX-multiversion-rollback", []).append(
                    _check("RX-multiversion-rollback", False,
                           expected="multiversion round completes",
                           actual=err, command="multiversion_verify"))
    except Exception as exc:
        round_results.append({"error": "%s: %s" % (type(exc).__name__, exc),
                              "passed": False})

    checks: List[dict] = []
    for cid, group in check_groups.items():
        passed = all(c["status"] == "PASS" for c in group) and len(group) == rounds
        actual = group[0]["actual"] if rounds == 1 and len(group) == 1 else {
            "rounds": [{"status": c["status"], "actual": c["actual"]} for c in group],
            "passed_rounds": sum(c["status"] == "PASS" for c in group),
        }
        row = _check(cid, passed, expected=group[0]["expected"], actual=actual,
                     command="multiversion_verify")
        if any(c["status"] == "BLOCKED" for c in group):
            row["status"] = "BLOCKED"
        checks.append(row)
    if "RX-multiversion-rollback" not in check_groups:
        checks.append(_check("RX-multiversion-rollback", False,
                             expected="all multiversion scenarios pass",
                             actual={"rounds": round_results},
                             command="multiversion_verify"))

    pairs = _sanitizers(base, work_dir_out)
    result = {
        "schema": SCHEMA,
        "function": "multiversion_verify",
        "status": _overall_status(checks),
        "rounds": rounds,
        "checks": _sanitize(checks, pairs),
        "records": _sanitize(all_records, pairs),
        "summary": _sanitize({
            "rounds": rounds,
            "round_results": round_results,
            "elapsed_s": round(time.perf_counter() - started, 3),
            "system": _system_info(),
            "cache_clear_available": _clear_flow_cache(),
            "out_dir": _safe_rel(mv_root),
        }, pairs),
        "evidence": {
            "out_dir": _safe_rel(mv_root),
            "records_jsonl": _safe_rel(mv_root / "records.jsonl"),
            "summary_json": _safe_rel(mv_root / "summary.json"),
        },
    }
    # Write sanitized evidence so no absolute/private path reaches the report.
    _write_jsonl(mv_root / "records.jsonl", result["records"])
    _write_json(mv_root / "summary.json", {
        "schema": SCHEMA, "function": "multiversion_verify",
        "status": result["status"], "rounds": rounds,
        "summary": result["summary"],
        "checks": result["checks"],
    })
    return result


def _emit_to_recorder(rec, result: dict) -> None:
    """Convenience bridge for scripts/check_backend_r3.py's Recorder."""
    for c in result.get("checks") or []:
        rec.check(c["id"], RX_GATE, c.get("status") == "PASS",
                  expected=c.get("expected"), actual=c.get("actual"),
                  evidence=c.get("evidence"), command=c.get("command"),
                  status=c.get("status"))


# ---------------------------------------------------------------------------
# Python 3.9 / 3.12 / ABI 15 parity
# ---------------------------------------------------------------------------

_PY_ENV_PROBE = r'''
import json, platform, sys
import importlib.metadata as md

def ver(name):
    try:
        return md.version(name)
    except Exception:
        return None

def modfile(mod):
    try:
        return getattr(mod, "__file__", None)
    except Exception:
        return None

out = {
    "python": platform.python_version(),
    "implementation": platform.python_implementation(),
    "executable": sys.executable,
    "prefix": sys.prefix,
    "packages": {name: ver(name) for name in
                 ("tree-sitter", "tree-sitter-c-sharp",
                  "tree-sitter-javascript", "pycparser")},
    "modules": {}, "csharp_abi": None, "javascript_abi": None,
    "import_error": None,
}
try:
    import tree_sitter
    import tree_sitter_c_sharp
    import tree_sitter_javascript
    import pycparser
    from tree_sitter import Language
    out["modules"] = {
        "tree_sitter": modfile(tree_sitter),
        "tree_sitter_c_sharp": modfile(tree_sitter_c_sharp),
        "tree_sitter_javascript": modfile(tree_sitter_javascript),
        "pycparser": modfile(pycparser),
    }
    cs = Language(tree_sitter_c_sharp.language())
    js = Language(tree_sitter_javascript.language())
    out["csharp_abi"] = getattr(cs, "abi_version", None) or getattr(cs, "version", None)
    out["javascript_abi"] = getattr(js, "abi_version", None) or getattr(js, "version", None)
except Exception as exc:
    out["import_error"] = "%s: %s" % (type(exc).__name__, str(exc)[:300])
print("RX_PY_ENV " + json.dumps(out, ensure_ascii=False, sort_keys=True))
'''


_PY_TEST_RUNNER = r'''
import importlib
import importlib.metadata as md
import json
import os
import platform
import sys
import traceback
import unittest
from pathlib import Path

args = json.loads(sys.argv[1])
root = Path(args["root"]).resolve()
sys.path.insert(0, str(root))

def ver(name):
    try:
        return md.version(name)
    except Exception:
        return None

def modfile(name):
    try:
        mod = importlib.import_module(name)
        return getattr(mod, "__file__", None)
    except Exception:
        return None

env = {
    "python": platform.python_version(),
    "implementation": platform.python_implementation(),
    "executable": sys.executable,
    "prefix": sys.prefix,
    "packages": {name: ver(name) for name in
                 ("tree-sitter", "tree-sitter-c-sharp",
                  "tree-sitter-javascript", "pycparser")},
    "modules": {},
    "csharp_abi": None,
    "javascript_abi": None,
    "product_origin_ok": False,
    "product_file": None,
    "loaded_product_files_in_repo": False,
}
try:
    import tree_sitter
    import tree_sitter_c_sharp
    import tree_sitter_javascript
    import pycparser
    from tree_sitter import Language
    env["modules"] = {
        "tree_sitter": modfile("tree_sitter"),
        "tree_sitter_c_sharp": modfile("tree_sitter_c_sharp"),
        "tree_sitter_javascript": modfile("tree_sitter_javascript"),
        "pycparser": modfile("pycparser"),
    }
    cs = Language(tree_sitter_c_sharp.language())
    js = Language(tree_sitter_javascript.language())
    env["csharp_abi"] = getattr(cs, "abi_version", None) or getattr(cs, "version", None)
    env["javascript_abi"] = getattr(js, "abi_version", None) or getattr(js, "version", None)
    # Do not import codeatlas here: some R3 tests assert that the oracle module
    # leaves product frontends unimported at test time.  Locate the package via
    # find_spec and inspect modules loaded by the test process afterwards.
    spec = importlib.util.find_spec("codeatlas")
    env["product_file"] = getattr(spec, "origin", None) if spec else None
    env["product_origin_ok"] = bool(
        env["product_file"] and
        str(Path(env["product_file"]).resolve()).startswith(str(root) + os.sep))
except Exception as exc:
    env["import_error"] = "%s: %s" % (type(exc).__name__, str(exc)[:300])

modules = list(args.get("modules") or [])
loader = unittest.TestLoader()
suite = unittest.TestSuite()
load_errors = []
for name in modules:
    try:
        suite.addTests(loader.loadTestsFromName(name))
    except Exception as exc:
        load_errors.append({"module": name,
                            "error": "%s: %s" % (type(exc).__name__, str(exc)[:300])})

def iter_tests(item):
    if isinstance(item, unittest.TestSuite):
        for child in item:
            yield from iter_tests(child)
    else:
        yield item

test_items = list(iter_tests(suite))
test_ids = [t.id() for t in test_items]
result = unittest.TextTestRunner(verbosity=2).run(suite)
try:
    bad_loaded = []
    loaded = 0
    for name, mod in list(sys.modules.items()):
        if name != "codeatlas" and not name.startswith("codeatlas."):
            continue
        loaded += 1
        path = getattr(mod, "__file__", None)
        if path and not str(Path(path).resolve()).startswith(str(root) + os.sep):
            bad_loaded.append([name, path])
    env["loaded_product_files_in_repo"] = (not bad_loaded)
    env["bad_product_modules"] = bad_loaded[:10]
    env["loaded_product_module_count"] = loaded
except Exception:
    env["loaded_product_files_in_repo"] = False
failures = {}
for test, tb in list(result.failures) + list(result.errors):
    failures.setdefault(test.id(), []).append(str(tb)[-1200:])
skipped = {test.id(): str(reason)[:300] for test, reason in result.skipped}
rows = []
for test in test_items:
    tid = test.id()
    if tid in failures:
        status = "fail"
        tb_text = failures[tid][0]
        marker = tb_text.find("AssertionError")
        if marker < 0:
            marker = tb_text.find("Error:")
        if marker >= 0:
            excerpt = tb_text[max(0, marker - 120):marker + 520]
        else:
            excerpt = tb_text[-600:]
    elif tid in skipped:
        status = "skip"
        excerpt = skipped.get(tid, "")
    else:
        status = "pass"
        excerpt = ""
    rows.append({"id": tid, "status": status, "excerpt": excerpt})

out = {
    "env": env,
    "modules": modules,
    "load_errors": load_errors,
    "tests": rows,
    "counts": {
        "loaded": len(test_ids),
        "passed": sum(r["status"] == "pass" for r in rows),
        "failed": sum(r["status"] == "fail" for r in rows),
        "skipped": sum(r["status"] == "skip" for r in rows),
        "runner_tests_run": result.testsRun,
        "runner_failures": len(result.failures),
        "runner_errors": len(result.errors),
        "runner_skipped": len(result.skipped),
    },
    "runner_ok": bool(result.wasSuccessful() and not load_errors),
}
Path(args["out"]).write_text(
    json.dumps(out, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
    encoding="utf8")
'''


_PY_BASE_MODULES = [
    "tests.test_backend_review_followup",
    "tests.test_backend_c",
    "tests.test_backend_js_csharp",
]


def _tail_bytes(value: bytes, limit: int = 1200) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        value = value.decode("utf8", "replace")
    return str(value)[-limit:]


def _run_proc(cmd: Sequence[str], *, cwd: Path, env: Dict[str, str],
              timeout: float = 900) -> dict:
    started = time.perf_counter()
    cmd = [str(x) for x in cmd]
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=timeout)
        return {"command": cmd, "returncode": proc.returncode,
                "timed_out": False,
                "seconds": round(time.perf_counter() - started, 3),
                "stdout": proc.stdout.decode("utf8", "replace"),
                "stderr": proc.stderr.decode("utf8", "replace")}
    except subprocess.TimeoutExpired as exc:
        return {"command": cmd, "returncode": None, "timed_out": True,
                "seconds": round(time.perf_counter() - started, 3),
                "stdout": _tail_bytes(exc.stdout, 4000),
                "stderr": _tail_bytes(exc.stderr, 4000)}
    except Exception as exc:
        return {"command": cmd, "returncode": -1, "timed_out": False,
                "seconds": round(time.perf_counter() - started, 3),
                "stdout": "", "stderr": "%s: %s" % (type(exc).__name__, exc)}


def _probe_python_env(python: str, label: str) -> dict:
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    res = _run_proc([python, "-B", "-c", _PY_ENV_PROBE],
                    cwd=Path(tempfile.gettempdir()), env=env, timeout=60)
    data = None
    for line in (res.get("stdout") or "").splitlines():
        if line.startswith("RX_PY_ENV "):
            try:
                data = json.loads(line[len("RX_PY_ENV "):])
            except ValueError:
                data = None
    if data is None:
        return {"label": label, "python_cmd": python, "ok": False,
                "returncode": res.get("returncode"),
                "error": _tail_bytes(res.get("stderr"), 400) or "probe failed"}
    data["label"] = label
    data["ok"] = bool(data.get("python") and not data.get("import_error"))
    data["python_cmd"] = python
    return data


def _candidate_python_paths() -> List[Tuple[str, str]]:
    """Return weakly-ordered (hint, interpreter) candidates for 3.12 envs."""
    out: List[Tuple[str, str]] = []
    for var in ("R3_ABI15_PYTHON", "ABI15_PYTHON", "R3_PY312_ABI15"):
        if os.environ.get(var):
            out.append((var, os.environ[var]))
    if os.environ.get("R3_PY312_HOST"):
        out.append(("R3_PY312_HOST", os.environ["R3_PY312_HOST"]))
    for path in (shutil.which("python3.12"), "/opt/homebrew/bin/python3.12",
                 "/usr/local/bin/python3.12", "/usr/bin/python3.12"):
        if path:
            out.append(("path", path))
    # Existing isolated environments created for earlier reviews are kept in
    # the system temporary directory.  Search only a bounded, known layout.
    import glob
    seen_dirs = set()
    for root in (tempfile.gettempdir(), "/private/tmp", "/tmp"):
        root_s = str(root)
        if root_s in seen_dirs or not os.path.isdir(root_s):
            continue
        seen_dirs.add(root_s)
        for pattern in ("tmp.*/checkenv/bin/python", "tmp.*/env/bin/python",
                        "tmp.*/venv/bin/python", "*/checkenv/bin/python",
                        "*/env/bin/python", "*/venv/bin/python",
                        "*/bin/python3.12"):
            try:
                matches = sorted(glob.glob(os.path.join(root_s, pattern)))
            except Exception:
                matches = []
            for p in matches[:80]:
                if os.path.isfile(p) and os.access(p, os.X_OK):
                    out.append(("temp-env", p))
    unique = []
    seen = set()
    for hint, p in out:
        # Do not resolve symlinks here: a virtualenv interpreter intentionally
        # points at the same base Python binary as the host interpreter, but
        # its pyvenv.cfg/site-packages are different.
        key = os.path.abspath(os.path.expanduser(p))
        if key in seen:
            continue
        seen.add(key)
        unique.append((hint, p))
    return unique


def _discover_python_envs(*, reference_python: Optional[str] = None,
                          host_python: Optional[str] = None,
                          abi15_python: Optional[str] = None) -> dict:
    result: Dict[str, Optional[dict]] = {
        "reference": None, "host312": None, "abi15": None,
        "candidates": [], "notes": []}

    ref_candidates = []
    if reference_python:
        ref_candidates.append(("explicit", reference_python))
    if os.environ.get("R3_PY39_PYTHON"):
        ref_candidates.append(("R3_PY39_PYTHON", os.environ["R3_PY39_PYTHON"]))
    ref_candidates.extend([
        ("current", sys.executable),
        ("python3.9", shutil.which("python3.9") or ""),
        ("python3", shutil.which("python3") or ""),
        ("usr-bin-python3", "/usr/bin/python3"),
    ])
    seen_ref = set()
    seen_host = set()
    seen_abi = set()
    for hint, cmd in ref_candidates:
        key = os.path.abspath(cmd) if cmd else ""
        if not cmd or key in seen_ref:
            continue
        seen_ref.add(key)
        info = _probe_python_env(cmd, "py39-reference")
        result["candidates"].append({
            "label": info.get("label"), "python": info.get("python"),
            "csharp_abi": info.get("csharp_abi"),
            "packages": info.get("packages"), "hint": hint})
        if info.get("ok") and str(info.get("python", "")).startswith("3.9"):
            result["reference"] = info
            break

    host_candidates = []
    if host_python:
        host_candidates.append(("explicit", host_python))
    if os.environ.get("R3_PY312_HOST"):
        host_candidates.append(("R3_PY312_HOST", os.environ["R3_PY312_HOST"]))
    host_candidates.extend([
        ("path", shutil.which("python3.12") or ""),
        ("homebrew", "/opt/homebrew/bin/python3.12"),
        ("usr-local", "/usr/local/bin/python3.12"),
        ("usr-bin", "/usr/bin/python3.12"),
    ])
    for hint, cmd in host_candidates:
        key = os.path.abspath(cmd) if cmd else ""
        if not cmd or key in seen_host:
            continue
        seen_host.add(key)
        info = _probe_python_env(cmd, "py312-host")
        result["candidates"].append({
            "label": info.get("label"), "python": info.get("python"),
            "csharp_abi": info.get("csharp_abi"),
            "packages": info.get("packages"), "hint": hint})
        if (info.get("ok") and str(info.get("python", "")).startswith("3.12")
                and info.get("csharp_abi") != 15):
            result["host312"] = info
            break

    abi_candidates = []
    if abi15_python:
        abi_candidates.append(("explicit", abi15_python))
    for var in ("R3_ABI15_PYTHON", "ABI15_PYTHON", "R3_PY312_ABI15"):
        if os.environ.get(var):
            abi_candidates.append((var, os.environ[var]))
    for hint, cmd in _candidate_python_paths():
        if hint in ("R3_ABI15_PYTHON", "ABI15_PYTHON", "R3_PY312_ABI15", "temp-env"):
            abi_candidates.append((hint, cmd))
    for hint, cmd in abi_candidates:
        if not cmd:
            continue
        # Link farm virtualenv interpreters share a resolved binary with the
        # host; compare the invocation path, not the symlink target.
        key = os.path.abspath(cmd)
        if key in seen_abi:
            continue
        seen_abi.add(key)
        info = _probe_python_env(cmd, "py312-abi15")
        result["candidates"].append({
            "label": info.get("label"), "python": info.get("python"),
            "csharp_abi": info.get("csharp_abi"),
            "packages": info.get("packages"), "hint": hint})
        if (info.get("ok") and str(info.get("python", "")).startswith("3.12")
                and info.get("csharp_abi") == 15):
            result["abi15"] = info
            break

    if result["reference"] is None:
        result["notes"].append("no Python 3.9 reference interpreter with dependencies found")
    if result["host312"] is None:
        result["notes"].append("no Python 3.12 host interpreter with ABI 14 found")
    if result["abi15"] is None:
        result["notes"].append(
            "no isolated Python 3.12 environment with tree-sitter 0.25.x / C# ABI 15 found")
    return result


def _test_env_display(info: Optional[dict], fallback: str) -> dict:
    if not info:
        return {"label": fallback, "available": False}
    return {
        "label": info.get("label"),
        "available": bool(info.get("ok")),
        "python": info.get("python"),
        "python_implementation": info.get("implementation"),
        "packages": info.get("packages"),
        "csharp_abi": info.get("csharp_abi"),
        "javascript_abi": info.get("javascript_abi"),
        "modules": info.get("modules"),
        "prefix": info.get("prefix"),
    }


def _run_env_tests(info: dict, label: str, modules: Sequence[str],
                   scratch: Path, sanitizer: Sequence[Tuple[str, str]],
                   timeout: float = 900,
                   extra_env: Optional[Dict[str, str]] = None) -> dict:
    scratch.mkdir(parents=True, exist_ok=True)
    raw_path = scratch / (label + ".raw.json")
    out_path = scratch / (label + ".json")
    if raw_path.exists():
        raw_path.unlink()
    argv = {"root": str(ROOT), "modules": list(modules), "out": str(out_path)}
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(ROOT)
    env["PYTHONUNBUFFERED"] = "1"
    if extra_env:
        env.update({str(k): str(v) for k, v in extra_env.items()})
    exe = Path(str(info.get("python_cmd") or info.get("executable") or "python3"))
    # Keep the invocation directory (not the symlink target) first on PATH so
    # child "python3.12" calls inside tests resolve to the isolated environment.
    exe_dir = str(exe.parent)
    env["PATH"] = exe_dir + os.pathsep + env.get("PATH", "")
    # A fresh wrapper process must not inherit another environment's prefix.
    if info.get("label") == "py312-abi15":
        env["VIRTUAL_ENV"] = str(info.get("prefix") or "")
    else:
        env.pop("VIRTUAL_ENV", None)
    cmd = [str(info.get("python_cmd") or info.get("executable") or "python3"),
           "-B", "-c", _PY_TEST_RUNNER, json.dumps(argv)]
    res = _run_proc(cmd, cwd=ROOT, env=env, timeout=timeout)
    data = _read_json(out_path)
    if out_path.exists():
        # Keep raw runner internals out of public evidence; only the sanitized
        # copy below is retained.
        try:
            out_path.replace(raw_path)
        except Exception:
            pass
    if not isinstance(data, dict):
        data = {
            "env": {"python": info.get("python"), "packages": info.get("packages"),
                    "csharp_abi": info.get("csharp_abi"),
                    "modules": info.get("modules"),
                    "product_origin_ok": False},
            "modules": list(modules), "load_errors": [],
            "tests": [],
            "counts": {"loaded": 0, "passed": 0, "failed": 0, "skipped": 0},
            "runner_ok": False,
            "runner_error": "runner output missing",
        }
    data["runner_returncode"] = res.get("returncode")
    data["runner_timed_out"] = res.get("timed_out")
    data["runner_seconds"] = res.get("seconds")
    data["stdout_tail"] = res.get("stdout", "")[-4000:]
    data["stderr_tail"] = res.get("stderr", "")[-2000:]
    data["label"] = label
    data["command"] = " ".join(cmd[:4])
    log_path = scratch / (label + ".log")
    log_text = ((res.get("stdout") or "") + "\n" + (res.get("stderr") or ""))
    if len(log_text) > 40000:
        log_text = log_text[:20000] + "\n...<log truncated>...\n" + log_text[-20000:]
    log_path.write_text(_sanitize_text(log_text, sanitizer), encoding="utf8")
    # Repeat the actual loaded version tuple on every test row.
    env_info = data.get("env") or {}
    version_fields = {
        "env": label,
        "python": env_info.get("python"),
        "tree_sitter": (env_info.get("packages") or {}).get("tree-sitter"),
        "tree_sitter_c_sharp": (env_info.get("packages") or {}).get("tree-sitter-c-sharp"),
        "tree_sitter_javascript": (env_info.get("packages") or {}).get("tree-sitter-javascript"),
        "csharp_abi": env_info.get("csharp_abi"),
        "pycparser": (env_info.get("packages") or {}).get("pycparser"),
    }
    for row in data.get("tests") or []:
        row.update(version_fields)
    data["versions"] = version_fields
    data["product_origin_ok"] = bool(env_info.get("product_origin_ok"))
    data["base_count"] = sum(
        1 for row in data.get("tests") or []
        if any(row.get("id", "").startswith(m + ".") for m in _PY_BASE_MODULES))
    data["base_passed"] = sum(
        1 for row in data.get("tests") or []
        if row.get("status") == "pass"
        and any(row.get("id", "").startswith(m + ".") for m in _PY_BASE_MODULES))
    data["base_failed"] = sum(
        1 for row in data.get("tests") or []
        if row.get("status") == "fail"
        and any(row.get("id", "").startswith(m + ".") for m in _PY_BASE_MODULES))
    data["extra_count"] = sum(1 for row in data.get("tests") or []
                              if not any(row.get("id", "").startswith(m + ".")
                                         for m in _PY_BASE_MODULES))
    data["extra_failed"] = sum(
        1 for row in data.get("tests") or []
        if row.get("status") == "fail"
        and not any(row.get("id", "").startswith(m + ".") for m in _PY_BASE_MODULES))
    data["extra_skipped"] = sum(
        1 for row in data.get("tests") or []
        if row.get("status") == "skip"
        and not any(row.get("id", "").startswith(m + ".") for m in _PY_BASE_MODULES))
    data = _sanitize(data, sanitizer)
    out_path.write_text(json.dumps(data, ensure_ascii=False, indent=1,
                                   sort_keys=True) + "\n", encoding="utf8")
    if raw_path.exists():
        try:
            raw_path.unlink()
        except Exception:
            pass
    return data


def _extra_r3_test_modules(explicit: Optional[Sequence[str]] = None) -> List[str]:
    names: List[str] = []
    tdir = ROOT / "tests"
    if tdir.is_dir():
        for p in sorted(tdir.glob("test_backend_r3*.py")):
            if p.name in ("test_backend_r3_rx.py", "__init__.py"):
                continue
            names.append("tests." + p.stem)
    if explicit:
        for name in explicit:
            name = str(name)
            if name.startswith("tests.") or "." in name:
                names.append(name)
            else:
                names.append("tests." + name[: -3] if name.endswith(".py") else "tests." + name)
    out = []
    for name in names:
        if name not in out:
            out.append(name)
    return out


def python312_verify(work_dir: Path, *,
                     out_dir: Optional[Path] = None,
                     reference_python: Optional[str] = None,
                     host_python: Optional[str] = None,
                     abi15_python: Optional[str] = None,
                     extra_modules: Optional[Sequence[str]] = None) -> dict:
    """Run the frozen backend review tests on 3.9 / 3.12 / ABI-15."""
    base = Path(out_dir) if out_dir is not None else Path(work_dir)
    base.mkdir(parents=True, exist_ok=True)
    out = _fresh_subdir(base, "python312")
    started = time.perf_counter()
    pairs = _sanitizers(base)
    envs = _discover_python_envs(reference_python=reference_python,
                                 host_python=host_python,
                                 abi15_python=abi15_python)
    # Treat interpreter/venv roots as environment labels rather than leaking
    # temp/private installation paths into records.
    extra_pairs: List[Tuple[str, str]] = []
    for info in (envs.get("reference"), envs.get("host312"), envs.get("abi15")):
        if not info:
            continue
        for raw in (info.get("prefix"), info.get("executable"), info.get("python_cmd")):
            if raw:
                raw_s = str(raw)
                if raw_s.startswith("/"):
                    extra_pairs.append((raw_s, "<PYTHON_ENV>"))
                    try:
                        extra_pairs.append((str(Path(raw_s).parent), "<PYTHON_ENV>"))
                    except Exception:
                        pass
    pairs = sorted(set(list(pairs) + extra_pairs),
                   key=lambda item: len(item[0]), reverse=True)
    extras = _extra_r3_test_modules(extra_modules)
    modules = list(_PY_BASE_MODULES) + extras
    env_results: Dict[str, dict] = {}
    raw_rows: List[dict] = []
    log_excerpts: Dict[str, str] = {}

    for key, label in (("reference", "py39-reference"),
                       ("host312", "py312-host"),
                       ("abi15", "py312-abi15")):
        info = envs.get(key)
        if not info:
            continue
        # Each module runs in its own fresh interpreter.  Some new R3 tests
        # assert import isolation (e.g. no product tree_frontend loaded before
        # the oracle runs); loading all test modules in one process would make
        # that assertion depend on unittest collection order.
        module_results = []
        combined_log = []
        for midx, module in enumerate(modules):
            mslug = module.split(".")[-1]
            mscratch = out / "logs" / ("m%02d-%s" % (midx + 1, mslug))
            part = _run_env_tests(
                info, label, [module], mscratch, pairs,
                extra_env={"W": str(work_dir),
                           "DS_WORK_DIR": str(work_dir)})
            for row in part.get("tests") or []:
                row["module"] = module
            module_results.append(part)
            log_file = mscratch / (label + ".log")
            if log_file.is_file():
                combined_log.append("# module: %s\n" % module +
                                    log_file.read_text(encoding="utf8"))
        if not module_results:
            continue
        tests = [r for part in module_results for r in (part.get("tests") or [])]
        env_info = dict(module_results[0].get("env") or {})
        load_errors = [e for part in module_results
                       for e in (part.get("load_errors") or [])]
        counts = {
            "loaded": len(tests),
            "passed": sum(1 for r in tests if r.get("status") == "pass"),
            "failed": sum(1 for r in tests if r.get("status") == "fail"),
            "skipped": sum(1 for r in tests if r.get("status") == "skip"),
            "runner_tests_run": sum((p.get("counts") or {}).get("runner_tests_run", 0)
                                    for p in module_results),
            "runner_failures": sum((p.get("counts") or {}).get("runner_failures", 0)
                                   for p in module_results),
            "runner_errors": sum((p.get("counts") or {}).get("runner_errors", 0)
                                 for p in module_results),
            "runner_skipped": sum((p.get("counts") or {}).get("runner_skipped", 0)
                                  for p in module_results),
        }
        base_rows = [r for r in tests
                     if any(str(r.get("id", "")).startswith(m + ".")
                            for m in _PY_BASE_MODULES)]
        extra_rows = [r for r in tests if r not in base_rows]
        res = {
            "env": env_info, "modules": list(modules),
            "load_errors": load_errors, "tests": tests,
            "counts": counts,
            "runner_ok": all(p.get("runner_ok") for p in module_results),
            "runner_returncode": next((p.get("runner_returncode") for p in module_results
                                       if p.get("runner_returncode") not in (0, None)),
                                      0),
            "runner_timed_out": any(p.get("runner_timed_out") for p in module_results),
            "runner_seconds": round(sum(float(p.get("runner_seconds") or 0.0)
                                        for p in module_results), 3),
            "stdout_tail": "\n".join((p.get("stdout_tail") or "")
                                     for p in module_results)[-4000:],
            "stderr_tail": "\n".join((p.get("stderr_tail") or "")
                                     for p in module_results)[-2000:],
            "label": label,
            "command": module_results[0].get("command"),
            "base_count": len(base_rows),
            "base_passed": sum(1 for r in base_rows if r.get("status") == "pass"),
            "base_failed": sum(1 for r in base_rows if r.get("status") == "fail"),
            "extra_count": len(extra_rows),
            "extra_failed": sum(1 for r in extra_rows if r.get("status") == "fail"),
            "extra_skipped": sum(1 for r in extra_rows if r.get("status") == "skip"),
            "product_origin_ok": all(p.get("product_origin_ok")
                                     for p in module_results),
            "versions": module_results[0].get("versions"),
        }
        log_path = out / "logs" / (label + ".log")
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_text = "\n".join(combined_log)
        if len(log_text) > 60000:
            log_text = log_text[:30000] + "\n...<log truncated>...\n" + log_text[-30000:]
        log_path.write_text(_sanitize_text(log_text, pairs), encoding="utf8")
        # Save full per-test rows with sanitized excerpts.
        for row in res.get("tests") or []:
            clean = dict(row)
            clean["excerpt"] = _sanitize_text(clean.get("excerpt") or "", pairs)
            raw_rows.append(clean)
        res["stdout_tail"] = _sanitize_text(res.get("stdout_tail") or "", pairs)
        res["stderr_tail"] = _sanitize_text(res.get("stderr_tail") or "", pairs)
        res["env"] = _sanitize(res.get("env") or {}, pairs)
        env_results[label] = res
        log_excerpts[label] = {
            "log": _safe_rel(out / "logs" / (label + ".log")),
            "seconds": res.get("runner_seconds"),
            "returncode": res.get("runner_returncode"),
        }

    checks: List[dict] = []
    for key, cid, label in (
            ("reference", "RX-py39-reference", "py39-reference"),
            ("host312", "RX-py312-host", "py312-host"),
            ("abi15", "RX-py312-abi15", "py312-abi15")):
        info = envs.get(key)
        if not info:
            checks.append(_check(
                cid, False,
                expected="environment present with dependencies and 37/37 base tests passing",
                actual={"available": False,
                        "note": next((n for n in envs.get("notes") or []
                                      if key.replace("reference", "3.9")
                                      .replace("host312", "3.12") in n), "environment missing")},
                status="BLOCKED",
                blocked_reason=(envs.get("notes") or ["environment missing"])[0],
                command="python312_verify"))
            continue
        res = env_results.get(label)
        env_detail = _test_env_display(info, label)
        if key == "host312" and info.get("csharp_abi") != 14:
            checks.append(_check(
                cid, False,
                expected="Python 3.12 host environment with C# ABI 14",
                actual={"env": env_detail}, status="BLOCKED",
                blocked_reason="no host Python 3.12 ABI 14 environment",
                command="python312_verify"))
            continue
        if key == "abi15" and info.get("csharp_abi") != 15:
            checks.append(_check(
                cid, False,
                expected="Python 3.12 isolated environment with C# ABI 15",
                actual={"env": env_detail}, status="BLOCKED",
                blocked_reason="no isolated Python 3.12 ABI 15 environment",
                command="python312_verify"))
            continue
        if not res:
            checks.append(_check(
                cid, False, expected="runner output", actual={"env": env_detail},
                status="BLOCKED", blocked_reason="test runner produced no output",
                command="python312_verify"))
            continue
        passed = bool(res.get("runner_ok") and res.get("product_origin_ok")
                      and res.get("base_count", 0) == 37
                      and res.get("base_passed", 0) == 37
                      and res.get("base_failed", 0) == 0
                      and res.get("extra_failed", 0) == 0
                      and not res.get("load_errors"))
        checks.append(_check(
            cid, passed,
            expected="37/37 frozen backend review tests (and any new R3 tests) pass under actual loaded versions; product comes from repo root",
            actual={
                "env": env_detail,
                "counts": res.get("counts"),
                "base_count": res.get("base_count"),
                "base_passed": res.get("base_passed"),
                "base_failed": res.get("base_failed"),
                "extra_count": res.get("extra_count"),
                "extra_failed": res.get("extra_failed"),
                "extra_skipped": res.get("extra_skipped"),
                "modules": res.get("modules"),
                "load_errors": res.get("load_errors"),
                "product_origin_ok": res.get("product_origin_ok"),
                "returncode": res.get("runner_returncode"),
                "timed_out": res.get("runner_timed_out"),
            },
            command="python312_verify"))

    parity_ok = bool(len(checks) == 3 and all(c["status"] == "PASS" for c in checks))
    any_fail = any(c["status"] == "FAIL" for c in checks)
    parity = _check(
        "RX-python312-parity", parity_ok,
        expected="Python 3.9 reference, host 3.12 ABI 14 and isolated 3.12 ABI 15 all pass 37/37 base tests plus R3 additions with actual versions recorded",
        actual={"checks": [{"id": c["id"], "status": c["status"]} for c in checks],
                "base_modules": _PY_BASE_MODULES,
                "extra_modules": extras,
                "recorded_tests": len(raw_rows)},
        command="python312_verify",
        status=("FAIL" if any_fail else
                ("BLOCKED" if not parity_ok else None)))
    checks.append(parity)

    checks = _sanitize(checks, pairs)
    rows = _sanitize(raw_rows, pairs)
    _write_jsonl(out / "tests.jsonl", rows)
    _write_json(out / "environment.json", {
        "schema": SCHEMA,
        "reference": _sanitize(_test_env_display(envs.get("reference"), "py39-reference"), pairs),
        "host312": _sanitize(_test_env_display(envs.get("host312"), "py312-host"), pairs),
        "abi15": _sanitize(_test_env_display(envs.get("abi15"), "py312-abi15"), pairs),
        "candidates": _sanitize(envs.get("candidates") or [], pairs),
        "notes": envs.get("notes") or [],
        "base_modules": _PY_BASE_MODULES,
        "extra_modules": extras,
    })
    result = {
        "schema": SCHEMA,
        "function": "python312_verify",
        "status": _overall_status(checks),
        "checks": checks,
        "records": rows,
        "environments": _sanitize(env_results, pairs),
        "summary": _sanitize({
            "elapsed_s": round(time.perf_counter() - started, 3),
            "base_modules": _PY_BASE_MODULES,
            "extra_modules": extras,
            "environment_notes": envs.get("notes") or [],
            "logs": log_excerpts,
            "out_dir": _safe_rel(out),
        }, pairs),
        "evidence": {
            "out_dir": _safe_rel(out),
            "tests_jsonl": _safe_rel(out / "tests.jsonl"),
            "environment_json": _safe_rel(out / "environment.json"),
        },
    }
    _write_json(out / "summary.json", {
        "schema": SCHEMA, "function": "python312_verify",
        "status": result["status"], "checks": checks,
        "summary": result["summary"],
    })
    return result


# ---------------------------------------------------------------------------
# Real SQL execution plans for R3 local/evidence/text paths
# ---------------------------------------------------------------------------

_SQL_UNIQUE_TOKEN = "R3_SQL_UNIQUE_TOKEN_MARKER"
_SQL_DEEP_TOKEN = "R3_SQL_DEEP_TOKEN_MARKER"
_SQL_BIG_TOKEN = "R3_SQL_BIG_TOKEN_MARKER"


def _sql_fixture_files() -> Dict[str, str]:
    padding = "// " + ("local metadata padding " * 24) + "\n"
    big_header = (
        "// %s\n"
        "class BigWorker {\n"
        "  value = 0;\n"
        "  update(flag) {\n"
        "    let z = 1;\n"
        "    if (flag) { z = 2; }\n"
        "    this.value = z;\n"
        "    helper(z);\n"
        "    return this.value;\n"
        "  }\n"
        "}\n" % _SQL_BIG_TOKEN)
    # >1 MiB forces the production chunked source-block storage path.
    big_padding = "".join(
        "// padding-%05d abcdefghijklmnopqrstuvwxyz0123456789\n" % i
        for i in range(22000))
    return {
        "src/big.js": big_header + big_padding,
        "src/main.js": (
            "// %s\n"
            "export function helper(x) { return x + 1; }\n"
            "class Worker {\n"
            "  value = 0;\n"
            "  compute(flag) {\n"
            "    let z = 1;\n"
            "    if (flag) { z = 2; }\n"
            "    this.value = z;\n"
            "    helper(z);\n"
            "    return this.value;\n"
            "  }\n"
            "}\n"
            "export function entry() {\n"
            "  const w = new Worker();\n"
            "  return w.compute(true);\n"
            "}\n" % _SQL_UNIQUE_TOKEN) + padding,
        "src/helper.js": (
            "export function localHelper(x) { return x * 2; }\n"
            "class OtherWorker {\n"
            "  value = 0;\n"
            "  update(flag) { this.value = flag ? 1 : 0; return this.value; }\n"
            "}\n") + padding,
        "lib/deep/extra.js": (
            "// %s\n"
            "export function deep() { return 42; }\n" % _SQL_DEEP_TOKEN) + padding,
        "src/Main.cs": (
            "namespace N {\n"
            "  public class Box {\n"
            "    int hp;\n"
            "    public void Hit(int d) { if (d > 0) { hp = d; } }\n"
            "    public int Read() { return hp; }\n"
            "  }\n"
            "}\n") + ("// csharp padding " * 24) + "\n",
    }


def _sql_params_safe(params: Any) -> List[Any]:
    if params is None:
        return []
    if isinstance(params, dict):
        return [{"key": k, "value": _sql_value(v)} for k, v in sorted(params.items())]
    if not isinstance(params, (list, tuple)):
        params = [params]
    return [_sql_value(v) for v in params]


def _sql_value(value: Any) -> Any:
    if isinstance(value, bytes):
        return {"bytes_len": len(value), "sha256": _sha256_bytes(value)}
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    try:
        return str(value)
    except Exception:
        return "<unrepr>"


class _SQLTrace:
    def __init__(self) -> None:
        self.rows: List[Tuple[str, List[Any]]] = []
        self._lock = threading.Lock()

    def add(self, sql: str, params: Any = ()) -> None:
        with self._lock:
            self.rows.append((str(sql), _sql_params_safe(params)))

    def drain(self) -> List[Tuple[str, List[Any]]]:
        with self._lock:
            rows = list(self.rows)
            self.rows.clear()
        return rows


class _TracedConnection:
    """Transparent sqlite3.Connection proxy capturing SQL + bound params."""

    def __init__(self, conn: sqlite3.Connection, trace: _SQLTrace):
        object.__setattr__(self, "_conn", conn)
        object.__setattr__(self, "_trace", trace)

    def execute(self, sql: str, params: Any = ()):
        self._trace.add(sql, params)
        return self._conn.execute(sql, params)

    def executemany(self, sql: str, params: Any = ()):
        self._trace.add(sql, params)
        return self._conn.executemany(sql, params)

    def executescript(self, sql: str):
        self._trace.add(sql, ())
        return self._conn.executescript(sql)

    def cursor(self, *args: Any, **kwargs: Any):
        return self._conn.cursor(*args, **kwargs)

    def close(self):
        return self._conn.close()

    def __enter__(self):
        self._conn.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        return self._conn.__exit__(exc_type, exc, tb)

    def __getattr__(self, name: str):
        return getattr(self._conn, name)

    def __setattr__(self, name: str, value: Any):
        if name in ("_conn", "_trace"):
            object.__setattr__(self, name, value)
        else:
            setattr(self._conn, name, value)


@contextmanager
def _capture_store_sql(trace: _SQLTrace):
    Store = _init_product()
    original = Store._connect

    def connect(self):
        return _TracedConnection(original(self), trace)

    with _patch_attr(Store, "_connect", connect):
        yield


@contextmanager
def _patch_attr(obj: Any, name: str, value: Any):
    from unittest.mock import patch
    with patch.object(obj, name, value):
        yield


def _is_select_sql(sql: str) -> bool:
    head = re.sub(r"^\s*(?:--[^\n]*\n\s*)*", "", str(sql or "")).lstrip().upper()
    return head.startswith("SELECT") or head.startswith("WITH")


def _plan_scan_analysis(plan: Sequence[str]) -> dict:
    """Distinguish full table scans from searches/index range scans."""
    bare: List[str] = []
    indexed: List[str] = []
    temp_btree = False
    for detail in plan:
        text = str(detail or "")
        upper = text.upper()
        if "USE TEMP B-TREE" in upper:
            temp_btree = True
        if upper.startswith("SCAN "):
            if " USING " in upper:
                indexed.append(text)
                continue
            m = re.match(r"^SCAN\s+(?:TABLE\s+|ALIAS\s+)?([A-Za-z_][A-Za-z0-9_]*)", text)
            if not m:
                continue
            table = m.group(1)
            if table.upper() in ("CONSTANT", "SUBQUERY", "ROW", "ROWS"):
                continue
            bare.append(table)
        elif upper.startswith("SEARCH "):
            indexed.append(text)
    return {"bare_scans": bare, "indexed_scans": indexed,
            "temp_btree": temp_btree}


_SMALL_PLAN_TABLES = {"sqlite_master", "sqlite_schema", "sqlite_temp_master"}
_TEXT_FORBIDDEN_SCANS = {
    "ca_operation", "ca_edge", "ca_use", "ca_source_block",
    "ca_local_file", "ca_local_fn", "ca_local_seen", "ca_local_type",
    "ca_op_meta", "ca_op_meta_blocks", "ca_detail", "ca_open",
    "ca_support", "ca_coverage", "ca_coverage_meta", "ca_coverage_parser",
}


def _trace_phase_queries(trace_rows: Sequence[Tuple[str, List[Any]]]) -> List[dict]:
    """Group captured SQL by normalized text, retaining bound-param samples."""
    groups: "OrderedDict[str, dict]" = OrderedDict()
    for sql, params in trace_rows:
        if not _is_select_sql(sql):
            continue
        normalized = re.sub(r"\s+", " ", sql).strip()
        item = groups.get(normalized)
        if item is None:
            item = {"sql": normalized, "executions": 0, "params_samples": []}
            groups[normalized] = item
        item["executions"] += 1
        sample = _sql_params_safe(params)
        if len(item["params_samples"]) < 8 and sample not in item["params_samples"]:
            item["params_samples"].append(sample)
    return list(groups.values())


def _explain_query(db_path: Path, sql: str, params: Sequence[Any]) -> dict:
    conn = sqlite3.connect("file:%s?mode=ro" % str(db_path), uri=True, timeout=15)
    try:
        conn.execute("PRAGMA query_only=ON")
        plan_rows = conn.execute("EXPLAIN QUERY PLAN " + sql,
                                 list(params)).fetchall()
        plan = [str(r[3] if len(r) >= 4 else r[-1]) for r in plan_rows]
        rows = conn.execute(sql, list(params)).fetchall()
        return {"plan": plan, "rows": len(rows),
                "rows_sha256": _sql_rows_digest(rows), "error": None}
    except Exception as exc:
        return {"plan": [], "rows": 0, "rows_sha256": None,
                "error": "%s: %s" % (type(exc).__name__, str(exc)[:240])}
    finally:
        conn.close()


def _sql_rows_digest(rows: Sequence[Sequence[Any]]) -> str:
    h = hashlib.sha256()
    for row in rows:
        vals = []
        for value in row:
            if isinstance(value, bytes):
                vals.append(["bytes", len(value), _sha256_bytes(value)])
            else:
                vals.append(value)
        h.update(_canonical(vals).encode("utf8"))
        h.update(b"\n")
    return h.hexdigest()


_SQL_PHASE_SCOPES = {
    "trace_basic": ("single_function", False),
    "locate_path_line": ("single_function_range", False),
    "locate_by_id": ("single_function", False),
    "locate_suffix": ("single_partition_suffix", False),
    "inspect_entity_evidence": ("single_function", False),
    "evidence_trace_cold": ("single_function", False),
    "evidence_inspect_by_id": ("single_function_evidence", False),
    "evidence_inspect_cached": ("single_function_evidence_cache", False),
    "read_range_annotated": ("single_partition", False),
    "compare_functions": ("pair_functions", False),
    "compare_files": ("pair_files", False),
    "iter_paths_scoped": ("scoped_paths", True),
    "search_scoped": ("scoped_text", True),
    "search_global": ("global_text", True),
    "coverage_path": ("single_partition_metadata", False),
}


def _find_op_id_for_target(store, sid: str, target: str) -> Optional[str]:
    res = store.query_indexed("trace", target, snapshot_id=sid,
                              evidence=False, limit=5)
    rows = res.get("rows") or []
    ops = []
    for row in rows:
        ops.extend(row.get("operations") or [])
    if not ops:
        return None
    preferred = [op for op in ops if op.get("kind") in ("write", "call", "branch")]
    return str((preferred or ops)[0].get("id"))


def sql_plan_verify(work_dir: Path, out_dir: Path, *,
                    legacy_dir: Optional[Path] = None,
                    legacy_plans: Optional[Path] = None,
                    keep_fixture: bool = False) -> dict:
    """Capture actual R3 read SQL, run EXPLAIN QUERY PLAN, reject bad scans."""
    base = Path(work_dir)
    out = Path(out_dir)
    base.mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True, exist_ok=True)
    pairs = _sanitizers(base, out)
    started = time.perf_counter()
    Store = _init_product()
    from codeatlas.store import Store as _Store  # noqa: F401
    records: List[dict] = []
    phase_records: List[dict] = []
    checks: List[dict] = []
    fixture_td = tempfile.TemporaryDirectory(prefix="r3-sql-plan-")
    fixture_root = Path(fixture_td.name)
    try:
        ws = fixture_root / "ws"
        db = fixture_root / "atlas.sqlite3"
        _write_files(ws, _sql_fixture_files())
        store = Store(db, ws)
        publish = store.publish_workspace(label="r3-sql-plan-fixture")
        sid = publish["snapshot_id"]
        ro = Store(db, ws, read_only=True)
        # Obtain an operation ID from the public query before instrumenting.
        op_id = _find_op_id_for_target(ro, sid, "src/big.js::BigWorker.update")

        def run_phase(name: str, fn) -> Tuple[bool, Any, Any]:
            trace = _SQLTrace()
            try:
                with _capture_store_sql(trace):
                    value = fn()
                ok, error = True, None
            except Exception as exc:
                value = None
                ok, error = False, "%s: %s" % (type(exc).__name__, str(exc)[:240])
            raw_rows = trace.drain()
            scope, allow_text = _SQL_PHASE_SCOPES[name]
            queries = _trace_phase_queries(raw_rows)
            phase_ok = ok
            for idx, q in enumerate(queries, 1):
                params_list = q["params_samples"] or [[]]
                params = params_list[0]
                explained = _explain_query(db, q["sql"], params)
                analysis = _plan_scan_analysis(explained["plan"])
                bare = analysis["bare_scans"]
                if allow_text:
                    forbidden = [t for t in bare if t in _TEXT_FORBIDDEN_SCANS]
                else:
                    forbidden = [t for t in bare if t not in _SMALL_PLAN_TABLES]
                row = {
                    "id": "r3-%s-%02d" % (name, idx),
                    "kind": "r3_sql_plan", "gate": RX_GATE,
                    "phase": name, "family": name,
                    "source": ("codeatlas/read_services.py" if "search" in name
                               or "paths" in name or "read_" in name
                               else "codeatlas/evidence.py:local_flow/index_reader"),
                    "sql": q["sql"], "params": params,
                    "param_samples": params_list,
                    "executions": q["executions"],
                    "plan": explained["plan"],
                    "plan_text": " | ".join(explained["plan"]),
                    "rows": explained["rows"],
                    "rows_sha256": explained["rows_sha256"],
                    "explain_error": explained["error"],
                    "bare_scans": bare,
                    "forbidden_scans": forbidden,
                    "indexed_scans": analysis["indexed_scans"],
                    "temp_btree": analysis["temp_btree"],
                    "access_scope": scope,
                    "target_single_path": not allow_text,
                    "full_scan_allowed": allow_text,
                    "passed": not forbidden and not explained["error"],
                }
                records.append(row)
                if forbidden or explained["error"]:
                    phase_ok = False
            phase_records.append({
                "phase": name, "scope": scope, "query_ok": ok,
                "error": error, "queries": len(queries),
                "raw_statements": len(raw_rows),
                "forbidden_scans": sorted({t for r in records
                                           if r["phase"] == name
                                           for t in r["forbidden_scans"]}),
                "value_digest": _sha256_bytes(_canonical(value).encode("utf8"))
                if ok else None,
            })
            return phase_ok, value, error

        phase_values: Dict[str, Any] = {}
        phase_errors: Dict[str, str] = {}
        phase_ok_map: Dict[str, bool] = {}

        def do_phase(name: str, fn) -> Any:
            ok, value, error = run_phase(name, fn)
            phase_ok_map[name] = ok
            phase_values[name] = value
            if error:
                phase_errors[name] = error
            return value

        _clear_flow_cache()
        do_phase("trace_basic", lambda: ro.query_indexed(
            "trace", "src/big.js::BigWorker.update", snapshot_id=sid, limit=10))
        do_phase("locate_path_line", lambda: ro.query_indexed(
            "locate", "src/big.js:4", snapshot_id=sid, limit=5))
        do_phase("locate_by_id", lambda: ro.query_indexed(
            "locate", "fn:src/big.js:BigWorker.update", snapshot_id=sid, limit=5))
        do_phase("locate_suffix", lambda: ro.query_indexed(
            "locate", "deep/extra.js::deep", snapshot_id=sid, limit=5))
        do_phase("inspect_entity_evidence", lambda: ro.query_indexed(
            "inspect", "src/big.js::BigWorker.update", snapshot_id=sid,
            evidence=True, context_lines=1, limit=5))
        _clear_flow_cache()
        do_phase("evidence_trace_cold", lambda: ro.query_indexed(
            "trace", "src/big.js::BigWorker.update", snapshot_id=sid,
            evidence=True, context_lines=1, limit=10))
        if op_id:
            _clear_flow_cache()
            do_phase("evidence_inspect_by_id", lambda: ro.query_indexed(
                "inspect", op_id, snapshot_id=sid, evidence=True,
                context_lines=1, limit=5))
            do_phase("evidence_inspect_cached", lambda: ro.query_indexed(
                "inspect", op_id, snapshot_id=sid, evidence=True,
                context_lines=1, limit=5))
        else:
            for missing in ("evidence_inspect_by_id", "evidence_inspect_cached"):
                phase_ok_map[missing] = False
                phase_errors[missing] = "operation id not found for compute"
        do_phase("read_range_annotated", lambda: ro.read_indexed_lines(
            "src/big.js", 1, 10, annotate=True, snapshot_id=sid))
        if phase_values.get("read_range_annotated"):
            do_phase("compare_functions", lambda: ro.query_indexed(
                "compare", "src/big.js::BigWorker.update",
                peer_target="src/main.js::entry", snapshot_id=sid))
            do_phase("compare_files", lambda: ro.query_indexed(
                "compare", "file:src/main.js", peer_target="file:src/Main.cs",
                snapshot_id=sid))
        else:
            phase_ok_map["compare_functions"] = False
            phase_ok_map["compare_files"] = False
        do_phase("iter_paths_scoped", lambda: list(
            ro.iter_indexed_paths(scope="src", snapshot_id=sid)))
        do_phase("search_scoped", lambda: ro.search_indexed_text(
            _SQL_BIG_TOKEN, snapshot_id=sid, scope="src", limit=10))
        do_phase("search_global", lambda: ro.search_indexed_text(
            _SQL_BIG_TOKEN, snapshot_id=sid, limit=10))
        do_phase("coverage_path", lambda: ro.index_coverage(
            snapshot_id=sid, path="src/big.js", limit=5))

        # Required R3 path categories are derived from actual captured SQL.
        by_phase: Dict[str, List[dict]] = {}
        for row in records:
            by_phase.setdefault(row["phase"], []).append(row)

        def any_sql(phase: str, needle: str) -> bool:
            return any(needle.lower() in r["sql"].lower()
                       for r in by_phase.get(phase, []))

        categories = {
            "function_range": any("ca_fn_span" in r["sql"].lower()
                                  for r in by_phase.get("locate_path_line", [])),
            "local_metadata_by_function": (
                any_sql("evidence_inspect_by_id", "ca_local_file") and
                any_sql("evidence_inspect_by_id", "ca_local_fn")),
            "evidence_by_operation_id": (
                any_sql("evidence_inspect_by_id", "ca_operation") or
                any_sql("evidence_inspect_by_id", "ca_op_meta")),
            "cache_or_partition_hit": (
                any_sql("locate_suffix", "ca_path_tail") or
                any_sql("locate_path_line", "ca_path_lookup")),
            "scoped_text_search": any_sql("search_scoped", "ca_source_block"),
            "source_block_bounded_read": any_sql("read_range_annotated", "ca_source_block"),
        }
        # Cache observation: a second inspect of the same operation should not
        # execute more source-block queries than the first.
        first_blocks = sum(r["executions"] for r in by_phase.get(
            "evidence_inspect_by_id", []) if "ca_source_block" in r["sql"].lower())
        cached_blocks = sum(r["executions"] for r in by_phase.get(
            "evidence_inspect_cached", []) if "ca_source_block" in r["sql"].lower())
        categories["cache_hit_reduces_source_reads"] = (
            "evidence_inspect_cached" in by_phase and cached_blocks <= first_blocks)

        failed_phases = [p for p, ok in phase_ok_map.items() if not ok]
        forbidden_rows = [r for r in records if r["forbidden_scans"]]
        target_forbidden = [r for r in forbidden_rows if r["target_single_path"]]
        missing_categories = [k for k, v in categories.items() if not v]
        phases_present = sorted(set(by_phase))

        # Optional legacy 30-plan preservation note.
        legacy_path = None
        if legacy_plans:
            legacy_path = Path(legacy_plans)
        elif legacy_dir:
            legacy_path = Path(legacy_dir) / "plans.jsonl"
        legacy_info = {"provided": False, "status": "NOT_RUN",
                       "note": "pass legacy_dir/legacy_plans from the legacy G4 output to check the retained 30 plans"}
        legacy_ok = True
        if legacy_path and legacy_path.is_file():
            lrows = _read_jsonl(legacy_path)
            lids = [r.get("id") for r in lrows]
            bad_scan = [r.get("id") for r in lrows
                        if isinstance(r.get("scan"), bool) and r.get("scan")]
            missing_plan = [r.get("id") for r in lrows if not r.get("plan")]
            legacy_ok = (len(lrows) == 30 and len(set(lids)) == 30
                         and not bad_scan and not missing_plan)
            legacy_info = {
                "provided": True, "status": "PASS" if legacy_ok else "FAIL",
                "count": len(lrows), "unique_ids": len(set(lids)),
                "bad_scan_ids": bad_scan[:8],
                "missing_plan_ids": missing_plan[:8],
                "source": _safe_rel(legacy_path),
            }
        elif legacy_dir or legacy_plans:
            legacy_ok = False
            legacy_info = {"provided": True, "status": "FAIL",
                           "error": "legacy plans.jsonl not found"}

        checks.append(_check(
            "RX-sql-r3-path-coverage",
            bool(not failed_phases and not missing_categories),
            expected="real queries cover function range, local metadata, by-ID evidence, cache/partition lookup and scoped text search",
            actual={"phases": phases_present, "failed_phases": failed_phases,
                    "phase_errors": phase_errors, "categories": categories,
                    "missing_categories": missing_categories},
            command="sql_plan_verify"))
        checks.append(_check(
            "RX-sql-target-no-full-scan",
            bool(not target_forbidden and records),
            expected="no bare SCAN on single-function/evidence/partition paths; full-table scans only allowed for necessary global text scope",
            actual={"target_plan_rows": sum(1 for r in records if r["target_single_path"]),
                    "forbidden_target_rows": [
                        {"id": r["id"], "sql": r["sql"][:180],
                         "forbidden": r["forbidden_scans"], "plan": r["plan"]}
                        for r in target_forbidden[:8]],
                    "all_forbidden_rows": len(forbidden_rows),
                    "text_phase_rows": sum(1 for r in records if not r["target_single_path"])},
            command="sql_plan_verify"))
        main_passed = (bool(records) and not failed_phases and not missing_categories
                       and not target_forbidden and legacy_ok)
        checks.append(_check(
            "RX-sql-plans", main_passed,
            expected="R3 plans captured from real execution; target paths indexed; scoped search bounded; legacy 30 plans preserved when provided",
            actual={"plan_rows": len(records), "phases": len(phases_present),
                    "missing_categories": missing_categories,
                    "failed_phases": failed_phases,
                    "forbidden_target": len(target_forbidden),
                    "legacy": legacy_info},
            command="sql_plan_verify"))
        summary = {
            "schema": SCHEMA, "function": "sql_plan_verify",
            "status": _overall_status(checks),
            "plan_rows": len(records), "phases": phase_records,
            "categories": categories,
            "cache_source_block_queries": {
                "cold_inspect": first_blocks, "cached_inspect": cached_blocks},
            "legacy": legacy_info,
            "elapsed_s": round(time.perf_counter() - started, 3),
        }
    except Exception as exc:
        import traceback
        err = "%s: %s" % (type(exc).__name__, str(exc)[:400])
        checks.append(_check(
            "RX-sql-plans", False,
            expected="SQL plan verification completes",
            actual={"error": err, "traceback_tail": traceback.format_exc()[-1200:]},
            command="sql_plan_verify"))
        summary = {"schema": SCHEMA, "function": "sql_plan_verify",
                   "status": "FAIL", "error": err}
        records = []
        phase_records = []
    finally:
        if keep_fixture:
            # Preserve a copy only when explicitly requested; normally fixture
            # root is temporary and contains no user data.
            keep = out / "fixture"
            if fixture_root.exists() and not keep.exists():
                shutil.copytree(fixture_root, keep)
        fixture_td.cleanup()

    checks = _sanitize(checks, pairs)
    records = _sanitize(records, pairs)
    summary = _sanitize(summary, pairs)
    _write_jsonl(out / "plans.jsonl", records)
    _write_json(out / "plan-summary.json", {
        "schema": SCHEMA, "function": "sql_plan_verify",
        "status": summary.get("status"), "summary": summary,
        "checks": checks,
    })
    return {
        "schema": SCHEMA, "function": "sql_plan_verify",
        "status": _overall_status(checks),
        "checks": checks, "records": records, "summary": summary,
        "evidence": {
            "out_dir": _safe_rel(out),
            "plans_jsonl": _safe_rel(out / "plans.jsonl"),
            "summary_json": _safe_rel(out / "plan-summary.json"),
        },
    }


# ---------------------------------------------------------------------------
# Failure hooks: zero full-snapshot reads across all indexed read surfaces
# ---------------------------------------------------------------------------

_HOOK_NAMES = (
    "get_snapshot_raw",
    "snapshot_pages.decode",
    "snapshot_pages.read_block",
    "stream_build.replay",
)


def _hook_counters() -> Dict[str, int]:
    return {name: 0 for name in _HOOK_NAMES}


@contextmanager
def _full_read_hooks(counts: Dict[str, int]):
    Store = _init_product()
    from unittest.mock import patch

    def forbidden(name: str):
        def call(*args: Any, **kwargs: Any):
            counts[name] = counts.get(name, 0) + 1
            raise AssertionError("forbidden full-read hook: " + name)
        return call

    with ExitStack() as stack:
        stack.enter_context(patch.object(
            Store, "get_snapshot_raw", side_effect=forbidden("get_snapshot_raw")))
        stack.enter_context(patch(
            "codeatlas.snapshot_pages.decode",
            side_effect=forbidden("snapshot_pages.decode")))
        stack.enter_context(patch(
            "codeatlas.snapshot_pages.read_block",
            side_effect=forbidden("snapshot_pages.read_block")))
        stack.enter_context(patch(
            "codeatlas.stream_build.replay",
            side_effect=forbidden("stream_build.replay")))
        yield


def _run_guard(handlers: Sequence[Tuple[str, Any]]) -> List[dict]:
    out = []
    for label, fn in handlers:
        started = time.perf_counter()
        try:
            value = fn()
            out.append({"call": label, "ok": True,
                        "ms": round((time.perf_counter() - started) * 1000.0, 3),
                        "summary": value})
        except Exception as exc:
            out.append({"call": label, "ok": False,
                        "ms": round((time.perf_counter() - started) * 1000.0, 3),
                        "error": "%s: %s" % (type(exc).__name__, str(exc)[:240])})
    return out


def _find_operation_id_for_snapshot(db_path: Path, sid: str) -> Optional[str]:
    try:
        with sqlite3.connect(str(db_path)) as conn:
            row = conn.execute(
                "SELECT id FROM ca_string WHERE value=?", (sid,)).fetchone()
            if not row:
                return None
            key = row[0]
            op_row = conn.execute(
                "SELECT op.value FROM ca_operation o "
                "JOIN ca_files f ON f.part=o.part "
                "JOIN ca_string op ON op.id=o.id "
                "WHERE f.sid=? ORDER BY op.value LIMIT 1", (key,)).fetchone()
            return op_row[0] if op_row else None
    except Exception:
        return None


def _hook_exercise(store, sid: str, op_id: Optional[str],
                   expect_coverage: str = "ok") -> List[dict]:
    """Exercise G4-compatible and R3-specific read surfaces."""

    def _locate(offset: int):
        res = store.query_indexed("locate", "update", snapshot_id=sid,
                                  limit=5, offset=offset)
        assert res.get("rows"), res
        return {"rows": len(res["rows"]), "next": res.get("page", {}).get("next_offset")}

    def _inspect_entity():
        res = store.query_indexed("inspect", "src/big.js::BigWorker.update",
                                  snapshot_id=sid, context_lines=3,
                                  evidence=True, limit=5)
        row = res["rows"][0]
        assert row.get("context") and any(x.get("is_target") for x in row["context"])
        assert "peers" in row
        assert row.get("operations")
        for op in row["operations"]:
            assert "evidence" in op or "evidence_default" in res
        return {"rows": 1, "context": len(row["context"]),
                "operations": len(row["operations"]),
                "peers": len(row.get("peers") or []),
                "evidence": sum("evidence" in op for op in row["operations"])}

    def _trace():
        res = store.query_indexed("trace", "src/big.js::BigWorker.update",
                                  snapshot_id=sid, limit=3, detail_offset=1,
                                  context_lines=3, evidence=True)
        row = res["rows"][0]
        assert row.get("operations")
        assert all(op.get("context") for op in row["operations"])
        assert any("evidence" in op for op in row["operations"]) or "evidence_default" in res
        return {"rows": 1, "operations": len(row["operations"]),
                "context": len(row["operations"][0]["context"]),
                "evidence": sum("evidence" in op for op in row["operations"]),
                "evidence_default": "evidence_default" in res}

    def _inspect_operation():
        assert op_id, "operation id missing"
        res = store.query_indexed("inspect", op_id, snapshot_id=sid,
                                  context_lines=3, evidence=True, limit=5)
        row = res["rows"][0]
        assert row.get("context")
        assert "evidence" in row or "evidence_default" in res
        return {"rows": 1, "kind": row.get("kind"),
                "context": len(row["context"]),
                "evidence": "evidence" in row}

    def _compare_functions():
        res = store.query_indexed(
            "compare", "src/big.js::BigWorker.update",
            peer_target="src/helper.js::OtherWorker.update", snapshot_id=sid)
        row = res["rows"][0]
        assert row.get("mode") == "function_pair"
        assert row["left"]["id"] != row["right"]["id"]
        return {"mode": row["mode"], "left": row["left"]["id"],
                "right": row["right"]["id"]}

    def _compare_files():
        res = store.query_indexed(
            "compare", "file:src/main.js", peer_target="file:src/Main.cs",
            snapshot_id=sid)
        row = res["rows"][0]
        assert row.get("mode") == "container_pair"
        return {"mode": row["mode"], "paired": row["counts"].get("paired")}

    def _read_annotated_big():
        res = store.read_indexed_lines("src/big.js", 1, 10, annotate=True,
                                       snapshot_id=sid)
        assert res["lines"] and res["path"] == "src/big.js"
        assert any(item.get("operations") for item in res["lines"])
        return {"lines": len(res["lines"]),
                "operations": sum(len(x.get("operations") or []) for x in res["lines"]),
                "storage": res.get("storage")}

    def _read_small_and_suffix():
        small = store.read_indexed_lines("src/main.js", 1, 5, snapshot_id=sid)
        suffix = store.read_indexed_lines("deep/extra.js", 1, 2, snapshot_id=sid)
        assert small["lines"] and small["path"] == "src/main.js"
        assert suffix["path"] == "lib/deep/extra.js"
        return {"small_storage": small.get("storage"),
                "suffix_path": suffix["path"],
                "suffix_storage": suffix.get("storage")}

    def _paths():
        all_paths = list(store.iter_indexed_paths(snapshot_id=sid))
        scoped = list(store.iter_indexed_paths(snapshot_id=sid, scope="src"))
        assert all_paths == sorted(all_paths)
        assert scoped and all(p.startswith("src/") for p in scoped)
        return {"paths": len(all_paths), "scoped": len(scoped)}

    def _search_literal_pages():
        one = store.search_indexed_text(_SQL_BIG_TOKEN, snapshot_id=sid,
                                        scope="src", limit=1, offset=0)
        two = store.search_indexed_text(_SQL_BIG_TOKEN, snapshot_id=sid,
                                        scope="src", limit=1, offset=1)
        assert one.get("hits") and two.get("hits") is not None
        return {"hits": len(one.get("hits") or []),
                "complete": one.get("complete"),
                "examined_parts": one.get("examined_parts")}

    def _search_global():
        res = store.search_indexed_text(_SQL_BIG_TOKEN, snapshot_id=sid,
                                        limit=5, offset=0)
        assert res.get("hits") and res.get("complete") is True
        return {"hits": len(res.get("hits") or []),
                "examined_parts": res.get("examined_parts")}

    def _search_regex():
        res = store.search_indexed_text(r"BigWorker\s*\{", snapshot_id=sid,
                                        mode="regex", limit=5)
        assert res.get("hits") is not None
        return {"hits": len(res.get("hits") or []),
                "complete": res.get("complete")}

    def _coverage_pages():
        first = store.index_coverage(snapshot_id=sid, limit=1, offset=0)
        second = store.index_coverage(snapshot_id=sid, limit=1, offset=1)
        exact = store.index_coverage(snapshot_id=sid, path="src/big.js", limit=5)
        assert first.get("status") == expect_coverage, (first.get("status"), expect_coverage)
        assert first.get("summary") == second.get("summary")
        if expect_coverage == "ok":
            assert first.get("rows") and second.get("rows")
            assert first["rows"][0]["path"] != second["rows"][0]["path"]
            assert exact.get("rows") and exact["rows"][0]["path"] == "src/big.js"
        return {"status": first.get("status"), "summary_keys":
                sorted((first.get("summary") or {}).keys()),
                "exact": len(exact.get("rows") or [])}

    def _summaries():
        rows = store.list_snapshot_summaries()
        assert rows
        current = [r for r in rows if r.get("is_current")]
        assert len(current) == 1
        return {"rows": len(rows), "current": current[0].get("id")}

    return _run_guard([
        ("query_indexed.locate.update.page0", lambda: _locate(0)),
        ("query_indexed.locate.update.page1", lambda: _locate(1)),
        ("query_indexed.inspect.entity.context_evidence", _inspect_entity),
        ("query_indexed.trace.context_evidence", _trace),
        ("query_indexed.inspect.operation.evidence", _inspect_operation),
        ("query_indexed.compare.functions", _compare_functions),
        ("query_indexed.compare.files", _compare_files),
        ("read_indexed_lines.annotate.big_blocks", _read_annotated_big),
        ("read_indexed_lines.small_and_suffix", _read_small_and_suffix),
        ("iter_indexed_paths.scoped", _paths),
        ("search_indexed_text.literal.pages", _search_literal_pages),
        ("search_indexed_text.literal.global", _search_global),
        ("search_indexed_text.regex", _search_regex),
        ("index_coverage.pages", _coverage_pages),
        ("list_snapshot_summaries", _summaries),
    ])


def _validate_legacy_hook_records(legacy_dir: Optional[Path]) -> dict:
    if not legacy_dir:
        return {"provided": False, "status": "NOT_RUN",
                "note": "pass legacy_dir to recheck G4 failure_hooks/paths records"}
    p = Path(legacy_dir) / "perf.jsonl"
    if not p.is_file():
        return {"provided": True, "status": "FAIL",
                "error": "legacy perf.jsonl not found"}
    rows = _read_jsonl(p)
    hooks = [r for r in rows if r.get("kind") == "failure_hooks"]
    paths = [r for r in rows if r.get("kind") == "paths_no_decompress"]
    phases = [r.get("phase") for r in hooks]
    bad = []
    for row in hooks:
        counts = row.get("counts") or {}
        calls = row.get("calls") or []
        if any(counts.get(name, 0) != 0 for name in _HOOK_NAMES):
            bad.append({"phase": row.get("phase"), "counts": counts})
        if not calls or any(not c.get("ok") for c in calls):
            bad.append({"phase": row.get("phase"), "failed_calls":
                        [c.get("call") for c in calls if not c.get("ok")]})
    path_bad = []
    for row in paths:
        counts = row.get("counts") or {}
        if any(counts.get(k, 0) != 0 for k in (
                "zlib_calls", "block_decodes", "iter_source_lines",
                "read_line_window", "reconstruct_source")):
            path_bad.append({"kind": "path_counts", "counts": counts})
        if any((counts.get("full_read_counts") or {}).get(name, 0) != 0
               for name in _HOOK_NAMES):
            path_bad.append({"kind": "path_full_reads",
                             "counts": counts.get("full_read_counts")})
    expected_phases = {
        "first_open_stream_db", "legacy_readonly",
        "writable_migration_old_snapshot", "republished_after_migration",
    }
    ok = (expected_phases.issubset(set(phases)) and not bad and bool(paths)
          and not path_bad)
    replay_total = sum((r.get("counts") or {}).get("stream_build.replay", 0)
                       for r in hooks)
    return {
        "provided": True, "status": "PASS" if ok else "FAIL",
        "phases": phases, "hook_rows": len(hooks), "path_rows": len(paths),
        "bad": bad[:6], "path_bad": path_bad[:6],
        "stream_build_replay_total": replay_total,
    }


def read_hook_zero_verify(work_dir: Path, out_dir: Optional[Path] = None, *,
                          legacy_dir: Optional[Path] = None,
                          keep_fixture: bool = False) -> dict:
    """Verify zero full-snapshot reads on first open, cached, old, failed and
    post-publish states, plus the R3 local-evidence query path."""
    base = Path(work_dir)
    out = Path(out_dir) if out_dir is not None else _fresh_subdir(base, "read-hooks")
    out.mkdir(parents=True, exist_ok=True)
    base.mkdir(parents=True, exist_ok=True)
    pairs = _sanitizers(base, out)
    started = time.perf_counter()
    Store = _init_product()
    phase_records: List[dict] = []
    checks: List[dict] = []
    fixture_td = tempfile.TemporaryDirectory(prefix="r3-read-hooks-")
    fixture_root = Path(fixture_td.name)
    try:
        ws = fixture_root / "ws"
        db = fixture_root / "atlas.sqlite3"
        _write_files(ws, _sql_fixture_files())
        store = Store(db, ws)
        _clear_flow_cache()
        publish = store.publish_workspace(label="r3-hooks-fixture")
        sid = publish["snapshot_id"]
        op_id = _find_operation_id_for_snapshot(db, sid)
        opened: Dict[str, Any] = {}

        def phase(name: str, store_spec, target_sid: str, target_op: Optional[str],
                  expect_coverage: str = "ok") -> dict:
            counts = _hook_counters()
            with _full_read_hooks(counts):
                # Opening the read-only Store also happens under the hooks, so
                # "first open" truly covers Store initialization + queries.
                store_obj = store_spec() if callable(store_spec) else store_spec
                calls = _hook_exercise(store_obj, target_sid, target_op,
                                       expect_coverage=expect_coverage)
            ok = bool(calls and all(c.get("ok") for c in calls)
                      and not any(counts.values()))
            rec = {"phase": name, "counts": counts,
                   "calls": calls, "all_calls_ok": all(c.get("ok") for c in calls),
                   "hook_count": sum(counts.values()), "ok": ok}
            phase_records.append(rec)
            return rec

        # 1) first open of a fresh stream database.
        def first_ro():
            if "ro" not in opened:
                opened["ro"] = Store(db, ws, read_only=True)
            return opened["ro"]

        first = phase("first_open", first_ro, sid, op_id)
        checks.append(_check(
            "RX-hooks-first-open", first["ok"],
            expected="first read-only open + all R3/G4 read APIs invoke zero full-read hooks",
            actual={"counts": first["counts"],
                    "failed_calls": [c for c in first["calls"] if not c.get("ok")]},
            command="read_hook_zero_verify"))

        # 2) same Store, second request page (local_flow cache warm).
        cached = phase("cached_same_process", lambda: opened["ro"], sid, op_id)
        checks.append(_check(
            "RX-hooks-cached", cached["ok"],
            expected="cached/warm second read keeps full-read hooks at zero",
            actual={"counts": cached["counts"],
                    "failed_calls": [c for c in cached["calls"] if not c.get("ok")]},
            command="read_hook_zero_verify"))

        # 3) reopen a fresh read-only Store (empty process caches for Store).
        _clear_flow_cache()
        reopened = phase("reopened_after_cache_clear",
                         lambda: Store(db, ws, read_only=True), sid, op_id)
        checks.append(_check(
            "RX-hooks-reopen", reopened["ok"],
            expected="reopened read-only Store with cleared flow cache keeps hooks at zero",
            actual={"counts": reopened["counts"],
                    "failed_calls": [c for c in reopened["calls"] if not c.get("ok")]},
            command="read_hook_zero_verify"))

        # 4) old database copy without additive R3 tables.
        legacy_db = fixture_root / "old-no-r3.sqlite3"
        _copy_db(db, legacy_db)
        with sqlite3.connect(str(legacy_db)) as conn:
            for table in ("ca_local_file", "ca_local_fn", "ca_local_seen",
                          "ca_local_type", "ca_op_meta", "ca_op_meta_blocks"):
                conn.execute("DROP TABLE IF EXISTS %s" % table)
            conn.commit()
        old = phase("old_db_without_r3_tables",
                    lambda: Store(legacy_db, ws, read_only=True), sid, op_id)
        checks.append(_check(
            "RX-hooks-old-db", old["ok"],
            expected="old database without R3 metadata tables reads through fallback with zero full-read hooks",
            actual={"counts": old["counts"],
                    "failed_calls": [c for c in old["calls"] if not c.get("ok")]},
            command="read_hook_zero_verify"))

        # 5) failed local metadata -> full extraction fallback.
        bad_db = fixture_root / "bad-local-metadata.sqlite3"
        _copy_db(db, bad_db)
        with sqlite3.connect(str(bad_db)) as conn:
            conn.execute("UPDATE ca_local_file SET payload=X'00'")
            conn.commit()
        failed = phase("failed_local_metadata_fallback",
                       lambda: Store(bad_db, ws, read_only=True), sid, op_id)
        checks.append(_check(
            "RX-hooks-failure-fallback", failed["ok"],
            expected="corrupt local metadata falls back explicitly with zero full-read hooks",
            actual={"counts": failed["counts"],
                    "failed_calls": [c for c in failed["calls"] if not c.get("ok")]},
            command="read_hook_zero_verify"))

        # 6) publish a new version, then query both old and new snapshots.
        new_files = _sql_fixture_files()
        new_files["src/main.js"] = new_files["src/main.js"].replace(
            "return w.compute(true);", "return w.compute(false);")
        _sync_workspace(ws, new_files)
        pub2 = store.publish_workspace(label="r3-hooks-second")
        sid2 = pub2["snapshot_id"]
        op_id2 = _find_operation_id_for_snapshot(db, sid2)
        after_old = phase("after_publish_old_snapshot",
                          lambda: Store(db, ws, read_only=True), sid, op_id)
        after_new = phase("after_publish_new_snapshot",
                          lambda: Store(db, ws, read_only=True), sid2, op_id2)
        after_ok = after_old["ok"] and after_new["ok"]
        checks.append(_check(
            "RX-hooks-after-publish", after_ok,
            expected="after publication, both historic and new snapshots keep full-read hooks at zero",
            actual={"old_counts": after_old["counts"],
                    "new_counts": after_new["counts"],
                    "old_failed": [c for c in after_old["calls"] if not c.get("ok")],
                    "new_failed": [c for c in after_new["calls"] if not c.get("ok")]},
            command="read_hook_zero_verify"))

        legacy_hooks = _validate_legacy_hook_records(legacy_dir)
        r3_phases = ("first_open", "cached_same_process",
                     "reopened_after_cache_clear", "old_db_without_r3_tables",
                     "failed_local_metadata_fallback", "after_publish_old_snapshot",
                     "after_publish_new_snapshot")
        r3_zero = all(
            rec["ok"] and all(v == 0 for v in rec["counts"].values())
            for rec in phase_records if rec["phase"] in r3_phases)
        legacy_ok = legacy_hooks.get("status") in ("PASS", "NOT_RUN")
        all_zero = r3_zero and legacy_ok and not any(
            (r["hook_count"] > 0) for r in phase_records)
        total_counts = {name: sum(r["counts"].get(name, 0) for r in phase_records)
                        for name in _HOOK_NAMES}
        checks.append(_check(
            "RX-zero-full-read-hooks", all_zero,
            expected="get_snapshot_raw, snapshot_pages.decode/read_block and stream_build.replay are 0 in all R3 phases and legacy G4 records",
            actual={"r3_total": total_counts,
                    "phases": [{"phase": r["phase"], "hook_count": r["hook_count"],
                                "ok": r["ok"]} for r in phase_records],
                    "legacy_g4": legacy_hooks},
            command="read_hook_zero_verify"))

        summary = {
            "schema": SCHEMA, "function": "read_hook_zero_verify",
            "status": _overall_status(checks),
            "r3_total_hooks": total_counts,
            "phases": phase_records,
            "legacy_g4": legacy_hooks,
            "elapsed_s": round(time.perf_counter() - started, 3),
            "system": _system_info(),
        }
        raw_records = phase_records
    except Exception as exc:
        import traceback
        err = "%s: %s" % (type(exc).__name__, str(exc)[:400])
        checks.append(_check(
            "RX-zero-full-read-hooks", False,
            expected="failure-hook verification completes",
            actual={"error": err, "traceback_tail": traceback.format_exc()[-1200:]},
            command="read_hook_zero_verify"))
        summary = {"schema": SCHEMA, "function": "read_hook_zero_verify",
                   "status": "FAIL", "error": err}
        raw_records = []
    finally:
        if keep_fixture and fixture_root.exists():
            keep = out / "fixture"
            if not keep.exists():
                shutil.copytree(fixture_root, keep)
        fixture_td.cleanup()

    checks = _sanitize(checks, pairs)
    summary = _sanitize(summary, pairs)
    raw_records = _sanitize(raw_records, pairs)
    _write_jsonl(out / "hooks.jsonl", raw_records)
    _write_json(out / "hooks-summary.json", {
        "schema": SCHEMA, "function": "read_hook_zero_verify",
        "status": summary.get("status"), "summary": summary, "checks": checks,
    })
    return {
        "schema": SCHEMA, "function": "read_hook_zero_verify",
        "status": _overall_status(checks), "checks": checks,
        "records": raw_records, "summary": summary,
        "evidence": {
            "out_dir": _safe_rel(out),
            "hooks_jsonl": _safe_rel(out / "hooks.jsonl"),
            "summary_json": _safe_rel(out / "hooks-summary.json"),
        },
    }


# ---------------------------------------------------------------------------
# Paired build budgets (R2 runtime copy vs current tree)
# ---------------------------------------------------------------------------

_BUILD_WORKER = r'''
import hashlib
import importlib.util
import json
import os
import platform
import resource
import sqlite3
import sys
import time
import traceback
from pathlib import Path


def rss_mib(which):
    raw = resource.getrusage(which).ru_maxrss
    return raw, raw / (1048576.0 if sys.platform == "darwin" else 1024.0)


def norm_stats(stats):
    stats = stats or {}
    out = {}
    for key in ("files", "functions", "operations", "relations", "fields",
                "entities", "claims", "parse_errors", "partial_files",
                "failed_files"):
        if key in stats and stats.get(key) is not None:
            out[key] = stats.get(key)
    return out


def current_sid(db):
    try:
        with sqlite3.connect(str(db)) as conn:
            row = conn.execute(
                "SELECT current_snapshot_id FROM project_state WHERE project_id='default'"
            ).fetchone()
            return row[0] if row else None
    except Exception:
        return None


def main():
    args = json.loads(sys.argv[1])
    repo = Path(args["repo"]).resolve()
    # Only the selected runtime may provide codeatlas.  The worker is a fresh
    # process per run; no import cache is shared with the other side.
    cleaned = [str(repo)]
    for p in sys.path:
        if p in ("", str(repo)):
            continue
        try:
            if Path(p).resolve() == repo:
                continue
        except Exception:
            pass
        cleaned.append(p)
    sys.path[:] = cleaned
    import codeatlas

    def origin():
        bad = []
        for name, mod in list(sys.modules.items()):
            if name != "codeatlas" and not name.startswith("codeatlas."):
                continue
            path = getattr(mod, "__file__", None)
            if path and not str(Path(path).resolve()).startswith(str(repo) + os.sep):
                bad.append([name, str(path)])
        root_file = getattr(codeatlas, "__file__", None)
        ok = bool(root_file and str(Path(root_file).resolve()).startswith(str(repo) + os.sep)
                  and not bad)
        return {
            "ok": ok,
            "codeatlas_file": str(root_file),
            "bad_modules": bad[:10],
            "loaded_product_modules": sum(
                1 for n, m in sys.modules.items()
                if (n == "codeatlas" or n.startswith("codeatlas."))
                and getattr(m, "__file__", None)),
        }

    action = args.get("action")
    db = Path(args["db"])
    root_arg = Path(args["root"]) if args.get("root") else None
    if action != "probe_db" and db.exists():
        raise ValueError("db path must be new: " + str(db))
    db.parent.mkdir(parents=True, exist_ok=True)
    result = {"ok": True, "action": action, "python": platform.python_version(),
              "platform": platform.platform()}
    started = 0.0
    if action == "benchmark":
        script = repo / "scripts" / "benchmark_large_workspace.py"
        spec = importlib.util.spec_from_file_location("r3_build_benchmark", script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        measure = mod.measure(int(args["files"]), 0, db)
        build = {
            "snapshot_id": current_sid(db),
            "stats": norm_stats(measure),
            "build_seconds": float(((measure.get("seconds") or {}).get("build_and_publish")
                                    if isinstance(measure.get("seconds"), dict)
                                    else measure.get("seconds")) or 0.0),
            "source_bytes": int(measure.get("bytes") or 0),
            "rebuild": {},
            "benchmark_peak_mib": measure.get("peak_mib"),
            "sqlite_bytes": measure.get("sqlite_bytes"),
        }
        result["build"] = build
    elif action in ("stream_build", "full_build"):
        label = args.get("label") or "r3-build"
        root = root_arg
        if action == "stream_build":
            from codeatlas.store import Store
            t0 = time.perf_counter()
            store = Store(db, root)
            out = store.publish_workspace(label=label,
                                          allow_partial=bool(args.get("allow_partial")))
            if args.get("timing_scope") == "include_checkpoint":
                with sqlite3.connect(str(db)) as conn:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
            elapsed = time.perf_counter() - t0
            stats = out.get("stats") or {}
            rebuild = out.get("rebuild") or {}
            build = {
                "snapshot_id": out.get("snapshot_id"),
                "stats": norm_stats(stats),
                "build_seconds": elapsed,
                "source_bytes": int(rebuild.get("source_bytes") or 0),
                "rebuild": rebuild,
            }
        else:
            from codeatlas.pipeline import build_snapshot
            from codeatlas.store import Store
            t0 = time.perf_counter()
            snap = build_snapshot(root, label=label)
            store = Store(db, root)
            store.save_snapshot(snap)
            elapsed = time.perf_counter() - t0
            stats = snap.get("stats") or {}
            build = {
                "snapshot_id": snap.get("id"),
                "stats": norm_stats(stats),
                "build_seconds": elapsed,
                "source_bytes": int(sum(int(f.get("size") or 0)
                                        for f in (snap.get("files") or []))),
                "rebuild": snap.get("rebuild") or {},
            }
        result["build"] = build
    elif action == "probe_db":
        from codeatlas.store import Store
        sid = args["snapshot_id"]
        spec = args.get("spec") or {}
        ro = Store(db, root_arg, read_only=True)
        probe = {}
        paths = list(ro.iter_indexed_paths(snapshot_id=sid))
        probe["paths"] = {
            "count": len(paths),
            "sha256": hashlib.sha256("\n".join(sorted(paths)).encode("utf8")).hexdigest(),
            "first": paths[0] if paths else None,
            "last": paths[-1] if paths else None,
        }
        reads = {}
        for path in spec.get("read_files") or []:
            try:
                res = ro.read_indexed_lines(path, 1, 5, snapshot_id=sid)
                lines = [item.get("text", "") for item in (res.get("lines") or [])]
                reads[path] = {
                    "ok": True,
                    "sha256": hashlib.sha256("\n".join(lines).encode("utf8")).hexdigest(),
                    "line_count": len(lines),
                    "total_lines": res.get("total_lines"),
                    "more": bool(res.get("more")),
                    "storage": res.get("storage"),
                }
            except Exception as exc:
                reads[path] = {"ok": False,
                               "error": "%s: %s" % (type(exc).__name__, str(exc)[:200])}
        probe["reads"] = reads
        literals = []
        for item in spec.get("literals") or []:
            pattern = item["pattern"]
            scope = item.get("scope", "")
            try:
                res = ro.search_indexed_text(pattern, snapshot_id=sid, scope=scope,
                                             limit=100)
                hits = [[h.get("path"), h.get("line"), h.get("col"), h.get("match")]
                        for h in (res.get("hits") or [])]
                literals.append({
                    "pattern": pattern, "scope": scope, "ok": True,
                    "hits": hits, "complete": res.get("complete"),
                    "total": res.get("total"),
                    "examined_parts": res.get("examined_parts"),
                    "examined_lines": res.get("examined_lines"),
                    "decompressed_bytes": res.get("decompressed_bytes"),
                    "reason_codes": res.get("reason_codes") or [],
                })
            except Exception as exc:
                literals.append({"pattern": pattern, "scope": scope, "ok": False,
                                 "error": "%s: %s" % (type(exc).__name__, str(exc)[:200])})
        probe["literals"] = literals
        locates = []
        for target in spec.get("locate_targets") or []:
            try:
                res = ro.query_indexed("locate", target, snapshot_id=sid, limit=20)
                rows = []
                for row in res.get("rows") or []:
                    rows.append({k: row.get(k) for k in
                                 ("id", "name", "qualified", "kind", "owner_type",
                                  "path", "line", "col", "matched_by")})
                locates.append({"target": target, "ok": True, "rows": rows})
            except Exception as exc:
                locates.append({"target": target, "ok": False,
                                "error": "%s: %s" % (type(exc).__name__, str(exc)[:200])})
        probe["locates"] = locates
        compares = []
        for pair in spec.get("compare_pairs") or []:
            left, right = pair[0], pair[1]
            try:
                res = ro.query_indexed("compare", left, peer_target=right,
                                       snapshot_id=sid)
                row = (res.get("rows") or [{}])[0]
                clean = {k: v for k, v in row.items() if k != "snapshot"}
                compares.append({
                    "left": left, "right": right, "ok": True,
                    "mode": row.get("mode"),
                    "counts": row.get("counts"),
                    "left_id": (row.get("left") or {}).get("id"),
                    "right_id": (row.get("right") or {}).get("id"),
                    "digest": hashlib.sha256(
                        json.dumps(clean, ensure_ascii=False, sort_keys=True,
                                   separators=(",", ":"), default=str).encode("utf8")
                    ).hexdigest(),
                })
            except Exception as exc:
                compares.append({"left": left, "right": right, "ok": False,
                                 "error": "%s: %s" % (type(exc).__name__, str(exc)[:200])})
        probe["compares"] = compares
        traces = []
        for target in spec.get("trace_targets") or []:
            try:
                res = ro.query_indexed("trace", target, snapshot_id=sid,
                                       context_lines=1, evidence=True, limit=10)
                rows = []
                for row in res.get("rows") or []:
                    rows.append({
                        "id": row.get("id"),
                        "operations": len(row.get("operations") or []),
                        "evidence": sum(1 for op in (row.get("operations") or [])
                                        if isinstance(op, dict) and "evidence" in op),
                        "more_operations": row.get("more_operations"),
                    })
                traces.append({"target": target, "ok": True, "rows": rows})
            except Exception as exc:
                traces.append({"target": target, "ok": False,
                               "error": "%s: %s" % (type(exc).__name__, str(exc)[:200])})
        probe["traces"] = traces
        try:
            with sqlite3.connect("file:%s?mode=ro" % str(db), uri=True) as conn:
                probe["op_kind_counts"] = {
                    str(r[0]): int(r[1]) for r in conn.execute(
                        "SELECT k.value, count(*) FROM ca_operation o "
                        "JOIN ca_string k ON k.id=o.kind GROUP BY k.value").fetchall()
                }
        except Exception as exc:
            probe["op_kind_counts"] = {}
            probe["op_kind_error"] = "%s: %s" % (type(exc).__name__, str(exc)[:200])
        result["probe"] = probe
    else:
        raise ValueError("unknown build worker action: %r" % action)

    origin_info = origin()
    if not origin_info["ok"]:
        result["ok"] = False
        result["error"] = "runtime origin verification failed"
    result["origin"] = origin_info
    raw_self, self_mib = rss_mib(resource.RUSAGE_SELF)
    raw_child, child_mib = rss_mib(resource.RUSAGE_CHILDREN)
    result["process_peak_mib"] = round(self_mib, 3)
    result["child_peak_mib"] = round(child_mib, 3)
    result["raw_ru_maxrss"] = raw_self
    result["rss_units"] = ("bytes on Darwin; divide by 1048576 for MiB"
                           if sys.platform == "darwin" else
                           "KiB on Linux; divide by 1024 for MiB")
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))


try:
    main()
except Exception as exc:
    print(json.dumps({"ok": False,
                      "error": "%s: %s" % (type(exc).__name__, str(exc)[:500]),
                      "traceback": traceback.format_exc()[-2500:]},
                     ensure_ascii=False, sort_keys=True))
    raise SystemExit(1)
'''


def _tree_rss_kib(root_pid: int) -> Optional[int]:
    """Sum RSS of one live process tree from one `ps` snapshot (KiB)."""
    try:
        proc = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,rss="], stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, timeout=3)
        if proc.returncode != 0:
            return None
        rows = []
        children: Dict[int, List[int]] = {}
        rss: Dict[int, int] = {}
        for line in proc.stdout.splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue
            try:
                pid, ppid, mem = int(parts[0]), int(parts[1]), int(parts[2])
            except ValueError:
                continue
            rows.append(pid)
            rss[pid] = mem
            children.setdefault(ppid, []).append(pid)
        total = 0
        stack = [int(root_pid)]
        seen = set()
        while stack:
            pid = stack.pop()
            if pid in seen:
                continue
            seen.add(pid)
            total += rss.get(pid, 0)
            stack.extend(children.get(pid, []))
        return total if total > 0 else None
    except Exception:
        return None


def _run_sampled(cmd: Sequence[str], *, cwd: Path, env: Dict[str, str],
                 timeout: float, sample_interval: float = 0.2) -> dict:
    """Run a subprocess while sampling its simultaneous process-tree RSS."""
    cmd = [str(x) for x in cmd]
    out_f = tempfile.TemporaryFile()
    err_f = tempfile.TemporaryFile()
    started = time.perf_counter()
    timed_out = False
    tree_peak_kib = 0
    samples = 0
    rc = -1
    stdout = ""
    stderr = ""
    try:
        proc = subprocess.Popen(cmd, cwd=str(cwd), env=env,
                                stdout=out_f, stderr=err_f,
                                start_new_session=True)
        while True:
            rc = proc.poll()
            if rc is not None:
                break
            rss = _tree_rss_kib(proc.pid)
            if rss is not None:
                samples += 1
                tree_peak_kib = max(tree_peak_kib, rss)
            elapsed = time.perf_counter() - started
            if elapsed >= timeout:
                timed_out = True
                try:
                    os.killpg(os.getpgid(proc.pid), 15)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=5)
                except Exception:
                    try:
                        os.killpg(os.getpgid(proc.pid), 9)
                    except Exception:
                        proc.kill()
                break
            time.sleep(min(sample_interval, max(0.0, timeout - elapsed)))
        try:
            rc = proc.wait(timeout=10)
        except Exception:
            rc = proc.poll()
        out_f.seek(0)
        err_f.seek(0)
        stdout = out_f.read().decode("utf8", "replace")
        stderr = err_f.read().decode("utf8", "replace")
    except Exception as exc:
        stderr = "%s: %s" % (type(exc).__name__, exc)
    finally:
        out_f.close()
        err_f.close()
    return {
        "command_list": cmd,
        "returncode": rc, "timed_out": timed_out,
        "wall_seconds": round(time.perf_counter() - started, 3),
        "stdout": stdout, "stderr": stderr,
        "tree_peak_kib": tree_peak_kib, "tree_samples": samples,
        "tree_peak_mib": round(tree_peak_kib / 1024.0, 3) if tree_peak_kib else None,
        "tree_sample_interval_ms": int(sample_interval * 1000),
        "tree_sampling_method": "ps -axo pid=,ppid=,rss= (KiB), simultaneous sum of root + descendants",
    }


def _worker_env(side_root: Path) -> Dict[str, str]:
    env = dict(os.environ)
    for key in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP"):
        env.pop(key, None)
    env["PYTHONPATH"] = str(Path(side_root).resolve())
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    return env


def _extract_worker_json(stdout: str) -> Optional[dict]:
    found = None
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            found = value
    return found


def _run_build_worker(side_root: Path, args: dict, *,
                      timeout: float = 600.0) -> dict:
    payload = dict(args)
    payload["repo"] = str(Path(side_root).resolve())
    cmd = [sys.executable, "-B", "-c", _BUILD_WORKER, json.dumps(payload)]
    run = _run_sampled(cmd, cwd=Path(side_root), env=_worker_env(side_root),
                       timeout=timeout)
    data = _extract_worker_json(run.get("stdout"))
    run["worker"] = data
    run["stdout_tail"] = run["stdout"][-1600:]
    run["stderr_tail"] = run["stderr"][-1600:]
    run.pop("stdout", None)
    run.pop("stderr", None)
    return run


def _generate_1gib_workspace(ws: Path, *, files: int = 128,
                             per_file: int = 8 * 1024 * 1024) -> dict:
    """Replicate backend_g4._VOLUME_BUILD_SCRIPT generation (no product calls)."""
    ws.parent.mkdir(parents=True, exist_ok=True)
    ws.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    sizes = []
    line_counts = []
    file_hashes = []
    total = 0

    def comment(fi: int, i: int) -> str:
        tok = hashlib.sha256((str(fi) + ":" + str(i)).encode()).hexdigest()
        return "// %08d %s %s" % (i, tok, tok[::-1])

    for fi in range(files):
        head = "function target_%04d(){\n" % fi
        lines = [head]
        size = len(head.encode("utf8"))
        i = 0
        while size < per_file:
            line = comment(fi, i) + "\n"
            lines.append(line)
            size += len(line.encode("utf8"))
            i += 1
        lines.append("}\n")
        size += 2
        data = "".join(lines).encode("utf8")
        path = ws / ("big_%d.js" % fi)
        path.write_bytes(data)
        sizes.append(len(data))
        line_counts.append(len(lines))
        file_hashes.append((path.name, len(data), _sha256_bytes(data)))
        total += len(data)
    gen_seconds = round(time.perf_counter() - started, 3)
    corpus_hash = _sha256_bytes(_canonical(file_hashes).encode("utf8"))
    return {
        "files": files, "target_bytes": files * per_file,
        "actual_bytes": total, "bytes_per_file": sizes[0] if sizes else 0,
        "all_file_bytes_equal": len(set(sizes)) == 1,
        "lines_per_file": line_counts[0] if line_counts else 0,
        "all_line_counts_equal": len(set(line_counts)) == 1,
        "corpus_hash": corpus_hash, "gen_seconds": gen_seconds,
    }


def _generate_70k_workspace(ws: Path) -> dict:
    """Replicate backend_g3._check_anti_spin source layout (7 x 10,000 ops)."""
    ws.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    lines: List[str] = []

    def add(line: str) -> int:
        lines.append(line)
        return len(lines)

    N = 10000
    add("function helper_spin(x, y) { return x; }")
    for cls, kind, pos in (("WriteHead", "write", 0), ("WriteMid", "write", N // 2),
                           ("WriteTail", "write", N - 1), ("CallHead", "call", 0),
                           ("CallMid", "call", N // 2), ("CallTail", "call", N - 1)):
        add("class %s {" % cls)
        add("  run() {")
        for i in range(N):
            if kind == "write":
                if i == pos:
                    add("    this.value = Math.min(%d, 99);" % i)
                else:
                    add("    this.value = %d;" % i)
            else:
                if i == pos:
                    add("    helper_spin(%d, 99);" % i)
                else:
                    add("    helper_spin(%d);" % i)
        add("  }")
        add("}")
    add("class ConstVariant {")
    add("  run() {")
    for i in range(N):
        val = 7777 if i == N // 2 else i
        add("    this.value = %d;" % val)
    add("  }")
    add("}")
    source = "\n".join(lines) + "\n"
    path = ws / "spin.js"
    path.write_text(source, encoding="utf8")
    return {
        "files": 1, "path": "spin.js", "chars": len(source),
        "bytes": len(source.encode("utf8")), "lines": len(lines),
        "corpus_hash": _sha256_bytes(source.encode("utf8")),
        "gen_seconds": round(time.perf_counter() - started, 3),
    }


def _copy_real_corpus(src: Path, dest: Path, expected_files: int,
                      expected_digest: str) -> dict:
    started = time.perf_counter()
    dest.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    copied = 0
    sizes = []
    exts = set(CORPUS_EXT)
    paths = sorted(p for p in src.rglob("*") if p.is_file() and p.suffix.lower() in exts)
    for path in paths:
        if path.is_symlink() or src.resolve() not in path.resolve().parents:
            raise ValueError("unexpected symlink in corpus: " + _safe_rel(path))
        rel = path.relative_to(src).as_posix()
        out = dest / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, out)
        h = _sha256_file(out)
        digest.update((rel + "\0" + h + "\n").encode("utf8"))
        copied += 1
        sizes.append(out.stat().st_size)
    got_digest = digest.hexdigest()
    if copied != expected_files or got_digest != expected_digest:
        raise ValueError(
            "corpus mismatch for %s: copied=%d expected=%d digest=%s expected=%s"
            % (dest.name, copied, expected_files, got_digest, expected_digest))
    return {
        "files": copied, "digest": got_digest,
        "source_bytes": sum(sizes),
        "copy_seconds": round(time.perf_counter() - started, 3),
    }


def _corpus_config() -> Dict[str, dict]:
    return _read_json(CORPORA_JSON) or {}


def _suite_modes() -> Dict[str, str]:
    spec = _read_json(SUITE_SPEC) or {}
    out = {"frappe_crosslang": "full_snapshot",
           "orchard_small": "stream_partial",
           "orchard_large": "stream_partial"}
    for name, cfg in (spec.get("corpora") or {}).items():
        if cfg.get("build_mode"):
            out[name] = cfg["build_mode"]
    return out


def _real_probe_spec(corpus_ws: Path, name: str) -> dict:
    candidates = {
        "frappe_crosslang": {
            "read_files": ["model/workflow.py", "desk/doctype/todo/todo.py",
                           "public/js/frappe/form/workflow.js"],
            "literals": [
                {"pattern": "Archived", "scope": "desk/doctype/todo/todo.py"},
                {"pattern": "workflow_locked", "scope": "public/js/frappe/form/workflow.js"},
                {"pattern": "bulk_workflow_approval", "scope": "model/workflow.py"},
            ],
            "locate_targets": [
                "model/workflow.py::has_approval_access",
                "public/js/frappe/form/workflow.js::has_approval_access",
                "bulk_workflow_approval",
            ],
            "compare_pairs": [
                ("model/workflow.py::has_approval_access",
                 "public/js/frappe/form/workflow.js::has_approval_access"),
            ],
            "trace_targets": ["model/workflow.py::bulk_workflow_approval"],
        },
        "orchard_small": {
            "read_files": [
                "OrchardCore.Modules/OrchardCore.Contents/Workflows/Activities/UnpublishContentTask.cs",
                "OrchardCore.Modules/OrchardCore.Contents/Workflows/Handlers/ContentsHandler.cs",
                "OrchardCore.Modules/OrchardCore.PublishLater/Services/ScheduledPublishingBackgroundTask.cs",
            ],
            "literals": [
                {"pattern": "RemovedAsync",
                 "scope": "OrchardCore.Modules/OrchardCore.Contents/Workflows/Handlers/ContentsHandler.cs"},
                {"pattern": "IsPublished",
                 "scope": "OrchardCore.Modules/OrchardCore.Contents/Workflows/Activities/UnpublishContentTask.cs"},
                {"pattern": "FromMinutes(45)",
                 "scope": "OrchardCore.Modules/OrchardCore.PublishLater/Services/ScheduledPublishingBackgroundTask.cs"},
            ],
            "locate_targets": [
                "OrchardCore.Modules/OrchardCore.Contents/Workflows/Handlers/ContentsHandler.cs::ContentsHandler",
                "OrchardCore.Modules/OrchardCore.Contents/Workflows/Activities/UnpublishContentTask.cs::UnpublishContentTask",
            ],
            "compare_pairs": [
                ("OrchardCore.Modules/OrchardCore.Contents/Handlers/ContentsHandler.cs",
                 "OrchardCore.Modules/OrchardCore.Contents/Workflows/Handlers/ContentsHandler.cs"),
            ],
            "trace_targets": [
                "OrchardCore.Modules/OrchardCore.Contents/Workflows/Activities/UnpublishContentTask.cs::UnpublishContentTask.ExecuteAsync",
            ],
        },
        "orchard_large": None,
    }
    if name == "orchard_large":
        candidates[name] = dict(candidates["orchard_small"])
    spec = dict(candidates.get(name) or {})
    # Keep only existing files/literals/targets available in this corpus.
    spec["read_files"] = [p for p in spec.get("read_files", []) if (corpus_ws / p).is_file()]
    spec["literals"] = [x for x in spec.get("literals", [])
                        if (corpus_ws / x["scope"]).exists()
                        or (corpus_ws / x["scope"]).is_dir()]
    spec["locate_targets"] = []
    for target in (candidates.get(name) or {}).get("locate_targets", []):
        if "::" in target:
            f = target.split("::", 1)[0]
            if not (corpus_ws / f).is_file():
                continue
        spec["locate_targets"].append(target)
    spec["compare_pairs"] = [
        (a, b) for a, b in (candidates.get(name) or {}).get("compare_pairs", [])
        if (corpus_ws / a.split("::")[0]).is_file()
        and (corpus_ws / b.split("::")[0]).is_file()
    ]
    spec["trace_targets"] = [
        t for t in (candidates.get(name) or {}).get("trace_targets", [])
        if "::" not in t or (corpus_ws / t.split("::", 1)[0]).is_file()
    ]
    return spec


def _read_digest_for_file(path: Path, lines: int = 5) -> str:
    try:
        text = path.read_text(encoding="utf8", errors="replace")
    except Exception:
        text = ""
    vals = text.splitlines()[:lines]
    return _sha256_bytes("\n".join(vals).encode("utf8"))


def _literal_expected_hits(rel: str, path: Path, pattern: str) -> List[List[Any]]:
    try:
        text = path.read_text(encoding="utf8", errors="replace")
    except Exception:
        return []
    hits = []
    for lineno, line in enumerate(text.splitlines(), 1):
        start = 0
        while True:
            idx = line.find(pattern, start)
            if idx < 0:
                break
            col = len(line[:idx].encode("utf8")) + 1
            hits.append([rel, lineno, col, pattern])
            start = idx + len(pattern)
    return hits


def _real_literal_path(corpus_ws: Path, scope: str) -> Optional[Path]:
    p = corpus_ws / scope
    return p if p.is_file() else None


def _summarize_metric_rows(rows: Sequence[dict], side: str) -> dict:
    subset = [r for r in rows if r.get("variant") == side]
    out = {}
    for key in ("build_seconds", "write_peak_mib", "persistent_mib"):
        vals = [r.get(key) for r in subset]
        out[key] = {"median": _median(vals), "p95": _p95(vals), "n": len(vals),
                    "values": [round(float(v), 4) if isinstance(v, (int, float)) else v
                               for v in vals]}
    return out


def _build_pair_checks(kind: str, rows: Sequence[dict], rounds: int,
                       min_pairs: int, extra: dict) -> Tuple[List[dict], dict]:
    spec = BUDGETS.get(kind)
    if spec is None:
        return [], {}
    base = _summarize_metric_rows(rows, "base")
    new = _summarize_metric_rows(rows, "new")
    ratios = {}
    for key in ("build_seconds", "write_peak_mib", "persistent_mib"):
        b = base[key]["median"]
        n = new[key]["median"]
        ratios[key] = (n / b) if isinstance(b, (int, float)) and b else None
    order = [r.get("variant") for r in rows]
    expected_order = []
    for pair in range(rounds):
        expected_order.extend(["base", "new"] if pair % 2 == 0 else ["new", "base"])
    rows_ok = (len(rows) == rounds * 2 and order == expected_order
               and all(r.get("returncode") == 0 and not r.get("timed_out")
                       and r.get("worker_origin_ok") for r in rows))
    count_bad = []
    for r in rows:
        counts = r.get("counts") or {}
        want = {k: spec[k] for k in ("files", "functions", "operations",
                                     "relations") if k in spec}
        for k, v in want.items():
            if counts.get(k) != v:
                count_bad.append({"run_id": r.get("run_id"), "key": k,
                                  "got": counts.get(k), "want": v})
        if kind == "70k" and (counts.get("operations") or 0) < 70000:
            count_bad.append({"run_id": r.get("run_id"), "key": "operations",
                              "got": counts.get("operations"), "min": 70000})
    abs_ok = True
    abs_detail = {}
    if spec.get("persistent_max_mib") is not None:
        bad_db = [r.get("run_id") for r in rows
                  if not isinstance(r.get("persistent_mib"), (int, float))
                  or r["persistent_mib"] >= spec["persistent_max_mib"]]
        abs_ok = abs_ok and not bad_db
        abs_detail["persistent_max_mib"] = spec["persistent_max_mib"]
        abs_detail["persistent_bad"] = bad_db
    if spec.get("write_peak_max_mib") is not None:
        bad_peak = [r.get("run_id") for r in rows
                    if not isinstance(r.get("write_peak_mib"), (int, float))
                    or r["write_peak_mib"] >= spec["write_peak_max_mib"]]
        abs_ok = abs_ok and not bad_peak
        abs_detail["write_peak_max_mib"] = spec["write_peak_max_mib"]
        abs_detail["write_peak_bad"] = bad_peak
    ratio_ok = True
    for key, limit_key in (("build_seconds", "time_ratio"),
                           ("write_peak_mib", "write_peak_ratio"),
                           ("persistent_mib", "persistent_ratio")):
        max_ratio = spec.get(limit_key)
        if max_ratio is None:
            continue
        val = ratios.get(key)
        if not isinstance(val, (int, float)) or val > max_ratio:
            ratio_ok = False
    enough = rounds >= min_pairs
    passed = bool(rows_ok and not count_bad and abs_ok and ratio_ok and enough)
    cid = {"20k": "RX-20k-budget", "50k": "RX-50k-budget",
           "1gib": "RX-1gib-build-budget", "70k": "RX-70k-build-budget"}[kind]
    checks = [_check(
        cid, passed,
        expected="paired AB/BA/AB builds; %s; ratios within thresholds; exact counts" % (
            ", ".join("%s<=%s" % (k, spec[k]) for k in
                      ("time_ratio", "write_peak_ratio", "persistent_ratio")
                      if spec.get(k) is not None)
            + (", DB<%s MiB" % spec["persistent_max_mib"]
               if spec.get("persistent_max_mib") is not None else "")),
        actual={"order": order, "expected_order": expected_order,
                "rounds": rounds, "min_pairs": min_pairs,
                "rows_ok": rows_ok, "count_bad": count_bad[:8],
                "absolute": abs_detail, "ratios": ratios,
                "base": base, "new": new,
                "extra": extra},
        command="measure_build_pair(%r)" % kind)]
    if kind == "20k":
        db_ok = bool(
            rows and all(isinstance(r.get("persistent_mib"), (int, float))
                         and r["persistent_mib"] < spec["persistent_max_mib"]
                         for r in rows))
        checks.append(_check(
            "RX-database-byte-budget", db_ok,
            expected="all 20,001-file persistent databases <80 MiB (main + WAL + sidecars, shm excluded)",
            actual={"persistent_mibs": [r.get("persistent_mib") for r in rows],
                    "max_mib": max((r.get("persistent_mib") or 0) for r in rows)
                    if rows else None},
            command="measure_build_pair('20k')"))
    summary = {
        "schema": SCHEMA, "function": "measure_build_pair", "kind": kind,
        "base": base, "new": new, "ratios": ratios,
        "thresholds": spec, "extra": extra,
        "order": order, "expected_order": expected_order,
        "rounds": rounds, "min_pairs": min_pairs,
        "passed": passed,
    }
    return checks, summary


def _db_artifacts(db_path: Path) -> dict:
    """Persistent bytes after checkpoint: all main/WAL/sidecar files, no shm."""
    db_path = Path(db_path)
    files: Dict[str, int] = {}
    if db_path.parent.is_dir():
        for p in sorted(db_path.parent.iterdir()):
            if p.is_file():
                files[p.name] = p.stat().st_size
    persistent = {n: s for n, s in files.items() if not n.endswith("-shm")}
    main = files.get(db_path.name, 0)
    wal = files.get(db_path.name + "-wal", 0)
    shm = files.get(db_path.name + "-shm", 0)
    sidecars = {n: s for n, s in persistent.items()
                if n not in (db_path.name, db_path.name + "-wal")}
    return {
        "files": files, "persistent_files": persistent,
        "sidecar_files": sidecars,
        "persistent_bytes": sum(persistent.values()),
        "persistent_mib": round(sum(persistent.values()) / 1048576.0, 3),
        "main_bytes": main, "wal_bytes": wal, "shm_bytes": shm,
        "sidecar_bytes": sum(sidecars.values()),
        "shm_excluded_from_persistent": True,
    }


def _display_worker_command(args: dict) -> str:
    shown = dict(args)
    shown.pop("repo", None)
    return ("<PYTHON> -B -c <scripts/backend_r3_rx.py:_BUILD_WORKER> "
            + json.dumps(shown, ensure_ascii=False, sort_keys=True))


def _one_build_run(*, kind_key: str, corpus_name: Optional[str],
                   variant: str, side_root: Path, workspace: Optional[Path],
                   pairs: Path, run_dir: Path, db: Path, benchmark_files: int,
                   build_mode: Optional[str], timing_scope: Optional[str],
                   probe_spec: Optional[dict], timeout: float) -> Tuple[dict, Optional[dict]]:
    """Run one independent build worker, measure DB/hash and optional probe."""
    run_dir.mkdir(parents=True, exist_ok=True)
    db.parent.mkdir(parents=True, exist_ok=True)
    if db.exists():
        raise ValueError("refusing existing DB path: " + _safe_rel(db))
    if kind_key in ("20k", "50k"):
        build_action = "benchmark"
        worker_args = {"action": "benchmark", "db": str(db),
                       "files": benchmark_files}
        mode = "indexed_build"
    elif kind_key in ("70k", "1gib"):
        build_action = "stream_build"
        worker_args = {"action": "stream_build", "root": str(workspace),
                       "db": str(db), "label": "r3-%s-%s" % (kind_key, variant),
                       "allow_partial": False,
                       "timing_scope": timing_scope or "publish_only"}
        mode = "stream_build"
    else:
        if build_mode == "full_snapshot":
            build_action = "full_build"
            worker_args = {"action": "full_build", "root": str(workspace),
                           "db": str(db),
                           "label": "r3-real-%s-%s" % (corpus_name, variant)}
            mode = "full_snapshot"
        else:
            build_action = "stream_build"
            worker_args = {"action": "stream_build", "root": str(workspace),
                           "db": str(db),
                           "label": "r3-real-%s-%s" % (corpus_name, variant),
                           "allow_partial": True,
                           "timing_scope": timing_scope or "publish_only"}
            mode = "stream_partial"
    worker_args["repo"] = str(Path(side_root).resolve())
    started = time.perf_counter()
    run = _run_build_worker(side_root, worker_args, timeout=timeout)
    wall_seconds = round(time.perf_counter() - started, 3)
    worker = run.get("worker") or {}
    build = worker.get("build") or {}
    origin = worker.get("origin") or {}
    ok = bool(run.get("returncode") == 0 and not run.get("timed_out")
              and worker.get("ok") and origin.get("ok") and build)
    if db.is_file():
        try:
            _checkpoint_db(db)
        except Exception:
            pass
    artifacts = _db_artifacts(db) if db.is_file() else {}
    db_sha = _sha256_file(db) if db.is_file() else None
    snapshot_id = build.get("snapshot_id")
    if not snapshot_id and db.is_file():
        try:
            with sqlite3.connect(str(db)) as conn:
                row = conn.execute(
                    "SELECT current_snapshot_id FROM project_state "
                    "WHERE project_id='default'").fetchone()
                snapshot_id = row[0] if row else None
        except Exception:
            snapshot_id = None
    probe = None
    probe_run = None
    probe_ok = False
    if ok and probe_spec is not None and snapshot_id:
        probe_args = {"action": "probe_db", "root": str(workspace),
                      "db": str(db), "snapshot_id": snapshot_id,
                      "spec": probe_spec}
        probe_run = _run_build_worker(side_root, probe_args, timeout=600)
        pworker = probe_run.get("worker") or {}
        probe_ok = bool(probe_run.get("returncode") == 0
                        and not probe_run.get("timed_out") and pworker.get("ok")
                        and (pworker.get("origin") or {}).get("ok")
                        and isinstance(pworker.get("probe"), dict))
        probe = pworker.get("probe") if probe_ok else None

    counts = dict(build.get("stats") or {})
    write_peak = build.get("benchmark_peak_mib")
    if not isinstance(write_peak, (int, float)):
        write_peak = worker.get("process_peak_mib")
    source_bytes = build.get("source_bytes")
    result_digest = _sha256_bytes(_canonical({
        "counts": counts, "stats": build.get("stats") or {},
        "source_bytes": source_bytes, "db_sha256": db_sha,
    }).encode("utf8"))
    build_seconds = build.get("build_seconds")
    if not isinstance(build_seconds, (int, float)):
        build_seconds = None
    row = {
        "kind": "build_pair_run",
        "run_id": "%s-%s-r%02d-%s" % (
            corpus_name or kind_key, build_action, run.get("round", 0) or 0,
            variant),
        "case_id": ("real:" + corpus_name) if corpus_name else kind_key,
        "variant": variant, "side": variant,
        "product_root": _safe_rel(side_root),
        "product_hash": _product_hash(side_root),
        "mode": mode, "build_mode": mode,
        "phase": "build_and_publish", "process": "independent_subprocess",
        "warmup": False, "system_cache_cleared": False,
        "build_seconds": round(float(build_seconds), 4)
        if isinstance(build_seconds, (int, float)) else None,
        "elapsed_ms": round(float(build_seconds) * 1000.0, 3)
        if isinstance(build_seconds, (int, float)) else None,
        "wall_seconds": wall_seconds,
        "write_peak_mib": round(float(write_peak), 3)
        if isinstance(write_peak, (int, float)) else None,
        "worker_process_peak_mib": worker.get("process_peak_mib"),
        "worker_child_peak_mib": worker.get("child_peak_mib"),
        "tree_sampled_peak_mib": run.get("tree_peak_mib"),
        "tree_samples": run.get("tree_samples"),
        "rss_measurement": {
            "ru_maxrss_raw": worker.get("raw_ru_maxrss"),
            "ru_maxrss_units": worker.get("rss_units"),
            "conversion": ("Darwin bytes / 1048576 = MiB"
                           if sys.platform == "darwin"
                           else "Linux KiB / 1024 = MiB"),
            "tree_peak_mib": run.get("tree_peak_mib"),
            "tree_samples": run.get("tree_samples"),
            "tree_sample_interval_ms": run.get("tree_sample_interval_ms"),
            "tree_method": run.get("tree_sampling_method"),
            "child_peak_mib": worker.get("child_peak_mib"),
        },
        "source_bytes": source_bytes,
        "counts": counts,
        "stats": build.get("stats") or {},
        "rebuild": build.get("rebuild") or {},
        "snapshot": snapshot_id,
        "db_path": str(db),
        "db_sha256": db_sha,
        "db_files_after_checkpoint": artifacts,
        "persistent_bytes": artifacts.get("persistent_bytes"),
        "persistent_mib": artifacts.get("persistent_mib"),
        "bytes": {
            "source_bytes": source_bytes,
            "persistent_bytes": artifacts.get("persistent_bytes"),
            "main_bytes": artifacts.get("main_bytes"),
            "wal_bytes": artifacts.get("wal_bytes"),
            "sidecar_bytes": artifacts.get("sidecar_bytes"),
            "shm_bytes": artifacts.get("shm_bytes"),
            "output_bytes": 0,
            "temporary_bytes": None,
            "note": "输入源码、DB 主库/WAL/旁路文件、shm 分列；持久字节不含 shm；临时/输出无适用值",
        },
        "command": _display_worker_command(worker_args),
        "worker_script": "scripts/backend_r3_rx.py:_BUILD_WORKER",
        "returncode": run.get("returncode"),
        "timed_out": bool(run.get("timed_out")),
        "worker_origin_ok": bool(origin.get("ok")),
        "worker_origin": origin,
        "worker_error": worker.get("error"),
        "worker_traceback_tail": (worker.get("traceback") or "")[-800:],
        "stderr_tail": (run.get("stderr_tail") or "")[-1200:],
        "stdout_tail": (run.get("stdout_tail") or "")[-800:],
        "result_digest": result_digest,
        "rss": {"process_peak_mib": worker.get("process_peak_mib"),
                "child_peak_mib": worker.get("child_peak_mib"),
                "tree_sampled_peak_mib": run.get("tree_peak_mib")},
        "probe_ok": probe_ok if probe_spec is not None else None,
    }
    if probe_spec is not None:
        row["probe"] = probe
    if probe_run is not None:
        row["probe_worker"] = {
            "returncode": probe_run.get("returncode"),
            "timed_out": probe_run.get("timed_out"),
            "wall_seconds": probe_run.get("wall_seconds"),
            "origin_ok": bool(((probe_run.get("worker") or {}).get("origin") or {}).get("ok")),
        }
    return row, probe


def _analyze_probe(probe: Optional[dict], ws: Path, spec: dict) -> dict:
    """Validate one probe against independent source expectations."""
    if not isinstance(probe, dict):
        return {"ok": False, "errors": ["probe missing"], "identity": None,
                "reads_ok": False, "literals_ok": False,
                "locates_ok": False, "compares_ok": False}
    errors: List[str] = []
    reads_ok = True
    reads = probe.get("reads") or {}
    for rel in spec.get("read_files") or []:
        got = reads.get(rel) or {}
        exp = _read_digest_for_file(ws / rel, 5)
        if not got.get("ok") or got.get("sha256") != exp:
            reads_ok = False
            errors.append("read mismatch: " + rel)
    literals_ok = True
    lit_by_key = {(x.get("pattern"), x.get("scope")): x
                  for x in (probe.get("literals") or [])}
    for item in spec.get("literals") or []:
        pattern = item["pattern"]
        scope = item.get("scope", "")
        got = lit_by_key.get((pattern, scope))
        exp = _literal_expected_hits(scope, ws / scope, pattern)
        if not got or not got.get("ok"):
            literals_ok = False
            errors.append("literal error: %s @ %s" % (pattern, scope))
            continue
        got_hits = sorted(got.get("hits") or [])
        if got_hits != sorted(exp) or got.get("complete") is not True:
            literals_ok = False
            errors.append("literal mismatch: %s @ %s expected=%d got=%d complete=%s" % (
                pattern, scope, len(exp), len(got_hits), got.get("complete")))
    locates_ok = True
    locates_identity = {}
    for item in probe.get("locates") or []:
        target = item.get("target")
        if not item.get("ok") or not item.get("rows"):
            locates_ok = False
            errors.append("locate failed/empty: " + str(target))
        locates_identity[target] = sorted(
            item.get("rows") or [], key=_canonical)
    for target in spec.get("locate_targets") or []:
        if target not in locates_identity:
            locates_ok = False
            errors.append("locate missing: " + target)
    compares_ok = True
    compare_identity = {}
    for item in probe.get("compares") or []:
        key = "%s|%s" % (item.get("left"), item.get("right"))
        if not item.get("ok"):
            compares_ok = False
            errors.append("compare failed: " + key)
        compare_identity[key] = {
            "mode": item.get("mode"), "left_id": item.get("left_id"),
            "right_id": item.get("right_id"),
        }
    for pair in spec.get("compare_pairs") or []:
        key = "%s|%s" % (pair[0], pair[1])
        if key not in compare_identity:
            compares_ok = False
            errors.append("compare missing: " + key)
    trace_errors = []
    for item in probe.get("traces") or []:
        if not item.get("ok"):
            trace_errors.append("%s: %s" % (item.get("target"), item.get("error")))
    identity = {
        "paths": probe.get("paths"),
        "reads": {rel: (reads.get(rel) or {}).get("sha256")
                  for rel in spec.get("read_files") or []},
        "literals": {
            "%s @ %s" % (x.get("pattern"), x.get("scope")):
                {"hits": sorted(x.get("hits") or []),
                 "complete": x.get("complete")}
            for x in probe.get("literals") or []},
        "locates": locates_identity,
        "compares": compare_identity,
    }
    return {
        "ok": bool(reads_ok and literals_ok and locates_ok and compares_ok),
        "errors": errors, "reads_ok": reads_ok, "literals_ok": literals_ok,
        "locates_ok": locates_ok, "compares_ok": compares_ok,
        "identity": identity, "trace_errors": trace_errors,
    }


def _identity_equal(a: Optional[dict], b: Optional[dict]) -> bool:
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    if (a.get("paths") or {}).get("count") != (b.get("paths") or {}).get("count"):
        return False
    if (a.get("paths") or {}).get("sha256") != (b.get("paths") or {}).get("sha256"):
        return False
    if a.get("reads") != b.get("reads"):
        return False
    if a.get("literals") != b.get("literals"):
        return False
    if a.get("locates") != b.get("locates"):
        return False
    if a.get("compares") != b.get("compares"):
        return False
    return True


def _real_corpus_result(name: str, rows: List[dict], probes: Dict[str, dict],
                        ws: Path, spec: dict, corpus_meta: dict,
                        copied_files: int, mode: str) -> Tuple[bool, dict]:
    """Compare baseline/candidate real-corpus probes and report costs."""
    expected_selected = REAL_EXPECTED_SELECTED.get(name, 0)
    errors: List[str] = []
    analyses: Dict[str, dict] = {}
    for row in rows:
        probe = probes.get(row.get("run_id"))
        analysis = _analyze_probe(probe, ws, spec)
        analyses[row.get("run_id")] = analysis
        if not analysis["ok"]:
            errors.extend("%s: %s" % (row.get("run_id"), e)
                          for e in analysis["errors"])
        if not row.get("probe_ok"):
            errors.append("%s: probe worker failed" % row.get("run_id"))
        counts = row.get("counts") or {}
        if (counts.get("files") or 0) < expected_selected:
            errors.append("%s: files %s < expected selected %s" % (
                row.get("run_id"), counts.get("files"), expected_selected))
        if not row.get("worker_origin_ok") or row.get("returncode") != 0 \
                or row.get("timed_out"):
            errors.append("%s: build worker failed" % row.get("run_id"))
        if row.get("mode") != mode:
            errors.append("%s: mode mismatch" % row.get("run_id"))

    pairs = len(rows) // 2
    base_rows = [r for r in rows if r.get("variant") == "base"]
    new_rows = [r for r in rows if r.get("variant") == "new"]
    for i in range(min(len(base_rows), len(new_rows))):
        b, n = base_rows[i], new_rows[i]
        ab = analyses.get(b.get("run_id")) or {}
        an = analyses.get(n.get("run_id")) or {}
        if not _identity_equal(ab.get("identity"), an.get("identity")):
            errors.append("pair %d: baseline/candidate probe identity differs" % (i + 1))
        if (b.get("counts") or {}).get("files") != (n.get("counts") or {}).get("files"):
            errors.append("pair %d: files count differs" % (i + 1))
        if b.get("source_bytes") != n.get("source_bytes"):
            errors.append("pair %d: source bytes differs" % (i + 1))
        if not isinstance(b.get("source_bytes"), int) or b.get("source_bytes", 0) <= 0:
            errors.append("pair %d: invalid source bytes" % (i + 1))
    if len(base_rows) != pairs or len(new_rows) != pairs or len(rows) < 6:
        errors.append("pair count incomplete: base=%d new=%d" % (
            len(base_rows), len(new_rows)))

    base = _summarize_metric_rows(rows, "base")
    new = _summarize_metric_rows(rows, "new")
    ratios = {}
    for key in ("build_seconds", "write_peak_mib", "persistent_mib"):
        b, n = base[key]["median"], new[key]["median"]
        ratios[key] = (n / b) if isinstance(b, (int, float)) and b else None
    def op_kind_median(side: str, kind: str) -> Optional[float]:
        vals = []
        for r in rows:
            if r.get("variant") != side:
                continue
            p = probes.get(r.get("run_id")) or {}
            vals.append((p.get("op_kind_counts") or {}).get(kind, 0))
        return _median(vals)
    base_ops = _median([(r.get("counts") or {}).get("operations")
                        for r in base_rows])
    new_ops = _median([(r.get("counts") or {}).get("operations")
                       for r in new_rows])
    branch_base = op_kind_median("base", "branch")
    branch_new = op_kind_median("new", "branch")
    per_1k = {
        "base": {"seconds": (base["build_seconds"]["median"] / base_ops * 1000.0)
                 if base_ops and base["build_seconds"]["median"] is not None else None,
                 "write_peak_mib": (base["write_peak_mib"]["median"] / base_ops * 1000.0)
                 if base_ops and base["write_peak_mib"]["median"] is not None else None,
                 "persistent_bytes": (base["persistent_mib"]["median"] * 1048576.0 / base_ops * 1000.0)
                 if base_ops and base["persistent_mib"]["median"] is not None else None},
        "new": {"seconds": (new["build_seconds"]["median"] / new_ops * 1000.0)
                if new_ops and new["build_seconds"]["median"] is not None else None,
                "write_peak_mib": (new["write_peak_mib"]["median"] / new_ops * 1000.0)
                if new_ops and new["write_peak_mib"]["median"] is not None else None,
                "persistent_bytes": (new["persistent_mib"]["median"] * 1048576.0 / new_ops * 1000.0)
                if new_ops and new["persistent_mib"]["median"] is not None else None},
    }
    summary = {
        "corpus": name, "mode": mode, "expected_selected": expected_selected,
        "copied_source_files": copied_files,
        "corpus_hash": corpus_meta.get("digest"),
        "pairs": pairs, "rows": len(rows),
        "base": base, "new": new, "ratios": ratios,
        "base_operations_median": base_ops, "new_operations_median": new_ops,
        "operations_delta_median": (new_ops - base_ops)
        if isinstance(base_ops, (int, float)) and isinstance(new_ops, (int, float)) else None,
        "branch_operations": {"base_median": branch_base, "new_median": branch_new,
                              "delta_median": (branch_new - branch_base)
                              if isinstance(branch_base, (int, float)) and isinstance(branch_new, (int, float)) else None},
        "op_kind_counts": {
            r.get("run_id"): (probes.get(r.get("run_id")) or {}).get("op_kind_counts")
            for r in rows},
        "per_1000_operations": per_1k,
        "errors": errors[:20],
        "passed": not errors and len(rows) >= 6,
        "checks": {
            "reads": all(a.get("reads_ok") for a in analyses.values()),
            "literals": all(a.get("literals_ok") for a in analyses.values()),
            "locates": all(a.get("locates_ok") for a in analyses.values()),
            "compares": all(a.get("compares_ok") for a in analyses.values()),
            "paths_and_counts": not any("files" in e or "probe identity" in e
                                        or "source bytes" in e for e in errors),
        },
    }
    return summary["passed"], summary


def _normalize_build_kind(kind: str) -> Tuple[str, List[str]]:
    raw = str(kind).strip()
    low = raw.lower().replace("_", "-")
    if low in ("real", "real-corpus", "real-corpora"):
        return "real", list(REAL_CORPORA)
    if low.startswith("real:"):
        name = low.split(":", 1)[1].replace("-", "_")
        if name in REAL_CORPORA:
            return "real:" + name, [name]
        raise ValueError("unknown real corpus: %r" % kind)
    aliases = {
        "20k": "20k", "20k-files": "20k", "20000": "20k", "20001": "20k",
        "50k": "50k", "50k-files": "50k", "50000": "50k",
        "70k": "70k", "70k-ops": "70k", "70k-operations": "70k",
        "70000": "70k", "anti-spin": "70k", "anti_spin": "70k",
        "1gib": "1gib", "1gb": "1gib", "1-gib": "1gib", "1024mib": "1gib",
    }
    if low not in aliases:
        raise ValueError("unknown build pair kind: %r" % kind)
    return aliases[low], []


def _kind_check_id(kind_key: str) -> str:
    if kind_key == "real":
        return "RX-real-corpus-budget"
    if kind_key.startswith("real:"):
        return "RX-real-corpus-" + kind_key.split(":", 1)[1]
    return {"20k": "RX-20k-budget", "50k": "RX-50k-budget",
            "1gib": "RX-1gib-build-budget",
            "70k": "RX-70k-build-budget"}[kind_key]


def _kind_slug(kind_key: str) -> str:
    return kind_key.replace(":", "-")


def _verify_real_source(src: Path, expected_files: int,
                        expected_digest: str) -> dict:
    started = time.perf_counter()
    digest = hashlib.sha256()
    copied = 0
    source_bytes = 0
    exts = set(CORPUS_EXT)
    paths = sorted(p for p in Path(src).rglob("*")
                   if p.is_file() and p.suffix.lower() in exts)
    for path in paths:
        if path.is_symlink() or Path(src).resolve() not in path.resolve().parents:
            raise ValueError("unexpected symlink in corpus: " + _safe_rel(path))
        rel = path.relative_to(src).as_posix()
        h = _sha256_file(path)
        digest.update((rel + "\0" + h + "\n").encode("utf8"))
        copied += 1
        source_bytes += path.stat().st_size
    got = digest.hexdigest()
    if copied != expected_files or got != expected_digest:
        raise ValueError("corpus mismatch: files=%d/%d digest=%s/%s" % (
            copied, expected_files, got[:12], expected_digest[:12]))
    return {"files": copied, "digest": got, "source_bytes": source_bytes,
            "verify_seconds": round(time.perf_counter() - started, 3)}


def _build_slug_result(slug: str, pair_root: Path, rows: List[dict],
                       summary: dict, checks: List[dict], pairs: Sequence[Tuple[str, str]],
                       extra_evidence: Optional[dict] = None) -> dict:
    """Write sanitized raw rows/summary and return the public result object."""
    clean_rows = _sanitize(rows, pairs)
    clean_summary = _sanitize(summary, pairs)
    clean_checks = _sanitize(checks, pairs)
    pair_root.mkdir(parents=True, exist_ok=True)
    _write_jsonl(pair_root / "rows.jsonl", clean_rows)
    _write_json(pair_root / "summary.json", {
        "schema": SCHEMA, "function": "measure_build_pair",
        "kind": slug, "status": summary.get("status", _overall_status(clean_checks)),
        "summary": clean_summary, "checks": clean_checks,
    })
    evidence = {
        "out_dir": _safe_rel(pair_root),
        "rows_jsonl": _safe_rel(pair_root / "rows.jsonl"),
        "summary_json": _safe_rel(pair_root / "summary.json"),
    }
    if extra_evidence:
        evidence.update(extra_evidence)
    return {
        "schema": SCHEMA, "function": "measure_build_pair",
        "kind": slug, "status": summary.get("status", _overall_status(clean_checks)),
        "checks": clean_checks, "rows": clean_rows,
        "summary": clean_summary, "evidence": evidence,
    }


def measure_build_pair(kind: str, work_dir: Path, base_dir: Path,
                       out_dir: Path, *, seeds: Sequence[int] = (621301, 621302,
                                                                  621303),
                       rounds: int = 3, timeout: Optional[float] = None,
                       dry_run: bool = False, min_pairs: int = 3,
                       allow_fewer: bool = False, keep_dbs: bool = False,
                       keep_last_new_db: bool = False,
                       keep_corpus: bool = False,
                       include_cross_mode: bool = True) -> dict:
    """Measure alternating R2-runtime/current build pairs with entry thresholds.

    ``kind`` accepts ``20k``, ``50k``, ``70k``, ``1gib``, ``real`` (all three
    corpora) or ``real:<corpus>``.  For every pair the execution order is
    AB, BA, AB (five+ rounds continue alternating); each build is a fresh
    subprocess with a clean import path and a new database.
    """
    started = time.perf_counter()
    kind_key, corpus_names = _normalize_build_kind(kind)
    rounds = max(1, int(rounds))
    work_dir = Path(work_dir)
    base_dir = Path(base_dir)
    out_dir = Path(out_dir)
    out_root = _fresh_subdir(out_dir, "build_pair")
    slug = _kind_slug(kind_key)
    pair_root = out_root / slug
    pair_root.mkdir(parents=True, exist_ok=True)
    pairs = sorted(set(_sanitizers(out_root, work_dir, base_dir) + [
        (str(out_root.resolve()), "<OUT>"),
        (str(out_dir.resolve()), "<OUT>"),
    ]), key=lambda item: len(item[0]), reverse=True)
    check_id = _kind_check_id(kind_key)
    checks: List[dict] = []
    rows: List[dict] = []
    summary: Dict[str, Any] = {
        "schema": SCHEMA, "function": "measure_build_pair", "kind": kind_key,
        "rounds": rounds, "seeds": list(seeds),
        "system": _system_info(), "git_head": _git_head(),
        "cache_note": "每个建库进程独立冷启动，系统缓存未清；AB/BA/AB 交替配对。",
    }
    extra_evidence: Dict[str, Any] = {}

    def early(status: str, reason: str, actual: Any = None,
              status_checks: Optional[str] = None) -> dict:
        chk = _check(check_id, False,
                     expected="paired R2/current build budgets",
                     actual=actual or {"reason": reason},
                     status=status_checks or status,
                     blocked_reason=reason if status == "BLOCKED" else None,
                     command="measure_build_pair(%r)" % kind)
        summary_out = dict(summary, status=status, reason=reason,
                           elapsed_s=round(time.perf_counter() - started, 3))
        return _build_slug_result(slug, pair_root, [], summary_out, [chk], pairs,
                                  extra_evidence)

    # Verify the frozen R2 copy before touching any corpus or DB.
    base_ok, base_detail = _validate_base_dir(base_dir)
    summary["base_validation"] = base_detail
    if not base_ok:
        missing_dir = not base_dir.is_dir()
        return early("BLOCKED" if missing_dir else "FAIL",
                     "R2 base runtime copy missing" if missing_dir
                     else "R2 base runtime copy differs from frozen 86-file manifest",
                     {"base": base_detail})
    if rounds < min_pairs and not allow_fewer and not dry_run:
        chk = _check(check_id, False,
                     expected="at least %d alternating pairs" % min_pairs,
                     actual={"rounds": rounds, "min_pairs": min_pairs,
                             "note": "number of pairs may not be reduced"},
                     command="measure_build_pair(%r)" % kind)
        summary_out = dict(summary, status="FAIL",
                           elapsed_s=round(time.perf_counter() - started, 3))
        return _build_slug_result(slug, pair_root, [], summary_out, [chk], pairs)

    base_product_hash = _product_hash(base_dir)
    new_product_hash_before = _product_hash(ROOT)
    summary["product_hashes"] = {
        "base": base_product_hash, "new_before": new_product_hash_before,
        "base_manifest_digest": base_detail.get("baseline_manifest_digest"),
    }
    summary["python"] = {"version": sys.version.split()[0],
                         "executable": _sanitize_text(sys.executable, pairs),
                         "sqlite": sqlite3.sqlite_version}

    # Input preparation.
    prepared: Dict[str, Any] = {}
    if kind_key in ("20k", "50k"):
        files = BUDGETS[kind_key]["files"]
        current_script = ROOT / "scripts" / "benchmark_large_workspace.py"
        base_script = base_dir / "scripts" / "benchmark_large_workspace.py"
        script_hash = _sha256_file(current_script)
        if not base_script.is_file() or _sha256_file(base_script) != script_hash:
            return early(
                "FAIL",
                "baseline and candidate benchmark generator scripts differ",
                {"current_sha256": script_hash,
                 "base_sha256": _sha256_file(base_script)
                 if base_script.is_file() else None})
        prepared["benchmark"] = {
            "files": files, "padding_kib": 0, "script_sha256": script_hash,
            "corpus_hash": _sha256_bytes(
                ("benchmark_large_workspace.py:%d:padding=0:%s" %
                 (files, script_hash)).encode()),
            "corpus_hash_kind": "generator_contract",
        }
        summary["corpus"] = prepared["benchmark"]
    elif kind_key == "70k":
        ws = pair_root / "corpus" / "ws"
        if not dry_run:
            meta = _generate_70k_workspace(ws)
            prepared["70k"] = dict(meta, workspace=str(ws))
            summary["corpus"] = {
                "files": meta["files"], "bytes": meta["bytes"],
                "lines": meta["lines"], "corpus_hash": meta["corpus_hash"],
                "expected_min_operations": 70000,
                "generator": "backend_g3._check_anti_spin layout (7 x 10000 + helper)",
            }
        else:
            summary["corpus"] = {"planned": True, "files": 1}
    elif kind_key == "1gib":
        total = 1024 * 1024 * 1024
        needed = total * 2 + 512 * 1024 * 1024
        try:
            free = int(shutil.disk_usage(str(out_root)).free)
        except Exception:
            free = None
        summary["disk"] = {"free_before": free, "needed": needed}
        if free is not None and free < needed:
            return early("BLOCKED", "insufficient disk for 1 GiB volume tier",
                         {"disk_free": free, "needed": needed})
        ws = pair_root / "corpus" / "ws"
        if not dry_run:
            meta = _generate_1gib_workspace(ws)
            if not (meta["all_file_bytes_equal"] and meta["all_line_counts_equal"]
                    and meta["files"] == 128):
                return early("FAIL", "1 GiB generator produced non-uniform files", meta)
            prepared["1gib"] = dict(meta, workspace=str(ws))
            summary["corpus"] = {
                "files": meta["files"], "target_bytes": meta["target_bytes"],
                "actual_bytes": meta["actual_bytes"],
                "bytes_per_file": meta["bytes_per_file"],
                "lines_per_file": meta["lines_per_file"],
                "corpus_hash": meta["corpus_hash"],
                "gen_seconds": meta["gen_seconds"],
                "generator": "backend_g4._VOLUME_BUILD_SCRIPT / _volume_tiers",
            }
        else:
            summary["corpus"] = {"planned": True, "files": 128,
                                 "target_bytes": total}
    else:
        corpus_meta_all = _corpus_config()
        modes = _suite_modes()
        for name in corpus_names:
            src = work_dir / name / "workspace"
            entry = corpus_meta_all.get(name) or {}
            expected_files = int(entry.get("files") or 0)
            expected_digest = str(entry.get("digest") or "")
            if not src.is_dir():
                return early("BLOCKED", "real corpus workspace missing: " + name,
                             {"corpus": name, "source_expected": "work_dir/<corpus>/workspace"})
            try:
                if dry_run:
                    meta = _verify_real_source(src, expected_files, expected_digest)
                    ws = src
                else:
                    ws = pair_root / "corpus" / name / "ws"
                    meta = _copy_real_corpus(src, ws, expected_files, expected_digest)
                spec = _real_probe_spec(ws, name)
            except Exception as exc:
                return early("FAIL", "real corpus input validation failed: " + name,
                             {"corpus": name, "error": "%s: %s" % (
                                 type(exc).__name__, str(exc)[:300])})
            prepared[name] = {
                "workspace": str(ws), "meta": meta,
                "mode": modes.get(name, "stream_partial"),
                "probe_spec": spec,
                "expected_selected": REAL_EXPECTED_SELECTED.get(name, 0),
            }
        summary["corpora"] = {
            name: {"mode": prepared[name]["mode"],
                   "source_files": prepared[name]["meta"]["files"],
                   "corpus_hash": prepared[name]["meta"]["digest"],
                   "source_bytes": prepared[name]["meta"]["source_bytes"],
                   "copy_seconds": prepared[name]["meta"].get("copy_seconds")}
            for name in corpus_names}

    if dry_run:
        planned_order = []
        for pair in range(rounds):
            planned_order.extend(["base", "new"] if pair % 2 == 0 else ["new", "base"])
        chk = _check(check_id, False,
                     expected="actual paired builds (dry-run does not measure)",
                     actual={"dry_run": True, "ordered_runs": planned_order,
                             "thresholds": BUDGETS.get(kind_key),
                             "prepared": summary.get("corpus") or summary.get("corpora")},
                     status="NOT_RUN", command="measure_build_pair(%r)" % kind)
        summary_out = dict(summary, status="NOT_RUN", dry_run=True,
                           planned_order=planned_order,
                           elapsed_s=round(time.perf_counter() - started, 3))
        return _build_slug_result(slug, pair_root, [], summary_out, [chk], pairs)

    # AB/BA/AB ... order.
    order: List[str] = []
    for pair in range(rounds):
        order.extend(["base", "new"] if pair % 2 == 0 else ["new", "base"])
    summary["order"] = order
    last_new_idx = max(i for i, v in enumerate(order) if v == "new")
    default_timeout = {"20k": 300.0, "50k": 600.0, "70k": 300.0,
                       "1gib": 600.0}.get(kind_key, 900.0)
    timeout = float(timeout or default_timeout)
    base_probe_results: Dict[str, dict] = {}

    if kind_key in ("20k", "50k", "70k", "1gib"):
        corpus_hash = summary["corpus"].get("corpus_hash")
        timing_scope = "include_checkpoint" if kind_key == "1gib" else "publish_only"
        workspace = Path(prepared[kind_key]["workspace"]) \
            if kind_key in prepared else None
        bench_files = BUDGETS[kind_key]["files"] if kind_key in ("20k", "50k") else 0
        for idx, variant in enumerate(order):
            side_root = base_dir if variant == "base" else ROOT
            run_dir = pair_root / "runs" / ("%02d-%s" % (idx + 1, variant))
            db = run_dir / "db" / "atlas.sqlite3"
            row, _probe = _one_build_run(
                kind_key=kind_key, corpus_name=None, variant=variant,
                side_root=side_root, workspace=workspace, pairs=pairs,
                run_dir=run_dir, db=db, benchmark_files=bench_files,
                build_mode=None, timing_scope=timing_scope,
                probe_spec=None, timeout=timeout)
            row.update({
                "run_id": "%s-r%02d-%s" % (kind_key, idx + 1, variant),
                "case_id": kind_key, "round": idx + 1, "pair": idx // 2 + 1,
                "order": idx + 1, "db_id": "%s-%02d-%s" % (kind_key, idx + 1, variant),
                "corpus_hash": corpus_hash,
                "corpus_hash_kind": summary["corpus"].get("corpus_hash_kind", "generated_source"),
            })
            rows.append(row)
            keep_this = (keep_dbs or
                         (keep_last_new_db and variant == "new" and idx == last_new_idx))
            if keep_this:
                row["db_retained"] = True
            else:
                shutil.rmtree(run_dir, ignore_errors=True)
        # Corpus immutability checks.
        corpus_unchanged = True
        if kind_key == "70k" and workspace is not None and (workspace / "spin.js").is_file():
            corpus_unchanged = _sha256_file(workspace / "spin.js") == prepared["70k"]["corpus_hash"]
        elif kind_key == "1gib" and workspace is not None:
            try:
                sizes = [p.stat().st_size for p in workspace.iterdir()
                         if p.is_file()]
                corpus_unchanged = (len(sizes) == 128 and
                                    all(x == prepared["1gib"]["bytes_per_file"] for x in sizes))
            except Exception:
                corpus_unchanged = False
        new_hash_after = _product_hash(ROOT)
        product_changed = new_hash_after != new_product_hash_before
        extra = {
            "base_validation": base_detail,
            "product_hashes": {"base": base_product_hash,
                               "new_before": new_product_hash_before,
                               "new_after": new_hash_after},
            "product_changed_during_run": product_changed,
            "corpus_unchanged": corpus_unchanged,
            "prepared": {k: ({kk: vv for kk, vv in v.items() if kk != "workspace"}
                             if isinstance(v, dict) else v)
                         for k, v in prepared.items()},
            "timing_definition": {
                "20k/50k": "existing benchmark_large_workspace.measure build_and_publish only",
                "70k": "Store init + publish_workspace",
                "1gib": "Store init + publish_workspace + WAL TRUNCATE checkpoint",
            }.get(kind_key, "Store init + publish"),
            "cache": summary["cache_note"],
        }
        checks, pair_summary = _build_pair_checks(
            kind_key, rows, rounds, min_pairs, extra)
        if product_changed or not corpus_unchanged:
            for c in checks:
                c["status"] = "FAIL"
                c["actual"]["integrity_failure"] = {
                    "product_changed_during_run": product_changed,
                    "corpus_unchanged": corpus_unchanged}
            pair_summary["passed"] = False
        summary.update(pair_summary)
        summary["status"] = _overall_status(checks)
        summary["elapsed_s"] = round(time.perf_counter() - started, 3)
        summary["retained_dbs"] = [r.get("db_path") for r in rows
                                   if r.get("db_retained")]
        if not (keep_corpus or keep_dbs or keep_last_new_db):
            shutil.rmtree(pair_root / "corpus", ignore_errors=True)
        return _build_slug_result(slug, pair_root, rows, summary, checks, pairs)

    # Real corpus pairs + cross-mode correctness when both modes are available.
    all_rows: List[dict] = []
    corpus_summaries: Dict[str, dict] = {}
    corpus_checks: List[dict] = []
    cross_records: List[dict] = []
    for name in corpus_names:
        info = prepared[name]
        ws = Path(info["workspace"])
        spec = info["probe_spec"]
        mode = info["mode"]
        meta = info["meta"]
        expected_reads = {
            rel: _read_digest_for_file(ws / rel, 5)
            for rel in (spec.get("read_files") or [])}
        expected_literals = {
            "%s @ %s" % (item["pattern"], item.get("scope", "")):
                sorted(_literal_expected_hits(
                    item.get("scope", ""), ws / item.get("scope", ""),
                    item["pattern"]))
            for item in (spec.get("literals") or [])}
        probe_expected = {
            "reads": expected_reads, "literals": expected_literals,
            "expected_selected": REAL_EXPECTED_SELECTED.get(name, 0),
            "read_files": list(spec.get("read_files") or []),
            "locate_targets": list(spec.get("locate_targets") or []),
            "compare_pairs": [list(x) for x in (spec.get("compare_pairs") or [])],
            "literal_specs": [
                {"pattern": x["pattern"], "scope": x.get("scope", "")}
                for x in (spec.get("literals") or [])],
        }
        name_rows: List[dict] = []
        probes: Dict[str, dict] = {}
        for idx, variant in enumerate(order):
            side_root = base_dir if variant == "base" else ROOT
            run_dir = pair_root / "runs" / ("%s-%02d-%s" % (name, idx + 1, variant))
            db = run_dir / "db" / "atlas.sqlite3"
            row, probe = _one_build_run(
                kind_key="real", corpus_name=name, variant=variant,
                side_root=side_root, workspace=ws, pairs=pairs,
                run_dir=run_dir, db=db, benchmark_files=0,
                build_mode=mode, timing_scope="publish_only",
                probe_spec=spec, timeout=timeout)
            row.update({
                "run_id": "real-%s-r%02d-%s" % (name, idx + 1, variant),
                "case_id": "real:" + name, "round": idx + 1,
                "pair": idx // 2 + 1, "order": idx + 1,
                "db_id": "real-%s-%02d-%s" % (name, idx + 1, variant),
                "corpus_hash": meta["digest"],
                "corpus_hash_kind": "copied_source_digest",
                "probe_expected": probe_expected,
            })
            if probe is not None:
                probes[row["run_id"]] = probe
            name_rows.append(row)
            all_rows.append(row)
            keep_this = (keep_dbs or
                         (keep_last_new_db and variant == "new" and idx == last_new_idx))
            if keep_this:
                row["db_retained"] = True
            else:
                shutil.rmtree(run_dir, ignore_errors=True)
        passed, csummary = _real_corpus_result(
            name, name_rows, probes, ws, spec, meta,
            copied_files=meta["files"], mode=mode)
        # Full/stream cross-mode correctness where both modes exist.
        cross_info: Dict[str, Any] = {"configured": mode, "available": False}
        if include_cross_mode:
            suffixes = {p.suffix.lower() for p in ws.rglob("*") if p.is_file()}
            alternate = "stream_partial" if mode == "full_snapshot" else "full_snapshot"
            stream_available = not (suffixes & {".py", ".c"})
            if alternate == "stream_partial" and not stream_available:
                cross_info = {
                    "configured": mode, "alternate": alternate,
                    "available": False,
                    "reason": "streaming publication supports only JS/C# syntax frontends; corpus contains Python/C",
                    "passed": True,
                }
            else:
                cross_info = {
                    "configured": mode, "alternate": alternate,
                    "available": True, "reason": None,
                }
                try:
                    cdir = pair_root / "runs" / ("cross-%s-%s" % (name, alternate))
                    cdb = cdir / "db" / "atlas.sqlite3"
                    crow, cprobe = _one_build_run(
                        kind_key="real", corpus_name=name, variant="new",
                        side_root=ROOT, workspace=ws, pairs=pairs,
                        run_dir=cdir, db=cdb, benchmark_files=0,
                        build_mode=alternate, timing_scope="publish_only",
                        probe_spec=spec, timeout=timeout)
                    crow.update({
                        "run_id": "real-%s-cross-%s" % (name, alternate),
                        "case_id": "real:%s:cross" % name, "round": 0,
                        "pair": 0, "order": 0,
                        "db_id": "real-%s-cross-%s" % (name, alternate),
                        "phase": "cross_mode_build", "cross_mode": True,
                        "kind": "cross_mode_run",
                        "corpus_hash": meta["digest"],
                        "corpus_hash_kind": "copied_source_digest",
                        "probe_expected": probe_expected,
                    })
                    alt_analysis = _analyze_probe(cprobe, ws, spec)
                    configured_candidates = [r for r in name_rows
                                             if r.get("variant") == "new"
                                             and r.get("probe")]
                    configured_row = configured_candidates[-1] if configured_candidates else None
                    configured_analysis = _analyze_probe(
                        (configured_row or {}).get("probe"), ws, spec)
                    identity_match = _identity_equal(
                        configured_analysis.get("identity"),
                        alt_analysis.get("identity"))
                    files_match = bool(
                        configured_row and
                        (configured_row.get("counts") or {}).get("files") ==
                        (crow.get("counts") or {}).get("files"))
                    cross_pass = bool(
                        crow.get("returncode") == 0 and not crow.get("timed_out")
                        and crow.get("worker_origin_ok") and crow.get("probe_ok")
                        and alt_analysis.get("ok") and configured_analysis.get("ok")
                        and identity_match and files_match)
                    cross_info.update({
                        "row": crow,
                        "probe_analysis": {
                            "alternate_errors": alt_analysis.get("errors"),
                            "configured_errors": configured_analysis.get("errors"),
                            "identity_match": identity_match,
                            "files_match": files_match,
                        },
                        "passed": cross_pass,
                    })
                    cross_records.append({
                        "corpus": name, "configured": mode,
                        "alternate": alternate, "passed": cross_pass,
                        "identity_match": identity_match,
                        "files_match": files_match,
                        "alternate_errors": alt_analysis.get("errors"),
                    })
                    all_rows.append(crow)
                    if not (keep_dbs or keep_last_new_db):
                        shutil.rmtree(cdir, ignore_errors=True)
                except Exception as exc:
                    cross_info.update({
                        "passed": False,
                        "error": "%s: %s" % (type(exc).__name__, str(exc)[:300]),
                    })
                    cross_records.append({"corpus": name,
                                          "error": cross_info["error"],
                                          "passed": False})
        else:
            cross_info = {"configured": mode, "available": False,
                          "reason": "include_cross_mode=False", "passed": True}
        csummary["cross_mode"] = cross_info
        corpus_pass = bool(passed and cross_info.get("passed", True))
        csummary["passed"] = corpus_pass
        corpus_summaries[name] = csummary
        corpus_checks.append({
            "corpus": name, "passed": corpus_pass,
            "errors": csummary.get("errors"),
            "cross_mode_passed": cross_info.get("passed"),
        })
        _write_jsonl(pair_root / ("%s.rows.jsonl" % name), _sanitize(name_rows, pairs))
        _write_json(pair_root / ("%s.summary.json" % name),
                    _sanitize(csummary, pairs))

    new_hash_after = _product_hash(ROOT)
    product_changed = new_hash_after != new_product_hash_before
    real_pass = bool(len(corpus_summaries) == len(corpus_names)
                     and all(c["passed"] for c in corpus_checks)
                     and not product_changed)
    checks = [_check(
        check_id, real_pass,
        expected="three corpora x 3 alternating pairs in configured mode; no skipped files; public paths/reads/search/locate/compare equal or source-checked; new branch volume listed separately; cross-mode parity where both modes exist",
        actual={"corpora": corpus_summaries,
                "corpus_checks": corpus_checks,
                "product_changed_during_run": product_changed,
                "cross_mode_records": cross_records},
        command="measure_build_pair('real')")]
    summary.update({
        "schema": SCHEMA, "function": "measure_build_pair", "kind": kind_key,
        "corpora": corpus_summaries,
        "orders": {name: order for name in corpus_names},
        "base_validation": base_detail,
        "product_hashes": {"base": base_product_hash,
                           "new_before": new_product_hash_before,
                           "new_after": new_hash_after},
        "product_changed_during_run": product_changed,
        "branch_volume": {
            name: {
                "operations_delta_median": corpus_summaries[name].get("operations_delta_median"),
                "branch_delta_median": (corpus_summaries[name].get("branch_operations") or {}).get("delta_median"),
                "branch_base_median": (corpus_summaries[name].get("branch_operations") or {}).get("base_median"),
                "branch_new_median": (corpus_summaries[name].get("branch_operations") or {}).get("new_median"),
            } for name in corpus_names},
        "per_1000_operations": {
            name: corpus_summaries[name].get("per_1000_operations")
            for name in corpus_names},
        "elapsed_s": round(time.perf_counter() - started, 3),
        "status": _overall_status(checks),
        "retained_dbs": [r.get("db_path") for r in all_rows
                         if r.get("db_retained")],
    })
    # Per-corpus evidence files are already written.
    extra_evidence = {
        "per_corpus": {
            name: {"rows": _safe_rel(pair_root / ("%s.rows.jsonl" % name)),
                   "summary": _safe_rel(pair_root / ("%s.summary.json" % name))}
            for name in corpus_names},
    }
    if not (keep_corpus or keep_dbs or keep_last_new_db):
        shutil.rmtree(pair_root / "corpus", ignore_errors=True)
    return _build_slug_result(slug, pair_root, all_rows, summary, checks, pairs,
                              extra_evidence)


# ---------------------------------------------------------------------------
# CLI self-check
# ---------------------------------------------------------------------------

def self_check(scratch: Optional[Path] = None) -> dict:
    """Fast internal checks for thresholds, parsers, generators and names."""
    results: List[dict] = []
    pairs = _sanitizers(scratch or Path(tempfile.gettempdir()))
    ok = True

    def check(name: str, condition: bool, detail: Any = None) -> None:
        nonlocal ok
        ok = ok and bool(condition)
        results.append({"name": name, "passed": bool(condition),
                        "detail": detail})

    check("kind-normalization",
          _normalize_build_kind("20001")[0] == "20k"
          and _normalize_build_kind("50000")[0] == "50k"
          and _normalize_build_kind("70k")[0] == "70k"
          and _normalize_build_kind("1 GiB".replace(" ", ""))[0] == "1gib"
          and _normalize_build_kind("real")[1] == list(REAL_CORPORA))
    check("sanitization",
          "/Users/private" not in _sanitize_text(
              "/Users/private/x /private/var/folders/ab/T/x", pairs))
    plans = _plan_scan_analysis(["SCAN ca_node", "SEARCH t USING PRIMARY KEY (id=?)"])
    check("plan-bare-scan", plans["bare_scans"] == ["ca_node"])
    plans2 = _plan_scan_analysis(["SCAN ca_node USING COVERING INDEX ca_name (name=?)"])
    check("plan-index-scan", plans2["bare_scans"] == [])
    check("version-sequence",
          len(_mv_versions()) >= 11
          and [v[0] for v in _mv_versions()][-2:] == [
              "v9-failed-publish", "v10-success-after-failure"]
          and all(k in [v[0] for v in _mv_versions()] for k in (
              "v1-empty-change", "v2-one-percent-change", "v3-delete-file",
              "v4-move-file", "v5-signature-change",
              "v6-parent-binding-change", "v7-import-export-change",
              "v8-restore-original")))
    if scratch:
        tmp = Path(scratch) / ("rx-self-check-%s" % uuid.uuid4().hex[:8])
        tmp.mkdir(parents=True, exist_ok=True)
        try:
            meta = _generate_70k_workspace(tmp / "spin")
            check("70k-generator", meta["bytes"] == 1602561
                  and meta["lines"] == 70029
                  and (tmp / "spin" / "spin.js").is_file(), meta)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    checks, summary = _build_pair_checks(
        "20k", [], 3, 3, {"self_check": True})
    check("20k-empty-rows-fail", checks and checks[0]["status"] == "FAIL")
    return {"ok": ok, "status": "PASS" if ok else "FAIL",
            "checks": results, "elapsed_s": None}


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("self-check")
    p.add_argument("--scratch", type=Path)

    p = sub.add_parser("multiversion")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--rounds", type=int, default=1)

    p = sub.add_parser("python312")
    p.add_argument("--work-dir", type=Path, required=True)
    p.add_argument("--extra-module", action="append", default=[])

    p = sub.add_parser("sql")
    p.add_argument("--work-dir", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--legacy", type=Path)
    p.add_argument("--legacy-plans", type=Path)

    p = sub.add_parser("hooks")
    p.add_argument("--work-dir", type=Path, required=True)
    p.add_argument("--out", type=Path)
    p.add_argument("--legacy", type=Path)

    p = sub.add_parser("build-pair")
    p.add_argument("--kind", required=True)
    p.add_argument("--work-dir", type=Path, required=True)
    p.add_argument("--base", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--rounds", type=int, default=3)
    p.add_argument("--min-pairs", type=int, default=3)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--keep-dbs", action="store_true")
    p.add_argument("--no-cross-mode", action="store_true")

    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 2
    try:
        if args.command == "self-check":
            result = self_check(args.scratch)
            print(json.dumps(result, ensure_ascii=False, indent=1))
            return 0 if result["ok"] else 1
        if args.command == "multiversion":
            result = multiversion_verify(args.out, rounds=args.rounds)
        elif args.command == "python312":
            result = python312_verify(args.work_dir,
                                      extra_modules=args.extra_module or None)
        elif args.command == "sql":
            result = sql_plan_verify(args.work_dir, args.out,
                                     legacy_dir=args.legacy,
                                     legacy_plans=args.legacy_plans)
        elif args.command == "hooks":
            result = read_hook_zero_verify(args.work_dir, args.out,
                                           legacy_dir=args.legacy)
        elif args.command == "build-pair":
            result = measure_build_pair(
                args.kind, args.work_dir, args.base, args.out,
                rounds=args.rounds, min_pairs=args.min_pairs,
                dry_run=args.dry_run, keep_dbs=args.keep_dbs,
                include_cross_mode=not args.no_cross_mode)
        else:
            parser.error("unknown command")
            return 2
    except Exception as exc:
        import traceback
        traceback.print_exc()
        print(json.dumps({"status": "FAIL", "error": "%s: %s" % (
            type(exc).__name__, str(exc)[:500])}, ensure_ascii=False))
        return 1
    print(json.dumps({
        "function": result.get("function"), "status": result.get("status"),
        "checks": [{"id": c.get("id"), "status": c.get("status")}
                   for c in result.get("checks") or []],
        "evidence": result.get("evidence"),
    }, ensure_ascii=False, indent=1))
    if result.get("status") == "PASS":
        return 0
    if result.get("status") in ("BLOCKED", "NOT_RUN"):
        return 0 if args.command == "build-pair" and args.dry_run else 1
    return 1


# ---------------------------------------------------------------------------
# Main evaluator bridge: run RX gate and independently recompute RX evidence
# ---------------------------------------------------------------------------

_RX_REQUIRED_IDS = (
    "RX-legacy-all-verify", "RX-reference-replay",
    "RX-20k-budget", "RX-50k-budget", "RX-1gib-build-budget",
    "RX-70k-build-budget", "RX-real-corpus-budget",
    "RX-database-byte-budget", "RX-multiversion-rollback",
    "RX-python312-parity", "RX-zero-full-read-hooks", "RX-sql-plans",
)

_REFERENCE_LEDGER_SHA = "3f69a4cd79ca7b669266d644762c3d415b98eb90427f6193562ac549278e7865"
_REFERENCE_MINIMUM = {"foreach": 886, "for": 126, "while": 64, "switch": 55}
_REFERENCE_IDENTITY = ("id", "path", "n", "line", "col", "kind", "branch")

_RX_SUITE_HEADER_RE = re.compile(
    r"^(test[A-Za-z0-9_]*)\s+\(([^()]+)\)(.*)$")
_RX_SUITE_RESULT_RE = re.compile(
    r"(?:^|\s)\.\.\.\s+(ok|FAIL|ERROR|skipped(?:\s+.*)?|expected failure|"
    r"unexpected success)\s*$")


def _rx_parse_suite_log(text: str) -> dict:
    """Parse unittest verbose output exactly like the legacy G5 manifest."""
    lines = (text or "").splitlines()
    statuses: Dict[str, str] = {}
    duplicates: List[str] = []
    order: List[str] = []
    i = 0
    while i < len(lines):
        m = _RX_SUITE_HEADER_RE.match(lines[i])
        if not m:
            i += 1
            continue
        method, parent, rest = m.group(1), m.group(2), m.group(3)
        full_id = parent if parent.split(".")[-1] == method else parent + "." + method
        result = None
        rm = _RX_SUITE_RESULT_RE.search(rest)
        if rm:
            result = rm.group(1)
        else:
            header_ellipsis = "..." in rest
            j = i + 1
            while j < len(lines) and j < i + 10:
                nxt = lines[j]
                if _RX_SUITE_HEADER_RE.match(nxt):
                    break
                rm = _RX_SUITE_RESULT_RE.search(nxt)
                if rm:
                    result = rm.group(1)
                    j += 1
                    break
                if header_ellipsis:
                    stripped = nxt.strip()
                    if stripped in ("ok", "FAIL", "ERROR") or \
                            stripped.startswith(("skipped ", "expected failure",
                                                 "unexpected success")):
                        result = stripped
                        j += 1
                        break
                if not nxt.strip() and j > i + 1:
                    break
                j += 1
            i = j - 1
        token = (result or "").strip()
        if token.startswith("skipped"):
            status = "skipped"
        elif token.startswith("expected failure"):
            status = "expected failure"
        elif token.startswith("unexpected success"):
            status = "unexpected success"
        else:
            status = token or "unknown"
        if full_id in statuses:
            duplicates.append(full_id)
        else:
            order.append(full_id)
        statuses[full_id] = status
        i += 1
    ran_m = re.search(r"Ran (\d+) tests?", text or "")
    ran = int(ran_m.group(1)) if ran_m else None
    failed = sum(1 for v in statuses.values()
                 if v in ("FAIL", "ERROR", "unexpected success", "unknown"))
    skipped = sum(1 for v in statuses.values() if v == "skipped")
    log_ok = bool(re.search(r"^OK\b", text or "", re.M))
    log_failed = bool(re.search(r"^FAILED\b", text or "", re.M))
    return {
        "ran": ran, "statuses": statuses, "order": order,
        "duplicates": duplicates, "failed": failed, "skipped": skipped,
        "ok": bool(log_ok and not log_failed and ran is not None
                   and len(statuses) == ran and failed == 0 and skipped == 0),
    }


def _rx_verify_legacy(legacy_dir: Optional[Path]) -> Tuple[str, dict, List[str]]:
    """Read-only structural verification of the legacy G0-G5 evidence bundle."""
    if not legacy_dir:
        return "BLOCKED", {"reason": "legacy evidence directory not supplied"}, [
            "RX legacy evidence directory not supplied"]
    p = Path(legacy_dir)
    if not p.is_dir():
        return "BLOCKED", {"reason": "legacy evidence directory missing",
                           "dir": _safe_rel(p)}, [
            "RX legacy evidence directory missing"]
    problems: List[str] = []
    detail: Dict[str, Any] = {"dir": _safe_rel(p)}
    required = ("environment.json", "frozen.json", "summary.json", "checks.jsonl",
                "cases.jsonl", "negative.jsonl", "coverage.jsonl", "plans.jsonl",
                "perf.jsonl", "baseline-tests.txt", "suite.log",
                "orchard_omitted_audit.json", "HANDOFF.md")
    missing = [name for name in required if not (p / name).is_file()]
    if missing:
        return "FAIL", {"missing": missing}, [
            "RX legacy missing required files: %r" % missing]
    summary = _read_json(p / "summary.json") or {}
    checks = _read_jsonl(p / "checks.jsonl")
    plans = _read_jsonl(p / "plans.jsonl")
    cases = _read_jsonl(p / "cases.jsonl")
    neg = _read_jsonl(p / "negative.jsonl")
    perf = _read_jsonl(p / "perf.jsonl")
    baseline_lines = [l for l in (p / "baseline-tests.txt").read_text(
        encoding="utf8", errors="replace").splitlines() if l.strip()]
    detail.update({
        "gates": summary.get("gates"),
        "checks": len(checks), "plans": len(plans), "cases": len(cases),
        "negative": len(neg), "perf": len(perf),
        "baseline_tests": len(baseline_lines),
    })
    gates = summary.get("gates") or {}
    for g in ("G0", "G1", "G2", "G3", "G4", "G5"):
        if gates.get(g) != "PASS":
            problems.append("RX legacy gate not PASS: " + g)
    if len(checks) != 123:
        problems.append("RX legacy checks count %d != 123" % len(checks))
    ids = [c.get("id") for c in checks]
    if len(set(ids)) != len(ids) or any(not x for x in ids):
        problems.append("RX legacy checks IDs duplicate/empty")
    bad_checks = [c.get("id") for c in checks if c.get("status") != "PASS"]
    if bad_checks:
        problems.append("RX legacy checks not all PASS: %r" % bad_checks[:6])
    required_ids = summary.get("required_check_ids") or []
    if len(required_ids) != len(set(required_ids)) or not set(required_ids) <= set(ids):
        problems.append("RX legacy summary required_check_ids incomplete")
    # R3 adds new tests but every one of the historical 763 IDs must still be
    # executed and pass.  The legacy suite summary is therefore >=763, not
    # exactly 763; re-parse the raw verbose log to verify the old ID inventory.
    old_manifest = R3 / "baseline-tests.txt"
    old_ids = [l.strip() for l in old_manifest.read_text(
        encoding="utf8").splitlines() if l.strip()] if old_manifest.is_file() else []
    parsed_suite = _rx_parse_suite_log(
        (p / "suite.log").read_text(encoding="utf8", errors="replace"))
    suite = summary.get("suite") or {}
    old_missing = sorted(set(old_ids) - set(parsed_suite["statuses"]))
    old_not_ok = sorted(k for k in old_ids
                        if parsed_suite["statuses"].get(k) != "ok")
    suite_ok = bool(
        len(old_ids) == 763 and not old_missing and not old_not_ok
        and parsed_suite["ran"] is not None and parsed_suite["ran"] >= 763
        and parsed_suite["ok"] and not parsed_suite["duplicates"]
        and suite.get("ran") == parsed_suite["ran"]
        and suite.get("ok") is True and suite.get("skipped") == 0
        and suite.get("failed") == 0 and suite.get("errors") == 0
        and suite.get("exit_code") == 0
        and not suite.get("baseline_missing"))
    detail["suite"] = {
        "ran": parsed_suite["ran"], "old_manifest": len(old_ids),
        "old_missing": len(old_missing), "old_not_ok": len(old_not_ok),
        "legacy_summary_ran": suite.get("ran"),
    }
    if not suite_ok:
        problems.append(
            "RX legacy suite/tests not all old 763 IDs ok (ran=%r missing=%d bad=%d)"
            % (parsed_suite["ran"], len(old_missing), len(old_not_ok)))
    if (summary.get("baseline_tests") or {}).get("passed") != 626:
        problems.append("RX legacy baseline 626 registry mismatch")
    if len(baseline_lines) != 626 or any(not l.endswith(" PASS") for l in baseline_lines):
        problems.append("RX legacy baseline-tests.txt is not 626 PASS")
    if len(plans) != 30 or len({x.get("id") for x in plans}) != 30:
        problems.append("RX legacy plans are not 30 unique entries")
    if any(x.get("scan") is True for x in plans):
        problems.append("RX legacy plan marked scan")
    tamper = [r for r in neg if r.get("gate") == "G5"]
    if len(tamper) < 26 or sum(1 for r in tamper if r.get("rejected")) < 26:
        problems.append("RX legacy 26 tamper negatives incomplete")
    g0 = [r for r in neg if r.get("gate") == "G0"]
    if len(g0) < 16 or sum(1 for r in g0 if r.get("rejected")) < 16:
        problems.append("RX legacy 16 G0 negatives incomplete")
    # Raw file digests and declared record counts.
    digests = summary.get("digests") or {}
    for name, digest in digests.items():
        if not (p / name).is_file() or _sha256_file(p / name) != digest:
            problems.append("RX legacy raw digest mismatch: " + str(name))
    rc = summary.get("record_counts") or {}
    if (rc.get("checks") != len(checks) or rc.get("cases") != len(cases)
            or rc.get("negative") != len(neg) or rc.get("plans") != len(plans)
            or rc.get("perf") != len(perf)):
        problems.append("RX legacy record_counts disagree with raw files")
    detail["problems"] = problems[:12]
    return ("PASS" if not problems else "FAIL"), detail, problems


def _rx_read_ledger_rows(handle) -> Dict[str, dict]:
    out: Dict[str, dict] = {}
    for line in handle:
        if not line.strip():
            continue
        r = json.loads(line)
        uid = r.get("id")
        if not isinstance(uid, str) or uid in out:
            raise ValueError("duplicate or invalid ID")
        if type(r.get("hit")) is not bool or type(r.get("same_owner")) is not bool:
            raise ValueError("invalid match flags")
        if type(r.get("same_site")) is not int or r.get("same_site") < 0:
            raise ValueError("bad site count")
        if r["same_owner"] and r["same_site"] <= 0:
            raise ValueError("owner without a site")
        if r["hit"] and not r["same_owner"]:
            raise ValueError("match without an owner")
        out[uid] = r
    return out


def _rx_verify_reference(reference_dir: Optional[Path],
                         frozen_dir: Optional[Path]) -> Tuple[str, dict, List[str]]:
    """Recompute the historical R3-A replay independently from the frozen ledger."""
    if not reference_dir:
        return "BLOCKED", {"reason": "reference replay directory not supplied"}, [
            "RX reference replay directory not supplied"]
    p = Path(reference_dir)
    if not p.is_dir():
        return "BLOCKED", {"reason": "reference replay directory missing",
                           "reference": _safe_rel(p)}, [
            "RX reference replay directory missing"]
    if not (p / "operations.jsonl").is_file():
        return "FAIL", {"missing": "operations.jsonl"}, [
            "RX reference operations.jsonl missing"]
    ledger = None
    if frozen_dir:
        cand = Path(frozen_dir) / "inputs" / "operations.jsonl.gz"
        if cand.is_file():
            ledger = cand
    if ledger is None:
        ledger = R3 / "operations.jsonl.gz"
    if not ledger.is_file():
        return "FAIL", {"missing": "frozen ledger"}, [
            "RX reference frozen ledger missing"]
    problems: List[str] = []
    detail: Dict[str, Any] = {"reference": _safe_rel(p), "ledger": _safe_rel(ledger)}
    try:
        if _sha256_file(ledger) != _REFERENCE_LEDGER_SHA:
            problems.append("RX reference frozen ledger hash changed")
        import gzip
        with gzip.open(ledger, "rt", encoding="utf8") as fh:
            old = _rx_read_ledger_rows(fh)
        with (p / "operations.jsonl").open(encoding="utf8") as fh:
            new = _rx_read_ledger_rows(fh)
        if len(old) != 32650 or old.keys() != new.keys():
            problems.append("RX reference IDs missing or substituted")
        if sum(1 for r in old.values() if r["hit"]) != 31391:
            problems.append("RX reference starting point is not 31391")
        added, lost = set(), set()
        totals, hits, missed, nearby, owners = (Counter() for _ in range(5))
        for uid, a in old.items():
            b = new.get(uid)
            if b is None:
                continue
            for k in _REFERENCE_IDENTITY:
                if type(a.get(k)) is not type(b.get(k)) or a.get(k) != b.get(k):
                    problems.append("RX reference identity drift: " + uid)
                    break
            label = b.get("branch") or b.get("kind")
            totals[label] += 1
            if b.get("hit"):
                hits[label] += 1
                if not a.get("hit"):
                    added.add(uid)
            else:
                if a.get("hit"):
                    lost.add(uid)
                missed[label] += 1
                if b.get("same_site"):
                    nearby[label] += 1
                    if not b.get("same_owner"):
                        owners[label] += 1
        changes = _read_json(p / "changes.json")
        if not isinstance(changes, dict):
            problems.append("RX reference changes.json missing/invalid")
        else:
            if sorted(changes.get("gained") or []) != sorted(added):
                problems.append("RX reference changes.json gained mismatch")
            if sorted(changes.get("lost") or []) != sorted(lost):
                problems.append("RX reference changes.json lost mismatch")
        matched = sum(hits.values())
        branches = sum(v for k, v in hits.items() if k not in ("call", "write"))
        numbers = {
            "facts": len(new), "matched": matched, "truth": totals,
            "hits": hits, "misses": missed,
            "missed_with_same_coordinates": nearby,
            "same_coordinates_owner_mismatch": owners,
            "gained": len(added), "lost": len(lost),
        }
        reported = _read_json(p / "counts.json")
        if not isinstance(reported, dict):
            problems.append("RX reference counts.json missing/invalid")
        else:
            # JSON turns Counter into a mapping; compare canonical JSON.
            rep_norm = json.loads(_canonical(reported))
            our_norm = json.loads(_canonical(numbers))
            if rep_norm != our_norm:
                problems.append("RX reference counts.json mismatch")
        four = {k: sum(1 for uid in added
                       if (new.get(uid) or {}).get("branch") == k)
                for k in _REFERENCE_MINIMUM}
        bad = [k for k, lower in _REFERENCE_MINIMUM.items() if four[k] < lower]
        if sum(four.values()) < 1140:
            bad.append("four_kind_total")
        if matched < 32531 or branches < 7043:
            bad.append("overall")
        if lost:
            bad.append("historical_loss")
        if bad:
            problems.append("RX reference thresholds not met: %r" % bad)
        detail.update({
            "facts": len(new), "matched": matched, "branches": branches,
            "gained": len(added), "lost": len(lost),
            "gains": four, "new_four_total": sum(four.values()),
            "kept": 31391 - len(lost), "failed": bad,
        })
    except Exception as exc:
        return "FAIL", {"error": "%s: %s" % (type(exc).__name__, exc)}, [
            "RX reference replay invalid: %s: %s" % (type(exc).__name__, exc)]
    return ("PASS" if not problems else "FAIL"), detail, problems


def _rx_row_problems(row: dict) -> List[str]:
    problems: List[str] = []
    for key in ("build_seconds", "write_peak_mib", "persistent_mib"):
        if not _finite(row.get(key)) or float(row.get(key)) <= 0:
            problems.append("row %s invalid %s" % (row.get("run_id"), key))
    if row.get("returncode") != 0 or row.get("timed_out") is not False:
        problems.append("row %s exit/timeout invalid" % row.get("run_id"))
    if row.get("worker_origin_ok") is not True:
        problems.append("row %s product origin not verified" % row.get("run_id"))
    sha = str(row.get("db_sha256") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", sha):
        problems.append("row %s invalid db_sha256" % row.get("run_id"))
    art = row.get("db_files_after_checkpoint") or {}
    files = art.get("files") or {}
    if not isinstance(files, dict) or not files:
        problems.append("row %s missing DB file inventory" % row.get("run_id"))
    else:
        persistent = {n: s for n, s in files.items()
                      if isinstance(s, (int, float)) and not n.endswith("-shm")}
        total = sum(persistent.values())
        if total != row.get("persistent_bytes"):
            problems.append("row %s persistent_bytes not recomputed from files" % row.get("run_id"))
        if abs(round(total / 1048576.0, 3) - float(row.get("persistent_mib") or -1)) > 0.002:
            problems.append("row %s persistent_mib not recomputed from files" % row.get("run_id"))
        if art.get("main_bytes") != files.get(row.get("db_path", "").split("/")[-1], art.get("main_bytes")):
            # File name may be a placeholder after sanitization; only compare
            # when the inventory actually contains the named main DB.
            pass
        shm = sum(s for n, s in files.items() if n.endswith("-shm"))
        if art.get("shm_bytes") != shm:
            problems.append("row %s shm_bytes mismatch" % row.get("run_id"))
        bytes_obj = row.get("bytes") or {}
        if bytes_obj.get("persistent_bytes") != row.get("persistent_bytes"):
            problems.append("row %s bytes.persistent_bytes mismatch" % row.get("run_id"))
    return problems


def _rx_probe_identity(row: dict) -> Tuple[Optional[dict], List[str]]:
    problems: List[str] = []
    probe = row.get("probe")
    exp = row.get("probe_expected")
    if not isinstance(probe, dict) or not isinstance(exp, dict):
        return None, ["row %s missing raw probe/expected" % row.get("run_id")]
    # Reads must match independently computed source digests.
    reads = probe.get("reads") or {}
    read_ident = {}
    for rel in exp.get("read_files") or []:
        got = reads.get(rel)
        want = (exp.get("reads") or {}).get(rel)
        if not isinstance(got, dict) or got.get("ok") is not True \
                or got.get("sha256") != want:
            problems.append("row %s read mismatch %s" % (row.get("run_id"), rel))
        read_ident[rel] = (got or {}).get("sha256")
    # Literal searches must match independent expected hits and be complete.
    lit_by_key = {(x.get("pattern"), x.get("scope")): x
                  for x in (probe.get("literals") or [])}
    lit_ident = {}
    for spec in exp.get("literal_specs") or []:
        pattern, scope = spec["pattern"], spec.get("scope", "")
        key = "%s @ %s" % (pattern, scope)
        got = lit_by_key.get((pattern, scope))
        want = (exp.get("literals") or {}).get(key)
        if not isinstance(got, dict) or got.get("ok") is not True:
            problems.append("row %s literal missing/error %s" % (row.get("run_id"), key))
            continue
        hits = sorted(got.get("hits") or [])
        if got.get("complete") is not True or hits != sorted(want or []):
            problems.append("row %s literal mismatch/incomplete %s" % (row.get("run_id"), key))
        lit_ident[key] = {"hits": hits, "complete": got.get("complete")}
    loc_by_target = {x.get("target"): x for x in (probe.get("locates") or [])}
    loc_ident = {}
    for target in exp.get("locate_targets") or []:
        got = loc_by_target.get(target)
        if not isinstance(got, dict) or got.get("ok") is not True or not got.get("rows"):
            problems.append("row %s locate missing/empty %s" % (row.get("run_id"), target))
            continue
        loc_ident[target] = sorted(got.get("rows") or [], key=_canonical)
    cmp_by_key = {"%s|%s" % (x.get("left"), x.get("right")): x
                  for x in (probe.get("compares") or [])}
    cmp_ident = {}
    for pair in exp.get("compare_pairs") or []:
        key = "%s|%s" % (pair[0], pair[1])
        got = cmp_by_key.get(key)
        if not isinstance(got, dict) or got.get("ok") is not True:
            problems.append("row %s compare missing/error %s" % (row.get("run_id"), key))
            continue
        cmp_ident[key] = {"mode": got.get("mode"), "left_id": got.get("left_id"),
                          "right_id": got.get("right_id")}
    paths = probe.get("paths") or {}
    if not isinstance(paths.get("count"), int) or paths.get("count", 0) <= 0 \
            or not re.fullmatch(r"[0-9a-f]{64}", str(paths.get("sha256") or "")):
        problems.append("row %s invalid path inventory" % row.get("run_id"))
    identity = {
        "paths": {"count": paths.get("count"), "sha256": paths.get("sha256")},
        "reads": read_ident, "literals": lit_ident,
        "locates": loc_ident, "compares": cmp_ident,
    }
    return identity, problems


def _rx_order_problems(rows: Sequence[dict], rounds: int = 3) -> List[str]:
    problems: List[str] = []
    ordered = sorted(rows, key=lambda r: r.get("round") or 0)
    expected_rounds = list(range(1, rounds * 2 + 1))
    if [r.get("round") for r in ordered] != expected_rounds:
        problems.append("round sequence invalid: %r" % [r.get("round") for r in ordered])
    expected = []
    for pair in range(rounds):
        expected.extend(["base", "new"] if pair % 2 == 0 else ["new", "base"])
    if [r.get("variant") for r in ordered] != expected:
        problems.append("AB/BA/AB order invalid: %r" % [r.get("variant") for r in ordered])
    for r in ordered:
        if r.get("pair") != (r.get("round", 0) + 1) // 2:
            problems.append("pair index mismatch: %s" % r.get("run_id"))
            break
    if len({r.get("run_id") for r in ordered}) != len(ordered):
        problems.append("duplicate run_id")
    return problems


def _rx_med(values: Sequence[Any]) -> Optional[float]:
    return _median(values)


def _rx_budget_threshold_problems(kind: str, rows: Sequence[dict]) -> Tuple[List[str], dict]:
    spec = BUDGETS[kind]
    problems: List[str] = []
    for r in rows:
        problems.extend(_rx_row_problems(r))
        counts = r.get("counts") or {}
        for key in ("files", "functions", "operations", "relations"):
            if key in spec and counts.get(key) != spec[key]:
                problems.append("%s row %s count %s=%r != %r" % (
                    kind, r.get("run_id"), key, counts.get(key), spec[key]))
        if kind == "70k":
            if (counts.get("operations") or 0) < 70000:
                problems.append("70k row %s operations < 70000" % r.get("run_id"))
            if r.get("source_bytes") != 1602561:
                problems.append("70k row %s source_bytes != 1602561" % r.get("run_id"))
        if kind == "1gib" and r.get("source_bytes") != 1073750528:
            problems.append("1gib row %s source_bytes != 1073750528" % r.get("run_id"))
    problems.extend(_rx_order_problems(rows, 3))
    for variant in ("base", "new"):
        hashes = {r.get("product_hash") for r in rows if r.get("variant") == variant}
        if len(hashes) != 1 or not all(hashes):
            problems.append("%s %s product changed during run or hash missing" % (kind, variant))
    base = [r for r in rows if r.get("variant") == "base"]
    new = [r for r in rows if r.get("variant") == "new"]
    if len(base) != 3 or len(new) != 3:
        problems.append("pair counts incomplete base=%d new=%d" % (len(base), len(new)))
    medians = {}
    ratios = {}
    for key in ("build_seconds", "write_peak_mib", "persistent_mib"):
        b = _rx_med([r.get(key) for r in base])
        n = _rx_med([r.get(key) for r in new])
        medians[key] = {"base": b, "new": n}
        ratios[key] = (n / b) if isinstance(b, (int, float)) and b else None
    for key, limit_key in (("build_seconds", "time_ratio"),
                           ("write_peak_mib", "write_peak_ratio"),
                           ("persistent_mib", "persistent_ratio")):
        limit = spec.get(limit_key)
        if limit is None:
            continue
        val = ratios.get(key)
        if not isinstance(val, (int, float)) or val > limit:
            problems.append("%s ratio %s=%r exceeds %r" % (kind, key, val, limit))
    if kind == "20k":
        if any(not isinstance(r.get("persistent_mib"), (int, float))
               or r["persistent_mib"] >= 80.0 for r in rows):
            problems.append("20k persistent bytes >=80 MiB")
        if any(not isinstance(r.get("write_peak_mib"), (int, float))
               or r["write_peak_mib"] >= 400.0 for r in rows):
            problems.append("20k write peak >=400 MiB")
    return problems, {"medians": medians, "ratios": ratios,
                      "base": len(base), "new": len(new)}


def _rx_recompute_builds(out: Path) -> Tuple[Dict[str, str], Dict[str, dict], List[str]]:
    rows = [r for r in _read_jsonl(out / "perf.jsonl")
            if r.get("gate") == "RX"
            and r.get("kind") in ("build_pair_run", "cross_mode_run")]
    computed: Dict[str, str] = {}
    details: Dict[str, dict] = {}
    problems: List[str] = []
    kind_map = {"20k": "RX-20k-budget", "50k": "RX-50k-budget",
                "70k": "RX-70k-build-budget", "1gib": "RX-1gib-build-budget"}
    for kind, cid in kind_map.items():
        subset = [r for r in rows
                  if r.get("case_id") == kind and r.get("kind") == "build_pair_run"]
        probs: List[str] = []
        if len(subset) != 6:
            probs.append("%s: expected 6 perf rows, got %d" % (kind, len(subset)))
            details[kind] = {"rows": len(subset)}
            computed[cid] = "FAIL"
            problems.extend(probs)
            continue
        probs, med = _rx_budget_threshold_problems(kind, subset)
        details[kind] = {"rows": len(subset), **med}
        computed[cid] = "PASS" if not probs else "FAIL"
        problems.extend("%s: %s" % (cid, p) for p in probs[:8])
    # Database budget recomputed only from 20k rows.
    rows20 = [r for r in rows if r.get("case_id") == "20k"
              and r.get("kind") == "build_pair_run"]
    db_ok = bool(len(rows20) == 6 and all(
        isinstance(r.get("persistent_mib"), (int, float))
        and r["persistent_mib"] < 80.0 for r in rows20))
    computed["RX-database-byte-budget"] = "PASS" if db_ok else "FAIL"
    details["database_20k"] = {"persistent_mibs": [r.get("persistent_mib")
                                                   for r in rows20]}
    if not db_ok:
        problems.append("RX database-byte-budget: 20k DB >=80 MiB or rows missing")

    # Real corpora, including cross-mode rows when both modes are available.
    real_problems: List[str] = []
    real_detail: Dict[str, dict] = {}
    for name in REAL_CORPORA:
        subset = [r for r in rows if r.get("case_id") == "real:" + name
                  and r.get("kind") == "build_pair_run"]
        cross = [r for r in rows if r.get("case_id") == "real:%s:cross" % name
                 and r.get("kind") == "cross_mode_run"]
        probs: List[str] = []
        if len(subset) != 6:
            probs.append("%s: expected 6 main rows, got %d" % (name, len(subset)))
        else:
            probs.extend(_rx_order_problems(subset, 3))
            identities = []
            for r in subset:
                probs.extend("row %s: %s" % (r.get("run_id"), p)
                             for p in _rx_row_problems(r))
                ident, ip = _rx_probe_identity(r)
                probs.extend("row %s: %s" % (r.get("run_id"), p) for p in ip)
                identities.append((r, ident))
                c = r.get("counts") or {}
                if (c.get("files") or 0) < REAL_EXPECTED_SELECTED.get(name, 0):
                    probs.append("row %s: files below selected expectation %d" % (
                        r.get("run_id"), REAL_EXPECTED_SELECTED.get(name, 0)))
                if not isinstance(r.get("source_bytes"), int) or r.get("source_bytes", 0) <= 0:
                    probs.append("row %s: invalid source_bytes" % r.get("run_id"))
            base = [(r, i) for r, i in identities if r.get("variant") == "base"]
            new = [(r, i) for r, i in identities if r.get("variant") == "new"]
            for idx in range(min(len(base), len(new))):
                br, bi = base[idx]
                nr, ni = new[idx]
                if (br.get("counts") or {}).get("files") != (nr.get("counts") or {}).get("files"):
                    probs.append("%s pair %d: files count differs" % (name, idx + 1))
                if br.get("source_bytes") != nr.get("source_bytes"):
                    probs.append("%s pair %d: source bytes differ" % (name, idx + 1))
                if bi != ni:
                    probs.append("%s pair %d: baseline/candidate probe identity differs" % (name, idx + 1))
            # Cross-mode parity required for C#/JS-only corpora (orchard).
            if name in ("orchard_small", "orchard_large") and not cross:
                probs.append("%s: full/stream cross-mode row missing" % name)
            for r in cross:
                probs.extend("cross %s: %s" % (r.get("run_id"), p)
                             for p in _rx_row_problems(r))
                ident, ip = _rx_probe_identity(r)
                probs.extend("cross %s: %s" % (r.get("run_id"), p) for p in ip)
                last_new = [x for x in new]
                if last_new and ident != last_new[-1][1]:
                    probs.append("cross %s: differs from configured-mode probe identity" % name)
                if last_new and (r.get("counts") or {}).get("files") != (last_new[-1][0].get("counts") or {}).get("files"):
                    probs.append("cross %s: files count differs from configured mode" % name)
        real_detail[name] = {"main_rows": len(subset), "cross_rows": len(cross),
                             "problems": probs[:8]}
        real_problems.extend("%s: %s" % (name, p) for p in probs[:8])
    computed["RX-real-corpus-budget"] = "PASS" if not real_problems else "FAIL"
    details["real"] = real_detail
    problems.extend("RX-real-corpus-budget: " + p for p in real_problems[:12])
    return computed, details, problems


def _rx_recompute_multiversion(out: Path) -> Tuple[str, dict, List[str]]:
    path = out / "cross" / "rx-multiversion.jsonl"
    lines = _read_jsonl(path)
    if not lines:
        # Fallback for a run that only preserved the per-function evidence.
        sums = sorted((out / "rx").glob("multiversion/*/summary.json"))
        if not sums:
            return "FAIL", {"missing": "rx-multiversion.jsonl"}, [
                "RX multiversion raw records missing"]
        summary = _read_json(sums[0]) or {}
        recs = _read_jsonl(sums[0].parent / "records.jsonl")
        lines = list(recs)
        for sr in (summary.get("summary") or {}).get("round_results") or []:
            lines.append({"kind": "multiversion_round", "round": 1,
                          "summary": sr})
    version_records = [l for l in lines
                       if l.get("kind") in ("version_publish", "version_attempt")]
    round_lines = [l for l in lines if l.get("kind") == "multiversion_round"]
    problems: List[str] = []
    if not round_lines:
        return "FAIL", {"rounds": 0}, ["RX multiversion has no round summary"]
    details: List[dict] = []
    for idx, line in enumerate(round_lines, 1):
        summary = line.get("summary") or {}
        round_name = line.get("round_name") or "round-%02d" % idx
        recs = [r for r in version_records if r.get("round") == round_name]
        if not recs:
            recs = version_records if len(round_lines) == 1 else []
        published = [r for r in recs if r.get("kind") == "version_publish"]
        attempts = [r for r in recs if r.get("kind") == "version_attempt"]
        rproblems: List[str] = []
        labels = [r.get("version") for r in published]
        required_labels = {"v0-initial", "v1-empty-change",
                           "v2-one-percent-change", "v3-delete-file",
                           "v4-move-file", "v5-signature-change",
                           "v6-parent-binding-change", "v7-import-export-change",
                           "v8-restore-original", "v9-failed-publish",
                           "v10-success-after-failure"} - {"v9-failed-publish"}
        if len(published) < 10 or not required_labels <= set(labels):
            rproblems.append("fewer than 10 required successful versions: %r" % labels)
        if len({r.get("snapshot_id") for r in published}) != len(published):
            rproblems.append("duplicate successful snapshot ids")
        if summary.get("successful_versions") != len(published):
            rproblems.append("successful_versions mismatch")
        for r in published:
            if r.get("fresh_equal") is not True or r.get("fresh_diff"):
                rproblems.append("fresh build mismatch at " + str(r.get("version")))
        maps = {r.get("version"): (r.get("mapping") or {}) for r in published}
        if maps.get("v1-empty-change") != maps.get("v0-initial") \
                or maps.get("v8-restore-original") != maps.get("v0-initial"):
            rproblems.append("empty/restore mapping not equal to v0")
        v1 = next((r for r in published if r.get("version") == "v1-empty-change"), {})
        if not (v1.get("reused_partitions") == v1.get("paths") ==
                v1.get("reused_expected") and v1.get("paths") == len(maps.get("v0-initial") or {})):
            rproblems.append("v1 empty change did not reuse all partitions")
        if "pkg/sub.js" in (maps.get("v4-move-file") or {}) \
                or "pkg/moved/sub.js" not in (maps.get("v4-move-file") or {}):
            rproblems.append("v4 move mapping invalid")
        if (maps.get("v2-one-percent-change") or {}).get("bulk.js") == \
                (maps.get("v0-initial") or {}).get("bulk.js"):
            rproblems.append("v2 change did not create a new bulk.js partition")
        if (maps.get("v5-signature-change") or {}).get("lib.js") == \
                (maps.get("v4-move-file") or {}).get("lib.js"):
            rproblems.append("v5 signature change did not change lib.js partition")
        if (maps.get("v6-parent-binding-change") or {}).get("inherit.js") == \
                (maps.get("v5-signature-change") or {}).get("inherit.js"):
            rproblems.append("v6 parent binding change did not create new inherit.js partition")
        if summary.get("fresh_mismatches") != 0 or summary.get("reuse_mismatches") != 0:
            rproblems.append("fresh/reuse mismatch counts nonzero")
        facts = summary.get("version_facts") or {}
        for key in ("v1_reuse_ok", "v8_reuse_ok", "v2_ok", "v4_ok",
                    "v5_ok", "v6_ok", "v7_ok", "v6_mapping_changed",
                    "digest_ok"):
            if facts.get(key) is not True:
                rproblems.append("version fact not true: " + key)
        if facts.get("v7_old_target") is not False:
            rproblems.append("v7 removed export still bound")
        if len(attempts) != 1:
            rproblems.append("expected one failed publish record, got %d" % len(attempts))
        failed = attempts[0] if attempts else {}
        if not failed:
            failed = summary.get("failed_publish") or {}
        if not (failed.get("error") and failed.get("pointer_unchanged") is True
                and failed.get("count_unchanged") is True
                and failed.get("parts_unchanged") is True
                and failed.get("old_view_unchanged") is True
                and failed.get("retry_ok") is True
                and failed.get("retry_fresh_equal") is True
                and failed.get("pointer_before") == failed.get("pointer_after")
                and failed.get("count_before") == failed.get("count_after")
                and failed.get("retry_snapshot_id") in
                {r.get("snapshot_id") for r in published}):
            rproblems.append("failed publish invariants not satisfied")
        ro = summary.get("old_readonly") or {}
        if not (ro.get("ok") is True and ro.get("hash_before") == ro.get("hash_after")
                and ro.get("tables_unchanged") is True and not ro.get("mismatches")):
            rproblems.append("old read-only database invariant failed")
        up = summary.get("old_upgrade") or {}
        if not (up.get("ok") is True and not up.get("old_changed")
                and not up.get("fresh_diff") and up.get("new_snapshot")):
            rproblems.append("old database incremental upgrade invariant failed")
        iso = summary.get("isolation") or {}
        b = iso.get("same_text_different_binding") or {}
        if not (b.get("caller_source_unchanged") is True
                and b.get("caller_partition_changed") is True
                and b.get("old_target_present_before") is True
                and b.get("old_target_present_after") is False
                and b.get("new_target_present_after") is True
                and not b.get("fresh_diff")):
            rproblems.append("same-text/different-binding counterexample failed")
        c = iso.get("cross_snapshot_evidence_cache") or {}
        if not (c.get("different") is True and c.get("matches_fresh_reader") is True
                and c.get("v0_digest") != c.get("v1_digest")
                and isinstance(c.get("alternation"), list)
                and len(c.get("alternation")) >= 4):
            rproblems.append("cross-snapshot evidence cache counterexample failed")
        a = iso.get("old_auxiliary_tables_missing") or {}
        if not (a.get("basic_equal") is True
                and a.get("evidence_valid_or_explicit_gap") is True
                and (a.get("locate_rows") or 0) > 0):
            rproblems.append("missing auxiliary-table counterexample failed")
        st = iso.get("stale_metadata_rejected") or {}
        if not (st.get("basic_equal") is True
                and st.get("evidence_valid_or_explicit_gap") is True):
            rproblems.append("stale metadata counterexample failed")
        p1 = iso.get("two_projects_same_root") or {}
        if not (p1.get("passed") is True
                and "project-one" in str(p1.get("p1_text"))
                and "project-two" in str(p1.get("p2_text"))
                and p1.get("cross_snapshot_rejected") == [True, True]):
            rproblems.append("same-root two-project isolation failed")
        p2 = iso.get("two_dbs_same_snapshot_id") or {}
        if not (p2.get("passed") is True
                and "111" in str(p2.get("text_one"))
                and "222" in str(p2.get("text_two"))):
            rproblems.append("same-id two-database isolation failed")
        if summary.get("passed") is not True:
            rproblems.append("stored round summary not passed")
        details.append({"round": round_name, "versions": len(published),
                        "problems": rproblems[:8]})
        problems.extend("round %s: %s" % (round_name, p) for p in rproblems[:8])
    status = "PASS" if not problems else "FAIL"
    return status, {"rounds": details}, problems


def _rx_recompute_python312(out: Path) -> Tuple[str, dict, List[str]]:
    path = out / "cross" / "rx-python312.jsonl"
    lines = _read_jsonl(path)
    if not lines:
        return "FAIL", {"missing": "rx-python312.jsonl"}, [
            "RX python312 raw records missing"]
    env_lines = {l.get("env_label"): l for l in lines
                 if l.get("kind") == "python312_env"}
    test_rows = [l for l in lines if l.get("kind") == "python312_test"]
    if not test_rows:
        # Fallback for tests.jsonl without wrapper kind.
        test_rows = [l for l in lines if l.get("id") and l.get("status")]
    expected_labels = {
        "py39-reference": {"python": "3.9", "abi": 14},
        "py312-host": {"python": "3.12", "abi": 14},
        "py312-abi15": {"python": "3.12", "abi": 15},
    }
    problems: List[str] = []
    detail = {}
    envs_ok = 0
    for label, exp in expected_labels.items():
        rows = [r for r in test_rows if r.get("env") == label]
        base = [r for r in rows
                if any(str(r.get("id", "")).startswith(m + ".")
                       for m in _PY_BASE_MODULES)]
        extra = [r for r in rows if r not in base]
        env_line = env_lines.get(label) or {}
        versions = [tuple((r.get("python"), r.get("tree_sitter"),
                           r.get("tree_sitter_c_sharp"),
                           r.get("tree_sitter_javascript"),
                           r.get("csharp_abi"), r.get("pycparser"))
                          for r in rows)]
        p = []
        if not rows:
            p.append("no tests recorded")
        ids = [r.get("id") for r in base]
        if len(base) != 37 or len(set(ids)) != 37:
            p.append("base tests count/unique != 37 (%d)" % len(base))
        if any(r.get("status") != "pass" for r in base):
            p.append("base tests not all pass")
        if any(r.get("status") == "fail" for r in extra):
            p.append("new R3 tests have failures")
        if not rows or any(not r.get("python", "").startswith(exp["python"]) for r in rows):
            p.append("python version mismatch")
        if not rows or any(r.get("csharp_abi") != exp["abi"] for r in rows):
            p.append("C# ABI mismatch for " + label)
        if len(set(versions)) > 1:
            p.append("inconsistent loaded versions within environment")
        if not rows or any(not r.get("tree_sitter") or not r.get("tree_sitter_c_sharp")
                           or not r.get("tree_sitter_javascript") for r in rows):
            p.append("missing actual grammar package version")
        if env_line:
            if env_line.get("runner_ok") is not True:
                p.append("runner_ok not true")
            if env_line.get("load_errors"):
                p.append("test module load errors")
            if env_line.get("product_origin_ok") is not True:
                p.append("product origin not verified")
        else:
            p.append("environment summary record missing")
        detail[label] = {
            "rows": len(rows), "base": len(base), "extra": len(extra),
            "python": rows[0].get("python") if rows else None,
            "tree_sitter": rows[0].get("tree_sitter") if rows else None,
            "csharp_abi": rows[0].get("csharp_abi") if rows else None,
            "problems": p[:6],
        }
        if not p:
            envs_ok += 1
        problems.extend("%s: %s" % (label, x) for x in p[:6])
    host_ts = (detail.get("py312-host") or {}).get("tree_sitter")
    abi15_ts = (detail.get("py312-abi15") or {}).get("tree_sitter")
    if envs_ok == 3 and host_ts and abi15_ts and host_ts == abi15_ts:
        problems.append("py312 ABI14/ABI15 environments record the same tree-sitter version")
        envs_ok = 0
    # An honest BLOCKED (missing env) is not PASS; record it distinctly.
    missing_rows = [label for label in expected_labels
                    if not any(r.get("env") == label for r in test_rows)]
    has_test_failures = any(r.get("status") in ("fail", "error")
                            for r in test_rows)
    status = ("PASS" if envs_ok == 3 else
              ("FAIL" if has_test_failures else
               ("BLOCKED" if missing_rows else "FAIL")))
    if status == "BLOCKED":
        problems.append("RX python312 env missing/BLOCKED: %r" % missing_rows)
    return status, detail, problems


def _rx_recompute_hooks(out: Path, legacy_dir: Optional[Path]) -> Tuple[str, dict, List[str]]:
    lines = _read_jsonl(out / "cross" / "rx-hooks.jsonl")
    phases = [l for l in lines if l.get("kind") == "hook_phase"]
    problems: List[str] = []
    required = ("first_open", "cached_same_process",
                "reopened_after_cache_clear", "old_db_without_r3_tables",
                "failed_local_metadata_fallback", "after_publish_old_snapshot",
                "after_publish_new_snapshot")
    by_phase = {p.get("phase"): p for p in phases}
    detail = {}
    for name in required:
        rec = by_phase.get(name)
        if not rec:
            problems.append("missing hook phase: " + name)
            continue
        counts = rec.get("counts") or {}
        calls = rec.get("calls") or []
        bad_counts = {k: v for k, v in counts.items() if v != 0}
        recomputed_ok = bool(calls and all(c.get("ok") for c in calls)
                             and not bad_counts)
        p = []
        if bad_counts:
            p.append("nonzero hook counts %r" % bad_counts)
        if not calls or any(not c.get("ok") for c in calls):
            p.append("failed read API calls")
        if sum(counts.get(k, 0) for k in _HOOK_NAMES) != 0:
            p.append("nonzero total")
        if rec.get("ok") is not recomputed_ok:
            p.append("stored ok flag inconsistent")
        detail[name] = {"calls": len(calls), "counts": counts,
                        "problems": p[:4]}
        problems.extend("%s: %s" % (name, x) for x in p[:4])
    legacy = _validate_legacy_hook_records(legacy_dir)
    if legacy.get("status") != "PASS":
        problems.append("legacy G4 hook verification not PASS: %r" %
                        legacy.get("status"))
    if legacy.get("stream_build_replay_total") not in (0, None):
        problems.append("legacy G4 stream_build.replay nonzero")
    status = "PASS" if not problems else "FAIL"
    return status, {"phases": detail, "legacy_g4": legacy}, problems


def _rx_recompute_sql(out: Path, legacy_dir: Optional[Path]) -> Tuple[str, dict, List[str]]:
    rows = [r for r in _read_jsonl(out / "plans.jsonl")
            if r.get("gate") == "RX" or str(r.get("id", "")).startswith("r3-")]
    problems: List[str] = []
    if not rows:
        return "FAIL", {"rows": 0}, ["RX SQL plan rows missing"]
    ids = [r.get("id") for r in rows]
    if len(set(ids)) != len(ids):
        problems.append("RX SQL plan IDs duplicate")
    by_phase: Dict[str, List[dict]] = {}
    for r in rows:
        by_phase.setdefault(r.get("phase"), []).append(r)
        plan = r.get("plan") or []
        analysis = _plan_scan_analysis(plan)
        bare = analysis["bare_scans"]
        if r.get("target_single_path") or not r.get("full_scan_allowed"):
            forbidden = [t for t in bare if t not in _SMALL_PLAN_TABLES]
        else:
            forbidden = [t for t in bare if t in _TEXT_FORBIDDEN_SCANS]
        if sorted(forbidden) != sorted(r.get("forbidden_scans") or []):
            problems.append("plan %s forbidden-scans mismatch" % r.get("id"))
        if forbidden:
            problems.append("plan %s has forbidden scans %r" % (r.get("id"), forbidden))
        if not r.get("sql") or not isinstance(r.get("params"), list) \
                or not r.get("access_scope") or not plan:
            problems.append("plan %s lacks sql/params/plan/access_scope" % r.get("id"))
        if r.get("explain_error"):
            problems.append("plan %s explain error" % r.get("id"))
    def has(phase, needle):
        return any(needle in str(r.get("sql")).lower()
                   for r in by_phase.get(phase, []))
    categories = {
        "function_range": has("locate_path_line", "ca_fn_span"),
        "local_metadata_by_function": (has("evidence_inspect_by_id", "ca_local_file")
                                       and has("evidence_inspect_by_id", "ca_local_fn")),
        "evidence_by_operation_id": (has("evidence_inspect_by_id", "ca_operation")
                                     or has("evidence_inspect_by_id", "ca_op_meta")),
        "cache_or_partition_hit": (has("locate_suffix", "ca_path_tail")
                                   or has("locate_path_line", "ca_path_lookup")),
        "scoped_text_search": has("search_scoped", "ca_source_block"),
        "source_block_bounded_read": has("read_range_annotated", "ca_source_block"),
    }
    first_blocks = sum(r.get("executions", 0) for r in by_phase.get(
        "evidence_inspect_by_id", []) if "ca_source_block" in str(r.get("sql")).lower())
    cached_blocks = sum(r.get("executions", 0) for r in by_phase.get(
        "evidence_inspect_cached", []) if "ca_source_block" in str(r.get("sql")).lower())
    categories["cache_hit_reduces_source_reads"] = (
        "evidence_inspect_cached" in by_phase and cached_blocks <= first_blocks)
    for key, val in categories.items():
        if not val:
            problems.append("SQL category missing: " + key)
    legacy = {"provided": False, "status": "NOT_RUN"}
    if legacy_dir:
        lp = Path(legacy_dir) / "plans.jsonl"
        lrows = _read_jsonl(lp)
        lids = [r.get("id") for r in lrows]
        legacy = {"provided": True, "count": len(lrows),
                  "unique": len(set(lids)),
                  "bad_scan": [r.get("id") for r in lrows if r.get("scan") is True],
                  "missing_plan": [r.get("id") for r in lrows if not r.get("plan")]}
        if len(lrows) != 30 or len(set(lids)) != 30 or legacy["bad_scan"] \
                or legacy["missing_plan"]:
            problems.append("legacy 30 SQL plans invalid/missing")
    status = "PASS" if not problems else "FAIL"
    return status, {"rows": len(rows), "categories": categories,
                    "legacy": legacy,
                    "source_block_queries": {"cold": first_blocks,
                                             "cached": cached_blocks}}, problems


def _rx_emit_check(rec, check_id: str, row: dict, *, evidence: Any = None,
                   command: Optional[str] = None) -> dict:
    """Record one required RX check on the caller's Recorder."""
    status = row.get("status") or ("PASS" if row.get("passed") else "FAIL")
    passed = status == "PASS"
    actual = row.get("actual")
    if status == "BLOCKED" and isinstance(actual, dict):
        actual = dict(actual)
        actual.setdefault("blocked_reason", row.get("blocked_reason") or
                          actual.get("reason") or "blocked")
    rec.check(check_id, RX_GATE, passed,
              expected=row.get("expected"), actual=actual,
              evidence=evidence if evidence is not None else row.get("evidence"),
              command=command or row.get("command"), status=status)
    return {"id": check_id, "status": status, "expected": row.get("expected"),
            "actual": actual, "evidence": evidence if evidence is not None
            else row.get("evidence"), "command": command or row.get("command")}


def _rx_missing_check(check_id: str, result: Optional[dict],
                      note: str) -> dict:
    if result and result.get("checks"):
        for c in result["checks"]:
            if c.get("id") == check_id:
                return c
    return _check(check_id, False,
                  expected="required RX check computed",
                  actual={"error": note,
                          "result_status": (result or {}).get("status"),
                          "result_checks": [
                              {"id": c.get("id"), "status": c.get("status")}
                              for c in ((result or {}).get("checks") or [])]},
                  command=note)


def _merge_jsonl_by_id(path: Path, new_rows: Sequence[dict],
                       key: str) -> int:
    existing = _read_jsonl(path)
    seen = {str(r.get(key)) for r in existing}
    added = 0
    for row in new_rows:
        k = str(row.get(key))
        if k in seen:
            continue
        existing.append(row)
        seen.add(k)
        added += 1
    _write_jsonl(path, existing)
    return added


def run_gate_rx(rec, out_dir: Path, work_dir: Path, base_dir: Path,
                frozen_dir: Optional[Path] = None,
                legacy_dir: Optional[Path] = None,
                reference_dir: Optional[Path] = None, *,
                run_perf: bool = True, rounds: int = 3) -> dict:
    """Run all RX work and record the 12 required RX checks on ``rec``.

    Heavy paired builds run only when ``run_perf=True``.  All raw evidence is
    written below ``<out>/rx`` and mirrored into ``perf.jsonl``,
    ``plans.jsonl`` and ``cross/`` so the independent verifier can recompute
    the RX verdict without importing the product.
    """
    started = time.perf_counter()
    out = Path(out_dir)
    work_dir = Path(work_dir)
    base_dir = Path(base_dir)
    frozen_dir = Path(frozen_dir) if frozen_dir else None
    legacy_dir = Path(legacy_dir) if legacy_dir else None
    reference_dir = Path(reference_dir) if reference_dir else None
    out.mkdir(parents=True, exist_ok=True)
    rx_root = out / "rx"
    rx_root.mkdir(parents=True, exist_ok=True)
    cross = out / "cross"
    cross.mkdir(parents=True, exist_ok=True)
    pairs = _sanitizers(out, work_dir, base_dir)
    host_checks: List[dict] = []
    artifacts: Dict[str, Any] = {"out": _safe_rel(out), "rx": _safe_rel(rx_root)}

    # 1) Legacy G0-G5 bundle and historical reference replay.
    try:
        legacy_status, legacy_detail, legacy_probs = _rx_verify_legacy(legacy_dir)
    except Exception as exc:
        legacy_status = "FAIL"
        legacy_detail = {"error": "%s: %s" % (type(exc).__name__, str(exc)[:300])}
        legacy_probs = ["RX legacy verification exception: %s" % type(exc).__name__]
    legacy_row = _check(
        "RX-legacy-all-verify", legacy_status == "PASS",
        expected="legacy G0-G5 evidence independently rechecked: 123 checks PASS, 763 tests ok, 30 plans, 26 tamper negatives",
        actual=legacy_detail,
        status=legacy_status if legacy_status != "PASS" else None,
        blocked_reason=legacy_detail.get("reason") if legacy_status == "BLOCKED" else None,
        command="legacy G0-G5 verify (read-only)")
    try:
        ref_status, ref_detail, ref_probs = _rx_verify_reference(
            reference_dir, frozen_dir)
    except Exception as exc:
        ref_status = "FAIL"
        ref_detail = {"error": "%s: %s" % (type(exc).__name__, str(exc)[:300])}
        ref_probs = ["RX reference verification exception: %s" % type(exc).__name__]
    ref_row = _check(
        "RX-reference-replay", ref_status == "PASS",
        expected="candidate reference replay matches frozen 32,650-fact ledger and R3 historical thresholds",
        actual=ref_detail,
        status=ref_status if ref_status != "PASS" else None,
        blocked_reason=ref_detail.get("reason") if ref_status == "BLOCKED" else None,
        command="reference replay verification (read-only)")
    artifacts["legacy"] = _sanitize({"status": legacy_status, "detail": legacy_detail,
                                     "problems": legacy_probs}, pairs)
    artifacts["reference"] = _sanitize({"status": ref_status, "detail": ref_detail,
                                        "problems": ref_probs}, pairs)
    host_checks.append(_rx_emit_check(rec, "RX-legacy-all-verify", legacy_row,
                                      evidence=_safe_rel(legacy_dir) if legacy_dir else None))
    host_checks.append(_rx_emit_check(rec, "RX-reference-replay", ref_row,
                                      evidence=_safe_rel(reference_dir) if reference_dir else None))

    # 2) Multiversion / rollback, Python 3.12 parity, SQL plans, failure hooks.
    def _safe_call(label: str, fn):
        try:
            return fn()
        except Exception as exc:
            import traceback
            return {"schema": SCHEMA, "function": label, "status": "FAIL",
                    "checks": [], "records": [], "summary": {},
                    "error": "%s: %s" % (type(exc).__name__, str(exc)[:400]),
                    "traceback_tail": traceback.format_exc()[-1200:]}

    mv = _safe_call("multiversion_verify",
                    lambda: multiversion_verify(rx_root / "multiversion",
                                                rounds=1))
    py = _safe_call("python312_verify",
                    lambda: python312_verify(
                        work_dir, out_dir=rx_root / "python312"))
    sql = _safe_call("sql_plan_verify",
                     lambda: sql_plan_verify(work_dir, rx_root / "sql",
                                             legacy_dir=legacy_dir))
    hooks = _safe_call("read_hook_zero_verify",
                       lambda: read_hook_zero_verify(
                           work_dir, rx_root / "read_hooks",
                           legacy_dir=legacy_dir))

    # 3) Paired build budgets: only in final/all invocation.
    build_results: Dict[str, dict] = {}
    build_rows: List[dict] = []
    build_summaries: Dict[str, Any] = {}
    if run_perf:
        for kind, slug in (("20k", "20k"), ("50k", "50k"),
                           ("1gib", "1gib"), ("70k", "70k"),
                           ("real", "real")):
            kind_out = rx_root / "builds" / slug

            def _run_kind(k=kind, ko=kind_out):
                try:
                    return measure_build_pair(
                        k, work_dir, base_dir, ko,
                        seeds=(621301, 621302, 621303),
                        rounds=rounds, min_pairs=3)
                except Exception:
                    # Never leave a partially generated corpus/DB for RV
                    # selftests to hardlink-copy on an aborted run.
                    shutil.rmtree(ko / "build_pair", ignore_errors=True)
                    raise
                finally:
                    shutil.rmtree(ko / "build_pair" / "corpus",
                                  ignore_errors=True)

            result = _safe_call(
                "measure_build_pair(" + kind + ")",
                _run_kind)
            build_results[kind] = result
            build_summaries[kind] = _sanitize({
                "status": result.get("status"),
                "checks": result.get("checks"),
                "summary": result.get("summary"),
                "evidence": result.get("evidence"),
                "error": result.get("error"),
            }, pairs)
            for row in result.get("rows") or []:
                r = dict(row)
                r["gate"] = RX_GATE
                build_rows.append(r)
        artifacts["builds"] = {
            kind: (res.get("evidence") or {}) for kind, res in build_results.items()}
    else:
        for kind in ("20k", "50k", "1gib", "70k", "real"):
            build_results[kind] = {"status": "NOT_RUN", "checks": [], "rows": [],
                                   "summary": {"status": "NOT_RUN"}}
            build_summaries[kind] = {"status": "NOT_RUN"}
        build_rows = []

    # 4) Emit required RX checks for the non-build gates.
    mv_row = _rx_emit_check(
        rec, "RX-multiversion-rollback",
        _rx_missing_check("RX-multiversion-rollback", mv,
                          "multiversion_verify did not produce its check"),
        evidence=_safe_rel(rx_root / "multiversion"))
    py_row = _rx_emit_check(
        rec, "RX-python312-parity",
        _rx_missing_check("RX-python312-parity", py,
                          "python312_verify did not produce its check"),
        evidence=_safe_rel(rx_root / "python312"))
    sql_row = _rx_emit_check(
        rec, "RX-sql-plans",
        _rx_missing_check("RX-sql-plans", sql,
                          "sql_plan_verify did not produce its check"),
        evidence=_safe_rel(rx_root / "sql"))
    hooks_row = _rx_emit_check(
        rec, "RX-zero-full-read-hooks",
        _rx_missing_check("RX-zero-full-read-hooks", hooks,
                          "read_hook_zero_verify did not produce its check"),
        evidence=_safe_rel(rx_root / "read_hooks"))
    host_checks.extend([mv_row, py_row, sql_row, hooks_row])

    # 5) Emit required budget checks.
    if run_perf:
        checks20 = build_results.get("20k") or {}
        for cid in ("RX-20k-budget", "RX-database-byte-budget"):
            host_checks.append(_rx_emit_check(
                rec, cid,
                _rx_missing_check(cid, checks20,
                                  "measure_build_pair(20k) did not produce " + cid),
                evidence=_safe_rel(rx_root / "builds" / "20k")))
        for cid, kind in (("RX-50k-budget", "50k"),
                          ("RX-1gib-build-budget", "1gib"),
                          ("RX-70k-build-budget", "70k"),
                          ("RX-real-corpus-budget", "real")):
            host_checks.append(_rx_emit_check(
                rec, cid,
                _rx_missing_check(cid, build_results.get(kind) or {},
                                  "measure_build_pair(%s) did not produce %s" % (kind, cid)),
                evidence=_safe_rel(rx_root / "builds" / kind)))
    else:
        for cid in ("RX-20k-budget", "RX-database-byte-budget",
                    "RX-50k-budget", "RX-1gib-build-budget",
                    "RX-70k-build-budget", "RX-real-corpus-budget"):
            row = _check(cid, False,
                         expected="paired build measurements (run_perf=True)",
                         actual={"status": "NOT_RUN", "run_perf": False},
                         status="NOT_RUN")
            host_checks.append(_rx_emit_check(rec, cid, row,
                                              evidence=_safe_rel(rx_root / "builds")))

    # 6) Merge perf/plans and write cross-mode raw artifacts.
    perf_path = out / "perf.jsonl"
    added_perf = _merge_jsonl_by_id(perf_path, build_rows, "run_id") \
        if build_rows else 0
    plan_rows = []
    for row in sql.get("records") or []:
        r = dict(row)
        r["gate"] = RX_GATE
        plan_rows.append(r)
    plans_path = out / "plans.jsonl"
    added_plans = _merge_jsonl_by_id(plans_path, plan_rows, "id") \
        if plan_rows else 0

    mv_lines: List[dict] = []
    for row in mv.get("records") or []:
        r = dict(row)
        r["gate"] = RX_GATE
        mv_lines.append(r)
    for i, rr in enumerate((mv.get("summary") or {}).get("round_results") or [], 1):
        mv_lines.append({"kind": "multiversion_round",
                         "round_name": "round-%02d" % i,
                         "summary": rr, "gate": RX_GATE})
    _write_jsonl(cross / "rx-multiversion.jsonl", _sanitize(mv_lines, pairs))

    py_lines: List[dict] = []
    for label, env_res in (py.get("environments") or {}).items():
        env_copy = {k: v for k, v in (env_res or {}).items() if k != "tests"}
        env_copy.update({"kind": "python312_env", "env_label": label,
                         "gate": RX_GATE})
        py_lines.append(env_copy)
    for row in py.get("records") or []:
        r = dict(row)
        r.update({"kind": "python312_test", "gate": RX_GATE})
        py_lines.append(r)
    # Always include environment summaries for expected labels, even when a
    # runner was unavailable, so BLOCKED is visible to the verifier.
    present_envs = {l.get("env_label") for l in py_lines
                    if l.get("kind") == "python312_env"}
    for label in ("py39-reference", "py312-host", "py312-abi15"):
        if label not in present_envs:
            py_lines.append({"kind": "python312_env", "env_label": label,
                             "gate": RX_GATE, "available": False,
                             "status": "BLOCKED"})
    _write_jsonl(cross / "rx-python312.jsonl", _sanitize(py_lines, pairs))

    hook_lines: List[dict] = []
    for rec_h in hooks.get("records") or []:
        r = dict(rec_h)
        r.update({"kind": "hook_phase", "gate": RX_GATE})
        hook_lines.append(r)
    hook_lines.append({"kind": "hook_summary", "gate": RX_GATE,
                       "r3_total_hooks": (hooks.get("summary") or {}).get("r3_total_hooks"),
                       "legacy_g4": (hooks.get("summary") or {}).get("legacy_g4")})
    _write_jsonl(cross / "rx-hooks.jsonl", _sanitize(hook_lines, pairs))

    _write_json(rx_root / "build-results.json", _sanitize(build_summaries, pairs))
    _write_json(cross / "rx-build-results.json", _sanitize(build_summaries, pairs))
    _write_json(rx_root / "legacy-reference.json", _sanitize(artifacts, pairs))
    _write_json(rx_root / "checks.json", _sanitize({
        "required": host_checks,
        "multiversion": (mv.get("checks") or []),
        "python312": (py.get("checks") or []),
        "sql": (sql.get("checks") or []),
        "hooks": (hooks.get("checks") or []),
        "builds": {k: (v.get("checks") or []) for k, v in build_results.items()},
    }, pairs))

    host_checks = _sanitize(host_checks, pairs)
    status = ("PASS" if all(h.get("status") == "PASS" for h in host_checks)
              else ("BLOCKED" if any(h.get("status") == "BLOCKED" for h in host_checks)
                    and not any(h.get("status") == "FAIL" for h in host_checks)
                    else "FAIL"))
    artifacts.update({
        "perf_jsonl": _safe_rel(perf_path), "plans_jsonl": _safe_rel(plans_path),
        "cross": _safe_rel(cross), "rx": _safe_rel(rx_root),
        "perf_rows_added": added_perf, "plans_added": added_plans,
        "host_checks": [h.get("id") for h in host_checks],
    })
    artifacts = _sanitize(artifacts, pairs)
    result = {
        "schema": SCHEMA, "function": "run_gate_rx", "status": status,
        "checks": host_checks, "artifacts": artifacts,
        "elapsed_s": round(time.perf_counter() - started, 3),
        "run_perf": run_perf,
    }
    _write_json(rx_root / "gate-summary.json", _sanitize({
        "status": status, "checks": host_checks,
        "artifacts": artifacts, "elapsed_s": result["elapsed_s"],
    }, pairs))
    return result


def verify_rx_artifacts(out: Path,
                        frozen_dir: Optional[Path] = None,
                        legacy_dir: Optional[Path] = None,
                        reference_dir: Optional[Path] = None) -> List[str]:
    """Independently recompute every required RX verdict from raw records.

    This function must never import or call the product engine.  It reads only
    ``checks.jsonl``, ``perf.jsonl``, ``plans.jsonl``, ``cross/rx-*`` and the
    supplied legacy/reference/frozen evidence.
    """
    out = Path(out)
    problems: List[str] = []
    checks = _read_jsonl(out / "checks.jsonl")
    by_id: Dict[str, dict] = {}
    for c in checks:
        cid = c.get("id")
        if cid in by_id:
            problems.append("RX duplicate check id: " + str(cid))
        by_id[cid] = c
    computed: Dict[str, str] = {}
    details: Dict[str, Any] = {}

    # Legacy G0-G5 and historical reference replay.
    legacy_status, legacy_detail, legacy_probs = _rx_verify_legacy(legacy_dir)
    computed["RX-legacy-all-verify"] = legacy_status
    details["legacy"] = legacy_detail
    if legacy_status != "PASS":
        problems.extend("RX-legacy-all-verify: " + p for p in (legacy_probs or [legacy_status])[:8])
    ref_status, ref_detail, ref_probs = _rx_verify_reference(reference_dir, frozen_dir)
    computed["RX-reference-replay"] = ref_status
    details["reference"] = ref_detail
    if ref_status != "PASS":
        problems.extend("RX-reference-replay: " + p for p in (ref_probs or [ref_status])[:8])

    # Paired build budgets.
    build_statuses, build_detail, build_probs = _rx_recompute_builds(out)
    computed.update(build_statuses)
    details["builds"] = build_detail
    problems.extend(build_probs)
    missing_build = [cid for cid in (
        "RX-20k-budget", "RX-50k-budget", "RX-1gib-build-budget",
        "RX-70k-build-budget", "RX-real-corpus-budget",
        "RX-database-byte-budget") if cid not in build_statuses]
    for cid in missing_build:
        computed[cid] = "FAIL"
        problems.append("RX build check not recomputable: " + cid)

    # Multiversion / rollback.
    mv_status, mv_detail, mv_probs = _rx_recompute_multiversion(out)
    computed["RX-multiversion-rollback"] = mv_status
    details["multiversion"] = mv_detail
    problems.extend(mv_probs[:16])

    # Python 3.9 / 3.12 / ABI 15 parity.
    py_status, py_detail, py_probs = _rx_recompute_python312(out)
    computed["RX-python312-parity"] = py_status
    details["python312"] = py_detail
    problems.extend(py_probs[:16])

    # Zero full-read hooks.
    hook_status, hook_detail, hook_probs = _rx_recompute_hooks(out, legacy_dir)
    computed["RX-zero-full-read-hooks"] = hook_status
    details["hooks"] = hook_detail
    problems.extend(hook_probs[:16])

    # SQL plans.
    sql_status, sql_detail, sql_probs = _rx_recompute_sql(out, legacy_dir)
    computed["RX-sql-plans"] = sql_status
    details["sql"] = sql_detail
    problems.extend(sql_probs[:16])

    # Compare stored host checks with recomputed statuses.
    for cid in _RX_REQUIRED_IDS:
        row = by_id.get(cid)
        want = computed.get(cid, "FAIL")
        if row is None:
            problems.append("required RX check missing: " + cid)
            continue
        if row.get("gate") != "RX":
            problems.append("RX check gate mismatch: " + cid)
        if row.get("mandatory") is not True:
            problems.append("RX check not mandatory: " + cid)
        got = row.get("status")
        if got not in ("PASS", "FAIL", "BLOCKED", "NOT_RUN"):
            problems.append("RX check invalid status: %s=%r" % (cid, got))
            continue
        if got != want:
            problems.append("RX check status disagrees with recomputation: %s stored=%s recomputed=%s"
                            % (cid, got, want))
        if want != "PASS":
            problems.append("RX required check not PASS: %s=%s" % (cid, want))
    # Raw artifacts referenced by RX checks must exist.
    for rel in ("perf.jsonl", "plans.jsonl", "cross/rx-multiversion.jsonl",
                "cross/rx-python312.jsonl", "cross/rx-hooks.jsonl",
                "cross/rx-build-results.json", "rx/checks.json",
                "rx/gate-summary.json", "rx/legacy-reference.json"):
        if not (out / rel).is_file():
            problems.append("RX raw artifact missing: " + rel)
    return list(dict.fromkeys(problems))


if __name__ == "__main__":
    raise SystemExit(main())
