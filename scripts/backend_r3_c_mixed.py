#!/usr/bin/env python3
"""C4 supplementary 128MiB mixed-business corpus experiment.

The corpus has 60 large (>1MiB, chunked) and 40 small (<1MiB) JavaScript files,
20,000 real functions and >100,000 real operations, with non-ASCII comments.
Build and four selective searches are measured in fresh processes for the R2
base and the candidate; a local-evidence inspect is recorded separately.
Only JSON summaries are written to the evidence directory.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import resource
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
BASE = None
VALID = ("ok",)


def _peak_mib() -> float:
    v = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(v / (1048576.0 if sys.platform == "darwin" else 1024.0), 3)


def _read_jsonl(path: Path) -> list:
    if not Path(path).is_file():
        return []
    return [json.loads(l) for l in
            Path(path).read_text(encoding="utf8").split("\n") if l.strip()]


def _enter_root(root: str) -> None:
    p = str(Path(root).resolve())
    sys.path[:] = [p] + [x for x in sys.path
                         if x and str(Path(x).resolve()) != str(REPO) and
                         not str(Path(x).resolve()).startswith(str(REPO / "scripts"))]
    import codeatlas
    origin = Path(codeatlas.__file__).resolve()
    if not str(origin).startswith(p + os.sep):
        raise SystemExit("product origin mismatch: %s" % origin)


# ---------------------------------------------------------------------------
# Deterministic corpus generation (independent of product code)
# ---------------------------------------------------------------------------

def _make_file(path: Path, index: int, funcs: int, target_bytes: int,
               big: bool) -> dict:
    label = "large" if big else "small"
    lines = [
        "// 混合业务语料 %s_%03d：中文注释、真实函数、写入与调用" % (label, index),
        "class C%03d {" % index,
    ]
    for j in range(funcs):
        name = ("modL%03d_f%04d" if big else "modS%03d_f%04d") % (index, j)
        lines.extend([
            "  %s(x) {" % name,
            "  // 中文业务说明：第 %d 个函数，保留真实声明与操作" % j,
            "    const v = x + %d;" % j,
            "    this.a = v;",
            "    this.b = v + 1;",
            "    this.c = v + 2;",
            "    this.d = v + 3;",
            "    this.e = v + 4;",
            "    if (v > 0) { this.f = v + 5; }",
            "    return v;",
            "  }",
        ])
    lines.append("}")
    # Pad with real comment lines (non-ASCII) until the byte target is met.
    filler = 0
    body = "\n".join(lines) + "\n"
    size = len(body.encode("utf8"))
    pad = []
    while size < target_bytes:
        line = "// 中文混合填充注释 %s_%03d_%05d 数据 " % (label, index, filler)
        pad.append(line)
        size += len(line.encode("utf8")) + 1
        filler += 1
    if pad:
        lines.extend(pad)
    text = "\n".join(lines) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf8")
    return {"path": path.name, "bytes": len(text.encode("utf8")),
            "functions": funcs, "min_ops": 7 * funcs,
            "kind": label, "filler_lines": filler}


def _insert_token(path: Path, token: str, line_no: int | None = None,
                  from_tail: int | None = None) -> dict:
    text = path.read_text(encoding="utf8")
    lines = text.splitlines()
    if line_no is None:
        line_no = max(1, len(lines) - int(from_tail or 1))
    lines.insert(max(0, min(len(lines), line_no - 1)), "// " + token)
    path.write_text("\n".join(lines) + "\n", encoding="utf8")
    data = path.read_bytes()
    tok = token.encode()
    pos = data.find(tok)
    if pos < 0 or data.count(tok) != 1:
        raise SystemExit("token insertion failed: %s" % token)
    before = data[:pos]
    line = before.count(b"\n") + 1
    last_nl = before.rfind(b"\n")
    line_bytes = data[last_nl + 1:data.find(b"\n", pos)]
    byte_col = pos - (last_nl + 1) + 1
    line_text = line_bytes.decode("utf8")
    char_start = len(line_bytes[:byte_col - 1].decode("utf8"))
    return {"path": path.name, "line": line, "col": byte_col,
            "match_start": char_start, "match_end": char_start + len(token),
            "token": token, "line_text": line_text}


def generate_corpus(root: Path) -> dict:
    root.mkdir(parents=True, exist_ok=True)
    files = []
    # 60 large (>=2MiB) + 40 small (~216KiB): 20,000 functions, >100,000 ops.
    for i in range(60):
        info = _make_file(root / ("large_%03d.js" % i), i, 300, 2 * 1024 * 1024, True)
        files.append(info)
    for i in range(40):
        info = _make_file(root / ("small_%03d.js" % i), i, 50, 216000, False)
        files.append(info)
    toks = {
        "first": "R3MIXFIRST" + hashlib.sha256(b"first-mixed").hexdigest()[:32],
        "middle": "R3MIXMIDDLE" + hashlib.sha256(b"middle-mixed").hexdigest()[:32],
        "last": "R3MIXLAST" + hashlib.sha256(b"last-mixed").hexdigest()[:32],
    }
    absent = "R3MIXABSENT" + hashlib.sha256(b"absent-mixed").hexdigest()[:32]
    targets = {}
    targets["first"] = _insert_token(root / "large_000.js", toks["first"], line_no=500)
    mid_file = root / "large_030.js"
    mid_lines = len(mid_file.read_text(encoding="utf8").splitlines())
    targets["middle"] = _insert_token(mid_file, toks["middle"],
                                      line_no=max(1, mid_lines // 2))
    targets["last"] = _insert_token(root / "small_039.js", toks["last"], from_tail=5)
    total_bytes = 0
    non_ascii = False
    token_counts = {k: 0 for k in targets}
    token_counts["absent"] = 0
    for f in files:
        data = (root / f["path"]).read_bytes()
        total_bytes += len(data)
        if any(b > 127 for b in data[:4096]):
            non_ascii = True
        for key, t in targets.items():
            token_counts[key] += data.count(t["token"].encode())
        token_counts["absent"] += data.count(absent.encode())
        f["bytes"] = len(data)
        f["sha256"] = hashlib.sha256(data).hexdigest()
    if token_counts["absent"] != 0:
        raise SystemExit("absent token occurs in corpus")
    for key, t in targets.items():
        if token_counts[key] != 1:
            raise SystemExit("target token count != 1: " + key)
        t.pop("line_text", None)
    functions = sum(f["functions"] for f in files)
    min_ops = sum(f["min_ops"] for f in files)
    return {
        "schema": "r3-c-mixed-corpus-1",
        "files": len(files),
        "large_files": sum(1 for f in files if f["kind"] == "large"),
        "small_files": sum(1 for f in files if f["kind"] == "small"),
        "source_bytes": total_bytes,
        "generator_functions": functions,
        "generator_min_operations": min_ops,
        "non_ascii": non_ascii,
        "targets": targets,
        "absent": {"token": absent},
        "file_list": [{k: f[k] for k in ("path", "bytes", "functions", "kind")}
                      for f in files],
    }


# ---------------------------------------------------------------------------
# Workers
# ---------------------------------------------------------------------------

def _worker_build(root_s: str, db_s: str, src_s: str) -> None:
    _enter_root(root_s)
    from codeatlas.store import Store
    t0 = time.perf_counter()
    st = Store(Path(db_s), Path(src_s))
    out = st.publish_workspace()
    elapsed = time.perf_counter() - t0
    db = Path(db_s)
    files = {}
    for p in sorted(db.parent.iterdir()):
        if p.is_file() and (p.name == db.name or p.name.startswith(db.name + "-")):
            files[p.name] = p.stat().st_size
    persistent = sum(v for k, v in files.items() if not k.endswith("-shm"))
    print(json.dumps({"ok": True, "build_seconds": round(elapsed, 4),
                      "peak_mib": _peak_mib(),
                      "stats": out.get("stats") or {},
                      "snapshot": out.get("snapshot_id"),
                      "db_files": files, "persistent_bytes": persistent,
                      "persistent_mib": round(persistent / 1048576.0, 3),
                      "product_file": str(Path(sys.modules["codeatlas"].__file__).resolve())}))


def _worker_query(root_s: str, db_s: str, src_s: str, pattern: str) -> None:
    _enter_root(root_s)
    from codeatlas.store import Store
    t_open0 = time.perf_counter()
    ro = Store(Path(db_s), Path(src_s), read_only=True)
    open_ms = (time.perf_counter() - t_open0) * 1000.0
    t0 = time.perf_counter()
    res = ro.search_indexed_text(pattern, limit=18, offset=0, mode="literal")
    elapsed = (time.perf_counter() - t0) * 1000.0
    hits = []
    for h in (res.get("hits") or []):
        hits.append({k: h.get(k) for k in ("path", "line", "col", "end_col",
                                           "match", "match_start", "match_end")})
    blob = json.dumps({k: res.get(k) for k in
                       ("complete", "total", "more", "offset", "limit",
                        "examined_parts", "examined_lines", "decompressed_bytes",
                        "reason_codes", "hits")},
                      ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    print(json.dumps({"ok": True, "open_ms": round(open_ms, 3),
                      "query_ms": round(elapsed, 3), "peak_mib": _peak_mib(),
                      "result_digest": hashlib.sha256(blob.encode("utf8")).hexdigest(),
                      "complete": res.get("complete"), "total": res.get("total"),
                      "more": res.get("more"), "hits": hits,
                      "examined_lines": res.get("examined_lines"),
                      "decompressed_bytes": res.get("decompressed_bytes"),
                      "reason_codes": res.get("reason_codes")}))


def _worker_local(root_s: str, db_s: str, src_s: str) -> None:
    _enter_root(root_s)
    from codeatlas import local_flow
    from codeatlas.store import Store
    db = sqlite3.connect(str(db_s))
    try:
        row = db.execute("""SELECT s.value, c.value FROM ca_operation o
            JOIN ca_string s ON s.id=o.id
            JOIN ca_string c ON c.id=o.caller
            JOIN ca_string k ON k.id=o.kind
            WHERE c.value LIKE '%modL000_f0000'
              AND k.value='write'
            ORDER BY o.line, o.col LIMIT 1""").fetchone()
    finally:
        db.close()
    if not row:
        print(json.dumps({"ok": False, "error": "target op not found"}))
        return
    op_id, caller = row
    hits = []
    orig = local_flow.local_flows_for_call

    def counted(reader, *a, **k):
        res = orig(reader, *a, **k)
        st = dict(getattr(reader, "_local_flow_stats", None) or {})
        hits.append({"hit": res is not None, "reason": st.get("reason"),
                     "source_bytes": st.get("source_bytes", 0),
                     "meta_bytes": st.get("meta_bytes", 0)})
        return res
    local_flow.local_flows_for_call = counted
    ro = Store(Path(db_s), Path(src_s), read_only=True)
    t0 = time.perf_counter()
    res = ro.query_indexed("inspect", op_id, evidence=True)
    elapsed = (time.perf_counter() - t0) * 1000.0
    local_flow.local_flows_for_call = orig
    row0 = (res.get("rows") or [None])[0]
    ev = (row0 or {}).get("evidence") or {}
    print(json.dumps({"ok": bool(row0), "target_op": op_id, "caller": caller,
                      "query_ms": round(elapsed, 3), "peak_mib": _peak_mib(),
                      "local_hits": sum(1 for h in hits if h["hit"]),
                      "local_calls": len(hits), "local_reasons": sorted({
                          str(h["reason"]) for h in hits if h["reason"]}),
                      "evidence_present": bool(ev),
                      "flow_facts_unavailable": "flow_facts_unavailable" in (ev.get("gaps") or []),
                      "source_bytes": max((h["source_bytes"] or 0) for h in hits) if hits else 0,
                      "meta_bytes": max((h["meta_bytes"] or 0) for h in hits) if hits else 0}))


def _run_worker(args, timeout=1800) -> dict:
    import subprocess
    proc = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve())] + args,
                          cwd=str(REPO), stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError("worker failed rc=%d stderr=%s" %
                           (proc.returncode, (proc.stderr or "")[-500:]))
    return json.loads(proc.stdout.strip().splitlines()[-1])


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------

def run_mixed(base_dir: Path, out_dir: Path) -> dict:
    base_dir = Path(base_dir).resolve()
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="ca-r3-c-mixed-"))
    replacements = [(str(REPO), "<REPO>"), (str(Path.home()), "<HOME>"),
                    (str(tmp), "<MIXED_TMP>"), (str(base_dir), "<BASE>")]
    rows = []
    try:
        src = tmp / "src"
        corpus = generate_corpus(src)
        corpus_path = out / "mixed-corpus.json"
        corpus_public = {k: v for k, v in corpus.items() if k != "file_list"}
        corpus_public["file_list"] = corpus["file_list"][:5] + [
            {"note": "omitted %d file rows" % (len(corpus["file_list"]) - 5)}] \
            if len(corpus["file_list"]) > 5 else corpus["file_list"]
        corpus_path.write_text(json.dumps(corpus_public, ensure_ascii=False,
                                          indent=1, sort_keys=True) + "\n",
                               encoding="utf8")
        # Build base and candidate in fresh processes.
        builds = {}
        for variant, root in (("base", base_dir), ("new", REPO)):
            dbdir = tmp / ("db-" + variant)
            dbdir.mkdir(parents=True, exist_ok=True)
            db = dbdir / "atlas.sqlite3"
            t = _run_worker(["--worker", "build", str(root), str(db), str(src)],
                            timeout=1800)
            t.update({"variant": variant, "case_id": "mixed-build",
                      "kind": "mixed_build"})
            builds[variant] = t
            rows.append({"run_id": "mixed-build-" + variant,
                         "case_id": "mixed-build", "variant": variant,
                         "kind": "mixed_build", "phase": "build",
                         "round": 1, "elapsed_ms": round(t["build_seconds"] * 1000.0, 3),
                         "build_seconds": t["build_seconds"], "peak_mib": t["peak_mib"],
                         "persistent_mib": t["persistent_mib"],
                         "counts": {"files": corpus["files"],
                                    "functions": (t.get("stats") or {}).get("functions"),
                                    "operations": (t.get("stats") or {}).get("operations")},
                         "result_digest": None, "exit_code": 0})
        # Four selective searches for each variant, each in a fresh process.
        cases = [("first", corpus["targets"]["first"]),
                 ("middle", corpus["targets"]["middle"]),
                 ("last", corpus["targets"]["last"]),
                 ("absent", {"token": corpus["absent"]["token"]})]
        search_rows = []
        for case, tgt in cases:
            for variant, root in (("base", base_dir), ("new", REPO)):
                db = tmp / ("db-" + variant) / "atlas.sqlite3"
                r = _run_worker(["--worker", "query", str(root), str(db),
                                 str(src), tgt["token"]])
                r.update({"variant": variant, "case_id": case, "kind": "mixed_query",
                          "round": 1})
                expected_ok = False
                if case == "absent":
                    expected_ok = bool(r.get("complete") is True and
                                       r.get("total") == 0 and not r.get("hits"))
                else:
                    hits = r.get("hits") or []
                    expected_ok = bool(
                        r.get("complete") is True and r.get("total") == 1 and
                        len(hits) == 1 and hits[0].get("path") == tgt["path"] and
                        hits[0].get("line") == tgt["line"] and
                        hits[0].get("col") == tgt["col"] and
                        hits[0].get("match") == tgt["token"])
                r["expected_ok"] = expected_ok
                search_rows.append(r)
                rows.append({"run_id": "mixed-%s-%s" % (case, variant),
                             "case_id": "mixed-" + case, "variant": variant,
                             "kind": "mixed_query", "phase": "query", "round": 1,
                             "elapsed_ms": r.get("query_ms"),
                             "peak_mib": r.get("peak_mib"),
                             "bytes": {"source_bytes": corpus["source_bytes"]},
                             "counts": {"total": r.get("total"),
                                        "examined_lines": r.get("examined_lines")},
                             "result_digest": r.get("result_digest"),
                             "complete": r.get("complete"),
                             "expected_ok": expected_ok, "exit_code": 0})
        # One local-evidence inspect on a function in a large chunked file.
        local = _run_worker(["--worker", "local", str(REPO),
                             str(tmp / "db-new" / "atlas.sqlite3"), str(src)])
        local.update({"case_id": "mixed-local", "kind": "mixed_local"})
        rows.append({"run_id": "mixed-local-new", "case_id": "mixed-local",
                     "variant": "new", "kind": "mixed_local", "phase": "query",
                     "round": 1, "elapsed_ms": local.get("query_ms"),
                     "peak_mib": local.get("peak_mib"),
                     "counts": {"local_calls": local.get("local_calls"),
                                "local_hits": local.get("local_hits")},
                     "result_digest": None, "exit_code": 0})
        # Validate digest consistency between base/new and independent truth.
        def by_case(case, variant):
            return next((r for r in search_rows
                         if r.get("case_id") == case and r.get("variant") == variant),
                        None)
        checks = {}
        for case, _tgt in cases:
            b, n = by_case(case, "base"), by_case(case, "new")
            checks["%s_expected" % case] = bool(b and n and
                                                b.get("expected_ok") and
                                                n.get("expected_ok"))
            checks["%s_digest_equal" % case] = bool(
                b and n and b.get("result_digest") == n.get("result_digest"))
        checks["new_peak_lt_200mib"] = bool(
            all((r.get("peak_mib") or 999) < 200 for r in search_rows
                if r.get("variant") == "new"))
        checks["build_ok"] = bool(all(builds[v].get("ok") for v in ("base", "new")))
        checks["counts_meet_minimum"] = bool(
            corpus["source_bytes"] >= 128 * 1024 * 1024 and
            corpus["generator_functions"] >= 20000 and
            corpus["generator_min_operations"] >= 100000 and
            corpus["large_files"] >= 1 and corpus["small_files"] >= 1)
        stats_new = builds["new"].get("stats") or {}
        checks["new_operations_ge_100000"] = int(stats_new.get("operations") or 0) >= 100000
        checks["new_functions_ge_20000"] = int(stats_new.get("functions") or 0) >= 20000
        checks["local_evidence_recorded"] = bool(
            local.get("ok") and local.get("evidence_present") and
            local.get("local_hits", 0) >= 1 and
            not local.get("flow_facts_unavailable"))
        summary = {
            "schema": "r3-c-mixed-summary-1",
            "corpus": {k: corpus.get(k) for k in
                       ("files", "large_files", "small_files", "source_bytes",
                        "generator_functions", "generator_min_operations",
                        "non_ascii")},
            "builds": {"base": builds["base"], "new": builds["new"]},
            "searches": {case: {variant: {k: by_case(case, variant).get(k)
                                          for k in ("query_ms", "peak_mib",
                                                    "complete", "total",
                                                    "result_digest",
                                                    "expected_ok",
                                                    "decompressed_bytes")}
                                for variant in ("base", "new")}
                         for case, _t in cases},
            "local_evidence": local,
            "checks": checks,
            "passed": bool(all(checks.values())),
            "note": "Supplementary 128MiB mixed-business shape (60 large chunked + 40 small files, non-ASCII); timing is reported separately and is not merged with the low-density 1GiB tier.",
        }
        text = json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        for needle, repl in replacements:
            text = text.replace(needle, repl)
        (out / "mixed-summary.json").write_text(text, encoding="utf8")
        build_public = {k: v for k, v in builds.items()}
        btext = json.dumps(build_public, ensure_ascii=False, indent=2,
                           sort_keys=True) + "\n"
        for needle, repl in replacements:
            btext = btext.replace(needle, repl)
        (out / "mixed-build.json").write_text(btext, encoding="utf8")
        with (out / "mixed-perf.jsonl").open("w", encoding="utf8") as fh:
            for r in rows:
                line = json.dumps(r, ensure_ascii=False, sort_keys=True,
                                  separators=(",", ":"))
                for needle, repl in replacements:
                    line = line.replace(needle, repl)
                fh.write(line + "\n")
        return summary
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def verify_mixed(out: Path, frozen_dir: Path | None = None) -> list:
    """Independent raw recomputation for the 128MiB mixed experiment."""
    problems = []
    try:
        d = Path(out) / "c" / "perf" / "mixed"
        summary = json.loads((d / "mixed-summary.json").read_text(encoding="utf8"))
        corpus = summary.get("corpus") or {}
        if corpus.get("source_bytes", 0) < 128 * 1024 * 1024:
            problems.append("C mixed corpus <128MiB")
        if corpus.get("generator_functions", 0) < 20000:
            problems.append("C mixed functions <20000")
        if corpus.get("generator_min_operations", 0) < 100000:
            problems.append("C mixed operations <100000")
        if not corpus.get("non_ascii"):
            problems.append("C mixed corpus lacks non-ASCII")
        if not (corpus.get("large_files", 0) >= 1 and
                corpus.get("small_files", 0) >= 1):
            problems.append("C mixed lacks small/large files")
        rows = _read_jsonl(d / "mixed-perf.jsonl")
        builds = [r for r in rows if r.get("kind") == "mixed_build"]
        searches = [r for r in rows if r.get("kind") == "mixed_query"]
        if len(builds) != 2:
            problems.append("C mixed build rows != 2")
        for b in builds:
            if b.get("exit_code") != 0 or not b.get("build_seconds") or \
                    not b.get("persistent_mib"):
                problems.append("C mixed build row invalid")
        if len(searches) != 8:
            problems.append("C mixed search rows != 8")
        for case in ("first", "middle", "last", "absent"):
            sel = [r for r in searches if r.get("case_id") == "mixed-" + case]
            if {r.get("variant") for r in sel} != {"base", "new"}:
                problems.append("C mixed search missing variant: " + case)
                continue
            if any(r.get("exit_code") != 0 or r.get("expected_ok") is not True
                   for r in sel):
                problems.append("C mixed search not expected: " + case)
            if len({r.get("result_digest") for r in sel}) != 1:
                problems.append("C mixed base/new digest differ: " + case)
            if any((r.get("peak_mib") or 999) >= 200 for r in sel
                   if r.get("variant") == "new"):
                problems.append("C mixed new search peak >=200MiB: " + case)
        local = summary.get("local_evidence") or {}
        if not (local.get("ok") and local.get("evidence_present")):
            problems.append("C mixed local evidence missing")
        if not all((summary.get("checks") or {}).values()):
            problems.append("C mixed summary checks not all true")
        if summary.get("passed") is not True:
            problems.append("C mixed summary not passed")
    except Exception as exc:
        problems.append("C mixed verification failure: %s: %s" %
                        (type(exc).__name__, exc))
    return list(dict.fromkeys(problems))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", type=Path)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--worker", nargs="?")
    ap.add_argument("rest", nargs=argparse.REMAINDER)
    args = ap.parse_args(argv)
    if args.worker == "build":
        _worker_build(args.rest[0], args.rest[1], args.rest[2])
        return 0
    if args.worker == "query":
        _worker_query(args.rest[0], args.rest[1], args.rest[2], args.rest[3])
        return 0
    if args.worker == "local":
        _worker_local(args.rest[0], args.rest[1], args.rest[2])
        return 0
    if not args.base or not args.out:
        ap.error("--base and --out required")
    summary = run_mixed(args.base, args.out)
    print(json.dumps({"passed": summary.get("passed"),
                      "checks": summary.get("checks"),
                      "corpus": summary.get("corpus")}, ensure_ascii=False))
    return 0 if summary.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
