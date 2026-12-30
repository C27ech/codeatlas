"""R3 B probe: independent flow equality, API sampling and scale measurements.

All expected values in the equality paths come from an independent reference:
the historical full-file ``flow_facts`` extractor (flow equality) or labelled
annotations (``annotations``).  Performance rows are raw measurements from
fresh processes; PASS/FAIL is computed by comparing recorded rows, never
asserted by the engine.

Imported callables:
  flow_equality(work_dir, frozen_dir=None, out_dir=None) -> dict
  api_equality(work_dir, annotated=None, out_dir=None) -> dict
  perf_70k(base_dir, out_dir, rounds=3, ...) -> dict
  perf_32mib(base_dir, out_dir, sizes=(1,8,32), ...) -> dict
  evaluate_annotations(work_dir, cases_path) -> dict
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------

def _sha(value) -> str:
    data = value if isinstance(value, bytes) else json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf8")
    return hashlib.sha256(data).hexdigest()[:16]


def _median(values):
    values = sorted(values)
    if not values:
        return None
    n = len(values)
    return values[n // 2] if n % 2 else (values[n // 2 - 1] + values[n // 2]) / 2.0


def _p95(values):
    values = sorted(values)
    if not values:
        return None
    import math
    return values[max(0, math.ceil(0.95 * len(values)) - 1)]


def _sync_imports(code_root):
    """Make codeatlas/scripts importable from ``code_root`` (first on path)."""
    root = str(Path(code_root).resolve())
    while root in sys.path:
        sys.path.remove(root)
    sys.path.insert(0, root)


def _corpus_files(work_dir, corpora=("frappe_crosslang", "orchard_small", "orchard_large")):
    work = Path(work_dir)
    out = []
    failures = REPO / "research" / "DS_BACKEND_388f870" / "orchard_failures.json"
    for corpus in corpora:
        cw = work / corpus / "workspace"
        if corpus == "orchard_large" and failures.is_file():
            names = sorted(e[0] for e in json.loads(failures.read_text())["corpora"]["orchard_large"]["errors"])
        else:
            names = sorted(p.relative_to(cw).as_posix() for p in cw.rglob("*")
                           if p.suffix in (".js", ".cs"))
        for rel in names:
            path = cw / rel
            if path.is_file():
                out.append((corpus, rel, path, "javascript" if rel.endswith(".js") else "csharp"))
    return out


def _memory_reader(text, meta, part=1):
    """In-process Reader over an in-memory partition (for flow equality)."""
    from codeatlas import local_flow, partitions
    from codeatlas.index_reader import Reader
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(partitions.SCHEMA)
    data = text.encode("utf8")
    if len(data) > (1 << 20):
        from codeatlas.source_blocks import store_source_blocks
        db.execute("INSERT INTO ca_partition(id,path,digest,source) VALUES(?,?,?,?)",
                   (part, 1, b"digest", None))
        store_source_blocks(db, part, text)
    else:
        db.execute("INSERT INTO ca_partition(id,path,digest,source) VALUES(?,?,?,?)",
                   (part, 1, b"digest", zlib.compress(data, 3)))
    local_flow.write_metadata(db, part, meta)
    db.commit()
    return Reader(db, "r3-b-equality")


# ---------------------------------------------------------------------------
# B3.1 real-file full-path vs local-path flow equality
# ---------------------------------------------------------------------------

def flow_equality(work_dir, frozen_dir=None, out_dir=None, corpora=("frappe_crosslang", "orchard_small", "orchard_large")):
    """Compare every flow record field-by-field (full reference vs local path).

    Returns / writes ``b/flow-diff.jsonl`` (one row per compared/fallback
    function) and a summary.  Full path is the independent reference entry
    (``tree_frontend.parse`` + ``flow_facts``); the local entry is
    ``local_flow.local_flows_for_call`` over persisted metadata and blocks.
    """
    from codeatlas import local_flow
    from codeatlas.frontends import tree_frontend, flow_facts
    files = _corpus_files(work_dir, corpora)
    frozen_digests = {}
    if frozen_dir:
        fpath = Path(frozen_dir) / "b" / "flow-files.jsonl"
        if fpath.is_file():
            rows_in = [json.loads(l) for l in fpath.read_text(encoding="utf8").splitlines() if l.strip()]
            files = []
            for row in rows_in:
                corpus = row["corpus"]
                if corpus not in corpora:
                    continue
                rel = row["path"]
                path = Path(work_dir) / corpus / "workspace" / rel
                lang = row.get("language") or ("javascript" if row.get("lang") == "js" else "csharp")
                files.append((corpus, rel, path, lang))
                frozen_digests[(corpus, rel)] = row.get("sha256")
    out = Path(out_dir) if out_dir else (Path(frozen_dir) / "b" if frozen_dir else None)
    if out is not None:
        out.mkdir(parents=True, exist_ok=True)
    rows = []
    agg = collections.Counter()
    reasons = collections.Counter()
    per_corpus = {}
    for corpus, rel, path, lang in files:
        cc = collections.Counter()
        cc["files_total"] += 1
        raw_data = None
        try:
            # Read raw bytes: universal-newline text mode would turn CRLF
            # into LF and break both the frozen digest and file byte offsets.
            raw_data = path.read_bytes()
            text = raw_data.decode("utf8")
        except Exception as exc:
            cc["read_error"] += 1
            per_corpus.setdefault(corpus, cc)
            continue
        file_bytes = len(raw_data)
        if (corpus, rel) in frozen_digests:
            got_sha = hashlib.sha256(raw_data).hexdigest()
            if frozen_digests[(corpus, rel)] != got_sha:
                raise ValueError("frozen flow file digest mismatch: %s:%s" % (corpus, rel))
        try:
            program = tree_frontend.parse(text, rel, lang)
            state = program.extra.get("syntax_state")
            full = program.extra.get("flows") or {}
        except SyntaxError:
            cc["parse_syntax_error"] += 1
            try:
                flow_facts.flows_for_source(text, rel, lang)
            except SyntaxError:
                cc["both_syntax_error"] += 1
            rows.append({"corpus": corpus, "file": rel, "language": lang,
                         "status": "both_syntax_error", "file_bytes": file_bytes,
                         "entry": "full_reference"})
            per_corpus[corpus] = cc
            agg.update(cc)
            continue
        cc["parse_ok"] += 1
        cc["functions_with_flow"] += len(full)
        cc["sites"] += sum(len(f.get("sites") or {}) for f in full.values())
        if state != "ok":
            cc["file_partial_fallback"] += 1
            for key in full:
                rows.append({"corpus": corpus, "file": rel, "language": lang,
                             "function": key, "status": "fallback",
                             "reason": "file_partial_syntax",
                             "file_bytes": file_bytes, "entry": "full_reference"})
            per_corpus[corpus] = cc
            agg.update(cc)
            continue
        if file_bytes < local_flow.MIN_LOCAL_BYTES:
            cc["file_small_fallback"] += 1
            for key in full:
                rows.append({"corpus": corpus, "file": rel, "language": lang,
                             "function": key, "status": "fallback",
                             "reason": "file_small", "file_bytes": file_bytes,
                             "entry": "full_reference"})
            per_corpus[corpus] = cc
            agg.update(cc)
            continue
        meta = local_flow.analyze_program(program, text)
        if meta is None:
            cc["file_not_eligible"] += 1
            for key in full:
                rows.append({"corpus": corpus, "file": rel, "language": lang,
                             "function": key, "status": "fallback",
                             "reason": "file_not_eligible", "file_bytes": file_bytes,
                             "entry": "full_reference"})
            per_corpus[corpus] = cc
            agg.update(cc)
            continue
        cc["file_eligible"] += 1
        reader = _memory_reader(text, meta)
        for key, ref in full.items():
            cc["queries"] += 1
            reader._local_flow_stats = None
            got = local_flow.local_flows_for_call(reader, 1, rel, lang, "fn:%s:%s" % (rel, key), cache=False)
            stats = dict(getattr(reader, "_local_flow_stats", None) or {})
            if got is None:
                reason = stats.get("reason") or "unknown"
                cc["fallback"] += 1
                reasons[reason] += 1
                rows.append({"corpus": corpus, "file": rel, "language": lang,
                             "function": key, "status": "fallback", "reason": reason,
                             "file_bytes": file_bytes,
                             "source_bytes": stats.get("source_bytes"),
                             "meta_bytes": stats.get("meta_bytes"),
                             "entry": "local_flow.local_flows_for_call"})
                continue
            cc["local_hits"] += 1
            function_bytes = int(meta["functions"].get(key, {}).get("end", 0)) - int(
                meta["functions"].get(key, {}).get("start", 0))
            if got != ref:
                fields = sorted(k for k in set(got) | set(ref) if got.get(k) != ref.get(k))
                cc["diffs"] += 1
                rows.append({"corpus": corpus, "file": rel, "language": lang,
                             "function": key, "status": "diff", "fields": fields,
                             "file_bytes": file_bytes, "function_bytes": function_bytes,
                             "source_bytes": stats.get("source_bytes"),
                             "meta_bytes": stats.get("meta_bytes"),
                             "entry": "local_flow.local_flows_for_call"})
            else:
                cc["equal"] += 1
                rows.append({"corpus": corpus, "file": rel, "language": lang,
                             "function": key, "status": "equal",
                             "file_bytes": file_bytes, "function_bytes": function_bytes,
                             "source_bytes": stats.get("source_bytes"),
                             "meta_bytes": stats.get("meta_bytes"), "ranges": stats.get("ranges"),
                             "entry": "local_flow.local_flows_for_call"})
        per_corpus[corpus] = cc
        agg.update(cc)
    if out is not None:
        with (out / "flow-diff.jsonl").open("w", encoding="utf8") as fh:
            for row in rows:
                fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        with (out / "fallbacks.jsonl").open("w", encoding="utf8") as fh:
            for row in rows:
                if row.get("status") == "fallback":
                    fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    by_reason: Dict[str, int] = {}
    for corpus, cc in per_corpus.items():
        for key in ("files_total", "file_eligible", "file_small_fallback",
                    "file_partial_fallback", "file_not_eligible", "parse_syntax_error",
                    "both_syntax_error"):
            if cc.get(key):
                by_reason["%s:%s" % (corpus, key)] = int(cc[key])
    local_bytes = [r.get("source_bytes") or 0 for r in rows if r.get("status") == "equal"]
    local_meta = [r.get("meta_bytes") or 0 for r in rows if r.get("status") == "equal"]
    summary = {
        "inputs": [c for c in corpora],
        "reference_entry": "tree_frontend.parse + flow_facts (full file)",
        "local_entry": "local_flow.local_flows_for_call",
        "aggregate": dict(agg),
        "fallback_reasons": dict(reasons),
        "per_corpus": {k: dict(v) for k, v in per_corpus.items()},
        "diff_count": agg.get("diffs", 0),
        "rows": len(rows),
        "equal_all_local_hits": agg.get("local_hits", 0) == agg.get("equal", 0),
        "denominators": by_reason,
        "costs": {
            "local_hit_source_bytes_max": max(local_bytes) if local_bytes else 0,
            "local_hit_source_bytes_median": _median(local_bytes) if local_bytes else None,
            "local_hit_meta_bytes_max": max(local_meta) if local_meta else 0,
            "local_hit_meta_bytes_median": _median(local_meta) if local_meta else None,
        },
        "frozen_flow_files": bool(frozen_digests),
        "frozen_flow_file_count": len(frozen_digests),
    }
    if out is not None:
        (out / "flow-summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1))
    return summary


# ---------------------------------------------------------------------------
# Public-API sampling (inspect / trace / query_request / reopen)
# ---------------------------------------------------------------------------

def _api_select(dbs, limit=1200, min_ops=600):
    """Select (corpus, root, db, caller_id, path, kind) candidates from DB rows."""
    out = []
    for corpus, root, db in dbs:
        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row
        rows = conn.execute("""SELECT n.id AS caller_int, ci.value AS caller, n.line AS line,
                n.part AS part, s.value AS path, c.value AS kind FROM ca_node n
            JOIN ca_string ci ON ci.id=n.id
            JOIN ca_string s ON s.id=(SELECT path FROM ca_partition WHERE id=n.part)
            JOIN ca_string c ON c.id=n.kind
            WHERE c.value IN ('function','method') ORDER BY s.value, n.id""").fetchall()
        # Prefer functions that actually own at least one operation.
        for row in rows:
            owns = conn.execute("SELECT 1 FROM ca_operation o WHERE o.caller=? AND o.part=? LIMIT 1",
                                (row["caller_int"], row["part"])).fetchone()
            if owns:
                out.append((corpus, str(root), str(db), row["caller"], row["path"], row["kind"]))
        conn.close()
    # Stable deterministic thinning while keeping every file represented.
    by_path = collections.OrderedDict()
    for item in out:
        by_path.setdefault((item[0], item[4]), []).append(item)
    # One representative per file first, deterministically interleaved across
    # repositories so every corpus/language is sampled before extra rows.
    per_corpus = collections.defaultdict(list)
    leftovers = []
    for (corpus, _path), items in by_path.items():
        per_corpus[corpus].append(items[0])
        leftovers.extend(items[1:])
    selected = []
    while any(per_corpus.values()):
        for corpus in sorted(list(per_corpus)):
            if per_corpus[corpus]:
                selected.append(per_corpus[corpus].pop(0))
    if len(selected) < limit:
        leftovers.sort(key=lambda x: hashlib.sha256(repr(x).encode()).hexdigest())
        selected.extend(leftovers[:limit - len(selected)])
    return selected, out


def _api_equality_frozen(work_dir, out_dir, samples, rebuild=False):
    """Run the frozen ``api-samples.json`` selection through public queries."""
    from codeatlas import local_flow, source_blocks
    from codeatlas.frontends import flow_facts
    from codeatlas.store import Store
    work = Path(work_dir)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    corpora = sorted({s["corpus"] for s in samples})
    dbs = {}
    digests = []
    for corpus in corpora:
        root = work / corpus / "workspace"
        db = out / "api-db" / (corpus + ".sqlite3")
        if rebuild or not db.is_file():
            db.parent.mkdir(parents=True, exist_ok=True)
            for stale in (db, Path(str(db) + "-wal"), Path(str(db) + "-shm")):
                if stale.exists():
                    stale.unlink()
            if corpus == "frappe_crosslang":
                # Frappe contains Python sources; streaming publication only
                # accepts JS/C#, so the frozen API sample set for this corpus
                # uses the full build path (same content/IDs).
                from codeatlas.pipeline import build_snapshot
                store = Store(db, root)
                store.save_snapshot(build_snapshot(root))
            else:
                Store(db, root).publish_workspace(allow_partial=True)
        dbs[corpus] = (root, db)
    # Hash the frozen input files exactly as supplied (no product call).
    input_mismatch = []
    for sample in samples:
        root = work / sample["corpus"] / "workspace"
        path = root / sample["path"]
        if not path.is_file():
            input_mismatch.append({"corpus": sample["corpus"], "path": sample["path"],
                                   "reason": "missing"})
            continue
        got = hashlib.sha256(path.read_bytes()).hexdigest()
        if sample.get("file_sha256") and got != sample["file_sha256"]:
            input_mismatch.append({"corpus": sample["corpus"], "path": sample["path"],
                                   "reason": "sha256"})
    counts = collections.Counter()
    calls = []
    orig_local = local_flow.local_flows_for_call
    orig_reconstruct = source_blocks.reconstruct_source
    orig_flows = flow_facts.flows_for_source

    def wrapped_local(reader, *a, **k):
        res = orig_local(reader, *a, **k)
        st = dict(getattr(reader, "_local_flow_stats", None) or {})
        calls.append({"hit": res is not None, "mode": st.get("mode"),
                      "reason": st.get("reason"), "cache": st.get("cache"),
                      "source_bytes": st.get("source_bytes", 0),
                      "meta_bytes": st.get("meta_bytes", 0),
                      "blocks": st.get("blocks", 0)})
        return res

    def wrapped_reconstruct(*a, **k):
        counts["reconstruct_calls"] += 1
        return orig_reconstruct(*a, **k)

    def wrapped_flows(*a, **k):
        counts["flows_for_source_calls"] += 1
        return orig_flows(*a, **k)

    local_flow.local_flows_for_call = wrapped_local
    source_blocks.reconstruct_source = wrapped_reconstruct
    flow_facts.flows_for_source = wrapped_flows
    rows = []
    evidence_by_key = {}
    coverage_cache = {}
    stores = {c: Store(db, root, read_only=True) for c, (root, db) in dbs.items()}
    conns = {c: sqlite3.connect(str(db)) for c, (_root, db) in dbs.items()}
    trace_cache = {}
    sid_cache = {}

    def caller_for(corpus, op_id):
        conn = conns[corpus]
        row = conn.execute("""SELECT ci.value FROM ca_operation o
            JOIN ca_string s ON s.id=o.id JOIN ca_string ci ON ci.id=o.caller
            WHERE s.value=? LIMIT 1""", (op_id,)).fetchone()
        return row[0] if row else None

    def trace_detail_offset(corpus, caller, op_id):
        """Exact rank of the operation in the public trace ordering."""
        try:
            conn = conns[corpus]
            sid = sid_cache.get(corpus)
            if sid is None:
                row = conn.execute("SELECT current_snapshot_id FROM project_state LIMIT 1").fetchone()
                sid = row[0] if row else None
                sid_cache[corpus] = sid
            vals = {}
            for label, text in (("sid", sid), ("caller", caller), ("op", op_id)):
                r = conn.execute("SELECT id FROM ca_string WHERE value=? LIMIT 1", (text,)).fetchone()
                if not r:
                    return None
                vals[label] = r[0]
            row = conn.execute("""SELECT u.part,u.kind,u.shape,u.identity,u.op
                FROM ca_use u JOIN ca_files f ON f.sid=? AND f.part=u.part
                WHERE u.subject=? AND u.op=? LIMIT 1""",
                (vals["sid"], vals["caller"], vals["op"])).fetchone()
            if row is None:
                return None
            part, kind, shape, identity, op = row
            cnt = conn.execute("""SELECT count(*) FROM ca_use u
                JOIN ca_files f ON f.sid=? AND f.part=u.part
                WHERE u.subject=? AND
                (u.part,u.kind,u.shape,u.identity,u.op) < (?,?,?,?,?)""",
                (vals["sid"], vals["caller"], part, kind, shape, identity, op)).fetchone()[0]
            return int(cnt)
        except Exception:
            return None

    def coverage_state(corpus, path):
        key = (corpus, path)
        if key in coverage_cache:
            return coverage_cache[key]
        state = None
        try:
            sid = sid_cache.get(corpus)
            if sid is None:
                row = conns[corpus].execute(
                    "SELECT current_snapshot_id FROM project_state LIMIT 1").fetchone()
                sid = row[0] if row else None
                sid_cache[corpus] = sid
            row = conns[corpus].execute(
                "SELECT state FROM ca_coverage WHERE sid=(SELECT id FROM ca_string WHERE value=?) AND path=?",
                (sid, path)).fetchone()
            state = row[0] if row else "unknown"
        except Exception:
            state = "unknown"
        coverage_cache[key] = state
        return state

    try:
        for idx, sample in enumerate(samples):
            corpus, path, op_id = sample["corpus"], sample["path"], sample["op_id"]
            store = stores.get(corpus)
            if store is None:
                rows.append({"id": sample.get("id"), "corpus": corpus, "path": path,
                             "op": op_id, "status": "error", "error": "store_missing"})
                counts["errors"] += 1
                continue
            calls.clear()
            summary_before = dict(counts)
            row = {"id": sample.get("id"), "corpus": corpus, "path": path,
                   "op": op_id, "kind": sample.get("kind"), "line": sample.get("line"),
                   "col": sample.get("col"), "lang": sample.get("lang"),
                   "category": sample.get("category"),
                   "function_size": sample.get("function_size"),
                   "position_bucket": sample.get("position_bucket"),
                   "fallback_hint": sample.get("fallback_hint"),
                   "independent_sample": sample.get("independent_sample")}
            try:
                ires = store.query_indexed("inspect", op_id, evidence=True)
                irow = (ires.get("rows") or [None])[0]
                iev = (irow or {}).get("evidence")
                row["inspect_ok"] = bool(irow)
                row["inspect_digest"] = _sha(iev) if iev is not None else None
                evidence_by_key[(corpus, op_id)] = iev
            except Exception as exc:
                irow = None
                iev = None
                row["inspect_ok"] = False
                row["inspect_error"] = type(exc).__name__ + ":" + str(exc)[:160]
                counts["inspect_errors"] += 1
            if not row.get("inspect_ok"):
                # Record why a frozen sample is absent; never drop it.
                row["coverage_state"] = coverage_state(corpus, path)
                absent = False
                err = row.get("inspect_error")
                try:
                    absent = conns[corpus].execute("""SELECT 1 FROM ca_operation o
                        JOIN ca_string s ON s.id=o.id WHERE s.value=? LIMIT 1""",
                        (op_id,)).fetchone() is None
                except Exception:
                    absent = False
                row["missing_reason"] = (
                    "operation_absent_from_index" if absent else
                    ("inspect_error" if err else "inspect_empty_or_unresolved"))
                counts["missing_" + row["missing_reason"]] += 1
                counts["missing_coverage_" + str(row["coverage_state"])] += 1
            caller = caller_for(corpus, op_id)
            row["caller"] = caller
            trace_ev = None
            if caller:
                rank = trace_detail_offset(corpus, caller, op_id)
                if rank is not None:
                    try:
                        tres = store.query_indexed("trace", caller, evidence=True,
                                                   limit=1, detail_offset=rank)
                        ops = ((tres.get("rows") or [{}])[0].get("operations") or [])
                        for o in ops:
                            if o.get("id") == op_id:
                                trace_ev = o.get("evidence")
                                break
                    except Exception:
                        trace_ev = None
                if trace_ev is None:
                    tkey = (corpus, caller)
                    if tkey not in trace_cache:
                        try:
                            tres = store.query_indexed("trace", caller, evidence=True, limit=100)
                            trace_cache[tkey] = {o.get("id"): o for o in
                                                 ((tres.get("rows") or [{}])[0].get("operations") or [])}
                        except Exception:
                            trace_cache[tkey] = None
                    tmap = trace_cache[tkey]
                    if tmap is not None and op_id in tmap:
                        trace_ev = (tmap[op_id] or {}).get("evidence")
                if trace_ev is not None:
                    row["trace_checked"] = True
                    row["trace_equals_inspect"] = bool(trace_ev == iev)
                    counts["trace_checked"] += 1
                    if trace_ev != iev:
                        counts["trace_inspect_mismatch"] += 1
                else:
                    row["trace_checked"] = False
                    row["trace_reason"] = ("trace_lookup_failed")
                    counts["trace_not_checked"] += 1
            else:
                row["trace_checked"] = False
                row["trace_reason"] = "caller_missing"
                counts["trace_not_checked"] += 1
            row["local_calls"] = [c for c in calls]
            row["local_hit"] = any(c["hit"] for c in calls)
            row["local_reason"] = next((c["reason"] for c in calls
                                        if c["reason"] is not None), None)
            if any(c["hit"] for c in calls):
                counts["samples_with_local_hit"] += 1
            if any(not c["hit"] for c in calls):
                counts["samples_with_fallback"] += 1
            # Evidence-off path must not build flow facts.
            if idx % 10 == 0:
                b_local = len(calls)
                b_flows = counts["flows_for_source_calls"]
                b_recon = counts["reconstruct_calls"]
                try:
                    store.query_indexed("trace", caller or "", limit=3, evidence=False)
                except Exception:
                    pass
                try:
                    store.query_indexed("compare", caller or "", limit=3)
                except Exception:
                    pass
                extra_local = len(calls) - b_local
                extra_flows = counts["flows_for_source_calls"] - b_flows
                extra_recon = counts["reconstruct_calls"] - b_recon
                counts["evidence_off_local_calls"] += extra_local
                counts["evidence_off_flow_calls"] += extra_flows
                counts["evidence_off_reconstruct_calls"] += extra_recon
            rows.append(row)
            counts["samples"] += 1
        # Reopen read-only, clear caches, and verify query_request evidence.
        for c in list(stores):
            try:
                stores[c].close()
            except Exception:
                pass
            stores[c] = Store(dbs[c][1], dbs[c][0], read_only=True)
        local_flow.clear_cache()
        for row in rows:
            if row.get("inspect_ok") is False:
                continue
            corpus, op_id = row["corpus"], row["op"]
            try:
                conn = conns[corpus]
                sid = conn.execute("SELECT current_snapshot_id FROM project_state LIMIT 1").fetchone()[0]
                req = {"v": "ca-index-1", "op": "inspect", "snapshot": sid,
                       "args": {"target": op_id, "evidence": True}}
                got = stores[corpus].query_request(req)
                gev = ((got.get("rows") or [{}])[0]).get("evidence")
                exp = evidence_by_key.get((corpus, op_id))
                same = gev == exp
                row["query_request_equals"] = bool(same)
                if not same:
                    counts["query_request_mismatch"] += 1
                else:
                    counts["query_request_equal"] += 1
            except Exception as exc:
                row["query_request_equals"] = False
                row["query_request_error"] = type(exc).__name__ + ":" + str(exc)[:160]
                counts["query_request_mismatch"] += 1
    finally:
        local_flow.local_flows_for_call = orig_local
        source_blocks.reconstruct_source = orig_reconstruct
        flow_facts.flows_for_source = orig_flows
        for conn in conns.values():
            try:
                conn.close()
            except Exception:
                pass
        for store in stores.values():
            try:
                store.close()
            except Exception:
                pass
    summary = dict(counts)
    found = sum(1 for r in rows if r.get("inspect_ok"))
    missing = sum(1 for r in rows if r.get("inspect_ok") is False)
    found_keys = {(r["corpus"], r["op"]) for r in rows if r.get("inspect_ok")}
    summary["found"] = found
    summary["found_distinct_ops"] = len(found_keys)
    summary["missing"] = missing
    summary["missing_rate"] = round(missing / len(rows), 4) if rows else None
    summary["missing_by_reason"] = {k[len("missing_"):]: v for k, v in counts.items()
                                    if k.startswith("missing_") and not k.startswith("missing_coverage_")}
    summary["missing_by_coverage_state"] = {k[len("missing_coverage_"):]: v
                                            for k, v in counts.items()
                                            if k.startswith("missing_coverage_")}
    summary["missing_rows"] = [{"corpus": r["corpus"], "path": r["path"], "op": r["op"],
                                "reason": r.get("missing_reason"),
                                "coverage_state": r.get("coverage_state"),
                                "inspect_error": r.get("inspect_error")}
                               for r in rows if r.get("inspect_ok") is False]
    for k in ("evidence_off_local_calls", "evidence_off_flow_calls",
              "evidence_off_reconstruct_calls"):
        counts.setdefault(k, 0)
    summary["files_with_samples"] = len({(r["corpus"], r["path"]) for r in rows})
    summary["files_with_found_sample"] = len({(r["corpus"], r["path"]) for r in rows
                                              if r.get("inspect_ok")})
    summary.update({
        "samples_source": "frozen api-samples.json",
        "samples_expected": len(samples),
        "input_mismatch": input_mismatch,
        "input_mismatch_count": len(input_mismatch),
        "distinct_operations": len({(r["corpus"], r["op"]) for r in rows}),
        "trace_equals_inspect_all_checked": counts.get("trace_inspect_mismatch", 0) == 0,
        "query_request_equals_all": counts.get("query_request_mismatch", 0) == 0,
        "evidence_off_zero_flow_builds": (counts.get("evidence_off_local_calls", 0) == 0
                                          and counts.get("evidence_off_flow_calls", 0) == 0
                                          and counts.get("evidence_off_reconstruct_calls", 0) == 0),
    })
    with (out / "api.jsonl").open("w", encoding="utf8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    result = {"summary": summary, "rows": len(rows), "api_out": str(out),
              "samples_source": "frozen"}
    (out / "api-summary.json").write_text(json.dumps(result, ensure_ascii=False, indent=1))
    return result


def api_equality(work_dir, annotated=None, out_dir=None, min_ops=600,
                 rebuild=False, frozen_dir=None):
    """Run public query API samples: inspect/trace evidence and query_request."""
    from codeatlas import local_flow
    from codeatlas.frontends import flow_facts
    from codeatlas.store import Store
    work = Path(work_dir)
    out = Path(out_dir) if out_dir else Path(tempfile.mkdtemp(prefix="r3-b-api-"))
    out.mkdir(parents=True, exist_ok=True)
    if frozen_dir:
        fpath = Path(frozen_dir) / "b" / "api-samples.json"
        if fpath.is_file():
            frozen = json.loads(fpath.read_text(encoding="utf8"))
            samples = frozen.get("samples") or []
            if samples:
                return _api_equality_frozen(work_dir, out, samples, rebuild=rebuild)
    dbs = []
    corpora = ("frappe_crosslang", "orchard_small", "orchard_large")
    for corpus in corpora:
        root = work / corpus / "workspace"
        if not root.is_dir() or not any(p.suffix in (".js", ".cs") for p in root.rglob("*")):
            continue
        db = out / "api-db" / (corpus + ".sqlite3")
        if rebuild or not db.is_file():
            db.parent.mkdir(parents=True, exist_ok=True)
            for stale in (db, Path(str(db) + "-wal"), Path(str(db) + "-shm")):
                if stale.exists():
                    stale.unlink()
            store = Store(db, root)
            if corpus == "frappe_crosslang":
                from codeatlas.pipeline import build_snapshot
                store.save_snapshot(build_snapshot(root))
            else:
                store.publish_workspace(allow_partial=True)
        dbs.append((corpus, root, db))

    # Count flow-entry usage without altering behaviour.
    counts = collections.Counter()
    orig_local = local_flow.local_flows_for_call

    def counted_local(*args, **kwargs):
        result = orig_local(*args, **kwargs)
        counts["local_calls"] += 1
        if result is not None:
            counts["local_hits"] += 1
        else:
            counts["local_fallbacks"] += 1
        return result

    local_flow.local_flows_for_call = counted_local
    orig_reconstruct = None
    try:
        from codeatlas import source_blocks
        orig_reconstruct = source_blocks.reconstruct_source

        def counted_reconstruct(*args, **kwargs):
            counts["reconstruct_calls"] += 1
            return orig_reconstruct(*args, **kwargs)
        source_blocks.reconstruct_source = counted_reconstruct
    except Exception:
        source_blocks = None
    selected, all_candidates = _api_select(dbs, limit=1400)
    rows = []
    summary = collections.Counter()
    summary["functions_with_ops"] = len(all_candidates)
    summary["files_with_ops"] = len({(c, p) for c, _r, _d, _id, p, _k in all_candidates})
    refs = {}
    for corpus, root, db, caller, path, kind in selected:
        conn = sqlite3.connect(db)
        try:
            sid = conn.execute("SELECT current_snapshot_id FROM project_state LIMIT 1").fetchone()[0]
        except Exception:
            sid = None
        finally:
            conn.close()
        if not sid:
            continue
        refs[(corpus, db)] = (root, sid)
    stores = {}
    for (corpus, db), (root, sid) in refs.items():
        stores[(corpus, db)] = Store(Path(db), Path(root), read_only=True)
    try:
        for corpus, root, db, caller, path, kind in selected:
            rootp = Path(root)
            dbp = Path(db)
            store = stores.get((corpus, db))
            if store is None:
                continue
            sid = refs[(corpus, db)][1]
            summary["functions_sampled"] += 1
            counts_before = dict(counts)
            try:
                trace = store.query_indexed("trace", caller, snapshot_id=sid, limit=20,
                                            evidence=True)
            except Exception as exc:
                rows.append({"corpus": corpus, "path": path, "function": caller,
                             "status": "error", "error": "trace:" + str(exc)[:200]})
                summary["errors"] += 1
                continue
            trow = trace["rows"][0] if trace.get("rows") else {}
            trace_ops = trow.get("operations") or []
            trace_ev = {o.get("id"): o.get("evidence") for o in trace_ops}
            inspected = 0
            for op in trace_ops[:4]:
                oid = op.get("id")
                if not oid:
                    continue
                try:
                    insp = store.query_indexed("inspect", oid, snapshot_id=sid, evidence=True)
                    irow = insp["rows"][0]
                except Exception as exc:
                    rows.append({"corpus": corpus, "path": path, "function": caller,
                                 "op": oid, "status": "error",
                                 "error": "inspect:" + str(exc)[:200]})
                    summary["errors"] += 1
                    continue
                inspected += 1
                trace_ok = trace_ev.get(oid) == irow.get("evidence")
                req_ok = None
                try:
                    req = {"v": "ca-index-1", "op": "inspect", "snapshot": sid,
                           "args": {"target": oid, "evidence": True}}
                    got = store.query_request(req)
                    req_ok = (got.get("rows") or [{}])[0].get("evidence") == irow.get("evidence")
                except Exception:
                    req_ok = False
                # Evidence-off must not build flow facts.
                before = dict(counts)
                store.query_indexed("trace", caller, snapshot_id=sid, limit=3, evidence=False)
                store.query_indexed("compare", caller, snapshot_id=sid, limit=3)
                flow_off = counts["local_calls"] - before.get("local_calls", 0)
                row = {
                    "corpus": corpus, "path": path, "function": caller, "op": oid,
                    "kind": op.get("kind"), "line": op.get("line"),
                    "trace_equals_inspect": bool(trace_ok),
                    "query_request_equals": bool(req_ok),
                    "evidence_off_flow_calls": flow_off,
                    "errors": [],
                    "status": "ok",
                }
                if not trace_ok:
                    summary["trace_inspect_mismatch"] += 1
                if not req_ok:
                    summary["query_request_mismatch"] += 1
                if flow_off:
                    summary["evidence_off_flow_calls"] += flow_off
                rows.append(row)
                summary["ops_sampled"] += 1
                params = None
                if counts["local_calls"] > counts_before.get("local_calls", 0):
                    summary["ops_with_local_attempt"] += 1
                if counts["local_hits"] > counts_before.get("local_hits", 0):
                    summary["ops_with_local_hit"] += 1
                counts_before = dict(counts)
            summary["trace_pages"] += 1
            if summary["ops_sampled"] >= max(min_ops, 1200) and summary["functions_sampled"] >= 200:
                break
    finally:
        local_flow.local_flows_for_call = orig_local
        if source_blocks is not None and orig_reconstruct is not None:
            source_blocks.reconstruct_source = orig_reconstruct
        for store in stores.values():
            try:
                store.close()
            except Exception:
                pass
    summary["local_hits"] = counts.get("local_hits", 0)
    summary["local_fallbacks"] = counts.get("local_fallbacks", 0)
    summary["reconstruct_calls"] = counts.get("reconstruct_calls", 0)
    summary["trace_equals_inspect_all"] = summary.get("trace_inspect_mismatch", 0) == 0
    summary["query_request_equals_all"] = summary.get("query_request_mismatch", 0) == 0
    summary["evidence_off_zero_flow_builds"] = summary.get("evidence_off_flow_calls", 0) == 0
    result = {"summary": dict(summary), "rows": len(rows),
              "api_out": str(out), "sample_min": min_ops}
    with (out / "api.jsonl").open("w", encoding="utf8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    (out / "api-summary.json").write_text(json.dumps(result, ensure_ascii=False, indent=1))
    return result


# ---------------------------------------------------------------------------
# 70k anti-spin generation and measurements
# ---------------------------------------------------------------------------

def _anti_spin_source():
    """Recreate the original G3 anti-spin generator output without querying it."""
    sys.path.insert(0, str(REPO / "scripts"))
    try:
        import backend_g3
    finally:
        try:
            sys.path.remove(str(REPO / "scripts"))
        except ValueError:
            pass
    N = 10000
    p = backend_g3.Plan()
    p.add("function helper_spin(x, y) { return x; }")
    positions = [("WriteHead", "write", 0), ("WriteMid", "write", N // 2),
                 ("WriteTail", "write", N - 1), ("CallHead", "call", 0),
                 ("CallMid", "call", N // 2), ("CallTail", "call", N - 1)]
    info = {}
    for cls, kind, pos in positions:
        p.add("class %s {" % cls)
        p.add("  run() {")
        anomaly = None
        first_normal = None
        for i in range(N):
            if kind == "write":
                line = p.add("    this.value = Math.min(%d, 99);" % i) if i == pos else p.add("    this.value = %d;" % i)
            else:
                line = p.add("    helper_spin(%d, 99);" % i) if i == pos else p.add("    helper_spin(%d);" % i)
            if i == pos:
                anomaly = line
            if i == (1 if pos == 0 else 0):
                first_normal = line
        p.add("  }")
        p.add("}")
        info[cls] = {"kind": kind, "position": pos, "anomaly_line": anomaly,
                     "first_normal_line": first_normal}
    p.add("class ConstVariant {")
    p.add("  run() {")
    changed = None
    first = None
    for i in range(N):
        val = 7777 if i == N // 2 else i
        line = p.add("    this.value = %d;" % val)
        if i == 0:
            first = line
        if i == N // 2:
            changed = line
    p.add("  }")
    p.add("}")
    info["ConstVariant"] = {"kind": "write", "position": N // 2,
                            "anomaly_line": changed, "first_normal_line": first}
    return p.text(), info


def _peak_mib():
    import resource
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return rss / (1048576.0 if sys.platform == "darwin" else 1024.0)


def _enter_code_root(root):
    root = str(Path(root).resolve())
    while root in sys.path:
        sys.path.remove(root)
    sys.path.insert(0, root)


def _worker_build70k(args):
    t0 = time.perf_counter()
    code_root, work_root = args[0], args[1]
    _enter_code_root(code_root)
    from codeatlas.store import Store
    source, info = _anti_spin_source()
    root = Path(work_root)
    root.mkdir(parents=True, exist_ok=True)
    (root / "spin.js").write_text(source, encoding="utf8")
    db = root / "data" / "db.sqlite3"
    for stale in (db, Path(str(db) + "-wal"), Path(str(db) + "-shm")):
        if stale.exists():
            stale.unlink()
    t = time.perf_counter()
    store = Store(db, root)
    out = store.publish_workspace()
    build_s = time.perf_counter() - t
    print(json.dumps({"build_s": round(build_s, 4), "elapsed_s": round(time.perf_counter() - t0, 4),
                      "peak_mib": round(_peak_mib(), 2), "db_bytes": db.stat().st_size,
                      "source_bytes": len(source.encode("utf8")),
                      "stats": out["stats"]}, ensure_ascii=False))


def _worker_build70k_cs(args):
    t0 = time.perf_counter()
    code_root, work_root = args[0], args[1]
    _enter_code_root(code_root)
    if str(REPO) not in sys.path:
        sys.path.append(str(REPO))
    import scripts.backend_r3_b_cases as bc
    from codeatlas.store import Store
    root = Path(work_root)
    root.mkdir(parents=True, exist_ok=True)
    meta = bc.make_70k_cs_workspace(root)
    db = root / "data" / "db.sqlite3"
    for stale in (db, Path(str(db) + "-wal"), Path(str(db) + "-shm")):
        if stale.exists():
            stale.unlink()
    t = time.perf_counter()
    store = Store(db, root)
    out = store.publish_workspace()
    build_s = time.perf_counter() - t
    print(json.dumps({"build_s": round(build_s, 4), "elapsed_s": round(time.perf_counter() - t0, 4),
                      "peak_mib": round(_peak_mib(), 2), "db_bytes": db.stat().st_size,
                      "source_bytes": meta["source_bytes"],
                      "source_sha256": meta["source_sha256"],
                      "stats": out["stats"]}, ensure_ascii=False))


def _prepare_targets(db, info):
    """Derive target operation IDs from persisted rows (no query API warming)."""
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    targets = {}
    try:
        for cls, meta in info.items():
            path = "spin.js"
            row = conn.execute("""SELECT s.value AS oid, o.id, o.kind AS k, o.line, k.value AS kind,
                    s2.value AS caller FROM ca_operation o
                JOIN ca_string s ON s.id=o.id JOIN ca_string k ON k.id=o.kind
                JOIN ca_string s2 ON s2.id=o.caller
                JOIN ca_partition p ON p.id=o.part JOIN ca_string ps ON ps.id=p.path
                WHERE ps.value='spin.js' AND o.line=? AND k.value=? AND s2.value LIKE ?
                ORDER BY s.value LIMIT 1""", (meta["anomaly_line"], meta["kind"],
                                             "fn:spin.js:%s.run" % cls)).fetchone()
            if row is None:
                raise RuntimeError("target operation not found for %s" % cls)
            targets[cls] = {"inspect_target": row["oid"], "caller": row["caller"],
                            "compare_target": "spin.js::%s.run" % cls,
                            "kind": meta["kind"], "line": meta["anomaly_line"],
                            "position": meta["position"]}
    finally:
        conn.close()
    return targets


def _prepare_targets_cs(db, meta):
    """C# twin targets from the frozen metadata, verified against DB rows."""
    conn = sqlite3.connect(str(db))
    try:
        targets = {}
        path = meta["path"]
        entries = []
        for sc in meta["scenarios"]:
            entries.append((sc["class"], sc["anomaly_op_id"],
                            "fn:%s:%s.Run" % (path, sc["class"]),
                            "%s::%s.Run" % (path, sc["class"]),
                            sc["kind"], sc["anomaly_line"], sc["position"]))
        const = meta["const_variant"]
        entries.append((const["class"], const["changed_op_id"],
                        "fn:%s:%s.Run" % (path, const["class"]),
                        "%s::%s.Run" % (path, const["class"]),
                        "write", const["changed_line"], 5000))
        for name, op_id, caller, compare, kind, line, pos in entries:
            row = conn.execute("""SELECT 1 FROM ca_operation o
                JOIN ca_string s ON s.id=o.id WHERE s.value=? LIMIT 1""",
                (op_id,)).fetchone()
            if row is None:
                raise RuntimeError("C# target operation missing: " + op_id)
            targets[name] = {"inspect_target": op_id, "caller": caller,
                             "compare_target": compare, "kind": kind,
                             "line": line, "position": pos}
        return targets
    finally:
        conn.close()


