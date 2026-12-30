#!/usr/bin/env python3
"""G4 independent acceptance: SQL plans, failure hooks, text search, scale.

Public entry point: ``run_g4(rec)`` where ``rec`` is the Recorder from
``scripts/check_backend.py``.  This module is self-contained; it only reads the
product through its public ``Store`` API plus read-only SQLite inspection and
never modifies the product, the frozen corpus or ``check_backend.py``.

All fixtures are generated in temporary directories.  Large benchmarks run in
separate subprocesses so their builder high-water mark cannot leak into a read
measurement.  Failure paths are recorded as FAIL/BLOCKED, never as PASS.
"""
from __future__ import annotations

import hashlib
import io
import json
import math
import os
import platform
import re
import resource
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import tarfile
import time
import zlib
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

GATE = "G4"

# Frozen query-corpus inputs.  These are synthetic acceptance strings; no text
# from the real benchmark work directory is read, copied or reported.
_QUERY_FILES = {
    "a.cs": (
        "class Hero {\n"
        "  int hp;\n"
        "  public void Hit(int d){ if(d>0) hp = Limit(hp - d); }\n"
        "  static int Limit(int n){ return n>0 ? n : 0; }\n"
        "  public void HitTwice(int d){ Hit(d); Hit(d); }\n"
        "}\n"
        "class Villain {\n"
        "  int hp;\n"
        "  public void Hit(int d){ hp = d; }\n"
        "}\n"
    ),
    "src/b.js": (
        "import { shared } from './lib.js';\n"
        "function run(){ return shared(); }\n"
        "function Run(){ return shared(); }\n"
    ),
    "src/lib.js": "export function shared(){ return 1; }\n",
    "src/c.js": "function shared(){ return 2; }\n",
    "src/pkg/nested/file.js": "function nested(){ return 3; }\n",
    "src/pkg/deep.js": "function deep(){ return 4; }\n",
    "src/other.cs": "class Other { int hp; void Hit(int d){ hp=d; } }\n",
}


# ---------------------------------------------------------------------------
# Small shared helpers
# ---------------------------------------------------------------------------

def _peak_mib() -> float:
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return rss / (1048576.0 if sys.platform == "darwin" else 1024.0)


def _ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000.0, 3)


def _p95_ms(samples):
    if not samples:
        return None
    ordered = sorted(float(x) for x in samples)
    index = max(0, min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1))
    return round(ordered[index], 3)


def _summary_stats(samples):
    vals = [float(x) for x in samples]
    return {
        "n": len(vals),
        "p50_ms": round(statistics.median(vals), 3) if vals else None,
        "p95_ms": _p95_ms(vals),
        "max_ms": round(max(vals), 3) if vals else None,
        "min_ms": round(min(vals), 3) if vals else None,
    }


def _json_objects(text):
    out = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def _run(cmd, *, cwd=None, timeout=180, env=None):
    started = time.perf_counter()
    environ = dict(os.environ)
    environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    environ["PYTHONPATH"] = str(ROOT) + (os.pathsep + environ["PYTHONPATH"]
                                        if environ.get("PYTHONPATH") else "")
    if env:
        environ.update(env)
    try:
        proc = subprocess.run([str(x) for x in cmd], cwd=str(cwd or ROOT),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, timeout=timeout, env=environ)
        return {"returncode": proc.returncode, "stdout": proc.stdout,
                "stderr": proc.stderr, "seconds": round(time.perf_counter() - started, 3),
                "timed_out": False, "json": _json_objects(proc.stdout),
                "command": " ".join(str(x) for x in cmd)}
    except subprocess.TimeoutExpired as exc:
        return {"returncode": -1, "stdout": exc.stdout or "", "stderr": exc.stderr or "",
                "seconds": round(time.perf_counter() - started, 3), "timed_out": True,
                "json": [], "command": " ".join(str(x) for x in cmd)}
    except Exception as exc:  # missing interpreter, permission, etc.
        return {"returncode": -2, "stdout": "", "stderr": f"{type(exc).__name__}: {exc}",
                "seconds": round(time.perf_counter() - started, 3), "timed_out": False,
                "json": [], "command": " ".join(str(x) for x in cmd)}


def _disk_free_bytes(path):
    try:
        return int(shutil.disk_usage(str(path)).free)
    except Exception:
        return None


def _total_memory_bytes():
    try:
        if sys.platform == "darwin":
            p = subprocess.run(["sysctl", "-n", "hw.memsize"], stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, text=True, timeout=5)
            if p.returncode == 0:
                return int(p.stdout.strip())
        else:
            for line in Path("/proc/meminfo").read_text(encoding="utf8").splitlines():
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) * 1024
    except Exception:
        return None
    return None


def _source_sha(text_bytes) -> str:
    return hashlib.sha256(text_bytes).hexdigest()


def _write_files(root: Path, files) -> None:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf8")


# ---------------------------------------------------------------------------
# Query corpus (shared by SQL plans and failure hooks)
# ---------------------------------------------------------------------------

def _build_query_corpus(base: Path):
    root = base / "query-ws"
    db = base / "query-db" / "atlas.sqlite3"
    root.mkdir(parents=True, exist_ok=True)
    db.parent.mkdir(parents=True, exist_ok=True)
    _write_files(root, _QUERY_FILES)
    from codeatlas.store import Store
    store = Store(db, root)
    out = store.publish_workspace()
    return {"root": root, "db": db, "store": store, "sid": out["snapshot_id"],
            "stats": out["stats"], "rebuild": out.get("rebuild")}


def _str(db, key):
    if key is None:
        return None
    row = db.execute("SELECT value FROM ca_string WHERE id=?", (key,)).fetchone()
    return row[0] if row else None


# ---------------------------------------------------------------------------
# G4.1 SQL plans
# ---------------------------------------------------------------------------

def _explain_and_exec(db, sid, rec, spec):
    """Run EXPLAIN QUERY PLAN and the real query; return plan, rows, extras."""
    params = list(spec["params"])
    plan = [r[3] for r in db.execute("EXPLAIN QUERY PLAN " + spec["sql"], params).fetchall()]
    rows = [tuple(r) for r in db.execute(spec["sql"], params).fetchall()]
    plan_text = " | ".join(plan)
    scan = any(re.search(r"\bSCAN\b", line) for line in plan)
    temp_btree = any("TEMP B-TREE" in line for line in plan)
    extra = {
        "source": spec.get("source"),
        "family": spec.get("family", "aux"),
        "scope": spec["scope"],
        "note": spec.get("note"),
        "required_plan_tokens": spec.get("required_plan_tokens", []),
        "ordered_no_temp": bool(spec.get("ordered_no_temp", False)),
        "temp_btree": temp_btree,
        "scan": scan,
        "rows": len(rows),
        "rows_sha256": hashlib.sha256(repr(rows).encode()).hexdigest(),
        "part_param": spec.get("part_param"),
        "expected_rows_nonempty": spec.get("nonempty", False),
    }
    if spec.get("part_param") is not None:
        part_value = spec["part_param"]
        part_cols = spec.get("part_columns")
        if part_cols:
            extra["all_rows_in_part"] = all(all(row[c] == part_value for c in part_cols
                                                if c < len(row)) for row in rows)
        elif part_cols == []:
            # Selected columns do not include part; the planned part=? probe is
            # the isolation evidence (verified in the section check).
            extra["all_rows_in_part"] = "part=?" in plan_text
        else:
            # Default: part is the first selected column.
            extra["all_rows_in_part"] = all(row[0] == part_value for row in rows)
        extra["part_columns"] = part_cols
    if spec.get("order_cols"):
        cols = spec["order_cols"]
        projected = [tuple(row[c] for c in cols) for row in rows]
        extra["rows_sorted"] = projected == sorted(projected)
    rec.add_plan(spec["pid"], spec["sql"], params, plan, spec["scope"], **extra)
    return plan, rows, extra