def _worker_query70k(args):
    code_root, db, root, command, target, out_path = args[:6]
    t0 = time.perf_counter()
    _enter_code_root(code_root)
    import resource
    stats = collections.Counter()
    info = {}

    def wrap(mod, name, label):
        orig = getattr(mod, name)

        def wrapped(*a, **k):
            s = time.perf_counter()
            try:
                return orig(*a, **k)
            finally:
                stats[label + "_s"] += time.perf_counter() - s
                stats[label + "_n"] += 1
        setattr(mod, name, wrapped)

    from codeatlas import evidence, source_blocks
    try:
        from codeatlas import local_flow
    except Exception:
        local_flow = None
    from codeatlas.frontends import flow_facts, tree_frontend
    from codeatlas.store import Store
    parsed = {"parses": [], "full_source_parse": 0}
    orig_parse = tree_frontend.parse

    def parse_counted(text, path, language, **kw):
        p = orig_parse(text, path, language, **kw)
        try:
            nonempty = 0
            try:
                raw = text.encode("utf8")
                for _key, fn in (getattr(p, "functions", {}) or {}).items():
                    try:
                        start, end = int(fn.span.start_offset or 0), int(fn.span.end_offset or 0)
                        span = raw[start:end]
                        lo, hi = span.find(b"{"), span.rfind(b"}")
                        if lo >= 0 and hi > lo and span[lo + 1:hi].strip():
                            nonempty += 1
                    except Exception:
                        nonempty += 1
            except Exception:
                pass
            parsed["parses"].append({"chars": len(text.encode("utf8")), "path": path,
                                     "functions": len(getattr(p, "functions", {}) or {}),
                                     "nonempty_functions": nonempty,
                                     "synthetic": flow_facts_synthetic[0]})
        except Exception:
            pass
        return p

    flow_facts_synthetic = [False]
    orig_local = None
    if local_flow is not None:
        orig_local = local_flow.local_flows_for_call

        def local_counted(reader, *a, **k):
            flow_facts_synthetic[0] = True
            try:
                res = orig_local(reader, *a, **k)
                st = dict(getattr(reader, "_local_flow_stats", None) or {})
                info["local"] = res is not None
                info["local_stats"] = st
                info["local_reason"] = st.get("reason")
                info["cache"] = st.get("cache")
                return res
            finally:
                flow_facts_synthetic[0] = False

        local_flow.local_flows_for_call = local_counted
    tree_frontend.parse = parse_counted
    wrap(source_blocks, "reconstruct_source", "reconstruct")
    wrap(flow_facts, "flows_for_source", "flows_for_source")
    wrap(flow_facts, "build_flows", "build_flows")
    wrap(evidence, "_meta_for", "meta_for")
    wrap(evidence, "_fn_ops", "fn_ops")
    t_import = time.perf_counter()
    store = Store(Path(db), Path(root), read_only=True)
    t_open = time.perf_counter()
    # query_request / public API call from before invocation to consumed result
    result = store.query_indexed(command, target, evidence=(command == "inspect"))
    t_query = time.perf_counter()
    blob = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    t_ser = time.perf_counter()
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    peak_mib = peak / (1048576.0 if sys.platform == "darwin" else 1024.0)
    local_stats = info.get("local_stats") or {}
    row = {
        "command": command, "target": target,
        "import_ms": round((t_import - t0) * 1000, 2),
        "open_ms": round((t_open - t_import) * 1000, 2),
        "query_ms": round((t_query - t_open) * 1000, 2),
        "serialize_ms": round((t_ser - t_query) * 1000, 2),
        "total_ms": round((t_ser - t0) * 1000, 2),
        "peak_mib": round(peak_mib, 2),
        "local": bool(info.get("local")),
        "local_reason": info.get("local_reason"),
        "cache": info.get("cache"),
        "source_bytes_decoded": local_stats.get("source_bytes", 0),
        "meta_bytes_decoded": local_stats.get("meta_bytes", 0) + local_stats.get("metadata_decompress_bytes", 0),
        "blocks_decompressed": local_stats.get("blocks", 0),
        "read_ranges": local_stats.get("ranges") or [],
        "reconstruct_calls": stats.get("reconstruct_n", 0),
        "flows_for_source_calls": stats.get("flows_for_source_n", 0),
        "meta_for_calls": stats.get("meta_for_n", 0),
        "fn_ops_calls": stats.get("fn_ops_n", 0),
        "parses": parsed["parses"],
        "unrelated_functions_parsed": sum(
            max(0, p.get("nonempty_functions", 0) - 1)
            for p in parsed["parses"] if p.get("synthetic")),
        "full_source_parses": sum(1 for p in parsed["parses"] if not p.get("synthetic")),
        "result_digest": _sha(blob),
        "result_keys": sorted(result.keys()) if isinstance(result, dict) else [],
        "exit_code": 0,
    }
    # Include metadata decode bytes from source_blocks stats if present.
    try:
        from codeatlas.source_blocks import blocks_present, load_meta
        if local_stats:
            row["metadata_decompress_bytes"] = local_stats.get("metadata_decompress_bytes", 0)
    except Exception:
        pass
    if out_path:
        with open(out_path, "w", encoding="utf8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    print(json.dumps(row, ensure_ascii=False, separators=(",", ":")))


def _run_worker(arguments, timeout=300):
    proc = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve())] + arguments,
                          capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError("worker failed rc=%s: %s" % (proc.returncode, proc.stderr[-500:]))
    lines = [l for l in proc.stdout.splitlines() if l.startswith("{")]
    if not lines:
        raise RuntimeError("worker returned no JSON: " + proc.stderr[-500:])
    return json.loads(lines[-1])