def _section_plans(rec, corpus, base):
    from codeatlas import partitions
    store, db_path, root, sid = corpus["store"], corpus["db"], corpus["root"], corpus["sid"]
    ro = None
    try:
        from codeatlas.store import Store
        ro = Store(db_path, root, read_only=True)
        plans = []
        with ro.read() as db:
            sid_key = partitions.lookup(db, sid)
            part0 = db.execute("SELECT part FROM ca_files WHERE sid=? ORDER BY part LIMIT 1",
                               (sid_key,)).fetchone()[0]
            file_kind = partitions.lookup(db, "file")
            dir_kind = partitions.lookup(db, "directory")
            hit_key = partitions.lookup(db, "Hit")
            shared_key = partitions.lookup(db, "shared")
            function_kind = partitions.lookup(db, "function")
            path_key = partitions.lookup(db, "src/pkg/nested/file.js")
            hit_by_owner = db.execute(
                "SELECT n.name,n.owner FROM ca_node n JOIN ca_string k ON k.id=n.kind "
                "WHERE k.value='field' ORDER BY n.id LIMIT 1").fetchone()
            field_name, field_owner = hit_by_owner[0], hit_by_owner[1]
            op_row = db.execute(
                "SELECT part,id,caller,kind,shape,line,col FROM ca_operation "
                "WHERE caller IS NOT NULL ORDER BY part,line,col,id LIMIT 1").fetchone()
            op_part, op_id, op_caller, op_kind, op_shape, op_line, op_col = op_row
            fn_part = db.execute(
                "SELECT part FROM ca_node WHERE id=? ORDER BY part LIMIT 1",
                (op_caller,)).fetchone()[0]
            node_row = db.execute(
                "SELECT part,id FROM ca_node ORDER BY part,line,col,id LIMIT 1").fetchone()
            node_part, node_id = node_row[0], node_row[1]
            edge_row = db.execute(
                "SELECT part,src,dst,kind FROM ca_edge ORDER BY part,id LIMIT 1").fetchone()
            write_row = db.execute(
                "SELECT src,dst,kind FROM ca_edge e JOIN ca_string k ON k.id=e.kind "
                "WHERE k.value IN ('WRITES','writes','write') LIMIT 1").fetchone()
            if write_row is None:
                write_row = edge_row[1:]
            span_row = db.execute(
                "SELECT part,line FROM ca_fn_span ORDER BY part,line LIMIT 1").fetchone()
            tail = "sj.elif/detsen"
            shape_key = op_shape
            kind_key = op_kind
            word_low = "hit"
            word_high = "hit\U0010ffff"

            def add(pid, sql, params, scope, family, *, source=None, required=(),
                    nonempty=False, ordered_no_temp=False, note=None, part_param=None,
                    part_columns=None, order_cols=None):
                plans.append({
                    "pid": pid, "sql": sql, "params": params, "scope": scope,
                    "family": family, "source": source,
                    "required_plan_tokens": list(required), "nonempty": nonempty,
                    "ordered_no_temp": ordered_no_temp, "note": note,
                    "part_param": part_param, "part_columns": part_columns,
                    "order_cols": order_cols,
                })

            add("entity_part_order_browse",
                "SELECT id, name, qualified, kind, owner, line, col, lang, summary "
                "FROM ca_node WHERE part=? ORDER BY line, col, id",
                [part0], "single_partition", "position",
                source="codeatlas/index_browse.py:browse_source",
                required=["ca_node_part_pos"], nonempty=True, ordered_no_temp=True,
                part_param=part0, part_columns=[], order_cols=[5, 6, 0],
                note="real single-partition entity fetch ordered by position")
            add("operation_part_order_browse_limit2000",
                "SELECT id, caller, kind, line, col, shape, slots, label, guards, strength "
                "FROM ca_operation WHERE part=? ORDER BY line, col, id LIMIT 2000",
                [part0], "single_partition", "position",
                source="codeatlas/index_browse.py:browse_source",
                required=["ca_operation_part_pos"], nonempty=True, ordered_no_temp=True,
                part_param=part0, part_columns=[], order_cols=[3, 4, 0],
                note="real single-partition operation fetch with LIMIT 2000")
            add("entity_part_order_unbounded",
                "SELECT * FROM ca_node WHERE part=? ORDER BY line, col, id",
                [part0], "single_partition", "position",
                required=["ca_node_part_pos"], nonempty=True, ordered_no_temp=True,
                part_param=part0, order_cols=[6, 7, 1],
                note="no-LIMIT positional fetch must still be index ordered")
            add("operation_part_order_unbounded",
                "SELECT * FROM ca_operation WHERE part=? ORDER BY line, col, id",
                [part0], "single_partition", "position",
                required=["ca_operation_part_pos"], nonempty=True, ordered_no_temp=True,
                part_param=part0, order_cols=[4, 5, 1],
                note="no-LIMIT operation fetch must still be index ordered")
            add("operation_line_window_annotate",
                "SELECT o.id,o.kind,o.line,o.col,o.label,o.shape,o.guards,o.strength,o.caller "
                "FROM ca_operation o WHERE o.part=? AND o.line>=? AND o.line<=? "
                "ORDER BY o.line,o.col,o.id LIMIT 4000",
                [part0, op_line, op_line], "single_partition", "position",
                source="codeatlas/read_services.py:_line_annotations",
                required=["ca_operation_part_pos"], nonempty=True, ordered_no_temp=True,
                part_param=part0, part_columns=[], order_cols=[2, 3, 0],
                note="annotation window over one partition; bounded LIMIT 4000")
            add("browse_entities_page_bounded",
                "SELECT n.part, n.id, n.name, n.qualified, n.kind, n.owner, n.line, n.col, "
                "n.lang, n.summary FROM ca_files f CROSS JOIN ca_node n ON n.part = f.part "
                "WHERE f.sid = ? AND n.kind != ? AND n.kind != ? "
                "ORDER BY n.part, n.line, n.col, n.id LIMIT ? OFFSET ?",
                [sid_key, dir_kind, file_kind, 51, 0], "cross_partition_page", "aux",
                source="codeatlas/index_browse.py:browse_entities",
                required=["ca_node_part_pos"], nonempty=True,
                note="bounded multi-partition page; TEMP B-TREE ORDER BY is expected and recorded")
            add("path_rows_enumeration",
                "SELECT s.value AS path, p.id AS part FROM ca_files f "
                "JOIN ca_partition p ON p.id=f.part JOIN ca_string s ON s.id=p.path "
                "JOIN ca_node n ON n.part=f.part AND n.kind=? WHERE f.sid=? "
                "GROUP BY p.id ORDER BY s.value",
                [file_kind, sid_key], "snapshot_paths", "aux",
                source="codeatlas/read_services.py:_path_rows_sql",
                required=["ca_node_part_pos"], nonempty=True,
                note="path enumeration uses GROUP BY/ORDER BY; temp b-tree recorded, no source column")
            add("subject_use_active",
                "SELECT t.* FROM ca_use t CROSS JOIN ca_files f "
                "WHERE f.sid=? AND f.part=t.part AND t.subject=? "
                "ORDER BY t.part,t.kind,t.shape,t.identity,t.op",
                [sid_key, op_caller], "snapshot_scoped", "subject_path",
                source="codeatlas/index_reader.py:Reader.active",
                required=["PRIMARY KEY"], nonempty=True,
                note="subject operation path uses ca_use primary key (subject first)")
            add("function_operations_owner",
                "SELECT t.* FROM ca_operation t CROSS JOIN ca_files f "
                "WHERE f.sid=? AND f.part=t.part AND t.caller=? "
                "ORDER BY t.part,t.line,t.col,t.id LIMIT 4097",
                [sid_key, op_caller], "snapshot_scoped", "subject_path",
                source="codeatlas/index_reader.py:Reader.function_ops",
                required=["ca_owner"], nonempty=True,
                note="operations of one owner use ca_owner(caller,part,line,col,id)")
            add("reverse_edge_dst_active",
                "SELECT t.* FROM ca_edge t CROSS JOIN ca_files f "
                "WHERE f.sid=? AND f.part=t.part AND t.dst=?",
                [sid_key, edge_row[2]], "snapshot_scoped", "reverse_call",
                source="codeatlas/index_reader.py:Reader.edge_rows",
                required=["ca_in"], nonempty=True,
                note="incoming edges use ca_in(dst,part,src,id)")
            add("forward_edge_src_active",
                "SELECT t.* FROM ca_edge t CROSS JOIN ca_files f "
                "WHERE f.sid=? AND f.part=t.part AND t.src=?",
                [sid_key, edge_row[1]], "snapshot_scoped", "reverse_call",
                source="codeatlas/index_reader.py:Reader.edge_rows",
                required=["PRIMARY KEY"], nonempty=True,
                note="outgoing edges use ca_edge primary key(src,part,id)")
            add("field_node_by_owner",
                "SELECT * FROM ca_node WHERE name=? AND owner=? ORDER BY part,id",
                [field_name, field_owner], "snapshot_scoped", "field",
                required=["ca_type"], nonempty=True,
                note="same-named fields are separated by owner through ca_type")
            add("field_use_seed",
                "SELECT u.kind,u.shape,k.value AS kind_name, s.value AS shape_text, "
                "CASE WHEN u.identity!=u.op THEN u.identity "
                "WHEN ek.value='WRITES' THEN e.dst END AS field "
                "FROM ca_use u CROSS JOIN ca_operation o ON o.id=u.op AND o.part=u.part "
                "CROSS JOIN ca_string k ON k.id=u.kind LEFT JOIN ca_string s ON s.id=u.shape "
                "LEFT JOIN ca_edge e ON e.src=u.op AND e.part=u.part AND u.identity=u.op "
                "AND k.value='write' LEFT JOIN ca_string ek ON ek.id=e.kind "
                "WHERE u.subject=? AND u.part=? AND o.caller=u.subject "
                "AND k.value IN ('write','call') LIMIT 32",
                [op_caller, fn_part], "snapshot_scoped", "field",
                source="codeatlas/index_reader.py:Reader.peers(seed)",
                required=["ca_part_use"], nonempty=True,
                note="field/shape seed for peers stays on one subject+part")
            add("field_write_edge_by_dst_kind",
                "SELECT t.* FROM ca_edge t CROSS JOIN ca_files f "
                "WHERE f.sid=? AND f.part=t.part AND t.dst=? AND t.kind=?",
                [sid_key, write_row[1], write_row[2]], "snapshot_scoped", "field",
                required=["ca_in"],
                note="field write edge lookup by dst+kind uses ca_in; row count may be zero")
            add("skeleton_shape_peers_fallback",
                "SELECT i.value AS id, nm.value AS name, q.value AS qualified, "
                "ow.value AS owner_type, path.value AS path, n.line, n.id AS eid "
                "FROM ca_operation o INDEXED BY ca_op_shape "
                "CROSS JOIN ca_files f ON f.sid=? AND f.part=o.part "
                "CROSS JOIN ca_node n ON n.id=o.caller AND n.part=o.part "
                "CROSS JOIN ca_partition p ON p.id=n.part "
                "CROSS JOIN ca_string path ON path.id=p.path "
                "CROSS JOIN ca_string i ON i.id=n.id "
                "CROSS JOIN ca_string nm ON nm.id=n.name "
                "CROSS JOIN ca_string q ON q.id=n.qualified "
                "CROSS JOIN ca_string ow ON ow.id=n.owner "
                "WHERE o.shape=? AND o.kind=? AND n.kind=? LIMIT 17",
                [sid_key, shape_key, kind_key, function_kind],
                "snapshot_scoped", "skeleton",
                source="codeatlas/index_reader.py:Reader.peers(shape)",
                required=["ca_op_shape"], nonempty=False,
                note="rare-skeleton peers probe uses ca_op_shape(shape,kind,part,id)")
            add("suffix_path_tail",
                "SELECT t.tail, t.part FROM ca_path_tail t CROSS JOIN ca_files f "
                "WHERE f.sid=? AND f.part=t.part AND t.tail>=? AND t.tail<? "
                "ORDER BY t.tail LIMIT 6",
                [sid_key, tail + "/", tail + "0"], "snapshot_scoped", "suffix",
                source="codeatlas/index_reader.py:Reader.file_part",
                required=["PRIMARY KEY"], nonempty=True,
                note="reversed suffix range probe uses ca_path_tail primary key")
            add("path_lookup_exact",
                "SELECT part FROM ca_path_lookup WHERE sid=? AND path=?",
                [sid_key, path_key], "snapshot_scoped", "suffix",
                source="codeatlas/index_reader.py:Reader.file_part",
                required=["PRIMARY KEY"], nonempty=True,
                note="exact path membership uses ca_path_lookup primary key")
            add("peers_by_name",
                "SELECT i.value AS id, nm.value AS name, q.value AS qualified, "
                "ow.value AS owner_type, path.value AS path, n.line, n.part, n.owner "
                "FROM ca_node n INDEXED BY ca_name "
                "CROSS JOIN ca_files f ON f.sid=? AND f.part=n.part "
                "CROSS JOIN ca_partition p ON p.id=n.part "
                "CROSS JOIN ca_string path ON path.id=p.path "
                "CROSS JOIN ca_string i ON i.id=n.id "
                "CROSS JOIN ca_string nm ON nm.id=n.name "
                "CROSS JOIN ca_string q ON q.id=n.qualified "
                "CROSS JOIN ca_string ow ON ow.id=n.owner "
                "WHERE n.name=? AND n.kind=? ORDER BY n.part,n.id LIMIT 6",
                [sid_key, hit_key, function_kind], "snapshot_scoped", "peers",
                source="codeatlas/index_reader.py:Reader.peers",
                required=["ca_name"], nonempty=True,
                note="peers window uses ca_name(name,part,id), bounded LIMIT 6")
            add("token_prefix_expand",
                "SELECT n.*,t.word FROM ca_token t CROSS JOIN ca_files f "
                "ON f.sid=? AND f.part=t.part CROSS JOIN ca_node n "
                "ON n.id=t.id AND n.part=t.part WHERE t.word>=? AND t.word<? "
                "ORDER BY t.word,t.part,t.id",
                [sid_key, word_low, word_high], "snapshot_scoped", "aux",
                source="codeatlas/index_reader.py:Reader.candidates(expand)",
                required=["PRIMARY KEY"], nonempty=True,
                note="token prefix expansion uses ca_token primary key range")
            add("cluster_groups_by_subject",
                "SELECT kind,n,example FROM ca_cluster WHERE sid=? AND subject=? "
                "ORDER BY n,kind,shape,identity LIMIT ? OFFSET ?",
                [sid_key, op_caller, 13, 0], "snapshot_scoped", "aux",
                source="codeatlas/index_reader.py:Reader.read",
                required=["PRIMARY KEY"], nonempty=False,
                note="cluster page uses ca_cluster primary key(sid,subject,n,...)")
            add("counts_by_subject",
                "SELECT module,kind,n FROM ca_counts WHERE sid=? AND subject=? "
                "ORDER BY module,kind LIMIT ? OFFSET ?",
                [sid_key, op_caller, 13, 0], "snapshot_scoped", "aux",
                source="codeatlas/index_reader.py:Reader.read",
                required=["PRIMARY KEY"], nonempty=False,
                note="counts page uses ca_counts primary key(sid,subject,module,kind)")
            add("coverage_rows_page",
                "SELECT * FROM ca_coverage WHERE sid=? ORDER BY path LIMIT ? OFFSET ?",
                [sid_key, 3, 0], "snapshot_metadata", "metadata",
                source="codeatlas/coverage.py:coverage_rows_page",
                required=["PRIMARY KEY"], nonempty=True,
                note="bounded coverage page, primary key(sid,path)")
            add("coverage_meta",
                "SELECT version,summary,inventory_complete,pruned FROM ca_coverage_meta WHERE sid=?",
                [sid_key], "snapshot_metadata", "metadata",
                source="codeatlas/coverage.py:load_snapshot_meta",
                required=[] , nonempty=True,
                note="single-row coverage metadata lookup")
            add("string_fingerprint_lookup",
                "SELECT id FROM ca_string WHERE fingerprint=? AND value=?",
                [partitions.fingerprint("Hit"), "Hit"], "metadata_small", "metadata",
                source="codeatlas/partitions.py:lookup",
                required=["ca_text_hash"], nonempty=True,
                note="string interning lookup narrows by fingerprint index then verifies value")
            add("files_membership",
                "SELECT * FROM ca_files WHERE sid=? AND part=?",
                [sid_key, part0], "snapshot_scoped", "aux",
                source="codeatlas/index_reader.py:Reader.active",
                required=["PRIMARY KEY"], nonempty=True,
                note="snapshot membership uses ca_files primary key(sid,part)")
            add("node_exact_id_active",
                "SELECT t.* FROM ca_node t CROSS JOIN ca_files f "
                "WHERE f.sid=? AND f.part=t.part AND t.id=?",
                [sid_key, node_id], "snapshot_scoped", "aux",
                source="codeatlas/index_reader.py:Reader.node",
                required=["PRIMARY KEY"], nonempty=True,
                note="exact entity id uses ca_node primary key(id,part)")
            add("operation_exact_id_active",
                "SELECT t.* FROM ca_operation t CROSS JOIN ca_files f "
                "WHERE f.sid=? AND f.part=t.part AND t.id=?",
                [sid_key, op_id], "snapshot_scoped", "aux",
                source="codeatlas/index_reader.py:Reader.operation",
                required=["PRIMARY KEY"], nonempty=True,
                note="exact operation id uses ca_operation primary key(id,part)")
            add("node_by_name_order_part_id",
                "SELECT t.* FROM ca_node t CROSS JOIN ca_files f "
                "WHERE f.sid=? AND f.part=t.part AND t.name=? ORDER BY t.part,t.id LIMIT 32",
                [sid_key, shared_key], "snapshot_scoped", "aux",
                source="codeatlas/index_reader.py:Reader.candidates",
                required=["ca_name"], nonempty=True,
                note="name candidate scan uses ca_name(name,part,id) and bounded LIMIT 32")
            add("fn_span_at_line",
                "SELECT n.*, s.last, s.end_col FROM ca_fn_span s "
                "CROSS JOIN ca_node n ON n.id=s.id AND n.part=s.part "
                "WHERE s.part=? AND s.line<=? AND s.last>=? "
                "ORDER BY s.line DESC,n.col DESC,s.last,s.end_col,n.id",
                [span_row[0], span_row[1], span_row[1]], "single_partition", "aux",
                source="codeatlas/index_reader.py:Reader.functions_at",
                required=["PRIMARY KEY"], nonempty=True,
                note="path:line innermost span query; bounded by line range, small temp sort noted")
            add("reverse_callers_distinct",
                "SELECT DISTINCT o.caller FROM ca_files f CROSS JOIN ca_use u ON u.part=f.part "
                "CROSS JOIN ca_operation o ON o.part=u.part AND o.id=u.op "
                "CROSS JOIN ca_node n ON n.part=o.part AND n.id=o.caller "
                "WHERE f.sid=? AND u.subject=? AND o.caller!=? AND n.name=? LIMIT 32",
                [sid_key, op_caller, op_caller, hit_key], "snapshot_scoped", "reverse_call",
                source="codeatlas/index_reader.py:Reader._shared_anchor_subjects",
                required=["ca_part_use"], nonempty=False,
                note="anchor reverse callers; TEMP B-TREE FOR DISTINCT expected and recorded")

        results = []
        for spec in plans:
            try:
                with ro.read() as db:
                    plan, rows, extra = _explain_and_exec(db, sid, rec, spec)
                results.append((spec, plan, rows, extra))
            except Exception as exc:
                rec.add_plan(spec["pid"], spec["sql"], spec["params"],
                             ["EXPLAIN_OR_EXEC_ERROR: " + f"{type(exc).__name__}: {exc}"],
                             spec["scope"], family=spec.get("family"),
                             source=spec.get("source"), error=str(exc)[:240])
                _check(rec, f"G4-plan-{spec['pid']}", False,
                       expected="plan recorded and real query executed",
                       actual=f"{type(exc).__name__}: {str(exc)[:240]}")

        # 1. Plans recorded and each executed against real data.
        ok_count = len(results)
        _check(rec, "G4-plans-recorded", ok_count >= 20 and all(
            r[2] or not r[0].get("nonempty") for r in results),
            expected=">=20 EXPLAIN QUERY PLAN records with real execution",
            actual={"plans": ok_count,
                    "empty_required": [r[0]["pid"] for r in results
                                       if r[0].get("nonempty") and not r[2]]},
            evidence="plans.jsonl")

        # 2. No full table scan in any plan.
        scanned = [(r[0]["pid"], r[1]) for r in results if r[3]["scan"]]
        _check(rec, "G4-plans-no-full-scan", not scanned,
               expected="no SCAN step in any recorded plan",
               actual={"scanned": scanned[:8], "plans": ok_count})

        # 3. Positional retrieval uses the covering order index with no sort.
        positional = [r for r in results if r[0].get("ordered_no_temp")]
        bad_order = []
        for spec, plan, rows, extra in positional:
            text = " | ".join(plan)
            if "TEMP B-TREE" in text or not all(tok in text for tok in spec["required_plan_tokens"]):
                bad_order.append({"id": spec["pid"], "plan": plan})
            if not extra.get("rows_sorted"):
                bad_order.append({"id": spec["pid"], "reason": "actual row order not sorted"})
        _check(rec, "G4-plans-positional-order-no-sort",
               bool(positional) and not bad_order,
               expected="(part,line,col,id) index removes extra ORDER BY sort",
               actual={"positional_plans": [r[0]["pid"] for r in positional],
                       "bad": bad_order})

        # 4. Single-partition queries stay in that partition.
        part_scoped = [r for r in results if r[0].get("part_param") is not None]
        bad_part = [{"id": r[0]["pid"], "plan": r[1], "in_part": r[3].get("all_rows_in_part")}
                    for r in part_scoped
                    if not r[3].get("all_rows_in_part") or "part=?" not in " | ".join(r[1])]
        _check(rec, "G4-plans-single-partition-isolation",
               bool(part_scoped) and not bad_part,
               expected="part=? search only; returned rows all in requested partition",
               actual={"part_scoped": [r[0]["pid"] for r in part_scoped], "bad": bad_part})

        # 5. Required index families covered.
        families = {}
        for spec, plan, rows, extra in results:
            families.setdefault(spec["family"], []).append(spec["pid"])
        needed = {"position", "subject_path", "reverse_call", "field",
                  "skeleton", "suffix", "peers"}
        missing = sorted(needed - set(families))
        bad_index = []
        for spec, plan, rows, extra in results:
            text = " | ".join(plan)
            tokens = spec.get("required_plan_tokens") or []
            if tokens and not all(tok in text for tok in tokens):
                bad_index.append({"id": spec["pid"], "plan": plan, "want": tokens})
        _check(rec, "G4-plans-index-families",
               not missing and not bad_index,
               expected="position/subject/reverse/field/skeleton/suffix/peers use indexes",
               actual={"families": {k: len(v) for k, v in families.items()},
                       "missing": missing, "bad_index": bad_index})

        # 6. Capture SQL actually issued by product API calls.
        executed = []
        real_connect = sqlite3.connect

        def _connect(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            try:
                conn.set_trace_callback(
                    lambda stmt: executed.append(" ".join(str(stmt).split())))
            except Exception:
                pass
            return conn

        with patch("sqlite3.connect", side_effect=_connect):
            api_store = Store(db_path, root, read_only=True)
            list(api_store.iter_indexed_paths())
            api_store.read_indexed_lines("a.cs", 1, 4, annotate=True)
            api_store.read_indexed_lines("nested/file.js", 1, 1)
            api_store.search_indexed_text("Hit", limit=4)
            api_store.index_coverage(limit=2)
            api_store.query_indexed("locate", "Hit", limit=1, offset=1)
            api_store.query_indexed("inspect", "fn:a.cs:Hero.Hit", context_lines=3)
            api_store.query_indexed("inspect", "fn:a.cs:Hero.HitTwice", evidence=True)
            api_store.query_indexed("trace", "fn:a.cs:Hero.HitTwice", limit=1,
                                    detail_offset=1, context_lines=3)
            api_store.query_indexed("compare", "fn:a.cs:Hero.Hit",
                                    peer_target="fn:src/b.js:run")
            api_store.query_indexed("compare", "file:a.cs", peer_target="file:src/b.js")
            # Optional real browse_source SQL, if the Gemini-owned module is callable.
            browse_ok = False
            try:
                from codeatlas import index_browse
                browse_ok = bool(index_browse.browse_source(api_store, "a.cs"))
            except Exception:
                browse_ok = False
        observed_text = "\n".join(executed)
        required_observed = {
            "coverage": "ca_coverage",
            "use_subject": "ca_use",
            "edges": "ca_edge",
            "suffix_tail": "ca_path_tail",
            "peers_name": "ca_name",
            "shape_fallback": "ca_op_shape",
            "operation_key": "ca_operation",
            "node_key": "ca_node",
        }
        observed = {k: (v in observed_text) for k, v in required_observed.items()}
        observed["browse_source"] = browse_ok
        observed["statements"] = len(executed)
        # The optional browse path is the only expected source of the exact
        # positional templates; record whether it was observed instead of
        # requiring a Gemini-owned module to be importable.
        core = {k: v for k, v in observed.items()
                if k not in ("browse_source", "statements")}
        _check(rec, "G4-plans-real-sql-observed",
               observed["statements"] >= 20 and all(core.values()),
               expected="product API calls issue the recorded SQL families",
               actual={"observed": observed,
                       "browse_source_observed": browse_ok},
               evidence="captured via sqlite3 trace callback during read-only API calls")
        rec.perf.append({
            "kind": "sql_trace", "gate": GATE, "statements": len(executed),
            "observed_families": observed,
            "sample": executed[:12],
        })
    finally:
        pass


def _check(rec, cid, passed, *, expected=None, actual=None, evidence=None,
           command=None, status=None, blocked_reason=None):
    return rec.check(cid, GATE, passed, expected=expected, actual=actual,
                     evidence=evidence, command=command, status=status,
                     blocked_reason=blocked_reason)


# ---------------------------------------------------------------------------
# G4.2 Failure hooks around full-snapshot / full-source paths
# ---------------------------------------------------------------------------

def _find_operation_id(db_path: Path):
    with sqlite3.connect(str(db_path)) as conn:
        row = conn.execute(
            "SELECT s.value FROM ca_operation o JOIN ca_string s ON s.id=o.id "
            "ORDER BY s.value LIMIT 1").fetchone()
        return row[0] if row else None


def _full_read_counters():
    return {
        "get_snapshot_raw": 0,
        "snapshot_pages.decode": 0,
        "snapshot_pages.read_block": 0,
        "stream_build.replay": 0,
    }


def _full_read_patches(counts):
    from codeatlas.store import Store

    def forbidden(name):
        def call(*args, **kwargs):
            counts[name] += 1
            raise AssertionError("forbidden full read: " + name)
        return call

    return [
        patch.object(Store, "get_snapshot_raw", side_effect=forbidden("get_snapshot_raw")),
        patch("codeatlas.snapshot_pages.decode",
              side_effect=forbidden("snapshot_pages.decode")),
        patch("codeatlas.snapshot_pages.read_block",
              side_effect=forbidden("snapshot_pages.read_block")),
        patch("codeatlas.stream_build.replay",
              side_effect=forbidden("stream_build.replay")),
    ]


def _run_guard(handlers):
    """Run labelled handlers, collecting outcome summaries without hiding errors."""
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
                        "error": f"{type(exc).__name__}: {str(exc)[:240]}"})
    return out


def _exercise_read_apis(store, op_id, expect_coverage):
    """Call every G4 read surface under the active failure hooks."""

    def _locate_page(offset):
        res = store.query_indexed("locate", "Hit", limit=1, offset=offset)
        assert len(res["rows"]) == 1, res
        assert res["rows"][0]["kind"] == "function"
        return {"rows": len(res["rows"]), "id": res["rows"][0]["id"],
                "next_offset": res["page"].get("next_offset")}

    def _inspect_entity():
        res = store.query_indexed("inspect", "fn:a.cs:Hero.Hit",
                                  context_lines=3, evidence=True, limit=2)
        row = res["rows"][0]
        assert row.get("context") and any(item.get("is_target") for item in row["context"])
        assert "peers" in row and row["peers"]
        assert row.get("operations")
        assert all("evidence" in op for op in row["operations"])
        return {"rows": 1, "context": len(row["context"]),
                "operations": len(row["operations"]),
                "evidence": sum("evidence" in op for op in row["operations"]),
                "peers": len(row["peers"])}

    def _trace_page():
        res = store.query_indexed("trace", "fn:a.cs:Hero.HitTwice", limit=1,
                                  detail_offset=1, context_lines=3, evidence=True)
        row = res["rows"][0]
        assert row.get("operations")
        assert all(op.get("context") for op in row["operations"])
        assert "evidence" in row["operations"][0]
        return {"rows": 1, "operations": len(row["operations"]),
                "more_operations": row.get("more_operations"),
                "context": len(row["operations"][0]["context"])}

    def _inspect_operation():
        res = store.query_indexed("inspect", op_id, context_lines=3,
                                  evidence=True, limit=2, detail_offset=0)
        row = res["rows"][0]
        assert row.get("context") and "evidence" in row
        return {"rows": 1, "kind": row.get("kind"), "context": len(row["context"]),
                "evidence": "evidence" in row}

    def _compare_functions():
        res = store.query_indexed("compare", "fn:a.cs:Hero.Hit",
                                  peer_target="fn:src/b.js:run")
        row = res["rows"][0]
        assert row["mode"] == "function_pair"
        assert row["left"]["id"] != row["right"]["id"]
        return {"mode": row["mode"], "shared": row["counts"].get("shared"),
                "left": row["left"]["id"], "right": row["right"]["id"]}

    def _compare_files():
        res = store.query_indexed("compare", "file:a.cs",
                                  peer_target="file:src/b.js")
        row = res["rows"][0]
        assert row["mode"] == "container_pair"
        return {"mode": row["mode"],
                "paired": row["counts"].get("paired")}

    def _read_annotated():
        res = store.read_indexed_lines("a.cs", 1, 4, annotate=True)
        assert res["lines"] and res["path"] == "a.cs"
        assert any(item.get("operations") for item in res["lines"])
        return {"lines": len(res["lines"]),
                "operations": sum(len(x.get("operations") or []) for x in res["lines"]),
                "storage": res.get("storage")}

    def _read_suffix():
        res = store.read_indexed_lines("nested/file.js", 1, 1)
        assert res["path"] == "src/pkg/nested/file.js"
        return {"path": res["path"], "lines": len(res["lines"]),
                "storage": res.get("storage")}

    def _paths():
        all_paths = list(store.iter_indexed_paths())
        scoped = list(store.iter_indexed_paths(scope="src"))
        assert all_paths == sorted(all_paths) and scoped
        assert all(p.startswith("src/") for p in scoped)
        return {"paths": len(all_paths), "scoped": len(scoped),
                "first": all_paths[0], "last": all_paths[-1]}

    def _search_literal():
        one = store.search_indexed_text("shared", limit=1, offset=0)
        two = store.search_indexed_text("shared", limit=1, offset=1)
        assert one["hits"] and two["hits"]
        assert one["more"] is True and one["total"] is None
        return {"page1": [(h["path"], h["line"]) for h in one["hits"]],
                "page2": [(h["path"], h["line"]) for h in two["hits"]],
                "examined_parts": one["examined_parts"]}

    def _search_regex():
        res = store.search_indexed_text(r"Hit\w*", mode="regex", limit=5)
        assert res["hits"] and all(h["match"].startswith("Hit") for h in res["hits"])
        return {"hits": len(res["hits"]), "complete": res["complete"]}

    def _coverage_pages():
        first = store.index_coverage(limit=1, offset=0)
        second = store.index_coverage(limit=1, offset=1)
        exact = store.index_coverage(path="src/pkg/deep.js")
        assert first["status"] == expect_coverage, (first["status"], expect_coverage)
        assert first["summary"] == second["summary"]
        if expect_coverage == "ok":
            assert first["rows"] and second["rows"]
            assert first["rows"][0]["path"] != second["rows"][0]["path"]
            assert exact["rows"] and exact["rows"][0]["path"] == "src/pkg/deep.js"
        else:
            assert first["rows"] == [] and exact["rows"] == []
            assert "republish" in str(first.get("message", ""))
        return {"status": first["status"],
                "summary_keys": sorted((first.get("summary") or {}).keys()),
                "exact_status": exact.get("status")}

    return _run_guard([
        ("query_indexed.locate.page0", lambda: _locate_page(0)),
        ("query_indexed.locate.page1", lambda: _locate_page(1)),
        ("query_indexed.inspect.context_evidence_peers", _inspect_entity),
        ("query_indexed.trace.detail_page_context_evidence", _trace_page),
        ("query_indexed.inspect.operation", _inspect_operation),
        ("query_indexed.compare.functions", _compare_functions),
        ("query_indexed.compare.files", _compare_files),
        ("read_indexed_lines.annotate", _read_annotated),
        ("read_indexed_lines.suffix", _read_suffix),
        ("iter_indexed_paths", _paths),
        ("search_indexed_text.literal.pages", _search_literal),
        ("search_indexed_text.regex", _search_regex),
        ("index_coverage.pages", _coverage_pages),
    ])