def _perf_70k_impl(base_dir, out_dir, rounds=3, skip_build=False, positions=None,
                   lang="js"):
    """Shared JS/C# 70k anti-spin measurement engine (fresh processes)."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    base_dir = Path(base_dir).resolve()
    new_dir = REPO
    if lang == "cs":
        if str(REPO) not in sys.path:
            sys.path.append(str(REPO))
        import scripts.backend_r3_b_cases as bc
        cs_meta = bc.anti_spin_cs_metadata()
        info = {}
        all_positions = []
        for sc in cs_meta["scenarios"]:
            info[sc["class"]] = {"kind": sc["kind"], "position": sc["position"],
                                 "anomaly_line": sc["anomaly_line"]}
            all_positions.append(sc["class"])
        const = cs_meta["const_variant"]
        info[const["class"]] = {"kind": "write", "position": 5000,
                                "anomaly_line": const["changed_line"]}
        all_positions.append(const["class"])
        build_worker = "build70k-cs"
    else:
        source, info = _anti_spin_source()
        all_positions = list(info.keys())
        build_worker = "build70k"
    if positions:
        all_positions = [p for p in all_positions if p in set(positions)]
    db_meta = {}
    build_rows = []
    for version, code_root in (("base", base_dir), ("new", new_dir)):
        root = out / ("build-" + version)
        if skip_build and (root / "data" / "db.sqlite3").is_file():
            row = {"build_s": None, "db_bytes": (root / "data" / "db.sqlite3").stat().st_size,
                   "reused": True}
        else:
            row = _run_worker(["--worker", build_worker, str(code_root), str(root)], timeout=1200)
            row["reused"] = False
        row["version"] = version
        build_rows.append(row)
        db_meta[version] = (root / "data" / "db.sqlite3", root)
    if lang == "cs":
        base_targets = _prepare_targets_cs(db_meta["base"][0], cs_meta)
        new_targets = _prepare_targets_cs(db_meta["new"][0], cs_meta)
    else:
        base_targets = _prepare_targets(db_meta["base"][0], info)
        new_targets = _prepare_targets(db_meta["new"][0], info)
    target_check = []
    for name in all_positions:
        b, n = base_targets.get(name), new_targets.get(name)
        ok = bool(b and n and b["inspect_target"] == n["inspect_target"]
                  and b["caller"] == n["caller"])
        target_check.append({"position": name, "same_id": ok,
                             "inspect_target": n["inspect_target"] if n else None})
    rows = []
    run_id = "r3b-70k-%s-%s" % (lang, time.strftime("%Y%m%d-%H%M%S"))
    for rnd in range(1, int(rounds) + 1):
        versions = (("base", base_dir), ("new", new_dir)) if rnd % 2 else (("new", new_dir), ("base", base_dir))
        for version, code_root in versions:
            db, root = db_meta[version]
            targets = base_targets if version == "base" else new_targets
            for name in all_positions:
                tgt = targets[name]
                for command, target in (("compare", tgt["compare_target"]),
                                        ("trace", tgt["caller"]),
                                        ("inspect", tgt["inspect_target"])):
                    row = _run_worker(["--worker", "query70k", str(code_root), str(db),
                                       str(root), command, target, ""], timeout=300)
                    row.update({"run_id": run_id, "version": version, "round": rnd,
                                "position": name, "scenario": name})
                    rows.append(row)
    prefix = "perf-70k-cs" if lang == "cs" else "perf-70k"
    with (out / (prefix + ".jsonl")).open("w", encoding="utf8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    summary = {"run_id": run_id, "language": "csharp" if lang == "cs" else "javascript",
               "rounds": int(rounds), "targets": target_check,
               "targets_consistent": all(t["same_id"] for t in target_check),
               "build": build_rows,
               "commands": {}, "gates": {}}
    for command in ("compare", "trace", "inspect"):
        per = {}
        for version in ("base", "new"):
            vals = [r["query_ms"] for r in rows if r["command"] == command and r["version"] == version]
            per[version] = {"n": len(vals), "median_ms": round(_median(vals), 2) if vals else None,
                            "p95_ms": round(_p95(vals), 2) if vals else None,
                            "max_ms": round(max(vals), 2) if vals else None,
                            "all_raw_ms": [round(v, 2) for v in vals]}
        summary["commands"][command] = per
    # Workload assertions for candidate inspect rows.
    insp = [r for r in rows if r["command"] == "inspect" and r["version"] == "new"]
    summary["inspect_workload"] = {
        "local_hits": sum(1 for r in insp if r["local"]),
        "full_fallbacks": sum(1 for r in insp if not r["local"]),
        "reconstruct_calls": sum(r.get("reconstruct_calls", 0) for r in insp),
        "flows_for_source_calls": sum(r.get("flows_for_source_calls", 0) for r in insp),
        "max_source_bytes_decoded": max((r.get("source_bytes_decoded") or 0 for r in insp), default=0),
        "max_meta_bytes_decoded": max((r.get("meta_bytes_decoded") or 0 for r in insp), default=0),
        "max_unrelated_functions_parsed": max(
            (r.get("unrelated_functions_parsed") or 0 for r in insp), default=0),
        "full_source_parses": sum(r.get("full_source_parses", 0) for r in insp),
        "max_peak_mib": max((r.get("peak_mib") or 0 for r in insp), default=0),
    }
    base_i = summary["commands"]["inspect"]["base"]["median_ms"]
    new_i = summary["commands"]["inspect"]["new"]
    summary["gates"]["inspect_median_le_1500ms"] = bool(new_i["median_ms"] is not None and new_i["median_ms"] <= 1500)
    summary["gates"]["inspect_median_le_40pct_base"] = bool(
        base_i and new_i["median_ms"] is not None and new_i["median_ms"] <= 0.4 * base_i)
    summary["gates"]["inspect_p95_le_2500ms"] = bool(new_i["p95_ms"] is not None and new_i["p95_ms"] <= 2500)
    insp_w = summary["inspect_workload"]
    summary["gates"]["inspect_all_local"] = bool(insp) and insp_w["local_hits"] == len(insp)
    summary["gates"]["inspect_no_reconstruct"] = insp_w["reconstruct_calls"] == 0
    summary["gates"]["inspect_no_flows_for_source"] = insp_w["flows_for_source_calls"] == 0
    summary["gates"]["inspect_unrelated_functions_zero"] = insp_w["max_unrelated_functions_parsed"] == 0
    summary["gates"]["inspect_full_source_parses_zero"] = insp_w["full_source_parses"] == 0
    summary["gates"]["inspect_source_decode_le_1mib"] = insp_w["max_source_bytes_decoded"] <= (1 << 20)
    summary["gates"]["inspect_meta_decode_le_2mib"] = insp_w["max_meta_bytes_decoded"] <= (2 << 20)
    non_insp = [r for r in rows if r["version"] == "new" and r["command"] in ("compare", "trace")]
    summary["gates"]["compare_trace_no_flow_build"] = all(
        (r.get("reconstruct_calls") or 0) == 0 and (r.get("flows_for_source_calls") or 0) == 0
        for r in non_insp)
    for cmd, limit_fn in (("compare", lambda b: 1.2 * b + 10), ("trace", lambda b: 1.2 * b + 10)):
        b = summary["commands"][cmd]["base"]["median_ms"]
        n = summary["commands"][cmd]["new"]["median_ms"]
        summary["gates"][cmd + "_within_120pct_plus_10ms"] = bool(b is not None and n is not None and n <= limit_fn(b))
    bbuild = next((r for r in build_rows if r["version"] == "base"), {})
    nbuild = next((r for r in build_rows if r["version"] == "new"), {})
    if bbuild.get("build_s") and nbuild.get("build_s"):
        summary["gates"]["build_le_130pct_base"] = nbuild["build_s"] <= 1.3 * bbuild["build_s"]
    if bbuild.get("db_bytes") and nbuild.get("db_bytes"):
        summary["gates"]["db_bytes_le_130pct_base"] = nbuild["db_bytes"] <= 1.3 * bbuild["db_bytes"]
    (out / (prefix + "-summary.json")).write_text(json.dumps(summary, ensure_ascii=False, indent=1))
    return summary


def perf_70k(base_dir, out_dir, rounds=3, skip_build=False, positions=None):
    """Measure the 7-position JS 70k anti-spin workload in fresh processes."""
    return _perf_70k_impl(base_dir, out_dir, rounds=rounds, skip_build=skip_build,
                          positions=positions, lang="js")


def perf_70k_cs(base_dir, out_dir, rounds=3, skip_build=False, positions=None):
    """Measure the C# 70k logical twin (separate timings from JS)."""
    return _perf_70k_impl(base_dir, out_dir, rounds=rounds, skip_build=skip_build,
                          positions=positions, lang="cs")


# ---------------------------------------------------------------------------
# 1/8/32 MiB target-in-filler scale test
# ---------------------------------------------------------------------------

_FILLER_JS = ("  m{i}(a, b) {{ let x = a + {i}; this.field = x; helper(x); "
              "if (b) {{ this.field = x + 1; }} return x; }}\n")


def _make_scale_source(lang, size_bytes, place, target_extra=0):
    """One localizable target method (<=4KiB, 16-32 ops) in unrelated fillers."""
    if lang == "js":
        header = "function helper(x) { return x + 1; }\nclass Big {\n  field = 0;\n"
        filler = _FILLER_JS
        target = ("  target(ok, x) {\n    let y = x + 13;\n    if (ok) { y = 92; }\n"
                  "    this.field = helper(y);\n    helper(y);\n"
                  "    if (ok && y > 0) { this.field = y + 1; }\n    return y;\n  }\n")
        footer = "}\n"
    else:
        header = "namespace N {\nclass Big {\n  int field = 0;\n"
        filler = ("  public int M{i}(int a, int b) {{ int x = a + {i}; this.field = x; "
                  "Helper(x); if (b > 0) {{ this.field = x + 1; }} return x; }}\n")
        target = ("  public int Target(bool ok, int x) {\n    int y = x + 13;\n"
                  "    if (ok) { y = 92; }\n    this.field = Helper(y);\n    Helper(y);\n"
                  "    if (ok && y > 0) { this.field = y + 1; }\n    return y;\n  }\n")
        footer = "  int Helper(int x) { return x + 1; }\n}\n}\n"
    head_size = len(header.encode()) + len(target.encode()) + len(footer.encode())
    fillers = []
    i = 0
    total = head_size
    while total < size_bytes:
        s = filler.format(i=i)
        fillers.append(s)
        total += len(s.encode())
        i += 1
    pos = 0 if place == "head" else (len(fillers) // 2 if place == "mid" else len(fillers))
    body = header + "".join(fillers[:pos]) + target + "".join(fillers[pos:]) + footer
    extra = size_bytes - len(body.encode())
    if extra > 0:
        body += "//" + "x" * max(0, extra - 4) + ("\n" if extra > 4 else "")
    return body


def _scale_target_id(conn, lang, size_bytes, place):
    path = f"scale_{lang}_{size_bytes}_{place}." + ("js" if lang == "js" else "cs")
    rows = conn.execute("""SELECT o.id, s.value AS oid, o.kind, o.line, o.col,
            c.value AS caller
        FROM ca_operation o JOIN ca_string s ON s.id=o.id
        JOIN ca_string c ON c.id=o.caller
        JOIN ca_node n ON n.id=o.caller AND n.part=o.part
        JOIN ca_string nm ON nm.id=n.name
        JOIN ca_partition p ON p.id=o.part JOIN ca_string ps ON ps.id=p.path
        WHERE ps.value=? AND nm.value IN ('target','Target')
        ORDER BY o.line, o.col, s.value LIMIT 1""", (path,)).fetchone()
    if rows is None:
        raise RuntimeError("scale target operation missing for %s" % path)
    return rows


def _worker_build_scale(args):
    code_root, root_s, lang, size_mib, places_csv = args[:5]
    low_density = bool(int(args[5])) if len(args) > 5 else False
    _enter_code_root(code_root)
    if str(REPO) not in sys.path:
        sys.path.append(str(REPO))
    import scripts.backend_r3_b_cases as bc
    from codeatlas.store import Store
    root = Path(root_s)
    root.mkdir(parents=True, exist_ok=True)
    places = [p for p in str(places_csv).split(",") if p]
    targets = {}
    for place in places:
        info = bc.generate_target_workspace(root, lang, int(size_mib), place,
                                            low_density=low_density)
        targets[place] = {"target_op": info["target_op_id"],
                          "path": info["path"], "source_bytes": info["source_bytes"]}
    db = root / "data" / "db.sqlite3"
    for stale in (db, Path(str(db) + "-wal"), Path(str(db) + "-shm")):
        if stale.exists():
            stale.unlink()
    t = time.perf_counter()
    out = Store(db, root).publish_workspace()
    build_s = time.perf_counter() - t
    conn = sqlite3.connect(str(db))
    try:
        for place in places:
            exists = conn.execute("""SELECT 1 FROM ca_operation o
                JOIN ca_string s ON s.id=o.id WHERE s.value=? LIMIT 1""",
                (targets[place]["target_op"],)).fetchone()
            targets[place]["exists"] = bool(exists)
    finally:
        conn.close()
    print(json.dumps({"build_s": round(build_s, 4), "db_bytes": db.stat().st_size,
                      "source_bytes": sum(t["source_bytes"] for t in targets.values()),
                      "targets": targets}, ensure_ascii=False))


def _worker_scale_cold(args):
    code_root, db, root, lang, size_mib, place, target, out_path = args[:8]
    t0 = time.perf_counter()
    _enter_code_root(code_root)
    import resource
    info = {}
    from codeatlas import evidence, source_blocks
    try:
        from codeatlas import local_flow
    except Exception:
        local_flow = None
    from codeatlas.frontends import flow_facts, tree_frontend
    from codeatlas.store import Store
    stats = collections.Counter()
    parsed = []

    def wrap(mod, name, label):
        orig = getattr(mod, name)

        def wrapped(*a, **k):
            stats[label + "_n"] += 1
            return orig(*a, **k)
        setattr(mod, name, wrapped)

    orig_parse = tree_frontend.parse
    active = [False]

    def parse_counted(text, path, language, **kw):
        p = orig_parse(text, path, language, **kw)
        nonempty = 0
        try:
            raw = text.encode("utf8")
            for _key, fn in (getattr(p, "functions", {}) or {}).items():
                try:
                    start, end = int(fn.span.start_offset or 0), int(fn.span.end_offset or 0)
                    span = raw[start:end]
                    lo, hi = span.find(b"{"), span.rfind(b"}")
                    if lo >= 0 and hi > lo and span[lo + 1:hi].strip():
                        nonempty += 1
                except Exception:
                    nonempty += 1
        except Exception:
            pass
        parsed.append({"chars": len(text.encode("utf8")),
                       "functions": len(getattr(p, "functions", {}) or {}),
                       "nonempty_functions": nonempty,
                       "synthetic": active[0], "path": path})
        return p

    tree_frontend.parse = parse_counted
    if local_flow is not None:
        orig_local = local_flow.local_flows_for_call

        def local_counted(reader, *a, **k):
            active[0] = True
            try:
                res = orig_local(reader, *a, **k)
                st = dict(getattr(reader, "_local_flow_stats", None) or {})
                info["local"] = res is not None
                info["local_stats"] = st
                info["local_reason"] = st.get("reason")
                return res
            finally:
                active[0] = False

        local_flow.local_flows_for_call = local_counted
    wrap(source_blocks, "reconstruct_source", "reconstruct")
    wrap(flow_facts, "flows_for_source", "flows_for_source")
    t_import = time.perf_counter()
    store = Store(Path(db), Path(root), read_only=True)
    t_open = time.perf_counter()
    result = store.query_indexed("inspect", target, evidence=True)
    t_query = time.perf_counter()
    blob = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    t_ser = time.perf_counter()
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    peak_mib = peak / (1048576.0 if sys.platform == "darwin" else 1024.0)
    ls = info.get("local_stats") or {}
    row = {
        "lang": lang, "size": int(size_mib), "place": place,
        "import_ms": round((t_import - t0) * 1000, 2),
        "open_ms": round((t_open - t_import) * 1000, 2),
        "query_ms": round((t_query - t_open) * 1000, 2),
        "serialize_ms": round((t_ser - t_query) * 1000, 2),
        "total_ms": round((t_ser - t0) * 1000, 2),
        "peak_mib": round(peak_mib, 2), "local": bool(info.get("local")),
        "local_reason": info.get("local_reason"),
        "cache": ls.get("cache"),
        "source_bytes_decoded": ls.get("source_bytes", 0),
        "meta_bytes_decoded": ls.get("meta_bytes", 0) + ls.get("metadata_decompress_bytes", 0),
        "metadata_decompress_bytes": ls.get("metadata_decompress_bytes", 0),
        "blocks_decompressed": ls.get("blocks", 0),
        "decompressed_blocks": ls.get("decompressed_blocks", 0),
        "decompress_calls": ls.get("decompress_calls", 0),
        "read_ranges": ls.get("ranges") or [],
        "reconstruct_calls": stats.get("reconstruct_n", 0),
        "flows_for_source_calls": stats.get("flows_for_source_n", 0),
        "parses": parsed,
        "unrelated_functions_parsed": sum(
            max(0, p["nonempty_functions"] - 1) for p in parsed if p["synthetic"]),
        "full_source_parses": sum(1 for p in parsed if not p["synthetic"]),
        "result_digest": _sha(blob), "exit_code": 0,
    }
    if out_path:
        with open(out_path, "a", encoding="utf8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    print(json.dumps(row, ensure_ascii=False, separators=(",", ":")))


def _worker_scale_hot(args):
    code_root, db, root, targets_json, out_path = args[:5]
    t0 = time.perf_counter()
    _enter_code_root(code_root)
    from codeatlas import local_flow
    from codeatlas.store import Store
    store = Store(Path(db), Path(root), read_only=True)
    targets = json.loads(Path(targets_json).read_text())
    # one warmup per target excluded from stats
    for item in targets:
        store.query_indexed("inspect", item["target_op"], evidence=True)
    times = []
    per_target = collections.defaultdict(list)
    for _ in range(100):
        for item in targets:
            s = time.perf_counter()
            res = store.query_indexed("inspect", item["target_op"], evidence=True)
            elapsed = (time.perf_counter() - s) * 1000.0
            times.append(elapsed)
            per_target[item["target_op"]].append(elapsed)
            assert res.get("rows")
    row = {"targets": [t["target_op"] for t in targets],
           "iterations": len(times), "p50_ms": round(_median(times), 2),
           "p95_ms": round(_p95(times), 2), "max_ms": round(max(times), 2),
           "all_ms": [round(x, 2) for x in times], "total_ms": round((time.perf_counter() - t0) * 1000, 2),
           "per_target": {k: {"p50_ms": round(_median(v), 2), "p95_ms": round(_p95(v), 2),
                              "max_ms": round(max(v), 2)} for k, v in per_target.items()},
           "exit_code": 0}
    if out_path:
        with open(out_path, "w", encoding="utf8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    print(json.dumps({k: v for k, v in row.items() if k != "all_ms"}, ensure_ascii=False))


def perf_32mib(base_dir, out_dir, sizes=(1, 8, 32), langs=("js", "cs"),
               positions=("head", "middle", "tail"), cold_runs=5, hot_rounds=1,
               build=True, reuse=False, low_density=False):
    """B4.1 target-in-filler scale test using frozen b_cases fixtures."""
    if str(REPO) not in sys.path:
        sys.path.append(str(REPO))
    import scripts.backend_r3_b_cases as bc
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    positions = tuple("middle" if p in ("mid", "middle") else p for p in positions)
    base_dir = Path(base_dir).resolve()
    new_dir = REPO
    rows = []
    builds = []
    hot_rows = []
    places_csv = ",".join(positions)
    low_flag = "1" if low_density else "0"
    for lang in langs:
        for size_mib in sizes:
            tag = f"{lang}-{size_mib}m"
            root_new = out / "new" / tag
            root_base = out / "base" / tag
            db_new = root_new / "data" / "db.sqlite3"
            db_base = root_base / "data" / "db.sqlite3"
            new_targets = {}
            base_targets = {}
            if build:
                bnew = _run_worker(["--worker", "build-scale", str(new_dir), str(root_new),
                                    lang, str(size_mib), places_csv, low_flag], timeout=3600)
                bnew.update({"version": "new", "tag": tag})
                builds.append(bnew)
                new_targets = bnew["targets"]
                if base_dir.is_dir():
                    bbase = _run_worker(["--worker", "build-scale", str(base_dir), str(root_base),
                                         lang, str(size_mib), places_csv, low_flag], timeout=3600)
                    bbase.update({"version": "base", "tag": tag})
                    builds.append(bbase)
                    base_targets = bbase["targets"]
            else:
                for place in positions:
                    plan = bc.plan_target_file(lang, size_mib, place, low_density=low_density)
                    path = bc.target_path(lang, size_mib, place, low_density=low_density)
                    op = "op:%s:L%d:C%d:%s:1" % (path, plan["target_op_line"],
                                                 plan["target_op_col"], plan["target_op_kind"])
                    new_targets[place] = {"target_op": op, "path": path}
                    base_targets[place] = {"target_op": op, "path": path}
            for place in positions:
                n_tgt = new_targets.get(place)
                if not n_tgt:
                    continue
                for run in range(1, int(cold_runs) + 1):
                    r = _run_worker(["--worker", "scale-cold", str(new_dir), str(db_new),
                                     str(root_new), lang, str(size_mib), place,
                                     n_tgt["target_op"], ""], timeout=600)
                    r.update({"version": "new", "run": run, "tag": tag + "-" + place,
                              "place": place, "phase": "cold"})
                    rows.append(r)
                    b_tgt = base_targets.get(place)
                    if b_tgt and db_base.is_file():
                        rb = _run_worker(["--worker", "scale-cold", str(base_dir), str(db_base),
                                          str(root_base), lang, str(size_mib), place,
                                          b_tgt["target_op"], ""], timeout=600)
                        rb.update({"version": "base", "run": run, "tag": tag + "-" + place,
                                   "place": place, "phase": "cold"})
                        rows.append(rb)
            if hot_rounds:
                tpath = out / f"targets-{tag}.json"
                tpath.write_text(json.dumps([
                    {"place": p, "target_op": new_targets[p]["target_op"]}
                    for p in positions if p in new_targets]))
                for hr in range(int(hot_rounds)):
                    h = _run_worker(["--worker", "scale-hot", str(new_dir), str(db_new),
                                     str(root_new), str(tpath), ""], timeout=900)
                    h.update({"lang": lang, "size": size_mib, "tag": tag, "round": hr + 1})
                    hot_rows.append(h)
    with (out / "scale.jsonl").open("w", encoding="utf8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    with (out / "hotspot.jsonl").open("w", encoding="utf8") as fh:
        for row in hot_rows:
            fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    summary = {"builds": builds, "cold_rows": len(rows), "hot_rows": len(hot_rows),
               "groups": {}, "gates": {}}
    by = collections.defaultdict(list)
    for row in rows:
        by[(row["lang"], row["size"], row["version"], row["place"])].append(row)
    for key, rs in sorted(by.items()):
        vals = [r["query_ms"] for r in rs]
        summary["groups"]["-".join(map(str, key))] = {
            "n": len(vals), "median_ms": round(_median(vals), 2), "p95_ms": round(_p95(vals), 2),
            "max_ms": round(max(vals), 2),
            "local_hits": sum(1 for r in rs if r.get("local")),
            "max_source_bytes": max((r.get("source_bytes_decoded") or 0 for r in rs), default=0),
            "max_meta_bytes": max((r.get("meta_bytes_decoded") or 0 for r in rs), default=0),
            "max_blocks": max((r.get("blocks_decompressed") or 0 for r in rs), default=0),
            "max_peak_mib": max((r.get("peak_mib") or 0 for r in rs), default=0),
            "unrelated_functions_parsed": max((r.get("unrelated_functions_parsed") or 0 for r in rs), default=0),
            "full_source_parses": sum(r.get("full_source_parses", 0) for r in rs),
        }
    new_rows = [r for r in rows if r["version"] == "new"]
    summary["gates"]["all_new_local"] = bool(new_rows) and all(r.get("local") for r in new_rows)
    summary["gates"]["no_full_source_parse"] = all(r.get("full_source_parses", 0) == 0 for r in new_rows)
    summary["gates"]["no_reconstruct"] = all(r.get("reconstruct_calls", 0) == 0 for r in new_rows)
    summary["gates"]["source_decode_le_1mib"] = all((r.get("source_bytes_decoded") or 0) <= (1 << 20) for r in new_rows)
    summary["gates"]["meta_decode_le_2mib"] = all((r.get("meta_bytes_decoded") or 0) <= (2 << 20) for r in new_rows)
    summary["gates"]["peak_lt_200mib"] = all((r.get("peak_mib") or 0) < 200 for r in new_rows)
    summary["gates"]["unrelated_functions_parsed_zero"] = all(
        (r.get("unrelated_functions_parsed") or 0) == 0 for r in new_rows)
    summary["gates"]["hot_p95_le_100ms"] = bool(hot_rows) and all(
        (h.get("p95_ms") or 0) <= 100 for h in hot_rows)
    for size in (8, 32):
        for lang in langs:
            for place in positions:
                key = f"{lang}-{size}-new-{place}"
                small_mib = 1 if size == 8 else 8
                small = f"{lang}-{small_mib}-new-{place}"
                g = summary["groups"].get(key)
                if g and size == 32 and summary["groups"].get(small):
                    med = g["median_ms"]
                    small_med = summary["groups"][small]["median_ms"]
                    summary["gates"][f"cold_med_{key}_le_300ms"] = med <= 300
                    summary["gates"][f"cold_med_{key}_le_2x_small_plus_30"] = med <= 2 * small_med + 30
    (out / "scale-summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1))
    return summary


# ---------------------------------------------------------------------------
# Independent annotations (B3.1 120 labelled operations)
# ---------------------------------------------------------------------------

def _evaluate_annotations_product_rows(work_dir, rows, out_dir, include_holdout=False):
    """Evaluate rb-annotation-1 rows with b_cases' template-truth comparator."""
    import scripts.backend_r3_b_cases as bc
    from codeatlas import local_flow
    from codeatlas.store import Store
    work = Path(work_dir)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    selected = [r for r in rows if include_holdout or r.get("split") != "holdout"]
    calls = []
    orig_local = None
    try:
        orig_local = local_flow.local_flows_for_call

        def counted(reader, *a, **k):
            res = orig_local(reader, *a, **k)
            st = dict(getattr(reader, "_local_flow_stats", None) or {})
            calls.append({"hit": res is not None, "reason": st.get("reason"),
                          "mode": st.get("mode")})
            return res

        local_flow.local_flows_for_call = counted
    except Exception:
        orig_local = None
    results = []
    summary = collections.Counter()
    errors = []
    try:
        for corrupt in (False, True):
            subset = [r for r in selected
                      if (r.get("mode") == "partial" or r.get("partial_allowed")) == corrupt]
            if not subset:
                continue
            label = "corrupt" if corrupt else "strict"
            root = out / ("annotation-src-" + label)
            if root.exists():
                shutil.rmtree(root)
            root.mkdir(parents=True)
            bc.make_annotation_workspace(subset, root, corrupt=corrupt)
            db = out / ("annotation-" + label + ".sqlite3")
            for stale in (db, Path(str(db) + "-wal"), Path(str(db) + "-shm")):
                if stale.exists():
                    stale.unlink()
            store = Store(db, root)
            if corrupt:
                store.publish_workspace(allow_partial=True)
            else:
                store.publish_workspace()
            ro = Store(db, root, read_only=True)
            try:
                for case in subset:
                    calls.clear()
                    q = case.get("query") or {}
                    row = None
                    trace_error = None
                    try:
                        tres = ro.query_indexed(q.get("op", "trace"), q.get("target", case.get("entry")),
                                                evidence=True, limit=int(q.get("limit", 64)))
                        row = (tres.get("rows") or [None])[0]
                    except Exception as exc:
                        trace_error = type(exc).__name__ + ":" + str(exc)[:160]
                    trace_calls = list(calls)
                    ok_t, probs_t = bc.evaluate_annotation(case, row)
                    op = bc._find_operation(row, case) if row else None
                    trace_evidence = (op or {}).get("evidence")
                    # inspect the exact frozen operation ID
                    irow = None
                    inspect_error = None
                    try:
                        ires = ro.query_indexed("inspect", case["op_id"], evidence=True)
                        irow = (ires.get("rows") or [None])[0]
                    except Exception as exc:
                        inspect_error = type(exc).__name__ + ":" + str(exc)[:160]
                    inspect_calls = calls[len(trace_calls):]
                    ok_i, probs_i = bc.evaluate_annotation(case, irow)
                    inspect_evidence = (irow or {}).get("evidence")
                    same = (trace_evidence == inspect_evidence) if (trace_evidence is not None
                                                                     or inspect_evidence is not None) else True
                    ok = bool(ok_t and ok_i and (same or case.get("mode") == "partial"
                                                 or case.get("partial_allowed")))
                    loc = [c for c in trace_calls + inspect_calls]
                    row_out = {
                        "id": case.get("id"), "lang": case.get("lang"),
                        "group": case.get("group"), "split": case.get("split"),
                        "mode": case.get("mode"), "path": case.get("path"),
                        "op": case.get("op_id"), "ok": ok,
                        "trace_ok": ok_t, "inspect_ok": ok_i,
                        "trace_inspect_evidence_equal": same,
                        "trace_problems": probs_t, "inspect_problems": probs_i,
                        "trace_error": trace_error, "inspect_error": inspect_error,
                        "actual_trace_op": op,
                        "actual_inspect_op": irow,
                        "local_hit": any(c["hit"] for c in loc),
                        "local_reasons": sorted({str(c["reason"]) for c in loc if c["reason"]}),
                        "must_not_unique": case.get("must_not_unique"),
                    }
                    results.append(row_out)
                    summary["cases"] += 1
                    summary["split_" + str(case.get("split"))] += 1
                    summary["lang_" + str(case.get("lang"))] += 1
                    summary["group_" + str(case.get("group"))] += 1
                    if ok:
                        summary["exact"] += 1
                    else:
                        errors.append({"id": case.get("id"), "problems":
                                       probs_t + probs_i})
                    if case.get("must_not_unique"):
                        summary["must_not_unique_cases"] += 1
                        if ok and "forbidden_unique" not in " ".join(probs_t + probs_i):
                            summary["must_not_unique_ok"] += 1
                    if any(c["hit"] for c in loc):
                        summary["cases_with_local_hit"] += 1
                    if any(not c["hit"] for c in loc):
                        summary["cases_with_full_fallback"] += 1
            finally:
                try:
                    ro.close()
                except Exception:
                    pass
                try:
                    store.close()
                except Exception:
                    pass
    finally:
        if orig_local is not None:
            local_flow.local_flows_for_call = orig_local
    summary["errors"] = len(errors)
    summary["exact_all"] = summary.get("exact", 0) == summary.get("cases", 0)
    result = {"status": "OK", "cases": summary.get("cases", 0),
              "exact": summary.get("exact", 0),
              "accuracy": round(summary.get("exact", 0) / summary.get("cases", 1), 4),
              "summary": dict(summary), "errors": errors,
              "include_holdout": bool(include_holdout),
              "rows": results}
    with (out / "annotations.jsonl").open("w", encoding="utf8") as fh:
        for r in results:
            fh.write(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n")
    (out / "annotations-summary.json").write_text(
        json.dumps({k: v for k, v in result.items() if k != "rows"},
                   ensure_ascii=False, indent=1))
    return result


def evaluate_annotations_product(work_dir, frozen_dir, out_dir, include_holdout=False):
    """Evaluate the frozen rb-annotation-1 cases through public trace/inspect."""
    path = Path(frozen_dir) / "b" / "annotations.jsonl"
    if not path.is_file():
        return {"status": "NOT_RUN", "reason": "annotations.jsonl missing",
                "cases": 0}
    rows = [json.loads(l) for l in path.read_text(encoding="utf8").splitlines() if l.strip()]
    if not rows or rows[0].get("schema") != "rb-annotation-1":
        return {"status": "NOT_RUN", "reason": "not rb-annotation-1", "cases": 0}
    return _evaluate_annotations_product_rows(work_dir, rows, out_dir, include_holdout)


def evaluate_annotations(work_dir, cases_path, out_dir=None):
    """Evaluate annotations (rb-annotation-1) or the legacy simple schema."""
    cases_file = Path(cases_path)
    if not cases_file.is_file():
        return {"status": "NOT_RUN", "reason": "annotations file missing", "cases": 0}
    raw_rows = [json.loads(l) for l in cases_file.read_text(encoding="utf8").splitlines() if l.strip()]
    if raw_rows and raw_rows[0].get("schema") == "rb-annotation-1":
        out = Path(out_dir) if out_dir else cases_file.parent
        return _evaluate_annotations_product_rows(work_dir, raw_rows, out, include_holdout=True)
    work = Path(work_dir)
    rows = raw_rows
    out = Path(out_dir) if out_dir else cases_file.parent
    out.mkdir(parents=True, exist_ok=True)
    # Group by corpus, build/read a Store per workspace using an existing DB if
    # available next to the annotations (``<out>/api-db/<corpus>.sqlite3``).
    stores = {}
    try:
        from codeatlas.store import Store
        for corpus in ("frappe_crosslang", "orchard_small", "orchard_large"):
            db = out / "api-db" / (corpus + ".sqlite3")
            if db.is_file():
                stores[corpus] = Store(db, work / corpus / "workspace", read_only=True)
    except Exception:
        stores = {}
    selected = []
    exact = 0
    errors = []
    for case in rows:
        corpus = case.get("corpus") or "frappe_crosslang"
        store = stores.get(corpus)
        if store is None:
            errors.append({"id": case.get("id"), "error": "store_missing:" + corpus})
            continue
        target = case.get("op") or case.get("op_id")
        if not target:
            conn = sqlite3.connect(str(out / "api-db" / (corpus + ".sqlite3")))
            try:
                row = conn.execute("""SELECT s.value AS oid FROM ca_operation o
                    JOIN ca_string s ON s.id=o.id JOIN ca_partition p ON p.id=o.part
                    JOIN ca_string ps ON ps.id=p.path JOIN ca_string k ON k.id=o.kind
                    WHERE ps.value=? AND o.line=? AND o.col=? AND k.value=?
                    ORDER BY s.value LIMIT 1""", (case.get("path"), case.get("line"),
                                                  case.get("col"), case.get("kind"))).fetchone()
                target = row[0] if row else None
            finally:
                conn.close()
        if not target:
            errors.append({"id": case.get("id"), "error": "operation_not_found"})
            continue
        try:
            res = store.query_indexed("inspect", target, evidence=True)
            ev = (res.get("rows") or [{}])[0].get("evidence") or {}
        except Exception as exc:
            errors.append({"id": case.get("id"), "error": str(exc)[:200]})
            continue
        values = []
        for inp in ev.get("inputs") or []:
            origin = inp.get("origin") or {}
            if origin.get("kind") == "literal":
                values.append(origin.get("text"))
            for src in origin.get("sources") or []:
                if src.get("value") is not None:
                    values.append(src.get("value"))
        # Normalize numeric-looking literals for comparison with annotations.
        exp_values = case.get("values")
        ok = True
        details = {}
        if exp_values is not None:
            got = sorted(str(v) for v in values if v is not None)
            exp = sorted(str(v) for v in exp_values)
            if got != exp:
                ok = False
                details["values"] = {"got": got, "expected": exp}
        if case.get("unknown") is not None:
            actual_unknown = bool(ev.get("gaps")) and all(
                (i.get("origin") or {}).get("kind") in (None, "unknown")
                for i in ev.get("inputs") or [])
            if bool(case["unknown"]) != actual_unknown:
                ok = False
                details["unknown"] = {"got": actual_unknown, "expected": case["unknown"]}
        if case.get("gap"):
            if case["gap"] not in (ev.get("gaps") or []):
                ok = False
                details["gap"] = {"got": ev.get("gaps"), "expected": case["gap"]}
        if case.get("sources") is not None:
            got_sources = []
            for inp in ev.get("inputs") or []:
                origin = inp.get("origin") or {}
                for src in origin.get("sources") or []:
                    got_sources.append([src.get("line"), src.get("col")])
                if origin.get("line") is not None:
                    got_sources.append([origin.get("line"), origin.get("col")])
            got_sources = sorted({tuple(x) for x in got_sources if x[0] is not None})
            exp_sources = sorted({tuple(x) for x in case["sources"]})
            if got_sources != exp_sources:
                ok = False
                details["sources"] = {"got": [list(x) for x in got_sources],
                                      "expected": [list(x) for x in exp_sources]}
        row = {"id": case.get("id"), "corpus": corpus, "path": case.get("path"),
               "op": target, "ok": ok, "details": details,
               "gaps": ev.get("gaps"), "values": values}
        selected.append(row)
        if ok:
            exact += 1
        else:
            errors.append({"id": case.get("id"), "mismatch": details})
    for store in stores.values():
        try:
            store.close()
        except Exception:
            pass
    result = {"status": "OK", "cases": len(rows), "evaluated": len(selected),
              "exact": exact, "errors": errors,
              "accuracy": round(exact / len(selected), 4) if selected else None,
              "rows": selected[:50], "out": str(out)}
    with (out / "annotations.jsonl").open("w", encoding="utf8") as fh:
        for row in selected:
            fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    return result


# ---------------------------------------------------------------------------
# CLI / workers
# ---------------------------------------------------------------------------

def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "--worker":
        kind = argv[1]
        rest = argv[2:]
        if kind == "build70k":
            _worker_build70k(rest)
        elif kind == "build70k-cs":
            _worker_build70k_cs(rest)
        elif kind == "query70k":
            _worker_query70k(rest)
        elif kind == "build-scale":
            _worker_build_scale(rest)
        elif kind == "scale-cold":
            _worker_scale_cold(rest)
        elif kind == "scale-hot":
            _worker_scale_hot(rest)
        else:
            raise SystemExit("unknown worker: " + kind)
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("flow-equality")
    p.add_argument("--work-dir", required=True)
    p.add_argument("--out-dir", required=True)
    p.add_argument("--frozen-dir")
    p = sub.add_parser("api-equality")
    p.add_argument("--work-dir", required=True)
    p.add_argument("--out-dir", required=True)
    p.add_argument("--min-ops", type=int, default=600)
    p.add_argument("--frozen-dir")
    p = sub.add_parser("perf-70k")
    p.add_argument("--base-dir", required=True)
    p.add_argument("--out-dir", required=True)
    p.add_argument("--rounds", type=int, default=3)
    p.add_argument("--positions")
    p.add_argument("--skip-build", action="store_true")
    p = sub.add_parser("perf-70k-cs")
    p.add_argument("--base-dir", required=True)
    p.add_argument("--out-dir", required=True)
    p.add_argument("--rounds", type=int, default=3)
    p.add_argument("--positions")
    p.add_argument("--skip-build", action="store_true")
    p = sub.add_parser("perf-32mib")
    p.add_argument("--base-dir", required=True)
    p.add_argument("--out-dir", required=True)
    p.add_argument("--sizes", default="1,8,32")
    p.add_argument("--langs", default="js,cs")
    p.add_argument("--positions", default="head,middle,tail")
    p.add_argument("--cold-runs", type=int, default=5)
    p.add_argument("--hot-rounds", type=int, default=1)
    p.add_argument("--no-build", action="store_true")
    p.add_argument("--low-density", action="store_true")
    p = sub.add_parser("annotations")
    p.add_argument("--work-dir", required=True)
    p.add_argument("--cases", required=True)
    p.add_argument("--out-dir")
    p = sub.add_parser("annotations-product")
    p.add_argument("--work-dir", required=True)
    p.add_argument("--frozen-dir", required=True)
    p.add_argument("--out-dir", required=True)
    p.add_argument("--include-holdout", action="store_true")
    args = parser.parse_args(argv)
    if args.cmd == "flow-equality":
        result = flow_equality(args.work_dir, args.frozen_dir, args.out_dir)
    elif args.cmd == "api-equality":
        result = api_equality(args.work_dir, out_dir=args.out_dir, min_ops=args.min_ops,
                              frozen_dir=args.frozen_dir)
    elif args.cmd == "perf-70k":
        result = perf_70k(args.base_dir, args.out_dir, rounds=args.rounds,
                          skip_build=args.skip_build,
                          positions=args.positions.split(",") if args.positions else None)
    elif args.cmd == "perf-70k-cs":
        result = perf_70k_cs(args.base_dir, args.out_dir, rounds=args.rounds,
                             skip_build=args.skip_build,
                             positions=args.positions.split(",") if args.positions else None)
    elif args.cmd == "perf-32mib":
        result = perf_32mib(args.base_dir, args.out_dir,
                            sizes=tuple(int(x) for x in args.sizes.split(",")),
                            langs=tuple(args.langs.split(",")),
                            positions=tuple(args.positions.split(",")),
                            cold_runs=args.cold_runs, hot_rounds=args.hot_rounds,
                            build=not args.no_build, low_density=args.low_density)
    elif args.cmd == "annotations-product":
        result = evaluate_annotations_product(args.work_dir, args.frozen_dir,
                                              args.out_dir, args.include_holdout)
    else:
        result = evaluate_annotations(args.work_dir, args.cases, args.out_dir)
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