def _all_ok(results):
    return bool(results) and all(item["ok"] for item in results)


def _probe_path_no_decompress(db_path, root):
    """Path enumeration must not decode any source or text cache."""
    from codeatlas.store import Store

    counts = {"zlib_calls": 0, "zlib_bytes": 0, "block_decodes": 0,
              "iter_source_lines": 0, "read_line_window": 0,
              "reconstruct_source": 0}
    original_decompress = zlib.decompress

    def counting_decompress(*args, **kwargs):
        counts["zlib_calls"] += 1
        value = original_decompress(*args, **kwargs)
        counts["zlib_bytes"] += len(value)
        return value

    def forbidden(name):
        def call(*args, **kwargs):
            counts[name] += 1
            raise AssertionError("unexpected source-text access: " + name)
        return call

    read_counts = _full_read_counters()
    with ExitStack() as stack:
        for ctx in _full_read_patches(read_counts):
            stack.enter_context(ctx)
        stack.enter_context(patch("zlib.decompress", side_effect=counting_decompress))
        stack.enter_context(patch("codeatlas.source_blocks.iter_source_lines",
                                  side_effect=forbidden("iter_source_lines")))
        stack.enter_context(patch("codeatlas.read_services.read_line_window",
                                  side_effect=forbidden("read_line_window")))
        stack.enter_context(patch("codeatlas.source_blocks.reconstruct_source",
                                  side_effect=forbidden("reconstruct_source")))
        stack.enter_context(patch("codeatlas.source_blocks._block_bytes",
                                  side_effect=forbidden("block_decodes")))
        ro = Store(db_path, root, read_only=True)
        paths = list(ro.iter_indexed_paths())
        scoped = list(ro.iter_indexed_paths(scope="src"))
    counts["paths"] = len(paths)
    counts["scoped_paths"] = len(scoped)
    counts["sorted"] = paths == sorted(paths)
    counts["full_read_counts"] = dict(read_counts)
    return counts


def _section_hooks(rec, corpus, base):
    from codeatlas.store import Store
    root, db_path, sid = corpus["root"], corpus["db"], corpus["sid"]
    op_id = _find_operation_id(db_path)
    # Checkpoint the source DB before making a coherent legacy copy.
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    legacy_dir = base / "legacy-old"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    legacy_db = legacy_dir / "old.sqlite3"
    shutil.copyfile(db_path, legacy_db)
    with sqlite3.connect(str(legacy_db)) as conn:
        for idx in ("ca_node_part_pos", "ca_operation_part_pos"):
            conn.execute(f"DROP INDEX IF EXISTS {idx}")
        for table in ("ca_coverage", "ca_coverage_meta", "ca_source_block",
                      "ca_source_meta", "ca_op_meta", "ca_op_meta_blocks"):
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.commit()
    with sqlite3.connect(str(db_path)) as conn:
        raw_row = conn.execute("SELECT raw_json FROM snapshots WHERE id=?",
                               (sid,)).fetchone()
    raw_storage = None
    if raw_row:
        try:
            raw_storage = json.loads(raw_row[0]).get("storage")
        except Exception:
            raw_storage = None

    # Phase 1: first open of a fresh stream-built database.
    counts = _full_read_counters()
    with ExitStack() as stack:
        for ctx in _full_read_patches(counts):
            stack.enter_context(ctx)
        ro = Store(db_path, root, read_only=True)
        results = _exercise_read_apis(ro, op_id, "ok")
    first_ok = _all_ok(results) and not any(counts.values())
    rec.perf.append({"kind": "failure_hooks", "gate": GATE, "phase": "first_open_stream_db",
                     "counts": dict(counts), "calls": results,
                     "raw_storage": raw_storage})
    _check(rec, "G4-hooks-first-open", first_ok,
           expected="first read-only open + all read APIs use zero full snapshot/source reads",
           actual={"counts": counts, "failed_calls": [r for r in results if not r["ok"]],
                   "raw_storage": raw_storage})

    # Phase 2: legacy schema read-only (no coverage/new positional/block tables).
    tables_before = sorted(r[0] for r in sqlite3.connect(str(legacy_db)).execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall())
    legacy_counts = _full_read_counters()
    with ExitStack() as stack:
        for ctx in _full_read_patches(legacy_counts):
            stack.enter_context(ctx)
        legacy_ro = Store(legacy_db, root, read_only=True)
        legacy_results = _exercise_read_apis(legacy_ro, op_id, "unknown")
    tables_after = sorted(r[0] for r in sqlite3.connect(str(legacy_db)).execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall())
    legacy_read = legacy_ro.read_indexed_lines("a.cs", 1, 1)
    legacy_ok = (_all_ok(legacy_results) and not any(legacy_counts.values())
                 and tables_before == tables_after
                 and legacy_read.get("storage") == "single_blob")
    rec.perf.append({"kind": "failure_hooks", "gate": GATE, "phase": "legacy_readonly",
                     "counts": dict(legacy_counts), "calls": legacy_results,
                     "storage": legacy_read.get("storage"),
                     "tables_unchanged": tables_before == tables_after})
    _check(rec, "G4-hooks-legacy-readonly", legacy_ok,
           expected="old schema read-only: zero full reads, no DDL, single-blob source fallback",
           actual={"counts": legacy_counts,
                   "failed_calls": [r for r in legacy_results if not r["ok"]],
                   "tables_unchanged": tables_before == tables_after,
                   "storage": legacy_read.get("storage")})

    # Phase 3: writable migration opens old DB and queries old snapshot.
    migration_counts = _full_read_counters()
    with ExitStack() as stack:
        for ctx in _full_read_patches(migration_counts):
            stack.enter_context(ctx)
        migrated = Store(legacy_db, root)
        migration_results = _exercise_read_apis(migrated, op_id, "unknown")
    migration_ok = _all_ok(migration_results) and not any(migration_counts.values())
    rec.perf.append({"kind": "failure_hooks", "gate": GATE,
                     "phase": "writable_migration_old_snapshot",
                     "counts": dict(migration_counts), "calls": migration_results})
    _check(rec, "G4-hooks-migration-queries", migration_ok,
           expected="writable migration (DDL) followed by queries keeps full reads at zero",
           actual={"counts": migration_counts,
                   "failed_calls": [r for r in migration_results if not r["ok"]]})

    # Phase 4: republish after migration creates coverage; queries stay indexed.
    republished = migrated.publish_workspace()
    republish_counts = _full_read_counters()
    with ExitStack() as stack:
        for ctx in _full_read_patches(republish_counts):
            stack.enter_context(ctx)
        republished_ro = Store(legacy_db, root, read_only=True)
        republish_results = _exercise_read_apis(republished_ro, op_id, "ok")
    republish_ok = (_all_ok(republish_results)
                    and not any(republish_counts.values())
                    and republished["stats"]["files"] == 7)
    rec.perf.append({"kind": "failure_hooks", "gate": GATE,
                     "phase": "republished_after_migration",
                     "counts": dict(republish_counts), "calls": republish_results,
                     "stats": republished.get("stats"),
                     "rebuild": republished.get("rebuild")})
    _check(rec, "G4-hooks-republished", republish_ok,
           expected="republished snapshot queries keep full reads at zero and coverage ok",
           actual={"counts": republish_counts,
                   "failed_calls": [r for r in republish_results if not r["ok"]],
                   "stats": republished.get("stats")})

    # Stream replay count is the sum over every hooked phase; verify raw format.
    replay_total = sum(x.get("stream_build.replay", 0) for x in
                       (counts, legacy_counts, migration_counts, republish_counts))
    _check(rec, "G4-hooks-stream-replay-zero", replay_total == 0,
           expected=0, actual={"stream_build.replay_calls": replay_total,
                               "raw_storage": raw_storage})

    # Path enumeration with a strict decompression/text-cache bait.
    path_counts = _probe_path_no_decompress(db_path, root)
    path_ok = (path_counts["zlib_calls"] == 0 and path_counts["zlib_bytes"] == 0
               and path_counts["block_decodes"] == 0
               and path_counts["iter_source_lines"] == 0
               and path_counts["read_line_window"] == 0
               and path_counts["reconstruct_source"] == 0
               and not any(path_counts["full_read_counts"].values())
               and path_counts["paths"] == 7 and path_counts["sorted"])
    rec.perf.append({"kind": "paths_no_decompress", "gate": GATE,
                     "counts": path_counts})
    _check(rec, "G4-hooks-paths-no-decompress", path_ok,
           expected="iter_indexed_paths decodes no source and builds no text cache",
           actual=path_counts)

    # Legacy single-blob fallback is recorded separately from the chunked path.
    rec.perf.append({"kind": "legacy_single_blob_fallback", "gate": GATE,
                     "storage": legacy_read.get("storage"),
                     "path": "a.cs",
                     "line_count": len(legacy_read.get("lines") or []),
                     "search_complete": legacy_results[10].get("summary", {}).get("complete")
                     if len(legacy_results) > 10 and legacy_results[10].get("ok") else None,
                     "note": "old schema without block tables; existing single source blob remains readable"})


# ---------------------------------------------------------------------------
# G4.3 Independent text-search oracle and cases
# ---------------------------------------------------------------------------

_SEARCH_SPECS = None
_SEARCH_CORPUS = None


def _frozen_search_corpus():
    """Return frozen (path -> content/lines) inputs and frozen query specs.

    Expected search results are computed by ``_expected_search`` walking these
    frozen line lists directly.  No product parser, index or SQL result is
    consulted for the expectation.
    """
    global _SEARCH_SPECS, _SEARCH_CORPUS
    if _SEARCH_CORPUS is not None and _SEARCH_SPECS is not None:
        return _SEARCH_CORPUS, _SEARCH_SPECS

    files = {}

    def add(path, lines, *, content=None):
        if content is None:
            content = "\n".join(lines) + ("\n" if lines else "")
        files[path] = {"lines": list(lines), "content": content}

    add("alpha.js", [
        "// alpha beta alpha_beta ALPHA",
        "const alpha = 'alpha';",
        "// 你好世界你好 hello HELLO",
        "function run(){ return shared(); } // alpha",
        "// end alpha",
    ])
    add("dir/alpha.js", [
        "// alpha in dir alpha",
        "// duplicated alpha alpha alpha",
    ])
    add("dir/sub/beta.cs", [
        "// beta Beta BETA",
        "class C { int x = 42; } // beta_42",
        "// 路径 作用域 测试",
    ])
    add("unicode.js", [
        "// 你好 世界 你好世界",
        "// café CAFÉ Élan",
        "// emoji 😀😀 end",
        "// tabs\tand  spaces",
    ])
    add("empty.js", [], content="")
    add("no_trailing.js", ["// tail alpha"], content="// tail alpha")
    add("crlf.js", ["// alpha", "// beta alpha", "// 你好 alpha"],
        content="// alpha\r\n// beta alpha\r\n// 你好 alpha\r\n")

    # Cross-block long line (>1 MiB file forces ca_source_block storage).
    chunk = [
        "// chunked alpha start",
        "// 你好 chunked 世界",
        "// ALPHA_BETA_UNDERSCORE alpha",
    ]
    size = sum(len(line.encode("utf8")) + 1 for line in chunk)
    i = 0
    while size < 1050 * 1024:
        line = f"// filler {i:05d} " + "x" * 140
        chunk.append(line)
        size += len(line.encode("utf8")) + 1
        i += 1
    cross = "// CROSS_START " + "a" * (200 * 1024) + " CROSS_BLOCK_ALPHA"
    chunk.append(cross)
    chunk.extend(["// chunked alpha end", "// tail alpha"])
    add("chunked.js", chunk)

    specs = []

    def spec(cat, pattern, mode="literal", scope="", limit=100, offset=0):
        specs.append({"cat": cat, "pattern": pattern, "mode": mode,
                      "scope": scope, "limit": limit, "offset": offset})

    # Unicode: literal and regex, Chinese and accented and emoji.
    for p in ("你好", "你好世界", "世界", "café", "CAFÉ", "Élan", "😀",
              "路径", "作用域", "测试", "chunked 世界"):
        spec("unicode", p)
    spec("unicode", "你好 世界")
    spec("unicode", "世界 你好")
    for p in (r"你好.", r"[你世]好", r"café|CAFÉ", r"😀+", r"路径.*测试",
              r"你好.*你好", r"é"):
        spec("unicode", p, "regex")

    # Underscores and word-boundary behavior.
    for p in ("alpha_beta", "ALPHA_BETA_UNDERSCORE", "beta_42", "_",
              "alpha_beta_alpha", "__", "beta_alpha"):
        spec("underscore", p)
    for p in (r"alt\w+_beta", r"alpha_\w+", r"[A-Z]+_[A-Z_]+"):
        spec("underscore", p, "regex")

    # Repeated words and whitespace.
    for p in ("alpha alpha", "alpha  alpha", "你好 世界", "世界 你好",
              "duplicated alpha alpha alpha", "alpha_beta alpha_beta",
              "alpha beta alpha", "beta alpha beta", "alpha end",
              "alpha in dir"):
        spec("duplicate", p)

    # Case sensitivity.
    for p in ("ALPHA", "Alpha", "alpha", "HELLO", "hello", "Hello",
              "Beta", "BETA", "beta", "ALPHA_BETA"):
        spec("case", p)
    for p in (r"(?i)alpha", r"(?i)élan", r"(?i)hello"):
        spec("case", p, "regex")

    # Path scopes including normalization and a boundary prefix.
    spec("scope", "alpha", scope="dir")
    spec("scope", "alpha", scope="dir/")
    spec("scope", "alpha", scope="./dir")
    spec("scope", "alpha", scope="dir/alpha.js")
    spec("scope", "alpha", scope="alpha.js")
    spec("scope", "alpha", scope="dir/sub")
    spec("scope", "beta", scope="dir/sub")
    spec("scope", "你好", scope="unicode.js")
    spec("scope", "alpha", scope="nonexistent")
    spec("scope", "alpha", scope="dir/alph")
    spec("scope", "CROSS_BLOCK_ALPHA", scope="chunked.js")
    spec("scope", "alpha", scope="chunked.js")
    spec("scope", "alpha", scope="dir", mode="regex")

    # Empty results.
    for p in ("zzz_not_present", "不存在的词", "alpha_beta_gamma",
              "qqqqqqqq", "XYZ_NOT_FOUND", "🤖"):
        spec("empty", p)
    for p in (r"alpha{99}", r"[0-9]{8}", r"no_such_\w+"):
        spec("empty", p, "regex")

    # Substring / partial matches.
    for p in ("lph", "alph", "beta", "eta", "ha_b", "ello", "世界你",
              "lan", "T_UNDER", "pha_bet"):
        spec("substring", p)

    # Cross-block long line and chunk-backed source.
    for p in ("CROSS_BLOCK_ALPHA", "CROSS_START", "CROSS_BLOCK",
              "filler 00001", "chunked alpha", "chunked alpha end",
              "tail alpha"):
        spec("cross_block", p)
    for p in (r"CROSS_BLOCK_\w+", r"filler 0{4}\d{1}", r"^// chunked",
              r"CROSS_(?:START|BLOCK_ALPHA)"):
        spec("cross_block", p, "regex")

    # General regular expressions (not tied to one literal feature).
    for p in (r"alpha\b", r"(?:beta|gamma)", r"(?i)hello|beta",
              r"[A-Za-z_]{5,}", r"filler\s\d+"):
        spec("regex", p, "regex", limit=100)

    # High-frequency hits: bounded pages and truncated totals.
    spec("high_frequency", "alpha", limit=5, offset=0)
    spec("high_frequency", "alpha", limit=5, offset=5)
    spec("high_frequency", "alpha", limit=5, offset=10)
    spec("high_frequency", "alpha", limit=100, offset=0)
    spec("high_frequency", "e", limit=20, offset=0)
    spec("high_frequency", "//", limit=10, offset=0)
    spec("high_frequency", " ", limit=50, offset=0)
    spec("high_frequency", " alpha", limit=10, offset=0)
    spec("high_frequency", r"[a-z]", "regex", limit=50, offset=0)
    spec("high_frequency", r"\b", "regex", limit=30, offset=0)
    spec("high_frequency", r"^\s*//", "regex", limit=20, offset=0)

    # Pagination inputs (offset > 0 across boundaries).
    spec("pagination", "alpha", limit=1, offset=3)
    spec("pagination", "alpha", limit=7, offset=20)
    spec("pagination", "e", limit=20, offset=20)
    spec("pagination", "你好", limit=1, offset=1)
    spec("pagination", "beta", limit=2, offset=2)
    spec("pagination", r"alpha", "regex", limit=10, offset=40)
    spec("pagination", "tail alpha", limit=1, offset=1)
    spec("pagination", "alpha", limit=5, offset=100)

    # Invalid expressions and invalid arguments: must raise ValueError.
    for p in ("(", "[", "a{2,1}", "(?P<", "\\"):
        spec("invalid", p, "regex")
    spec("invalid", "")
    spec("invalid", None)
    spec("invalid", "alpha", mode="bad")
    spec("invalid", "alpha", mode=None)
    spec("invalid", "alpha", limit=0)
    spec("invalid", "alpha", limit=101)
    spec("invalid", "alpha", limit=True)
    spec("invalid", "alpha", limit="3")
    spec("invalid", "alpha", offset=-1)
    spec("invalid", "alpha", offset=True)
    spec("invalid", "alpha", scope=123)

    _SEARCH_CORPUS = files
    _SEARCH_SPECS = specs
    return files, specs


def _scope_matches(path: str, scope: str) -> bool:
    scope = scope.replace("\\", "/")
    while scope.startswith("./"):
        scope = scope[2:]
    scope = scope.strip("/")
    if not scope:
        return True
    return path == scope or path.startswith(scope + "/")


def _clip_line(line: str, start: int, end: int, limit: int = 512) -> str:
    if len(line) <= limit:
        return line
    lo = max(0, start - limit // 3)
    hi = min(len(line), lo + limit)
    return line[lo:hi]


def _search_hit(path, line_no, line, start, end, *, line_truncated=False):
    prefix_bytes = len(line[:start].encode("utf8"))
    match_bytes = len(line[start:end].encode("utf8"))
    item = {
        "path": path, "line": line_no,
        "col": prefix_bytes + 1, "end_col": prefix_bytes + match_bytes + 1,
        "match": line[start:end],
        "text": _clip_line(line, start, end),
        "line_text_truncated": len(line) > 512,
        "match_start": start, "match_end": end,
    }
    if line_truncated:
        item["line_truncated"] = True
    return item


def _expected_search(files, pattern, mode, scope, limit, offset, snapshot,
                     *, line_limit_bytes=None, stop_at_long_line=False):
    """Independent line scan with the documented search contract."""
    scope_value = scope
    normalized_scope = scope
    if isinstance(normalized_scope, str):
        normalized_scope = normalized_scope.replace("\\", "/")
        while normalized_scope.startswith("./"):
            normalized_scope = normalized_scope[2:]
        normalized_scope = normalized_scope.strip("/")
    rx = re.compile(pattern) if mode == "regex" else None
    result = {
        "snapshot": snapshot, "pattern": pattern, "mode": mode,
        "scope": scope_value, "case_sensitive": True, "hits": [],
        "limit": limit, "offset": offset, "more": False, "complete": True,
        "next_offset": None, "total": None, "examined_parts": 0,
        "examined_lines": 0, "reason_codes": [],
    }
    raw_index = 0
    more = False
    incomplete = False
    reasons = []
    hits = []
    for path in sorted(files):
        if not _scope_matches(path, normalized_scope if isinstance(normalized_scope, str) else ""):
            continue
        result["examined_parts"] += 1
        for line_no, original in enumerate(files[path]["lines"], 1):
            result["examined_lines"] += 1
            line = original
            truncated = False
            if line_limit_bytes is not None:
                raw = original.encode("utf8")
                if len(raw) > line_limit_bytes:
                    line = raw[:line_limit_bytes].decode("utf8", errors="replace")
                    truncated = True
                    incomplete = True
                    if "line_too_long" not in reasons:
                        reasons.append("line_too_long")
            if mode == "literal":
                matches = []
                pos = 0
                while True:
                    found = line.find(pattern, pos)
                    if found < 0:
                        break
                    matches.append((found, found + len(pattern)))
                    pos = found + max(1, len(pattern))
            else:
                matches = [(m.start(), m.end()) for m in rx.finditer(line)]
            for a, b in matches:
                if raw_index < offset:
                    raw_index += 1
                    continue
                if raw_index >= offset + limit:
                    more = True
                    break
                hits.append(_search_hit(path, line_no, line, a, b,
                                        line_truncated=truncated))
                raw_index += 1
            if more:
                break
            if truncated and stop_at_long_line:
                break
        if more or (stop_at_long_line and incomplete):
            break
    result["hits"] = hits
    result["more"] = more
    result["complete"] = not (more or incomplete)
    result["next_offset"] = offset + limit if more else None
    result["total"] = raw_index if result["complete"] else None
    result["reason_codes"] = reasons
    return result


def _normalize_search_result(result):
    """Keep the public comparison contract; physical decompression bytes are
    verified separately (lazy early-stop makes exact per-page bytes product-
    implementation dependent, while complete scans are checked equal to source)."""
    keys = ("snapshot", "pattern", "mode", "scope", "case_sensitive", "hits",
            "limit", "offset", "more", "complete", "next_offset", "total",
            "examined_parts", "examined_lines", "reason_codes")
    return {key: result.get(key) for key in keys}


_SEARCH_CASE_MATRIX = None
_SEARCH_DECOMPRESSION_STATS = None


def _search_case_failure(rec, index, spec, expected, actual, category,
                         expected_hits, actual_hits, *, evidence=None):
    from collections import Counter
    exp = [tuple(x[k] for k in ("path", "line", "col", "end_col", "match"))
           for x in expected_hits]
    act = [tuple(x[k] for k in ("path", "line", "col", "end_col", "match"))
           for x in actual_hits]
    exp_counter, act_counter = Counter(exp), Counter(act)
    tp = sum((exp_counter & act_counter).values())
    fp = len(act) - tp
    fn = len(exp) - tp
    if not exp and not act:
        fp = fn = 1  # metadata mismatch without hit differences
    diag = {"match": False, "expected": expected, "actual": actual,
            "diff_fields": sorted(k for k in set(expected or {}) | set(actual or {})
                                  if (expected or {}).get(k) != (actual or {}).get(k))}
    name = _search_case_name(index, spec, category)
    rec.case(GATE, "text", "search", name, diag, diag, tp=tp, fp=fp, fn=fn,
             status="FAIL", evidence=evidence or diag,
             location={"spec": spec, "category": category})
    return {"index": index, "name": name, "category": category,
            "spec": spec, "fp": fp, "fn": fn, "diff_fields": diag["diff_fields"]}


def _search_case_name(index, spec, category):
    pattern = spec.get("pattern")
    shown = repr(pattern)
    if len(shown) > 60:
        shown = shown[:57] + "..."
    return (f"search#{index:03d} [{category}] mode={spec.get('mode')} "
            f"scope={spec.get('scope')!r} pattern={shown} "
            f"limit={spec.get('limit')} offset={spec.get('offset')}")


def _record_search_cases(rec, store, files, specs, base_snapshot):
    global _SEARCH_CASE_MATRIX, _SEARCH_DECOMPRESSION_STATS
    matrix = {}
    failures = []
    invalid_rejected = []
    invalid_not_rejected = []
    decompression_stats = {"complete_checked": 0, "complete_source_bytes": 0,
                           "complete_mismatches": [], "incomplete_checked": 0,
                           "incomplete_missing_fields": []}
    for index, spec in enumerate(specs):
        pattern = spec["pattern"]
        mode = spec["mode"]
        scope = spec["scope"]
        limit = spec["limit"]
        offset = spec["offset"]
        category = spec["cat"]
        matrix[category] = matrix.get(category, 0) + 1
        try:
            actual_raw = store.search_indexed_text(
                pattern, snapshot_id=base_snapshot, scope=scope, mode=mode,
                limit=limit, offset=offset)
            actual = _normalize_search_result(actual_raw)
            valid_actual = True
            scope_norm = (scope or "").replace("\\", "/")
            while scope_norm.startswith("./"):
                scope_norm = scope_norm[2:]
            scope_norm = scope_norm.strip("/")
            scoped_files = [p for p in files if _scope_matches(p, scope_norm)]
            nominal = sum(len(files[p]["content"].encode("utf8")) for p in scoped_files)
            if not actual_raw.get("complete"):
                decompression_stats["incomplete_checked"] += 1
                for key in ("decompressed_bytes", "decompress_calls",
                            "metadata_decompress_bytes", "metadata_decompress_calls"):
                    if not isinstance(actual_raw.get(key), int) or actual_raw.get(key) < 0:
                        decompression_stats["incomplete_missing_fields"].append((index, key))
            elif not actual_raw.get("more"):
                decompression_stats["complete_checked"] += 1
                decompression_stats["complete_source_bytes"] += nominal
                if actual_raw.get("decompressed_bytes") != nominal:
                    decompression_stats["complete_mismatches"].append(
                        {"index": index, "expected": nominal,
                         "actual": actual_raw.get("decompressed_bytes")})
        except ValueError as exc:
            actual = {"snapshot": base_snapshot, "raised": "ValueError"}
            valid_actual = False
        except Exception as exc:  # non-ValueError failures are visible mismatches
            actual = {"snapshot": base_snapshot, "raised": type(exc).__name__,
                      "message": str(exc)[:160]}
            valid_actual = False

        expected_invalid = category == "invalid"
        if expected_invalid:
            expected = {"snapshot": base_snapshot, "raised": "ValueError"}
            if actual == expected:
                invalid_rejected.append(index)
            else:
                invalid_not_rejected.append({"index": index, "spec": spec,
                                             "actual": actual})
            name = _search_case_name(index, spec, category)
            if expected == actual:
                rec.case(GATE, "text", "search", name, expected, actual, tp=1,
                         fp=0, fn=0, status="PASS",
                         evidence={"invalid_input": True, "rejected": True},
                         location={"spec": spec, "category": category})
            else:
                failures.append(_search_case_failure(
                    rec, index, spec, expected, actual, category, [], []))
            continue

        try:
            expected = _expected_search(files, pattern, mode, scope, limit,
                                        offset, base_snapshot)
        except re.error:
            # Our frozen corpus marks these invalid; reaching here is a bug in
            # the acceptance inputs, recorded as a visible failure.
            expected = {"snapshot": base_snapshot, "raised": "ValueError"}
            expected_invalid = True
        name = _search_case_name(index, spec, category)
        if expected == actual:
            tp = len(expected.get("hits") or []) if valid_actual else 1
            rec.case(GATE, "text", "search", name, expected, actual, tp=tp,
                     fp=0, fn=0, status="PASS",
                     evidence={"snapshot": base_snapshot,
                               "examined_parts": expected.get("examined_parts"),
                               "examined_lines": expected.get("examined_lines"),
                               "hits": len(expected.get("hits") or [])},
                     location={"spec": spec, "category": category})
        else:
            failures.append(_search_case_failure(
                rec, index, spec, expected, actual, category,
                expected.get("hits") or [], actual.get("hits") or []))
    _SEARCH_CASE_MATRIX = matrix
    _SEARCH_DECOMPRESSION_STATS = decompression_stats
    return failures, invalid_rejected, invalid_not_rejected


def _traverse_search(rec, store, files, snapshot, pattern, mode, page_limit):
    """Read every page and compare each page plus the stitched full hit list."""
    page_expected = []
    page_actual = []
    collected_actual = []
    collected_expected = []
    offset = 0
    pages = 0
    while True:
        expected = _expected_search(files, pattern, mode, "", page_limit, offset,
                                    snapshot)
        actual_raw = store.search_indexed_text(pattern, snapshot_id=snapshot,
                                              mode=mode, limit=page_limit,
                                              offset=offset)
        actual = _normalize_search_result(actual_raw)
        page_expected.append(expected)
        page_actual.append(actual)
        collected_expected.extend(expected["hits"])
        collected_actual.extend(actual["hits"])
        pages += 1
        if actual.get("more"):
            if actual.get("next_offset") != offset + page_limit:
                break
            offset = actual["next_offset"]
        else:
            break
        if pages > 100:
            break
    full_expected = _expected_search(files, pattern, mode, "", 10 ** 9, 0, snapshot)
    summary_expected = {
        "pages": page_expected,
        "collected": collected_expected,
        "full_total": len(full_expected["hits"]),
        "page_count": len(page_expected),
        "complete": bool(page_actual and page_actual[-1].get("complete")),
        "last_total": page_actual[-1].get("total") if page_actual else None,
        "last_more": page_actual[-1].get("more") if page_actual else None,
    }
    summary_actual = {
        "pages": page_actual,
        "collected": collected_actual,
        "full_total": len(full_expected["hits"]),
        "page_count": len(page_actual),
        "complete": bool(page_actual and page_actual[-1].get("complete")),
        "last_total": page_actual[-1].get("total") if page_actual else None,
        "last_more": page_actual[-1].get("more") if page_actual else None,
    }
    name = f"search-pagination {mode} {pattern!r} limit={page_limit} pages={pages}"
    if summary_expected == summary_actual:
        rec.case(GATE, "text", "search", name, summary_expected, summary_actual,
                 tp=len(collected_expected), fp=0, fn=0, status="PASS",
                 evidence={"pages": pages,
                           "hits": len(collected_expected),
                           "no_duplicates": len(collected_actual) == len(
                               {(h["path"], h["line"], h["col"], h["match"])
                                for h in collected_actual})},
                 location={"pattern": pattern, "mode": mode,
                           "page_limit": page_limit})
        return {"ok": True, "pattern": pattern, "mode": mode, "pages": pages,
                "hits": len(collected_expected),
                "final_total": summary_actual["last_total"]}
    diag = {"match": False, "expected": summary_expected, "actual": summary_actual}
    rec.case(GATE, "text", "search", name, diag, diag,
             tp=0, fp=1, fn=1, status="FAIL", evidence=diag,
             location={"pattern": pattern, "mode": mode, "page_limit": page_limit})
    return {"ok": False, "pattern": pattern, "mode": mode, "pages": pages,
            "error": "pagination pages differ"}


def _build_search_corpus(base: Path):
    from codeatlas.store import Store
    files, _ = _frozen_search_corpus()
    root = base / "search-ws"
    db = base / "search-db" / "atlas.sqlite3"
    root.mkdir(parents=True, exist_ok=True)
    db.parent.mkdir(parents=True, exist_ok=True)
    for rel, item in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(item["content"].encode("utf8"))
    store = Store(db, root)
    out = store.publish_workspace(allow_partial=True)
    ro = Store(db, root, read_only=True)
    return {"root": root, "db": db, "sid": out["snapshot_id"],
            "stats": out["stats"], "store": ro}


def _section_search(rec, base):
    from codeatlas.store import Store

    files, specs = _frozen_search_corpus()
    corpus = _build_search_corpus(base)
    sid, ro = corpus["sid"], corpus["store"]
    frozen_digest = hashlib.sha256()
    for path in sorted(files):
        frozen_digest.update(path.encode("utf8") + b"\0" +
                             files[path]["content"].encode("utf8") + b"\n")
    rec.perf.append({"kind": "search_frozen_inputs", "gate": GATE,
                     "files": len(files), "specs": len(specs),
                     "sha256": frozen_digest.hexdigest(),
                     "bytes": sum(len(f["content"].encode("utf8"))
                                  for f in files.values())})
    failures, invalid_rejected, invalid_not_rejected = _record_search_cases(
        rec, ro, files, specs, sid)
    _check(rec, "G4-search-cases-count", len(specs) >= 100,
           expected=">=100 independently frozen search inputs",
           actual={"cases": len(specs), "valid": len(specs) - len(
               [s for s in specs if s["cat"] == "invalid"]),
               "frozen_coordinates": str(frozen_digest.hexdigest())[:16]})
    _check(rec, "G4-search-all-match", not failures,
           expected="100% product/oracle agreement on hits and result fields",
           actual={"cases": len(specs), "failures": failures[:10],
                   "failure_count": len(failures)})
    required_categories = ("unicode", "underscore", "duplicate", "case",
                           "scope", "empty", "substring", "cross_block", "regex",
                           "invalid", "high_frequency", "pagination")
    matrix = _SEARCH_CASE_MATRIX or {}
    decomp = _SEARCH_DECOMPRESSION_STATS or {}
    decomp_ok = (decomp.get("complete_checked", 0) > 0
                 and not decomp.get("complete_mismatches")
                 and not decomp.get("incomplete_missing_fields"))
    _check(rec, "G4-search-decompression-accounting", decomp_ok,
           expected="complete scans report decompressed_bytes equal to source bytes; incomplete scans report integer decompression counters",
           actual=decomp)
    _check(rec, "G4-search-matrix-covered",
           all(matrix.get(cat, 0) > 0 for cat in required_categories),
           expected={cat: ">=1" for cat in required_categories},
           actual=matrix)
    _check(rec, "G4-search-invalid-rejected",
           len(invalid_not_rejected) == 0 and len(invalid_rejected) > 0,
           expected="invalid regex/arguments raise ValueError",
           actual={"rejected": len(invalid_rejected),
                   "not_rejected": invalid_not_rejected[:5]})

    # Pagination traversal: pages stitch back to the full hit set.
    traversal = []
    for pattern, mode, page_limit in (
            ("alpha", "literal", 3), ("beta", "literal", 2),
            ("你好", "literal", 2), ("CROSS", "literal", 1),
            (r"alpha\b", "regex", 4), ("tail alpha", "literal", 1)):
        traversal.append(_traverse_search(rec, ro, files, sid, pattern, mode,
                                          page_limit))
    _check(rec, "G4-search-pagination-no-gap",
           all(item["ok"] for item in traversal),
           expected="pages have no duplicate/omitted hits and agree on totals",
           actual=traversal)

    # Superlong line: a >8 MiB line is bounded and reports incompleteness.
    long_root = base / "search-long-ws"
    long_db = base / "search-long-db" / "atlas.sqlite3"
    long_root.mkdir(parents=True, exist_ok=True)
    long_db.parent.mkdir(parents=True, exist_ok=True)
    long_lines = [
        "// short start alpha",
        "// SUPERLONG_PREFIX " + "z" * (8 * 1024 * 1024 + 20000) + " SUPERLONG_END",
        "// after long alpha",
    ]
    long_files = {"long.js": {
        "lines": long_lines,
        "content": "\n".join(long_lines) + "\n",
    }}
    (long_root / "long.js").write_text(long_files["long.js"]["content"],
                                       encoding="utf8")
    long_store = Store(long_db, long_root)
    long_out = long_store.publish_workspace()
    long_ro = Store(long_db, long_root, read_only=True)
    long_sid = long_out["snapshot_id"]
    line_limit_bytes = 8 * 1024 * 1024
    long_specs = [
        {"cat": "superlong", "pattern": "SUPERLONG_PREFIX", "mode": "literal"},
        {"cat": "superlong", "pattern": "SUPERLONG_END", "mode": "literal"},
        {"cat": "superlong", "pattern": r"SUPERLONG_(?:PREFIX|END)", "mode": "regex"},
        {"cat": "superlong", "pattern": "short start", "mode": "literal"},
        {"cat": "superlong", "pattern": r"after long", "mode": "regex"},
        {"cat": "superlong", "pattern": "alpha", "mode": "literal"},
    ]
    long_failures = []
    long_details = []
    for index, spec in enumerate(long_specs):
        expected = _expected_search(long_files, spec["pattern"], spec["mode"], "",
                                    100, 0, long_sid,
                                    line_limit_bytes=line_limit_bytes)
        try:
            raw = long_ro.search_indexed_text(spec["pattern"], snapshot_id=long_sid,
                                              mode=spec["mode"], limit=100)
            actual = _normalize_search_result(raw)
        except Exception as exc:
            raw = None
            actual = {"snapshot": long_sid, "raised": type(exc).__name__}
        long_details.append({"pattern": spec["pattern"], "mode": spec["mode"],
                             "expected": expected, "actual": actual, "raw": raw})
        name = f"search-superlong#{index:02d} {spec['mode']} {spec['pattern']!r}"
        if expected == actual:
            rec.case(GATE, "text", "search", name, expected, actual,
                     tp=len(expected["hits"]), fp=0, fn=0, status="PASS",
                     evidence={"line_limit_bytes": line_limit_bytes},
                     location={"spec": spec})
        else:
            diag = {"match": False, "expected": expected, "actual": actual}
            rec.case(GATE, "text", "search", name, diag, diag, tp=0, fp=1, fn=1,
                     status="FAIL", evidence=diag, location={"spec": spec})
            long_failures.append({"pattern": spec["pattern"], "mode": spec["mode"]})
    prefix_ok = False
    end_ok = False
    regex_ok = False
    reason_ok = True
    for item in long_details:
        act, exp = item["actual"], item["expected"]
        if act != exp:
            reason_ok = False
            continue
        if item["pattern"] == "SUPERLONG_PREFIX" and act["hits"]:
            prefix_ok = (act["hits"][0].get("line_truncated") is True
                         and act["complete"] is False)
        if item["pattern"] == "SUPERLONG_END":
            raw = item.get("raw") or {}
            end_ok = (not act["hits"] and act["complete"] is False
                      and act["reason_codes"] == ["line_too_long"]
                      and act["total"] is None
                      and isinstance(raw.get("next_cursor"), dict))
        if item["pattern"].startswith("SUPERLONG_("):
            regex_ok = (act["hits"] and act["hits"][0].get("line_truncated") is True
                        and act["complete"] is False)
        if act["complete"] is not False or "line_too_long" not in act["reason_codes"]:
            reason_ok = False
    # Explicit continuation: the initial response stops at the 8 MiB line;
    # cursors must reach the tail and following lines without duplicates.
    continuation_ok = True
    continuation_details = []
    for spec in long_specs:
        raw = long_ro.search_indexed_text(spec["pattern"], snapshot_id=long_sid,
                                          mode=spec["mode"], limit=100)
        collected = list(raw.get("hits") or [])
        gaps = list(raw.get("continuations") or
                    ([raw["next_cursor"]] if raw.get("next_cursor") else []))
        steps = 0
        tails_complete = True
        for gap in gaps:
            cont = long_ro.search_indexed_text(spec["pattern"], snapshot_id=long_sid,
                                               mode=spec["mode"], limit=100, cursor=gap)
            steps += 1
            collected.extend(cont.get("hits") or [])
            if not cont.get("complete"):
                tails_complete = False
        full = _expected_search(long_files, spec["pattern"], spec["mode"], "", 100, 0,
                                long_sid, line_limit_bytes=None)
        collected.sort(key=lambda h: (h["line"], h["col"]))
        got_keys = [(h["line"], h["col"], h["end_col"], h["match"]) for h in collected]
        exp_keys = [(h["line"], h["col"], h["end_col"], h["match"]) for h in full["hits"]]
        ok = (got_keys == exp_keys and tails_complete and steps >= 1 and bool(gaps))
        continuation_ok = continuation_ok and ok
        continuation_details.append({"pattern": spec["pattern"], "mode": spec["mode"],
                                     "steps": steps, "gaps": len(gaps),
                                     "hits": len(collected), "ok": ok})
    _check(rec, "G4-search-superlong-incomplete",
           reason_ok and prefix_ok and end_ok and regex_ok and not long_failures
           and continuation_ok,
           expected="long line regex/literal visible incomplete reason; prefix hit truncated; tail token reachable via cursor; continuation matches full scan",
           actual={"prefix_truncated": prefix_ok, "end_not_found": end_ok,
                   "regex_truncated": regex_ok, "reason_ok": reason_ok,
                   "failures": long_failures, "continuations": continuation_details})

    # Separate performance entries for literal high selectivity and arbitrary regex.
    perf_specs = [
        ("search_perf_literal_high_selectivity", "CROSS_BLOCK_ALPHA", "literal", 20),
        ("search_perf_literal_common", "alpha", "literal", 20),
        ("search_perf_regex_arbitrary", r"(?i)alpha[_a-z]*", "regex", 20),
        ("search_perf_regex_rare", r"CROSS_[A-Z_]+", "regex", 20),
    ]
    search_perf_results = []
    for kind, pattern, mode, repeats in perf_specs:
        samples = []
        last = None
        for _ in range(repeats):
            started = time.perf_counter()
            last = ro.search_indexed_text(pattern, mode=mode, limit=100)
            samples.append((time.perf_counter() - started) * 1000.0)
        entry = {
            "kind": kind, "gate": GATE, "pattern": pattern, "mode": mode,
            "repeats": repeats, "samples_ms": [round(x, 3) for x in samples],
            **{k: v for k, v in _summary_stats(samples).items() if k != "n"},
            "n": repeats,
            "hits": len(last.get("hits") or []) if last else None,
            "complete": last.get("complete") if last else None,
            "total": last.get("total") if last else None,
            "examined_parts": last.get("examined_parts") if last else None,
            "examined_lines": last.get("examined_lines") if last else None,
            "decompressed_bytes": last.get("decompressed_bytes") if last else None,
            "note": "bounded streaming scan; no text index claimed" if last else "failed",
        }
        rec.perf.append(entry)
        search_perf_results.append({"kind": kind, "pattern": pattern,
                                    "p95_ms": entry["p95_ms"],
                                    "complete": entry["complete"],
                                    "examined_lines": entry["examined_lines"],
                                    "decompressed_bytes": entry["decompressed_bytes"]})
    kinds = {x["kind"] for x in search_perf_results}
    _check(rec, "G4-search-perf-separated",
           {"search_perf_literal_high_selectivity",
            "search_perf_regex_arbitrary"} <= kinds
           and all(x["complete"] for x in search_perf_results),
           expected="literal high-selectivity and arbitrary regex measured separately",
           actual=search_perf_results)
    return corpus


# ---------------------------------------------------------------------------
# G4.4 Performance matrix: 20k/50k benchmarks, 100x new-interface stress, caps
# ---------------------------------------------------------------------------

def _db_file_sizes(db_path: Path):
    db_path = Path(db_path)
    files = {}
    if db_path.parent.is_dir():
        for path in sorted(db_path.parent.iterdir()):
            if not path.is_file():
                continue
            if path.name == db_path.name or path.name.startswith(db_path.name + "-"):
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


def _checkpoint_sizes(db_path: Path):
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    return _db_file_sizes(db_path)


def _benchmark_command(rec, base, count, timeout):
    work = base / f"bench-{count}"
    work.mkdir(parents=True, exist_ok=True)
    db = work / "atlas.sqlite3"
    cmd = [sys.executable, "-B", str(ROOT / "scripts" / "benchmark_large_workspace.py"),
           str(count), "--padding-kib", "0", "--indexed", "--db", str(db)]
    result = _run(cmd, timeout=timeout, cwd=ROOT)
    stages = {}
    for item in result["json"]:
        if isinstance(item, dict) and item.get("stage"):
            stages[item["stage"]] = item
    before = _db_file_sizes(db)
    after = _checkpoint_sizes(db) if db.is_file() else before
    entry = {
        "kind": f"benchmark_{count}", "gate": GATE,
        "command": result["command"], "returncode": result["returncode"],
        "timed_out": result["timed_out"], "seconds": result["seconds"],
        "stages": stages, "raw_json": result["json"],
        "stderr_tail": result["stderr"][-1200:],
        "db_files_before_checkpoint": before,
        "db_files_after_checkpoint": after,
        "persistent_bytes_after_checkpoint": after["persistent_bytes"],
        "system_cache_cleared": False,
        "note": "benchmark script changed file cache is not cleared; same machine comparison",
    }
    rec.perf.append(entry)
    return result, stages, before, after, db


def _section_perf(rec, base):
    count_specs = [
        (20001, 150, 40002, 100005, 160008),
        (50000, 300, 100000, 250000, 400000),
    ]
    results = {}
    for count, timeout, want_functions, want_operations, want_relations in count_specs:
        res, stages, before, after, db = _benchmark_command(rec, base, count, timeout)
        build = stages.get("indexed_build") or {}
        query = stages.get("indexed_query") or {}
        results[count] = {"res": res, "stages": stages, "before": before,
                          "after": after, "db": db}
        _check(rec, f"G4-perf-{count}-command",
               res["returncode"] == 0 and not res["timed_out"]
               and bool(build) and bool(query),
               expected="benchmark exits 0 with build and query JSON stages",
               actual={"returncode": res["returncode"], "timed_out": res["timed_out"],
                       "seconds": res["seconds"], "stages": sorted(stages),
                       "stderr_tail": res["stderr"][-300:]})
        _check(rec, f"G4-perf-{count}-build",
               build.get("files") == count
               and build.get("functions") == want_functions
               and build.get("operations") == want_operations
               and build.get("relations") == want_relations
               and (count != 20001 or build.get("peak_mib", 1e9) < 400)
               and (count != 20001 or after["persistent_bytes"] < 80 * 1048576),
               expected=("files/functions/operations/relations exact, write peak<400 MiB"
                         + (", checkpointed DB<80 MiB" if count == 20001 else "")),
               actual={"files": build.get("files"),
                       "functions": build.get("functions"),
                       "operations": build.get("operations"),
                       "relations": build.get("relations"),
                       "write_peak_mib": build.get("peak_mib"),
                       "persistent_mib": after["persistent_mib"],
                       "persistent_bytes": after["persistent_bytes"],
                       "wal_bytes": after["wal_bytes"],
                       "main_bytes": after["main_bytes"],
                       "shm_excluded": after["shm_excluded_from_persistent"]})
        first = query.get("first_ms") or {}
        p95 = query.get("p95_ms") or {}
        _check(rec, f"G4-perf-{count}-read",
               bool(query) and query.get("files") == count
               and (query.get("samples_per_op") or 0) >= 100
               and query.get("forbidden_calls") == 0
               and query.get("peak_mib", 1e9) < 200
               and bool(first) and all(v < 30 for v in first.values())
               and bool(p95) and all(v < 30 for v in p95.values())
               and p95.get("locate", 1e9) < 5
               and query.get("prefix_p95_ms", 1e9) < 5
               and query.get("passed") is True,
               expected="first & four P95<30ms, locate P95<5ms, read peak<200MiB, forbidden_calls=0",
               actual={"files": query.get("files"),
                       "samples_per_op": query.get("samples_per_op"),
                       "first_ms": first, "p95_ms": p95,
                       "prefix_p95_ms": query.get("prefix_p95_ms"),
                       "open_ms": query.get("open_ms"),
                       "read_peak_mib": query.get("peak_mib"),
                       "forbidden_calls": query.get("forbidden_calls"),
                       "passed": query.get("passed")})
        if count == 20001:
            _stress_20001(rec, base, db)
        # Clean benchmark artifacts before the next scale.
        shutil.rmtree(db.parent, ignore_errors=True)
    _compare_caps(rec, base)


def _sample_bench_targets(db_path, n_functions=200, n_files=200):
    with sqlite3.connect(str(db_path)) as conn:
        fn_rows = conn.execute(
            "SELECT s.value FROM ca_node n JOIN ca_string s ON s.id=n.id "
            "JOIN ca_string k ON k.id=n.kind JOIN ca_string nm ON nm.id=n.name "
            "WHERE k.value='function' AND nm.value IN ('Hit','hit') "
            "ORDER BY n.part,n.line,s.value").fetchall()
        file_rows = conn.execute(
            "SELECT s.value FROM ca_node n JOIN ca_string s ON s.id=n.id "
            "JOIN ca_string k ON k.id=n.kind WHERE k.value='file' "
            "ORDER BY n.part,s.value").fetchall()
    def pick(rows, count):
        values = [r[0] for r in rows]
        if len(values) <= count:
            return values
        return [values[min(len(values) - 1, round(i * (len(values) - 1) / (count - 1)))]
                for i in range(count)]
    functions = pick(fn_rows, n_functions)
    files = pick(file_rows, n_files)
    return functions, files


def _stress_category(store, items, call, validate):
    samples = []
    errors = []
    shape_bad = []
    for item in items:
        started = time.perf_counter()
        try:
            value = call(item)
        except Exception as exc:
            errors.append({"item": item if isinstance(item, str) else list(item),
                           "error": f"{type(exc).__name__}: {str(exc)[:180]}"})
            continue
        samples.append((time.perf_counter() - started) * 1000.0)
        ok, detail = validate(value, item)
        if not ok:
            shape_bad.append({"item": item if isinstance(item, str) else list(item),
                              "detail": detail})
    return {"samples_ms": [round(x, 3) for x in samples],
            **_summary_stats(samples), "errors": errors[:8],
            "error_count": len(errors), "shape_bad": shape_bad[:8],
            "shape_bad_count": len(shape_bad)}


def _stress_20001(rec, base, db_path):
    from codeatlas.store import Store
    functions, files = _sample_bench_targets(db_path, 200, 400)
    cs_files = [p for p in files if p.endswith(".cs")]
    js_files = [p for p in files if p.endswith(".js")]
    if len(functions) < 200 or len(cs_files) < 100 or len(js_files) < 100:
        _check(rec, "G4-stress-20001-targets", False,
               expected="200 sample functions and 200 files in benchmark DB",
               actual={"functions": len(functions), "files": len(files),
                       "cs_files": len(cs_files), "js_files": len(js_files)})
        return
    counts = _full_read_counters()
    ro = None
    categories = {}
    with ExitStack() as stack:
        for ctx in _full_read_patches(counts):
            stack.enter_context(ctx)
        ro = Store(db_path, db_path.parent, read_only=True)
        peer_targets = functions[:100]
        fn_pairs = [(functions[i], functions[i + 1]) for i in range(0, 200, 2)]
        file_pairs = ([(cs_files[i], cs_files[i + 1]) for i in range(0, 100, 2)]
                      + [(js_files[i], js_files[i + 1]) for i in range(0, 100, 2)])

        def peers_call(fn_id):
            return ro.query_indexed("inspect", fn_id)

        def peers_validate(res, fn_id):
            row = res["rows"][0]
            peers = row.get("peers") or []
            return (bool(peers) and all(p.get("id") != fn_id for p in peers),
                    {"peers": len(peers), "id": fn_id})

        def context_call(fn_id):
            return ro.query_indexed("inspect", fn_id, context_lines=3)

        def context_validate(res, fn_id):
            row = res["rows"][0]
            ctx = row.get("context") or []
            return (bool(ctx) and any(x.get("is_target") for x in ctx),
                    {"context": len(ctx)})

        def evidence_call(fn_id):
            return ro.query_indexed("inspect", fn_id, evidence=True)

        def evidence_validate(res, fn_id):
            row = res["rows"][0]
            ops = row.get("operations") or []
            has = [op for op in ops if "evidence" in op]
            return (bool(ops) and len(has) == len(ops),
                    {"operations": len(ops), "evidence": len(has)})

        def compare_fn_call(pair):
            return ro.query_indexed("compare", pair[0], peer_target=pair[1])

        def compare_fn_validate(res, pair):
            row = res["rows"][0]
            return (row.get("mode") == "function_pair"
                    and row["left"]["id"] == pair[0]
                    and row["right"]["id"] == pair[1],
                    {"mode": row.get("mode")})

        def compare_file_call(pair):
            return ro.query_indexed("compare", pair[0], peer_target=pair[1])

        def compare_file_validate(res, pair):
            row = res["rows"][0]
            counts_ = row.get("counts") or {}
            return (row.get("mode") == "container_pair"
                    and counts_.get("paired", 0) >= 1,
                    {"mode": row.get("mode"), "paired": counts_.get("paired")})

        categories["peers"] = _stress_category(
            ro, peer_targets, peers_call, peers_validate)
        categories["context_3_lines"] = _stress_category(
            ro, peer_targets, context_call, context_validate)
        categories["evidence"] = _stress_category(
            ro, peer_targets, evidence_call, evidence_validate)
        categories["compare_functions"] = _stress_category(
            ro, fn_pairs, compare_fn_call, compare_fn_validate)
        categories["compare_files"] = _stress_category(
            ro, file_pairs, compare_file_call, compare_file_validate)
    rec.perf.append({"kind": "stress_20001", "gate": GATE, "files": 20001,
                     "samples_per_category": 100,
                     "categories": categories,
                     "full_read_counts": dict(counts),
                     "targets": {"functions": len(functions), "files": len(files)},
                     "system_cache_cleared": False})
    for name, data in categories.items():
        _check(rec, f"G4-stress-{name.replace('_', '-')}",
               data["n"] == 100 and data["error_count"] == 0
               and data["shape_bad_count"] == 0
               and data["p95_ms"] is not None and data["p95_ms"] < 30,
               expected="100 calls, P95<30ms, no errors, required result shape",
               actual={"n": data["n"], "p95_ms": data["p95_ms"],
                       "max_ms": data["max_ms"], "p50_ms": data["p50_ms"],
                       "errors": data["errors"],
                       "shape_bad": data["shape_bad"]})
    _check(rec, "G4-stress-full-reads-zero",
           not any(counts.values()),
           expected=0, actual={"full_read_counts": dict(counts),
                               "forbidden_calls": sum(counts.values())})


def _compare_caps(rec, base):
    from codeatlas.store import Store
    root = base / "caps-ws"
    root.mkdir(parents=True, exist_ok=True)
    for n in (64, 65):
        for side in ("a", "b"):
            (root / f"{side}{n}.js").write_text(
                "".join(f"function f{i}(){{ return {i}; }}\n" for i in range(n)),
                encoding="utf8")
    (root / "big4096.js").write_text(
        "function big(){\n" + "".join(f"c{i}();\n" for i in range(4096)) + "}\n",
        encoding="utf8")
    (root / "big4097.js").write_text(
        "function big(){\n" + "".join(f"c{i}();\n" for i in range(4097)) + "}\n",
        encoding="utf8")
    (root / "empty.js").write_text("function empty(){}\n", encoding="utf8")
    db = base / "caps-db" / "atlas.sqlite3"
    store = Store(db, root)
    t0 = time.perf_counter()
    published = store.publish_workspace()
    build_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    ro = Store(db, root, read_only=True)
    out = {"published": published["stats"], "build_ms": build_ms}
    accepted = {}
    rejected = {}

    def attempt(label, fn):
        started = time.perf_counter()
        try:
            value = fn()
            return {"ok": True, "ms": round((time.perf_counter() - started) * 1000, 3),
                    "value": value}
        except Exception as exc:
            return {"ok": False, "ms": round((time.perf_counter() - started) * 1000, 3),
                    "error": f"{type(exc).__name__}: {str(exc)[:200]}"}

    r64 = attempt("64 pairs", lambda: ro.query_indexed(
        "compare", "file:a64.js", peer_target="file:b64.js"))
    r65 = attempt("65 pairs", lambda: ro.query_indexed(
        "compare", "file:a65.js", peer_target="file:b65.js"))
    r4096 = attempt("4096 ops", lambda: ro.query_indexed(
        "compare", "fn:big4096.js:big", peer_target="fn:empty.js:empty"))
    r4097 = attempt("4097 ops", lambda: ro.query_indexed(
        "compare", "fn:big4097.js:big", peer_target="fn:empty.js:empty"))
    accepted["64_pairs"] = bool(r64["ok"] and r64.get("value", {}).get("rows")
                                and r64["value"]["rows"][0].get("counts", {}).get("paired") == 64)
    rejected["65_pairs"] = bool(not r65["ok"] and "64" in r65.get("error", ""))
    accepted["4096_ops"] = bool(r4096["ok"] and r4096.get("value", {}).get("rows")
                                and r4096["value"]["rows"][0].get("counts", {}).get("left") == 4096)
    rejected["4097_ops"] = bool(not r4097["ok"] and "4096" in r4097.get("error", ""))
    with sqlite3.connect(str(db)) as conn:
        op_counts = dict(conn.execute(
            "SELECT s.value, count(*) FROM ca_operation o JOIN ca_string s ON s.id=o.caller "
            "WHERE s.value IN ('fn:big4096.js:big','fn:big4097.js:big') GROUP BY s.value"))
    rec.perf.append({"kind": "compare_caps", "gate": GATE,
                     "build": out, "op_counts": op_counts,
                     "results": {"64_pairs": r64, "65_pairs": r65,
                                 "4096_ops": r4096, "4097_ops": r4097},
                     "accepted": accepted, "rejected": rejected})
    _check(rec, "G4-compare-64-pairs-accepted", accepted["64_pairs"],
           expected="64 paired functions accepted",
           actual={"ok": r64["ok"], "ms": r64["ms"],
                   "counts": (r64.get("value") or {}).get("rows", [{}])[0].get("counts")})
    _check(rec, "G4-compare-65-pairs-rejected", rejected["65_pairs"],
           expected="65 paired functions rejected with ValueError",
           actual={"result": r65})
    _check(rec, "G4-compare-4096-ops-accepted", accepted["4096_ops"],
           expected="4096 operations accepted",
           actual={"ok": r4096["ok"], "ms": r4096["ms"],
                   "left": (r4096.get("value") or {}).get("rows", [{}])[0].get("counts", {}).get("left")})
    _check(rec, "G4-compare-4097-ops-rejected", rejected["4097_ops"],
           expected="4097 operations rejected with ValueError",
           actual={"result": r4097})


# ---------------------------------------------------------------------------
# G4.5 Volume growth and the 32 MiB single-file / hotspot path
# ---------------------------------------------------------------------------

_VOLUME_BUILD_SCRIPT = r'''
import sys, json, time, hashlib, resource, sqlite3, shutil
from pathlib import Path
args = json.loads(sys.argv[1])
sys.path.insert(0, args["repo"])
from codeatlas.store import Store
def comment(fi, i):
    tok = hashlib.sha256((str(fi) + ":" + str(i)).encode()).hexdigest()
    return "// %08d %s %s" % (i, tok, tok[::-1])
root = Path(args["root"]); db = Path(args["db"])
files = int(args["files"]); per = int(args["per_file_bytes"])
root.mkdir(parents=True, exist_ok=True); db.parent.mkdir(parents=True, exist_ok=True)
t0 = time.time(); sizes = []; line_counts = []
for fi in range(files):
    path = root / ("big_%d.js" % fi)
    with open(path, "w", encoding="utf8", newline="") as fh:
        head = "function target_%04d(){\n" % fi
        fh.write(head); size = len(head.encode("utf8")); i = 0; lines = 1
        while size < per:
            line = comment(fi, i) + "\n"
            fh.write(line); size += len(line.encode("utf8")); i += 1; lines += 1
        fh.write("}\n"); size += 2; lines += 1
    sizes.append(size); line_counts.append(lines)
gen = time.time() - t0
free_before = None
try: free_before = shutil.disk_usage(str(db.parent)).free
except Exception: pass
t1 = time.time(); store = Store(db, root); out = store.publish_workspace()
conn = sqlite3.connect(str(db)); conn.execute("PRAGMA wal_checkpoint(TRUNCATE)"); conn.close()
build = time.time() - t1
rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
peak = rss / (1048576.0 if sys.platform == "darwin" else 1024.0)
db_files = {}
for p in sorted(db.parent.iterdir()):
    if p.is_file() and (p.name == db.name or p.name.startswith(db.name + "-")):
        db_files[p.name] = p.stat().st_size
free_after = None
try: free_after = shutil.disk_usage(str(db.parent)).free
except Exception: pass
print(json.dumps({"ok": True, "tier": args.get("tier"), "files": files,
                  "target_bytes": per * files, "actual_bytes": sum(sizes),
                  "bytes_per_file": sizes[0],
                  "all_file_bytes_equal": len(set(sizes)) == 1,
                  "lines_per_file": line_counts[0],
                  "all_line_counts_equal": len(set(line_counts)) == 1,
                  "stats": out["stats"], "gen_seconds": round(gen, 3),
                  "build_seconds": round(build, 3), "peak_mib": round(peak, 2),
                  "db_files": db_files, "db_bytes": db_files.get(db.name, 0),
                  "disk_free_before": free_before, "disk_free_after": free_after}))
'''


_VOLUME_READ_SCRIPT = r'''
import sys, json, time, zlib, sqlite3, resource, hashlib
from pathlib import Path
args = json.loads(sys.argv[1])
sys.path.insert(0, args["repo"])
from codeatlas.store import Store
from codeatlas import source_blocks
def comment(fi, i):
    tok = hashlib.sha256((str(fi) + ":" + str(i)).encode()).hexdigest()
    return "// %08d %s %s" % (i, tok, tok[::-1])
def rss_mib():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1048576.0 if sys.platform == "darwin" else 1024.0)
state = {"block_calls": 0, "blocks": set(), "block_payload_bytes": 0,
         "zlib_calls": 0, "zlib_bytes": 0}
def reset():
    state["block_calls"] = 0; state["blocks"] = set(); state["block_payload_bytes"] = 0
    state["zlib_calls"] = 0; state["zlib_bytes"] = 0
def snap():
    return {"block_calls": state["block_calls"], "unique_blocks": len(state["blocks"]),
            "block_payload_bytes": state["block_payload_bytes"],
            "zlib_calls": state["zlib_calls"], "zlib_bytes": state["zlib_bytes"]}
orig_block = source_blocks._block_bytes
def block_wrap(db, part, block, expected):
    state["block_calls"] += 1
    key = (part, block)
    if key not in state["blocks"]:
        state["blocks"].add(key)
        try:
            row = db.execute("SELECT length(payload) FROM ca_source_block WHERE part=? AND block=?",
                             (part, block)).fetchone()
            if row: state["block_payload_bytes"] += int(row[0])
        except Exception:
            pass
    return orig_block(db, part, block, expected)
source_blocks._block_bytes = block_wrap
orig_z = zlib.decompress
def z_wrap(*a, **k):
    value = orig_z(*a, **k); state["zlib_calls"] += 1; state["zlib_bytes"] += len(value)
    return value
zlib.decompress = z_wrap
out = {}
t = time.perf_counter(); ro = Store(args["db"], args["root"], read_only=True)
out["open_ms"] = round((time.perf_counter() - t) * 1000, 3)
out["baseline_mib"] = round(rss_mib(), 3)
files = int(args["files"]); total = int(args["lines_per_file"])
per_bytes = int(args["bytes_per_file"])
def expected_line(fi, line):
    if line == 1: return "function target_%04d(){" % fi
    if line == total: return "}"
    return comment(fi, line - 2)
expected_paths = sorted(["big_%d.js" % i for i in range(files)])
reset(); t = time.perf_counter(); paths = list(ro.iter_indexed_paths())
out["paths"] = {"ms": round((time.perf_counter() - t) * 1000, 3),
                "count": len(paths), "ok": paths == expected_paths, "blocks": snap(),
                "rss_mib": round(rss_mib(), 3)}
local_fi = int(args["local_file_index"]); local_path = "big_%d.js" % local_fi
mid = total // 2
reset(); t = time.perf_counter(); local = ro.read_indexed_lines(local_path, mid, mid + 4)
mid_ok = ([x["text"] for x in local["lines"]] ==
          [expected_line(local_fi, ln) for ln in range(mid, mid + 5)])
out["local_read"] = {"ms": round((time.perf_counter() - t) * 1000, 3),
                     "ok": bool(mid_ok and local.get("total_lines") == total),
                     "total_lines": local.get("total_lines"),
                     "line": mid, "blocks": snap(), "rss_mib": round(rss_mib(), 3)}
tail_start = total - 2
reset(); t = time.perf_counter(); tail = ro.read_indexed_lines(local_path, tail_start, total)
tail_ok = ([x["text"] for x in tail["lines"]] ==
           [expected_line(local_fi, ln) for ln in range(tail_start, total + 1)])
out["tail_read"] = {"ms": round((time.perf_counter() - t) * 1000, 3),
                    "ok": bool(tail_ok and tail.get("more") is False),
                    "blocks": snap(), "rss_mib": round(rss_mib(), 3)}
fn_id = "fn:big_%d.js:target_%04d" % (local_fi, local_fi)
reset(); t = time.perf_counter()
inspect_row = ro.query_indexed("inspect", fn_id, context_lines=3)["rows"][0]
context_blocks = snap()
context_ok = (bool(inspect_row.get("context"))
              and any(x.get("is_target") for x in inspect_row["context"]))
out["context_probe"] = {
    "ms": round((time.perf_counter() - t) * 1000, 3),
    "ok": bool(context_ok), "context_lines": len(inspect_row.get("context") or []),
    "blocks": context_blocks, "rss_mib": round(rss_mib(), 3),
}
def search_info(sr):
    return {"hits": [(h["path"], h["line"], h["match"]) for h in sr["hits"]],
            "complete": sr["complete"], "total": sr["total"],
            "examined_parts": sr["examined_parts"],
            "examined_lines": sr["examined_lines"],
            "decompressed_bytes": sr["decompressed_bytes"],
            "reason_codes": sr["reason_codes"]}
target = args["target_token"]
reset(); t = time.perf_counter(); sr = ro.search_indexed_text(target)
out["search_full"] = {"ms": round((time.perf_counter() - t) * 1000, 3),
                      "info": search_info(sr), "blocks": snap(),
                      "rss_mib": round(rss_mib(), 3)}
reset(); t = time.perf_counter()
sr2 = ro.search_indexed_text(target, scope="big_0.js")
out["search_scoped"] = {"ms": round((time.perf_counter() - t) * 1000, 3),
                        "info": search_info(sr2), "blocks": snap(),
                        "rss_mib": round(rss_mib(), 3)}
out["peak_mib"] = round(rss_mib(), 3)
out["incremental_mib"] = round(rss_mib() - out["baseline_mib"], 3)
out["total_source_bytes"] = files * per_bytes
print(json.dumps(out))
'''


_HOTSPOT_READ_SCRIPT = r'''
import sys, json, time, zlib, sqlite3, resource, hashlib
from pathlib import Path
args = json.loads(sys.argv[1])
sys.path.insert(0, args["repo"])
from codeatlas.store import Store
from codeatlas import source_blocks
def rss_mib():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1048576.0 if sys.platform == "darwin" else 1024.0)
state = {"block_calls": 0, "blocks": set(), "block_payload_bytes": 0,
         "zlib_calls": 0, "zlib_bytes": 0}
def reset():
    state["block_calls"] = 0; state["blocks"] = set(); state["block_payload_bytes"] = 0
    state["zlib_calls"] = 0; state["zlib_bytes"] = 0
def snap():
    return {"block_calls": state["block_calls"], "unique_blocks": len(state["blocks"]),
            "block_payload_bytes": state["block_payload_bytes"],
            "zlib_calls": state["zlib_calls"], "zlib_bytes": state["zlib_bytes"]}
orig_block = source_blocks._block_bytes
def block_wrap(db, part, block, expected):
    state["block_calls"] += 1
    key = (part, block)
    if key not in state["blocks"]:
        state["blocks"].add(key)
        try:
            row = db.execute("SELECT length(payload) FROM ca_source_block WHERE part=? AND block=?",
                             (part, block)).fetchone()
            if row: state["block_payload_bytes"] += int(row[0])
        except Exception:
            pass
    return orig_block(db, part, block, expected)
source_blocks._block_bytes = block_wrap
orig_z = zlib.decompress
def z_wrap(*a, **k):
    value = orig_z(*a, **k); state["zlib_calls"] += 1; state["zlib_bytes"] += len(value)
    return value
zlib.decompress = z_wrap
def norm(sr):
    keys = ("snapshot", "pattern", "mode", "scope", "case_sensitive", "hits",
            "limit", "offset", "more", "complete", "next_offset", "total",
            "examined_parts", "examined_lines", "reason_codes")
    return {k: sr.get(k) for k in keys}
path = args["path"]
out = {}
t = time.perf_counter(); ro = Store(args["db"], args["root"], read_only=True)
out["open_ms"] = round((time.perf_counter() - t) * 1000, 3)
out["baseline_mib"] = round(rss_mib(), 3)
with sqlite3.connect(args["db"]) as conn:
    out["total_blocks"] = conn.execute("SELECT count(*) FROM ca_source_block").fetchone()[0]
    out["source_ops"] = conn.execute("SELECT count(*) FROM ca_operation").fetchone()[0]
reset(); t = time.perf_counter(); first = ro.read_indexed_lines(path, 1, 1)
out["first"] = {"ms": round((time.perf_counter() - t) * 1000, 3),
                "text": first["lines"][0]["text"] if first["lines"] else None,
                "blocks": snap()}
reset(); t = time.perf_counter(); mid = ro.read_indexed_lines(path, args["mid_line"], args["mid_line"])
out["mid"] = {"ms": round((time.perf_counter() - t) * 1000, 3),
              "text": mid["lines"][0]["text"] if mid["lines"] else None,
              "blocks": snap()}
reset(); t = time.perf_counter()
hot = ro.read_indexed_lines(path, args["hot_line"], args["hot_line"], annotate=True)
ops = hot["lines"][0].get("operations") if hot["lines"] else []
out["annotated"] = {"ms": round((time.perf_counter() - t) * 1000, 3),
                    "text": hot["lines"][0]["text"] if hot["lines"] else None,
                    "operations": len(ops or []),
                    "operation_kinds": sorted({x.get("kind") for x in (ops or [])}),
                    "blocks": snap()}
reset(); t = time.perf_counter()
tail = ro.read_indexed_lines(path, args["tail_start"], args["total_lines"])
out["tail20"] = {"ms": round((time.perf_counter() - t) * 1000, 3),
                 "count": len(tail["lines"]),
                 "last_text": tail["lines"][-1]["text"] if tail["lines"] else None,
                 "more": tail["more"], "blocks": snap()}
reset(); t = time.perf_counter()
first_chunk = ro.read_indexed_lines(path, args["cross_line"], args["cross_line"])
chunks = [first_chunk["lines"][0]["text"]]
first_truncated = bool(first_chunk["lines"][0].get("truncated"))
next_cursor = first_chunk.get("next")
steps = 1
while next_cursor and steps < 16:
    part = ro.read_indexed_lines(path, next_cursor, args["cross_line"])
    chunks.append(part["lines"][0]["text"])
    next_cursor = part.get("next")
    steps += 1
joined = "".join(chunks).encode("utf8")
out["cross"] = {"ms": round((time.perf_counter() - t) * 1000, 3),
                "steps": steps, "first_truncated": first_truncated,
                "length": len(joined),
                "sha256": hashlib.sha256(joined).hexdigest(),
                "final_next": next_cursor, "blocks": snap(),
                "tail_text": chunks[-1][-32:] if chunks else ""}
reset(); t = time.perf_counter()
longhead = ro.read_indexed_lines(path, args["superlong_line"], args["superlong_line"])
item = longhead["lines"][0] if longhead["lines"] else {}
text_bytes = item.get("text", "").encode("utf8")
out["superlong_read"] = {"ms": round((time.perf_counter() - t) * 1000, 3),
                         "truncated": bool(item.get("truncated")),
                         "text_bytes": len(text_bytes),
                         "next": longhead.get("next"), "blocks": snap()}
searches = []
for pat, mode in (("SUPERLONG_PREFIX", "literal"), ("SUPERLONG_END", "literal"),
                  (r"SUPERLONG_(?:PREFIX|END)", "regex"),
                  ("TAIL_MARKER", "literal"), (r"TAIL_MARKER$", "regex"),
                  ("CROSS_BLOCK_TOKEN_END", "literal")):
    reset(); t = time.perf_counter()
    sr = ro.search_indexed_text(pat, mode=mode, limit=100)
    searches.append({"pattern": pat, "mode": mode,
                     "ms": round((time.perf_counter() - t) * 1000, 3),
                     "result": norm(sr), "blocks": snap()})
out["searches"] = searches
out["peak_mib"] = round(rss_mib(), 3)
out["incremental_mib"] = round(rss_mib() - out["baseline_mib"], 3)
print(json.dumps(out))
'''


def _write_responder(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf8")


def _volume_tiers():
    return [
        {"label": "16mib", "total": 16 * 1024 * 1024, "files": 4,
         "per_file": 4 * 1024 * 1024, "build_timeout": 120},
        {"label": "128mib", "total": 128 * 1024 * 1024, "files": 16,
         "per_file": 8 * 1024 * 1024, "build_timeout": 180},
        {"label": "1gib", "total": 1024 * 1024 * 1024, "files": 128,
         "per_file": 8 * 1024 * 1024, "build_timeout": 300},
    ]


def _section_volume(rec, base):
    build_script = base / "helpers" / "g4_volume_build.py"
    read_script = base / "helpers" / "g4_volume_read.py"
    _write_responder(build_script, _VOLUME_BUILD_SCRIPT)
    _write_responder(read_script, _VOLUME_READ_SCRIPT)
    tier_results = {}
    for tier in _volume_tiers():
        label = tier["label"]
        needed = tier["total"] * 2 + 512 * 1024 * 1024
        free = _disk_free_bytes(base)
        if free is not None and free < needed:
            _check(rec, f"G4-volume-build-{label}", False,
                   expected=f"sufficient disk for {label}",
                   actual={"disk_free": free, "needed": needed},
                   status="BLOCKED",
                   blocked_reason="insufficient disk for volume tier")
            continue
        tier_root = base / f"volume-{label}"
        ws = tier_root / "ws"
        db = tier_root / "db" / "atlas.sqlite3"
        build_args = {"repo": str(ROOT), "root": str(ws), "db": str(db),
                      "files": tier["files"], "per_file_bytes": tier["per_file"],
                      "tier": label}
        started = time.perf_counter()
        build_runs = _run([sys.executable, "-B", str(build_script),
                           json.dumps(build_args)], timeout=tier["build_timeout"])
        build_wall = round(time.perf_counter() - started, 3)
        build_data = build_runs["json"][-1] if build_runs["json"] else {}
        build_ok = (build_runs["returncode"] == 0 and build_data.get("ok") is True
                    and build_data.get("files") == tier["files"]
                    and build_data.get("all_file_bytes_equal") is True
                    and build_data.get("all_line_counts_equal") is True
                    and (build_data.get("stats") or {}).get("files") == tier["files"]
                    and (build_data.get("stats") or {}).get("functions") == tier["files"])
        build_record = {
            "kind": f"volume_build_{label}", "gate": GATE, "tier": label,
            "mode": "real_build_with_parser", "seconds": build_wall,
            "returncode": build_runs["returncode"], "data": build_data,
            "stderr_tail": build_runs["stderr"][-500:],
            "command": build_runs["command"],
            "density": {
                "functions_per_mib": round(
                    (build_data.get("stats") or {}).get("functions", 0) /
                    max(1.0, build_data.get("actual_bytes", 1) / 1048576.0), 4),
                "operations_per_mib": round(
                    (build_data.get("stats") or {}).get("operations", 0) /
                    max(1.0, build_data.get("actual_bytes", 1) / 1048576.0), 4),
                "note": "large-source tiers hold one target function per partition and zero operations; density is reported separately from the 20k/50k matrix",
            },
        }
        rec.perf.append(build_record)
        _check(rec, f"G4-volume-build-{label}", build_ok,
               expected=f"{label} corpus built on disk with declaration density recorded",
               actual={"returncode": build_runs["returncode"],
                       "files": build_data.get("files"),
                       "actual_bytes": build_data.get("actual_bytes"),
                       "stats": build_data.get("stats"),
                       "peak_mib": build_data.get("peak_mib"),
                       "db_bytes": build_data.get("db_bytes"),
                       "seconds": build_data.get("build_seconds"),
                       "density": build_record["density"]})
        if not build_ok:
            shutil.rmtree(tier_root, ignore_errors=True)
            continue

        target_line = 500
        target_token = hashlib.sha256(b"0:498").hexdigest()
        read_args = {
            "repo": str(ROOT), "db": str(db), "root": str(ws),
            "files": tier["files"], "lines_per_file": build_data["lines_per_file"],
            "bytes_per_file": build_data["bytes_per_file"],
            "local_file_index": tier["files"] // 2,
            "target_token": target_token,
        }
        read_runs = _run([sys.executable, "-B", str(read_script),
                          json.dumps(read_args)], timeout=180)
        read_data = read_runs["json"][-1] if read_runs["json"] else {}
        rec.perf.append({
            "kind": f"volume_read_{label}", "gate": GATE, "tier": label,
            "mode": "independent_read_subprocess",
            "returncode": read_runs["returncode"],
            "seconds": read_runs["seconds"], "data": read_data,
            "stderr_tail": read_runs["stderr"][-500:],
            "command": read_runs["command"],
            "system_cache_cleared": False,
        })
        expected_total = build_data["actual_bytes"]
        paths = read_data.get("paths") or {}
        local = read_data.get("local_read") or {}
        tail = read_data.get("tail_read") or {}
        full = read_data.get("search_full") or {}
        scoped = read_data.get("search_scoped") or {}
        full_info = full.get("info") or {}
        scoped_info = scoped.get("info") or {}
        read_ok = (
            read_runs["returncode"] == 0 and read_data.get("peak_mib", 1e9) < 200
            and paths.get("ok") is True and paths.get("count") == tier["files"]
            and (paths.get("blocks") or {}).get("zlib_calls") == 0
            and (paths.get("blocks") or {}).get("block_calls") == 0
            and local.get("ok") is True
            and (local.get("blocks") or {}).get("unique_blocks", 999) <= 8
            and (local.get("blocks") or {}).get("block_payload_bytes", 1e18) < 2 * 1048576
            and tail.get("ok") is True
            and (tail.get("blocks") or {}).get("unique_blocks", 999) <= 8
            and (read_data.get("context_probe") or {}).get("ok") is True
            and (read_data.get("context_probe") or {}).get("blocks", {}).get("block_calls", 999)
            == (read_data.get("context_probe") or {}).get("blocks", {}).get("unique_blocks", -1)
            and (read_data.get("context_probe") or {}).get("blocks", {}).get("unique_blocks", 999) <= 2
            and (read_data.get("context_probe") or {}).get("blocks", {}).get("block_payload_bytes", 1e18) < 1048576
        )
        _check(rec, f"G4-volume-read-{label}", read_ok,
               expected="read peak<200MiB; path enum decodes 0; local/tail reads touch few blocks",
               actual={"returncode": read_runs["returncode"],
                       "peak_mib": read_data.get("peak_mib"),
                       "baseline_mib": read_data.get("baseline_mib"),
                       "incremental_mib": read_data.get("incremental_mib"),
                       "paths": paths, "local_read": local, "tail_read": tail,
                       "context_probe": read_data.get("context_probe"),
                       "stderr_tail": read_runs["stderr"][-300:]})
        full_hits = full_info.get("hits") or []
        scoped_hits = scoped_info.get("hits") or []
        search_ok = (
            full_info.get("complete") is True and full_info.get("total") == 1
            and full_hits == [["big_0.js", target_line, target_token]]
            and full_info.get("examined_parts") == tier["files"]
            and full_info.get("examined_lines") == tier["files"] * build_data["lines_per_file"]
            and full_info.get("decompressed_bytes") == expected_total
            and scoped_info.get("complete") is True and scoped_info.get("total") == 1
            and scoped_hits == [["big_0.js", target_line, target_token]]
            and scoped_info.get("examined_parts") == 1
            and scoped_info.get("decompressed_bytes") == build_data["bytes_per_file"]
            and not full_info.get("reason_codes") and not scoped_info.get("reason_codes")
        )
        _check(rec, f"G4-volume-search-{label}", search_ok,
               expected="selective literal finds exactly one hit across all partitions; scoped search examines one partition",
               actual={"full": full, "scoped": scoped,
                       "expected_hit": ["big_0.js", target_line, target_token],
                       "source_bytes": expected_total})
        tier_results[label] = {"build": build_data, "read": read_data}
        # Clean the multi-hundred-MiB tier before building the next one.
        shutil.rmtree(tier_root, ignore_errors=True)

    r128 = (tier_results.get("128mib") or {}).get("read") or {}
    r1g = (tier_results.get("1gib") or {}).get("read") or {}
    if r128 and r1g:
        extra = round((r1g.get("peak_mib") or 0) - (r128.get("peak_mib") or 0), 3)
        _check(rec, "G4-volume-extra-cache-1g-vs-128m",
               extra <= 32 and r1g.get("peak_mib", 1e9) < 200,
               expected="1 GiB read process adds <=32 MiB resident source cache over 128 MiB",
               actual={"peak_128mib": r128.get("peak_mib"),
                       "peak_1gib": r1g.get("peak_mib"),
                       "extra_mib": extra,
                       "incremental_128mib": r128.get("incremental_mib"),
                       "incremental_1gib": r1g.get("incremental_mib"),
                       "baseline_128mib": r128.get("baseline_mib"),
                       "baseline_1gib": r1g.get("baseline_mib")})
    else:
        _check(rec, "G4-volume-extra-cache-1g-vs-128m", False,
               expected="128 MiB and 1 GiB read measurements available",
               actual={"128mib": bool(r128), "1gib": bool(r1g)},
               status="BLOCKED",
               blocked_reason="volume tier missing")


def _hotspot_lines():
    lines = ["function hot(){"]
    lines.extend(f"  sink({i});" for i in range(2100))
    lines.extend(["}", "// marker after function"])
    size = sum(len(line.encode("utf8")) + 1 for line in lines)
    i = 0
    while size < 24 * 1024 * 1024:
        tok = hashlib.sha256(f"h{i}".encode()).hexdigest()
        line = f"// {i:07d} {tok} {tok[::-1]}"
        lines.append(line)
        size += len(line.encode("utf8")) + 1
        i += 1
    cross_line = len(lines) + 1
    lines.append("// CROSS_START " + "a" * (200 * 1024) + " CROSS_BLOCK_TOKEN_END")
    superlong_line = len(lines) + 1
    lines.append("// SUPERLONG_PREFIX " + "b" * (8 * 1024 * 1024 + 400000) +
                 " SUPERLONG_END")
    for j in range(1, 21):
        lines.append(f"// tail line {j:02d}")
    lines.append("// TAIL_MARKER")
    return lines, cross_line, superlong_line


def _section_large_file(rec, base):
    from codeatlas.store import Store
    lines, cross_line, superlong_line = _hotspot_lines()
    text = "\n".join(lines) + "\n"
    total_lines = len(lines)
    root = base / "hotspot-ws"
    db = base / "hotspot-db" / "atlas.sqlite3"
    root.mkdir(parents=True, exist_ok=True)
    db.parent.mkdir(parents=True, exist_ok=True)
    (root / "hotspot.js").write_text(text, encoding="utf8")
    t0 = time.perf_counter()
    store = Store(db, root)
    out = store.publish_workspace(allow_partial=True)
    build_ms = round((time.perf_counter() - t0) * 1000, 3)
    stats = out["stats"]
    hotspot_files = {"hotspot.js": {"lines": list(lines), "content": text}}
    read_script = base / "helpers" / "g4_hotspot_read.py"
    _write_responder(read_script, _HOTSPOT_READ_SCRIPT)
    read_args = {
        "repo": str(ROOT), "db": str(db), "root": str(root),
        "path": "hotspot.js", "total_lines": total_lines,
        "mid_line": 1000, "hot_line": 2002,
        "tail_start": total_lines - 19,
        "cross_line": cross_line, "superlong_line": superlong_line,
    }
    read_runs = _run([sys.executable, "-B", str(read_script),
                      json.dumps(read_args)], timeout=120)
    data = read_runs["json"][-1] if read_runs["json"] else {}
    rec.perf.append({
        "kind": "large_file_32mib", "gate": GATE,
        "file_bytes": len(text.encode("utf8")), "total_lines": total_lines,
        "cross_line": cross_line, "superlong_line": superlong_line,
        "build_ms": build_ms, "stats": stats,
        "returncode": read_runs["returncode"], "read_seconds": read_runs["seconds"],
        "read": data, "stderr_tail": read_runs["stderr"][-500:],
        "command": read_runs["command"],
        "system_cache_cleared": False,
    })
    first = data.get("first") or {}
    mid = data.get("mid") or {}
    annotated = data.get("annotated") or {}
    tail20 = data.get("tail20") or {}
    cross = data.get("cross") or {}
    longread = data.get("superlong_read") or {}
    expected_cross_sha = hashlib.sha256(
        lines[cross_line - 1].encode("utf8")).hexdigest()
    read_path_ok = (
        read_runs["returncode"] == 0
        and data.get("source_ops", 0) > 2000
        and data.get("total_blocks", 0) > 100
        and first.get("text") == "function hot(){"
        and mid.get("text") == "  sink(998);"
        and annotated.get("text") == "  sink(2000);"
        and annotated.get("operations", 0) > 0
        and "call" in (annotated.get("operation_kinds") or [])
        and tail20.get("last_text") == "// TAIL_MARKER"
        and tail20.get("count") == 20
        and (tail20.get("blocks") or {}).get("unique_blocks", 999) <= 8
        and (tail20.get("blocks") or {}).get("block_payload_bytes", 1e18) < 2 * 1048576
        and cross.get("first_truncated") is True
        and cross.get("steps", 0) >= 4
        and cross.get("length") == len(lines[cross_line - 1].encode("utf8"))
        and cross.get("sha256") == expected_cross_sha
        and cross.get("tail_text", "").endswith("CROSS_BLOCK_TOKEN_END")
        and (cross.get("blocks") or {}).get("block_payload_bytes", 1e18) < 4 * 1048576
        and longread.get("truncated") is True
        and longread.get("text_bytes", 1e9) <= 65536
        and isinstance(longread.get("next"), dict)
        and data.get("peak_mib", 1e9) < 200
    )
    _check(rec, "G4-large-32mib-read-path", read_path_ok,
           expected="32MiB: first/mid/tail/annotated>2000, tail20 bounded, cross-block cursor intact, superlong first chunk truncated",
           actual={"file_bytes": len(text.encode("utf8")),
                   "source_ops": data.get("source_ops"),
                   "total_blocks": data.get("total_blocks"),
                   "first": first, "mid": mid, "annotated": annotated,
                   "tail20": tail20, "cross": cross,
                   "superlong_read": longread,
                   "peak_mib": data.get("peak_mib")})

    # Product searches on the hotspot file compared with the independent scan.
    search_cases = []
    search_ok = True
    search_details = []
    for idx, item in enumerate(data.get("searches") or []):
        pattern = item.get("pattern")
        mode = item.get("mode")
        expected = _expected_search(hotspot_files, pattern, mode, "", 100, 0,
                                    out["snapshot_id"],
                                    line_limit_bytes=8 * 1024 * 1024)
        actual = item.get("result")
        search_details.append({"pattern": pattern, "mode": mode,
                               "complete": (actual or {}).get("complete"),
                               "reasons": (actual or {}).get("reason_codes"),
                               "hits": len((actual or {}).get("hits") or [])})
        if expected != actual:
            search_ok = False
            search_cases.append((pattern, mode, "mismatch",
                                 sorted(k for k in expected if expected.get(k) !=
                                        (actual or {}).get(k))))
        else:
            rec.case(GATE, "text", "search",
                     f"search-hotspot#{idx:02d} {mode} {pattern!r}",
                     expected, actual, tp=len(expected["hits"]), fp=0, fn=0,
                     status="PASS",
                     evidence={"file": "hotspot.js", "line_limit": 8 * 1024 * 1024},
                     location={"pattern": pattern, "mode": mode})
    by_pattern = {(x["pattern"], x["mode"]): x["result"]
                  for x in (data.get("searches") or []) if x.get("result")}
    prefix = by_pattern.get(("SUPERLONG_PREFIX", "literal")) or {}
    end = by_pattern.get(("SUPERLONG_END", "literal")) or {}
    regex = by_pattern.get((r"SUPERLONG_(?:PREFIX|END)", "regex")) or {}
    tail_marker = by_pattern.get(("TAIL_MARKER", "literal")) or {}
    reason_ok = (
        prefix.get("complete") is False
        and prefix.get("hits")
        and prefix["hits"][0].get("line_truncated") is True
        and end.get("complete") is False and not end.get("hits")
        and end.get("reason_codes") == ["line_too_long"]
        and regex.get("complete") is False and regex.get("hits")
        and tail_marker.get("hits")
    )
    _check(rec, "G4-large-32mib-superlong",
           search_ok and reason_ok,
           expected="superlong regex/literal visibly incomplete; prefix hit truncated; end token not found; tail marker still found",
           actual={"searches": search_details,
                   "cases": search_cases,
                   "prefix_complete": prefix.get("complete"),
                   "end_reasons": end.get("reason_codes")})


# ---------------------------------------------------------------------------
# G4.6 Multi-version isolation, reuse and interrupted publication
# ---------------------------------------------------------------------------

def _mv_initial_files():
    return {
        "mod.js": "// tag v0\nexport function shared(){ return 1; }\n",
        "use.js": "import { shared } from './mod.js';\nfunction run(){ return shared(); }\n",
        "use2.js": "import { shared } from './mod.js';\nfunction run2(){ return shared(); }\n",
        "other.js": "// other v0\nfunction other(){ return 10; }\n",
        "extra.js": "function extra(){ return 99; }\n",
        "a.cs": "class A { int hp; void Hit(int d){ if(d>0) hp=d; } }\n",
        "b.cs": "class B { int hp; void Hit(int d){ hp=d; } }\n",
        "pkg/sub.js": "function sub(){ return 1; }\n",
    }


def _mv_versions():
    v0 = _mv_initial_files()
    versions = [("v0-initial", dict(v0))]
    versions.append(("v1-empty-change", dict(v0)))
    v2 = dict(v0)
    v2["other.js"] = "// other v2\nfunction other(){ return 11; }\n"
    versions.append(("v2-one-percent-change", v2))
    v3 = dict(v2)
    v3.pop("extra.js")
    versions.append(("v3-delete-file", v3))
    v4 = dict(v3)
    v4.pop("other.js")
    v4["pkg/other.js"] = v3["other.js"]
    versions.append(("v4-rename-file", v4))
    v5 = dict(v4)
    v5["mod.js"] = "// tag v0\nfunction shared(){ return 1; }\n"
    versions.append(("v5-export-disappears", v5))
    v6 = dict(v5)
    v6["mod.js"] = v0["mod.js"]
    versions.append(("v6-export-restored", v6))
    v7 = dict(v6)
    v7["a.cs"] = "class A { int hp; int mp; void Hit(int d){ if(d>0) hp=d; } }\n"
    versions.append(("v7-field-added", v7))
    v8 = dict(v7)
    v8["same.js"] = "function shared(){ return 7; }\n"
    versions.append(("v8-same-name-added", v8))
    v9 = dict(v8)
    v9["mod.js"] = "// tag v9\nexport function shared(){ return 2; }\n"
    versions.append(("v9-target-body-changed", v9))
    versions.append(("v10-restore-v0", dict(v0)))
    return versions


def _snapshot_projection(store, sid):
    from codeatlas import partitions
    with store.read() as db:
        sid_key = partitions.lookup(db, sid)
        nodes = db.execute(
            "SELECT ps.value,n.line,n.col,i.value,nm.value,q.value,k.value,"
            "COALESCE(ow.value,''),COALESCE(lg.value,''),COALESCE(sumr.value,'') "
            "FROM ca_files f JOIN ca_partition p ON p.id=f.part "
            "JOIN ca_string ps ON ps.id=p.path JOIN ca_node n ON n.part=f.part "
            "JOIN ca_string i ON i.id=n.id JOIN ca_string nm ON nm.id=n.name "
            "JOIN ca_string q ON q.id=n.qualified JOIN ca_string k ON k.id=n.kind "
            "LEFT JOIN ca_string ow ON ow.id=n.owner LEFT JOIN ca_string lg ON lg.id=n.lang "
            "LEFT JOIN ca_string sumr ON sumr.id=n.summary "
            "WHERE f.sid=? ORDER BY ps.value,n.line,n.col,i.value", (sid_key,)).fetchall()
        ops = db.execute(
            "SELECT ps.value,o.line,o.col,i.value,c.value,k.value,sh.value,sl.value,"
            "COALESCE(lb.value,''),COALESCE(g.value,''),COALESCE(st.value,'') "
            "FROM ca_files f JOIN ca_partition p ON p.id=f.part "
            "JOIN ca_string ps ON ps.id=p.path JOIN ca_operation o ON o.part=f.part "
            "JOIN ca_string i ON i.id=o.id JOIN ca_string c ON c.id=o.caller "
            "JOIN ca_string k ON k.id=o.kind JOIN ca_string sh ON sh.id=o.shape "
            "JOIN ca_string sl ON sl.id=o.slots LEFT JOIN ca_string lb ON lb.id=o.label "
            "LEFT JOIN ca_string g ON g.id=o.guards LEFT JOIN ca_string st ON st.id=o.strength "
            "WHERE f.sid=? ORDER BY ps.value,o.line,o.col,i.value", (sid_key,)).fetchall()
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


def _coverage_projection(store, sid):
    cov = store.index_coverage(snapshot_id=sid, limit=100)
    rows = []
    for row in cov.get("rows") or []:
        rows.append({k: row.get(k) for k in
                     ("path", "language", "state", "parser", "parser_version",
                      "counts", "gaps", "more_gaps", "reason_codes")})
    return {"status": cov.get("status"), "summary": cov.get("summary"),
            "rows": rows, "inventory_complete": cov.get("inventory_complete"),
            "pruned_roots": cov.get("pruned_roots")}


def _normalize_query_result(value):
    if not isinstance(value, dict):
        return value
    result = dict(value)
    result.pop("snapshot", None)
    rows = result.get("rows")
    if isinstance(rows, list):
        normalized_rows = []
        for row in rows:
            if not isinstance(row, dict):
                normalized_rows.append(row)
                continue
            item = dict(row)
            for key in ("operations", "edges", "peers"):
                if isinstance(item.get(key), list):
                    item[key] = sorted(
                        item[key], key=lambda x: str((x or {}).get("id", "")))
            for key in ("context",):
                if isinstance(item.get(key), list):
                    item[key] = sorted(
                        item[key], key=lambda x: (x or {}).get("line", 0))
            for key in ("paired_functions", "left_only_functions",
                        "right_only_functions"):
                if isinstance(item.get(key), list):
                    item[key] = sorted(
                        item[key], key=lambda x: str((x or {}).get("id", "")))
            normalized_rows.append(item)
        result["rows"] = sorted(normalized_rows,
                                key=lambda r: str((r or {}).get("id", "")))
    return result


def _query_projection(store, sid):
    queries = [
        ("locate-shared", "locate", "shared", {}),
        ("locate-run", "locate", "run", {}),
        ("inspect-shared", "inspect", "fn:mod.js:shared", {}),
        ("trace-run", "trace", "fn:use.js:run", {}),
        ("compare-functions", "compare", "fn:mod.js:shared",
         {"peer_target": "fn:use.js:run"}),
    ]
    out = {}
    for name, op, target, options in queries:
        try:
            value = store.query_indexed(op, target, snapshot_id=sid, **options)
        except Exception as exc:
            value = {"error": f"{type(exc).__name__}: {str(exc)[:200]}"}
        out[name] = _normalize_query_result(value)
    return out


def _full_view(store, sid):
    return {
        "sql": _snapshot_projection(store, sid),
        "coverage": _coverage_projection(store, sid),
        "queries": _query_projection(store, sid),
    }


def _view_digest(view):
    payload = json.dumps(view, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf8")).hexdigest()


def _view_diff(expected, actual, prefix=""):
    diffs = []
    if type(expected) is not type(actual):
        return [prefix or "<root>"]
    if isinstance(expected, dict):
        for key in sorted(set(expected) | set(actual)):
            sub = f"{prefix}.{key}" if prefix else str(key)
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


def _mv_part_mapping(store, sid):
    from codeatlas import partitions
    with store.read() as db:
        sid_key = partitions.lookup(db, sid)
        rows = db.execute(
            "SELECT s.value, l.part FROM ca_path_lookup l JOIN ca_string s ON s.id=l.path "
            "WHERE l.sid=? ORDER BY s.value", (sid_key,)).fetchall()
    return {row[0]: row[1] for row in rows}


def _mv_all_part_ids(store):
    with store.read() as db:
        return {row[0] for row in db.execute("SELECT id FROM ca_partition").fetchall()}


def _sync_workspace(ws_root: Path, files):
    shutil.rmtree(ws_root, ignore_errors=True)
    ws_root.mkdir(parents=True, exist_ok=True)
    _write_files(ws_root, files)


def _section_multiversion(rec, base):
    from codeatlas.store import Store
    ws_root = base / "mv-ws"
    db = base / "mv-db" / "atlas.sqlite3"
    ws_root.mkdir(parents=True, exist_ok=True)
    db.parent.mkdir(parents=True, exist_ok=True)
    versions = _mv_versions()
    _sync_workspace(ws_root, versions[0][1])
    store = Store(db, ws_root)
    steps = []
    snapshot_ids = {}
    mappings = {}
    views = {}
    view_digests = {}
    per_version_files = {}
    key_parts = {}
    path_parts = {}
    fresh_equal = []
    reuse_mismatches = []
    export_evidence = {}
    interrupted = None

    def publish(label, files, index):
        _sync_workspace(ws_root, files)
        before_parts = _mv_all_part_ids(store)
        started = time.perf_counter()
        out = store.publish_workspace()
        ms = round((time.perf_counter() - started) * 1000.0, 3)
        sid = out["snapshot_id"]
        mapping = _mv_part_mapping(store, sid)
        expected_reused = sum(1 for part in mapping.values() if part in before_parts)
        recorded_reused = (out.get("rebuild") or {}).get("reused_partitions")
        if recorded_reused != expected_reused:
            reuse_mismatches.append({"label": label, "reported": recorded_reused,
                                     "accounted": expected_reused})
        view = _full_view(store, sid)
        # Fresh full build from the same workspace, in its own database.
        fresh_root = base / f"mv-fresh-{index}" / "ws"
        fresh_db = base / f"mv-fresh-{index}" / "db" / "atlas.sqlite3"
        _write_files(fresh_root, files)
        fresh_store = Store(fresh_db, fresh_root)
        fresh_out = fresh_store.publish_workspace()
        fresh_view = _full_view(fresh_store, fresh_out["snapshot_id"])
        diffs = _view_diff(view, fresh_view)
        fresh_equal.append({"label": label, "equal": not diffs, "diff": diffs[:10]})
        shutil.rmtree(fresh_root.parent, ignore_errors=True)
        # Reuse invariants keyed by path + source + per-path SQL projection.
        per_path = {}
        for section in ("nodes", "operations", "edges"):
            for row in view["sql"][section]:
                path = row[0]
                per_path.setdefault(path, {"nodes": [], "operations": [], "edges": []})
                per_path[path][section].append(list(row))
        version_keys = {}
        for path, part in mapping.items():
            content = files.get(path)
            source_bytes = content.encode("utf8") if isinstance(content, str) else (content or b"")
            path_proj = per_path.get(path, {"nodes": [], "operations": [], "edges": []})
            key = (path, hashlib.sha256(source_bytes).hexdigest(),
                   hashlib.sha256(json.dumps(path_proj, ensure_ascii=False,
                                             sort_keys=True, separators=(",", ":"))
                                  .encode("utf8")).hexdigest())
            version_keys[path] = key
            if key in key_parts:
                if part not in key_parts[key]:
                    reuse_mismatches.append({
                        "label": label, "path": path,
                        "reason": "same source+binding projection got a different partition",
                        "part": part, "previous": sorted(key_parts[key])[:4]})
            else:
                if part in path_parts.get(path, set()):
                    reuse_mismatches.append({
                        "label": label, "path": path,
                        "reason": "changed source/binding projection reused an old partition",
                        "part": part})
            key_parts.setdefault(key, set()).add(part)
            path_parts.setdefault(path, set()).add(part)
        snapshot_ids[label] = sid
        mappings[label] = mapping
        views[label] = view
        view_digests[label] = _view_digest(view)
        per_version_files[label] = dict(files)
        step = {"index": index, "label": label, "snapshot_id": sid,
                "build_ms": ms, "reused_partitions": recorded_reused,
                "reused_expected": expected_reused,
                "paths": len(mapping), "rebuild": out.get("rebuild"),
                "stats": out.get("stats"), "view_digest": view_digests[label],
                "fresh_equal": not diffs, "fresh_diff": diffs[:8]}
        steps.append(step)
        return sid, view, mapping, out

    for index, (label, files) in enumerate(versions):
        if label == "v5-export-disappears":
            # Interrupt this exact publication first; the pointer must not move.
            _sync_workspace(ws_root, files)
            pointer_before = store.current_snapshot_id()
            count_before = None
            with store.read() as conn:
                count_before = conn.execute("SELECT count(*) FROM snapshots").fetchone()[0]
            error_text = None
            with patch("codeatlas.coverage.persist_coverage",
                       side_effect=RuntimeError("simulated publish interrupt")):
                try:
                    store.publish_workspace()
                except RuntimeError as exc:
                    error_text = str(exc)
            pointer_after = store.current_snapshot_id()
            with store.read() as conn:
                count_after = conn.execute("SELECT count(*) FROM snapshots").fetchone()[0]
            old_view_after = _full_view(store, pointer_before)
            old_view_before = views.get("v4-rename-file")
            interrupted = {
                "pointer_before": pointer_before, "pointer_after": pointer_after,
                "count_before": count_before, "count_after": count_after,
                "error": error_text,
                "old_view_stable": old_view_after == old_view_before,
                "retry_ok": False,
            }
            rec.perf.append({"kind": "multiversion_interrupt", "gate": GATE,
                             **interrupted})
        sid, view, mapping, out = publish(label, files, index)
        if label == "v5-export-disappears" and interrupted is not None:
            interrupted["retry_ok"] = True
            rec.perf.append({"kind": "multiversion_interrupt_retry", "gate": GATE,
                             "label": label, "snapshot_id": sid,
                             "pointer": store.current_snapshot_id()})
        rec.perf.append({"kind": "multiversion_step", "gate": GATE,
                         "index": index, "label": label,
                         "snapshot_id": sid,
                         "build_ms": steps[-1]["build_ms"],
                         "reused_partitions": steps[-1]["reused_partitions"],
                         "reused_expected": steps[-1]["reused_expected"],
                         "paths": len(mapping),
                         "stats": out.get("stats"),
                         "fresh_equal": steps[-1]["fresh_equal"],
                         "view_digest": view_digests[label]})

    # Empty change and restore-from-v0 reuse checks.
    v1_label = "v1-empty-change"
    v0_label = "v0-initial"
    v10_label = "v10-restore-v0"
    v1_step = next((x for x in steps if x["label"] == v1_label), {})
    v1_reuse_ok = bool(
        v1_step and v1_step["reused_partitions"] == v1_step["paths"] ==
        v1_step["reused_expected"] and mappings.get(v1_label) == mappings.get(v0_label))
    v10_mapping = mappings.get(v10_label) or {}
    v0_mapping = mappings.get(v0_label) or {}
    restore_ok = bool(v10_mapping) and v10_mapping == v0_mapping
    # Export disappearance removes the resolved edge; restoring reuses the old
    # caller partitions.
    v4_view, v5_view, v6_view = (views.get("v4-rename-file"),
                                 views.get("v5-export-disappears"),
                                 views.get("v6-export-restored"))
    def caller_edges(view, path):
        return [row for row in (view or {}).get("sql", {}).get("edges", [])
                if row[0] == path]
    export_removed = bool(
        v4_view and v5_view
        and caller_edges(v4_view, "use.js") != caller_edges(v5_view, "use.js")
        and not any(row[2] == "fn:mod.js:shared"
                    for row in caller_edges(v5_view, "use.js")))
    v6_restored = bool(
        v6_view and caller_edges(v6_view, "use.js") == caller_edges(v4_view, "use.js")
        and mappings.get("v6-export-restored", {}).get("use.js")
        == mappings.get("v4-rename-file", {}).get("use.js")
        and mappings.get("v6-export-restored", {}).get("use2.js")
        == mappings.get("v4-rename-file", {}).get("use2.js"))
    export_evidence = {
        "v4_use_edges": len(caller_edges(v4_view, "use.js")),
        "v5_use_edges": len(caller_edges(v5_view, "use.js")),
        "v6_use_edges": len(caller_edges(v6_view, "use.js")),
        "removed": export_removed, "restored_and_reused": v6_restored,
    }

    # Historic snapshots must keep reading their own content and search scope.
    cross_read_bad = []
    for label, sid in snapshot_ids.items():
        files = per_version_files[label]
        try:
            res = store.read_indexed_lines("mod.js", 1, 3, snapshot_id=sid)
            got = "\n".join(item["text"] for item in res["lines"]) + "\n"
            if got != files["mod.js"]:
                cross_read_bad.append({"label": label, "path": "mod.js",
                                       "reason": "content mismatch"})
        except Exception as exc:
            cross_read_bad.append({"label": label, "path": "mod.js",
                                   "error": f"{type(exc).__name__}: {exc}"})
        for old_path, new_path in (("extra.js", None), ("other.js", "pkg/other.js")):
            present = old_path in files
            lookup_path = old_path if present else (new_path if new_path in files else None)
            if lookup_path is None:
                continue
            try:
                rr = store.read_indexed_lines(lookup_path, 1, 20, snapshot_id=sid)
                got = "\n".join(item["text"] for item in rr["lines"]) + "\n"
                if got != files[lookup_path]:
                    cross_read_bad.append({"label": label, "path": lookup_path,
                                           "reason": "content mismatch"})
            except Exception as exc:
                cross_read_bad.append({"label": label, "path": lookup_path,
                                       "error": f"{type(exc).__name__}: {exc}"})
        found = store.search_indexed_text("tag v9", snapshot_id=sid, limit=10)
        expected_hits = [("mod.js", 1)] if label == "v9-target-body-changed" else []
        got_hits = [(h["path"], h["line"]) for h in found["hits"]]
        if got_hits != expected_hits or found.get("complete") is not True:
            cross_read_bad.append({"label": label, "path": "search:tag v9",
                                   "expected": expected_hits, "actual": got_hits,
                                   "complete": found.get("complete")})
    interrupted_ok = bool(
        interrupted and interrupted.get("error") is not None
        and interrupted["pointer_before"] == interrupted["pointer_after"]
        and interrupted["count_before"] == interrupted["count_after"]
        and interrupted["old_view_stable"] and interrupted["retry_ok"])
    _check(rec, "G4-mv-version-count", len(steps) >= 10,
           expected=">=10 published versions of the same corpus",
           actual={"published": len(steps), "labels": [s["label"] for s in steps]})
    _check(rec, "G4-mv-fresh-projection", all(x["equal"] for x in fresh_equal),
           expected="incremental visible projection equals fresh full build at every version",
           actual={"versions": len(fresh_equal),
                   "mismatches": [x for x in fresh_equal if not x["equal"]]})
    _check(rec, "G4-mv-reuse-accounting", not reuse_mismatches,
           expected="reused partition accounting and same-key/same-partition rules hold",
           actual={"mismatches": reuse_mismatches[:10],
                   "steps": [{"label": s["label"], "reused": s["reused_partitions"],
                              "expected": s["reused_expected"], "paths": s["paths"]}
                             for s in steps]})
    _check(rec, "G4-mv-empty-change-reuse", v1_reuse_ok,
           expected="empty change reuses every partition and restores identical mapping",
           actual={"v1": v1_step, "mapping_equal": mappings.get(v1_label) == mappings.get(v0_label)})
    _check(rec, "G4-mv-restore-reuse-v0", restore_ok,
           expected="v10 restoring v0 content reuses the exact v0 partition ids",
           actual={"v0_paths": len(v0_mapping), "v10_paths": len(v10_mapping),
                   "equal": v10_mapping == v0_mapping})
    _check(rec, "G4-mv-export-change-visible", export_removed and v6_restored,
           expected="removing export removes caller edges; restoring reuses caller partitions",
           actual=export_evidence)
    _check(rec, "G4-mv-no-cross-read", not cross_read_bad,
           expected="each historical snapshot reads its own version and never newer content",
           actual={"checked_snapshots": len(snapshot_ids),
                   "mismatches": cross_read_bad[:10]})
    _check(rec, "G4-mv-interrupted-publish", interrupted_ok,
           expected="interrupted publish keeps pointer/count/old view and retry succeeds",
           actual=interrupted)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _section_system(rec, base):
    mem = _total_memory_bytes()
    disk = _disk_free_bytes(base)
    rec.perf.append({
        "kind": "system_resources", "gate": GATE,
        "platform": platform.platform(), "machine": platform.machine(),
        "python": sys.version.split()[0], "sqlite": sqlite3.sqlite_version,
        "cpu_count": os.cpu_count(), "total_memory_bytes": mem,
        "total_memory_mib": round(mem / 1048576.0, 1) if mem else None,
        "disk_free_bytes": disk,
        "disk_free_mib": round(disk / 1048576.0, 1) if disk else None,
        "os_file_cache_cleared": False,
        "note": "No OS file-cache drop was performed; all timing comparisons are same-machine observations. Each large read runs in its own subprocess with ru_maxrss.",
    })
    _check(rec, "G4-system-resources-recorded",
           mem is not None and disk is not None and disk > 0,
           expected="system memory and disk recorded; file cache not claimed cleared",
           actual={"total_memory_bytes": mem, "disk_free_bytes": disk,
                   "os_file_cache_cleared": False})


def _section_baseline_compare(rec, base):
    """Same-machine alternating baseline/current 20k benchmark (>=3 rounds each).

    The baseline commit is extracted read-only into a temporary directory; the
    frozen benchmark script is used unchanged.  Both sides run in fresh
    subprocesses with fresh databases.  System file cache is not claimed cleared.
    """
    baseline_commit = "388f870ceabc0f7896ea78deed51568ddf929218"
    baseline_root = base / "baseline-src"
    baseline_root.mkdir(parents=True, exist_ok=True)
    archive = subprocess.run(
        ["git", "archive", baseline_commit, "codeatlas", "scripts/benchmark_large_workspace.py"],
        cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
    if archive.returncode != 0:
        _check(rec, "G4-baseline-compare-rounds", False,
               expected="baseline archive extractable from git",
               actual={"returncode": archive.returncode,
                       "stderr": archive.stderr.decode("utf8", "replace")[-400:]})
        return
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        for member in tar.getmembers():
            target = (baseline_root / member.name).resolve()
            if baseline_root.resolve() not in target.parents and target != baseline_root.resolve():
                raise ValueError("unsafe path in baseline archive")
        tar.extractall(baseline_root)
    base_script = baseline_root / "scripts" / "benchmark_large_workspace.py"
    new_script = ROOT / "scripts" / "benchmark_large_workspace.py"
    if not base_script.is_file() or not new_script.is_file():
        _check(rec, "G4-baseline-compare-rounds", False,
               expected="benchmark script present in baseline and current trees",
               actual={"baseline_script": base_script.is_file(),
                       "current_script": new_script.is_file()})
        return
    order = ["base", "new"] * 3
    runs = []
    run_entries = []
    for idx, which in enumerate(order, 1):
        work = base / f"baseline-compare-{idx:02d}-{which}"
        work.mkdir(parents=True, exist_ok=True)
        db = work / "atlas.sqlite3"
        if which == "base":
            cmd = [sys.executable, "-B", str(base_script), "20001",
                   "--padding-kib", "0", "--indexed", "--db", str(db)]
            cwd = baseline_root
            env = {"PYTHONPATH": str(baseline_root)}
        else:
            cmd = [sys.executable, "-B", str(new_script), "20001",
                   "--padding-kib", "0", "--indexed", "--db", str(db)]
            cwd = ROOT
            env = None
        result = _run(cmd, cwd=cwd, timeout=180, env=env)
        stages = {}
        for item in result["json"]:
            if isinstance(item, dict) and item.get("stage"):
                stages[item["stage"]] = item
        after = _checkpoint_sizes(db) if db.is_file() else _db_file_sizes(db)
        build = stages.get("indexed_build") or {}
        query = stages.get("indexed_query") or {}
        seconds = ((build.get("seconds") or {}).get("build_and_publish")
                   if isinstance(build.get("seconds"), dict) else None)
        runs.append({
            "round": idx, "which": which, "returncode": result["returncode"],
            "timed_out": result["timed_out"], "command": result["command"],
            "seconds_process": result["seconds"], "build_seconds": seconds,
            "write_peak_mib": build.get("peak_mib"),
            "persistent_mib": after.get("persistent_mib"),
            "persistent_bytes": after.get("persistent_bytes"),
            "wal_bytes": after.get("wal_bytes"),
            "data": result["json"],
            "stderr_tail": result["stderr"][-800:],
        })
        run_entries.append({
            "kind": "baseline_compare_run", "gate": GATE, "round": idx,
            "which": which, "returncode": result["returncode"],
            "timed_out": result["timed_out"], "build_seconds": seconds,
            "write_peak_mib": build.get("peak_mib"),
            "persistent_mib": after.get("persistent_mib"),
            "persistent_bytes": after.get("persistent_bytes"),
            "wal_bytes": after.get("wal_bytes"),
            "data": result["json"], "command": result["command"],
            "db_files_after_checkpoint": after,
            "system_cache_cleared": False,
        })

    def _median(values):
        values = [float(v) for v in values if isinstance(v, (int, float))]
        if not values:
            return None
        return float(statistics.median(values))

    base_runs = [r for r in runs if r["which"] == "base"]
    new_runs = [r for r in runs if r["which"] == "new"]
    peaks_base = [r["write_peak_mib"] for r in base_runs]
    peaks_new = [r["write_peak_mib"] for r in new_runs]
    times_base = [r["build_seconds"] for r in base_runs]
    times_new = [r["build_seconds"] for r in new_runs]
    medians = {
        "write_peak_mib": {"base": _median(peaks_base), "new": _median(peaks_new)},
        "build_seconds": {"base": _median(times_base), "new": _median(times_new)},
    }
    ratios = {
        "write_peak_mib": (medians["write_peak_mib"]["new"] / medians["write_peak_mib"]["base"]
                           if medians["write_peak_mib"]["base"] else None),
        "build_seconds": (medians["build_seconds"]["new"] / medians["build_seconds"]["base"]
                          if medians["build_seconds"]["base"] else None),
    }
    expected_counts = (20001, 40002, 100005, 160008)
    def _counts_ok(run):
        builds = [x for x in run.get("data") or [] if x.get("stage") == "indexed_build"]
        if not builds:
            return False
        b = builds[0]
        return ((b.get("files"), b.get("functions"), b.get("operations"), b.get("relations"))
                == expected_counts)
    order_ok = (len(runs) == 6
                and [r["which"] for r in runs] == ["base", "new"] * 3
                and len(base_runs) == 3 and len(new_runs) == 3)
    rounds_ok = (order_ok
                 and all(r["returncode"] == 0 and not r["timed_out"] and _counts_ok(r)
                         and isinstance(r["write_peak_mib"], (int, float))
                         and isinstance(r["build_seconds"], (int, float))
                         and isinstance(r["persistent_mib"], (int, float))
                         for r in runs)
                 and all(r["persistent_mib"] < 80.0 for r in runs)
                 and all(r["write_peak_mib"] < 400.0 for r in runs))
    _check(rec, "G4-baseline-compare-rounds", rounds_ok,
           expected="3+ alternating base/new 20,001-file runs; exit 0; counts exact; DB<80MiB; peak<400MiB",
           actual={"order": [r["which"] for r in runs],
                   "runs": [{k: r[k] for k in ("round", "which", "returncode", "build_seconds",
                                               "write_peak_mib", "persistent_mib")}
                            for r in runs],
                   "counts_ok": all(_counts_ok(r) for r in runs)})
    peak_ok = (ratios["write_peak_mib"] is not None
               and ratios["write_peak_mib"] <= 1.25
               and medians["write_peak_mib"]["new"] < 400.0)
    _check(rec, "G4-baseline-compare-write-peak", peak_ok,
           expected="new median write peak <=1.25x same-machine baseline median; absolute <400 MiB",
           actual={"base_runs_mib": peaks_base, "new_runs_mib": peaks_new,
                   "base_median_mib": medians["write_peak_mib"]["base"],
                   "new_median_mib": medians["write_peak_mib"]["new"],
                   "ratio": ratios["write_peak_mib"], "max_ratio": 1.25})
    time_ok = (ratios["build_seconds"] is not None
               and ratios["build_seconds"] <= 1.25)
    _check(rec, "G4-baseline-compare-build-time", time_ok,
           expected="new median build time <=1.25x same-machine baseline median",
           actual={"base_runs_s": times_base, "new_runs_s": times_new,
                   "base_median_s": medians["build_seconds"]["base"],
                   "new_median_s": medians["build_seconds"]["new"],
                   "ratio": ratios["build_seconds"], "max_ratio": 1.25})
    consistency_ok = (rounds_ok
                      and all(len(r.get("data") or []) == 2 for r in runs)
                      and all(r.get("persistent_bytes") is not None for r in runs))
    _check(rec, "G4-baseline-compare-consistency", consistency_ok,
           expected="each run has two raw stages, DB sizes and no missing/duplicate rounds",
           actual={"rounds": len(runs), "raw_stage_counts": [len(r.get("data") or []) for r in runs],
                   "order_ok": order_ok})
    summary = {
        "kind": "baseline_compare_summary", "gate": GATE,
        "baseline_commit": baseline_commit, "rounds": len(runs),
        "order": [r["which"] for r in runs],
        "base_runs": [{k: r[k] for k in ("round", "write_peak_mib", "build_seconds", "persistent_mib")}
                      for r in base_runs],
        "new_runs": [{k: r[k] for k in ("round", "write_peak_mib", "build_seconds", "persistent_mib")}
                     for r in new_runs],
        "metrics": medians, "ratios": ratios,
        "thresholds": {"max_ratio": 1.25, "max_write_peak_mib": 400.0,
                       "max_persistent_mib": 80.0, "files": 20001,
                       "functions": 40002, "operations": 100005, "relations": 160008},
        "absolute_ok": rounds_ok, "write_peak_ok": peak_ok, "build_time_ok": time_ok,
        "passed": bool(rounds_ok and peak_ok and time_ok and consistency_ok),
        "system_cache_cleared": False,
        "note": ("Independent subprocesses, fresh DBs, default Python, original benchmark script, "
                 "system file cache not cleared; medians across three runs per side."),
    }
    rec.perf.extend(run_entries)
    rec.perf.append(summary)


def run_g4(rec):
    """Run every G4 acceptance section and record checks/plans/cases/perf.

    The function deliberately catches section exceptions and still runs the
    remaining independent sections so a gate report is always produced.
    """
    import traceback

    started = time.perf_counter()
    base = Path(tempfile.mkdtemp(prefix="backend-g4-"))
    try:
        _section_system(rec, base)
        corpus = None
        try:
            corpus = _build_query_corpus(base)
        except Exception as exc:
            traceback.print_exc()
            _check(rec, "G4-query-corpus-exception", False,
                   expected="synthetic query corpus builds",
                   actual=f"{type(exc).__name__}: {str(exc)[:300]}")
        section_runs = []
        if corpus is not None:
            section_runs.append(("plans", lambda: _section_plans(rec, corpus, base)))
            section_runs.append(("hooks", lambda: _section_hooks(rec, corpus, base)))
        section_runs.extend([
            ("search", lambda: _section_search(rec, base)),
            ("perf", lambda: _section_perf(rec, base)),
            ("baseline-compare", lambda: _section_baseline_compare(rec, base)),
            ("volume", lambda: _section_volume(rec, base)),
            ("large-file", lambda: _section_large_file(rec, base)),
            ("multiversion", lambda: _section_multiversion(rec, base)),
        ])
        for name, fn in section_runs:
            try:
                fn()
            except Exception as exc:
                traceback.print_exc()
                _check(rec, f"G4-{name}-exception", False,
                       expected=f"G4 {name} section completes",
                       actual=f"{type(exc).__name__}: {str(exc)[:300]}")
        kinds = {row.get("kind") for row in rec.perf if isinstance(row, dict)}
        required_kinds = {
            "failure_hooks", "paths_no_decompress", "search_perf_literal_high_selectivity",
            "search_perf_regex_arbitrary", "benchmark_20001", "benchmark_50000",
            "stress_20001", "compare_caps", "volume_read_1gib", "large_file_32mib",
            "multiversion_step", "sql_trace", "system_resources",
            "baseline_compare_run", "baseline_compare_summary",
        }
        _check(rec, "G4-perf-records-present",
               required_kinds <= kinds,
               expected=sorted(required_kinds),
               actual={"present": sorted(kinds & required_kinds),
                       "missing": sorted(required_kinds - kinds),
                       "perf_records": len(rec.perf)})
    finally:
        rec.perf.append({
            "kind": "g4_total", "gate": GATE,
            "seconds": round(time.perf_counter() - started, 2),
            "parent_peak_mib": round(_peak_mib(), 2),
            "os_file_cache_cleared": False,
        })
        shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    # Small standalone runner for local smoke checks; the real entry point is
    # scripts/check_backend.py --gate g4.
    import argparse
    from check_backend import Recorder
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="/tmp/backend-g4-out")
    args = parser.parse_args()
    recorder = Recorder(Path(args.out), None)
    run_g4(recorder)
    failed = [c for c in recorder.checks if c["status"] != "PASS"]
    print(f"G4 checks={len(recorder.checks)} failed={len(failed)} "
          f"search_cases={len(recorder.cases)} plans={len(recorder.plans)} "
          f"perf={len(recorder.perf)}")
    sys.exit(1 if failed else 0)
