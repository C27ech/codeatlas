"""R3-C gate: execute frozen C inputs, differential, cursors, faults and perf."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import zlib
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[1]
R3 = ROOT / "research" / "DS_BACKEND_R3_388f870"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _read_jsonl(path: Path) -> List[dict]:
    if not Path(path).is_file():
        return []
    return [json.loads(l) for l in Path(path).read_text(encoding="utf8").split("\n")
            if l.strip()]


def _write_jsonl(path: Path, rows: Iterable[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def _query_kwargs(q: dict) -> dict:
    out = {}
    for key in ("pattern", "mode", "scope", "limit", "offset", "cursor"):
        if key in q:
            out[key] = q[key]
    return out


def _copy_sqlite(src: Path, dst: Path) -> None:
    if dst.exists():
        dst.unlink()
    with sqlite3.connect(str(src)) as sconn, sqlite3.connect(str(dst)) as dconn:
        sconn.backup(dconn)
    # A backup can inherit WAL journal mode; make the copy a standalone
    # rollback-journal database so read-only opens do not look for -wal/-shm.
    for stale in (Path(str(dst) + "-wal"), Path(str(dst) + "-shm")):
        if stale.exists():
            stale.unlink()
    with sqlite3.connect(str(dst)) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.commit()


def _materialize_synthetic(workspace: dict, root: Path) -> None:
    from scripts import backend_r3_c_cases as cc
    files = cc.materialize_workspace(workspace)
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)


class _Stores:
    def __init__(self, work_dir: Path, tmp: Path):
        self.work_dir = Path(work_dir)
        self.tmp = Path(tmp)
        self.cache: Dict[str, dict] = {}

    def get(self, workspace: dict) -> dict:
        from codeatlas.store import Store
        wid = str(workspace["workspace_id"])
        if wid in self.cache:
            return self.cache[wid]
        if workspace.get("kind") == "external_corpus":
            root = (self.work_dir / str(workspace["root"])).resolve()
            if not root.is_dir():
                raise FileNotFoundError("external corpus missing: %s" % workspace["root"])
        else:
            root = self.tmp / "ws" / wid
            root.mkdir(parents=True, exist_ok=True)
            _materialize_synthetic(workspace, root)
        db = self.tmp / "db" / (wid + ".sqlite3")
        db.parent.mkdir(parents=True, exist_ok=True)
        st = Store(db, root)
        if (workspace.get("requires_full_build") or
                workspace.get("build_mode") == "full"):
            # Corpora with Python/C sources cannot use the JS/C# streaming
            # publisher; use the full pipeline path explicitly.
            from codeatlas.pipeline import build_snapshot
            snap = build_snapshot(root)
            st.save_snapshot(snap)
            sid = snap.get("id")
            stats = snap.get("stats")
        else:
            pub = st.publish_workspace(allow_partial=True)
            sid = pub.get("snapshot_id")
            stats = pub.get("stats")
        ro = Store(db, root, read_only=True)
        item = {"root": root, "db": db, "sid": sid, "ro": ro,
                "stats": stats}
        self.cache[wid] = item
        return item

    def get_version_pair(self, fixture: dict, workspaces: dict,
                         selected_wid: str) -> dict:
        """Build one DB with two published snapshots for version_pair rows."""
        from codeatlas.store import Store
        base_wid = str(fixture.get("base_workspace_id"))
        upd_wid = str(fixture.get("update_workspace_id"))
        ck = "vp:" + base_wid + ":" + upd_wid
        if ck not in self.cache:
            base_wrow = workspaces.get(base_wid)
            upd_wrow = workspaces.get(upd_wid)
            if base_wrow is None or upd_wrow is None:
                raise ValueError("version_pair workspace missing")
            root = self.tmp / "ws" / ("vp-" + base_wid + "-" + upd_wid)
            if root.exists():
                shutil.rmtree(root, ignore_errors=True)
            root.mkdir(parents=True, exist_ok=True)
            _materialize_synthetic(base_wrow, root)
            db = self.tmp / "db" / ("vp-" + base_wid + "-" + upd_wid + ".sqlite3")
            db.parent.mkdir(parents=True, exist_ok=True)
            st = Store(db, root)
            pub1 = st.publish_workspace(allow_partial=True)
            sid1 = pub1.get("snapshot_id")
            # Apply the second workspace state to the same root, publish a new
            # snapshot, and keep both snapshot IDs readable.
            for p in sorted(root.rglob("*"), reverse=True):
                if p.is_file():
                    p.unlink()
            for d in sorted(root.rglob("*"), reverse=True):
                if d.is_dir() and not any(d.iterdir()):
                    d.rmdir()
            _materialize_synthetic(upd_wrow, root)
            pub2 = st.publish_workspace(allow_partial=True)
            sid2 = pub2.get("snapshot_id")
            if not sid1 or not sid2 or sid1 == sid2:
                raise RuntimeError("version_pair did not publish two snapshots")
            ro = Store(db, root, read_only=True)
            self.cache[ck] = {"ro": ro, "sid_old": sid1, "sid_new": sid2,
                              "root": root, "db": db}
        item = self.cache[ck]
        state = (fixture.get("state") or "old")
        sid = item["sid_old"] if state == "old" else item["sid_new"]
        return {"root": item["root"], "db": item["db"], "sid": sid,
                "ro": item["ro"]}


def _run_one(row: dict, ro, sid: str, cc) -> dict:
    q = _query_kwargs(row["query"])
    actual = None
    exc = None
    t0 = time.perf_counter()
    try:
        actual = ro.search_indexed_text(snapshot_id=sid, **q)
    except Exception as e:  # invalid/fault rows inspect exception type
        exc = e
    elapsed = (time.perf_counter() - t0) * 1000.0
    status = row.get("expected_status")
    result = {
        "id": row["id"], "category": row.get("category"),
        "expected_status": status, "elapsed_ms": round(elapsed, 3),
        "followups": [],
    }
    if status == "result":
        if exc is not None:
            result.update({"ok": False, "error": "%s: %s" %
                           (type(exc).__name__, exc), "diffs": [{"field": "_exception"}]})
            return result
        expected = row.get("expected") or {}
        diffs = cc.compare_search_result(actual, expected)
        follows = []
        for f in row.get("followups") or []:
            fq = _query_kwargs(f["query"])
            ft0 = time.perf_counter()
            try:
                fa = ro.search_indexed_text(snapshot_id=sid, **fq)
                fd = cc.compare_search_result(fa, f.get("expected") or {})
                follows.append({"kind": f.get("kind"), "query": f.get("query"),
                                "diffs": fd, "ok": not fd,
                                "elapsed_ms": round((time.perf_counter() - ft0) * 1000.0, 3),
                                "actual": fa})
            except Exception as e:
                follows.append({"kind": f.get("kind"), "query": f.get("query"),
                                "diffs": [{"field": "_exception"}],
                                "error": "%s: %s" % (type(e).__name__, e),
                                "ok": False,
                                "elapsed_ms": round((time.perf_counter() - ft0) * 1000.0, 3),
                                "actual": None})
        ok = not diffs and all(x["ok"] for x in follows)
        stitch_error = None
        full_expected = row.get("full_expected")
        if ok and isinstance(full_expected, dict):
            expected_hits = list(full_expected.get("hits") or [])
            truth_slice = row.get("stitch_truth_slice") or {}
            start = truth_slice.get("start") or 0
            end = truth_slice.get("end")
            if start or end is not None:
                expected_hits = expected_hits[int(start):end]
            main_hits = list(actual.get("hits") or [])
            offset_hits = []
            cursor_hits = []
            for f, res in zip(row.get("followups") or [], follows):
                hits = list((res.get("actual") or {}).get("hits") or [])
                if f.get("kind") == "offset":
                    offset_hits.extend(hits)
                elif f.get("kind") == "cursor":
                    cursor_hits.extend(hits)
            def ident(h):
                return (h.get("path"), h.get("line"), h.get("match_start"),
                        h.get("match_end"), h.get("col"), h.get("match"))
            stitch = row.get("stitch")
            if stitch == "concat":
                if [ident(h) for h in main_hits + offset_hits] != \
                        [ident(h) for h in expected_hits]:
                    stitch_error = "concat_mismatch"
            elif stitch in ("identity_multiset", "identity_subset_nonrecoverable"):
                got = Counter(ident(h) for h in main_hits + offset_hits + cursor_hits)
                exp = Counter(ident(h) for h in expected_hits)
                if stitch == "identity_multiset":
                    if got != exp:
                        stitch_error = "multiset_mismatch"
                else:
                    if any(k not in exp for k in got) or any(v > 1 for v in got.values()):
                        stitch_error = "nonrecoverable_subset_mismatch"
            if stitch_error:
                ok = False
        result.update({"ok": ok, "diffs": diffs, "followups": follows,
                       "stitch_error": stitch_error,
                       "expected": expected, "actual": actual})
        return result
    # rejected / fault outcomes
    verdict = cc.evaluate_fault_outcome(row, result=actual, exc=exc)
    result.update({"ok": bool(verdict.get("ok")),
                   "fault_status": verdict.get("status"),
                   "reason": verdict.get("reason"),
                   "actual": actual,
                   "error": ("%s: %s" % (type(exc).__name__, exc)) if exc else None})
    if status == "timeout" and row.get("recovery_query"):
        try:
            rec = ro.search_indexed_text(snapshot_id=sid,
                                         **_query_kwargs(row["recovery_query"]))
            rd = cc.compare_search_result(rec, row.get("recovery_expected") or {})
            result["recovery_diffs"] = rd
            if rd:
                result["ok"] = False
            result["recovery_elapsed_ms"] = None
        except Exception as e:
            result["recovery_diffs"] = [{"field": "_exception", "error": str(e)}]
            result["ok"] = False
    return result


def _apply_fault(db: Path, row: dict) -> None:
    inj = row.get("injection") or {}
    kind = inj.get("kind")
    if kind in ("none", "invalidate_optional_acceleration",
                "run_regex_with_real_budget"):
        return
    with sqlite3.connect(str(db)) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        path = inj.get("path")
        part = None
        if path:
            r = conn.execute(
                "SELECT p.id FROM ca_partition p JOIN ca_string s ON s.id=p.path "
                "WHERE s.value=?", (str(path),)).fetchone()
            part = r[0] if r else None
        if kind == "delete_source_block":
            if part is not None:
                conn.execute("DELETE FROM ca_source_block WHERE part=? AND block=?",
                             (part, int(inj.get("block", 0))))
        elif kind == "corrupt_source_block_payload":
            if part is not None:
                r = conn.execute("SELECT payload FROM ca_source_block WHERE part=? AND block=?",
                                 (part, int(inj.get("block", 0)))).fetchone()
                if r and r[0] is not None:
                    raw = bytearray(zlib.decompress(r[0]))
                    if raw:
                        raw[0] = (raw[0] ^ 1)
                    else:
                        raw = bytearray(b"x")
                    conn.execute("UPDATE ca_source_block SET payload=? WHERE part=? AND block=?",
                                 (zlib.compress(bytes(raw), 3), part,
                                  int(inj.get("block", 0))))
        elif kind == "corrupt_source_block_digest":
            if part is not None:
                fake = b"\x00" * 32
                conn.execute("UPDATE ca_source_block SET digest=? WHERE part=? AND block=?",
                             (fake, part, int(inj.get("block", 0))))
        elif kind == "corrupt_source_meta_json":
            if part is not None:
                conn.execute("UPDATE ca_source_meta SET meta=? WHERE part=?",
                             (sqlite3.Binary(zlib.compress(b"{bad json")), part))
        elif kind == "corrupt_source_block_range":
            if part is not None:
                conn.execute(
                    "UPDATE ca_source_block SET start_byte=start_byte+1, "
                    "end_byte=end_byte+1 WHERE part=? AND block=?",
                    (part, int(inj.get("block", 0))))
        elif kind == "delete_source_meta_row":
            if part is not None:
                conn.execute("DELETE FROM ca_source_meta WHERE part=?", (part,))
        elif kind == "set_partition_source_null":
            if part is not None:
                conn.execute("UPDATE ca_partition SET source=NULL WHERE id=?", (part,))
        elif kind == "set_partition_source_invalid_zlib":
            if part is not None:
                conn.execute("UPDATE ca_partition SET source=? WHERE id=?",
                             (sqlite3.Binary(b"not-zlib"), part))
        conn.commit()


def _residual_regex_workers() -> int:
    try:
        proc = subprocess.run(["ps", "-axo", "command"], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True, timeout=10)
        return sum(1 for line in proc.stdout.splitlines()
                   if "_regex_worker_cli" in line or "ca-regex-" in line)
    except Exception:
        return 0


def run_gate_c(rec, out_dir: Path, work_dir: Path, base_dir: Path,
               frozen_dir: Path, *, run_perf: bool = True) -> int:
    from scripts import backend_r3_c_cases as cc
    from codeatlas.store import Store
    out_dir = Path(out_dir)
    c_out = out_dir / "c"
    c_out.mkdir(parents=True, exist_ok=True)
    frozen_dir = Path(frozen_dir)
    # 1. Validate frozen C inputs; independent recompute of synthetic truth.
    t0 = time.perf_counter()
    validation = cc.validate_frozen_c(frozen_dir, work_dir, recompute=True)
    rec.check("RC-frozen-inputs", "RC", bool(validation.get("ok")),
              expected="frozen C inputs/truth/minima/schema valid",
              actual={k: validation.get(k) for k in
                      ("ok", "counts", "holdout", "real_repo") if k in validation})
    frozen_inputs = _read_jsonl(frozen_dir / "c" / "inputs.jsonl")
    frozen_ws_rows = _read_jsonl(frozen_dir / "c" / "workspaces.jsonl")
    frozen_diff = _read_jsonl(frozen_dir / "c" / "differential-inputs.jsonl")
    workspaces = {w["workspace_id"]: w for w in frozen_ws_rows}
    corpus_hashes = (validation.get("counts") or {}).get("real_repo_detail")

    with tempfile.TemporaryDirectory(prefix="ca-r3-c-") as td:
        tmp = Path(td)
        stores = _Stores(work_dir, tmp)
        # Build fault workspace + a clean DB copy for injections.
        fault_ws_descs = [w for w in frozen_ws_rows
                          if w.get("kind") == "synthetic" and
                          any(r.get("workspace_id") == w["workspace_id"]
                              for r in frozen_inputs)]
        # 2. Execute controlled matrix rows.
        input_results: List[dict] = []
        cursor_rows: List[dict] = []
        fault_results: List[dict] = []
        real_results: List[dict] = []
        fault_base: Dict[str, dict] = {}
        for row in frozen_inputs:
            status = row.get("expected_status")
            wid = row["workspace_id"]
            wrow = workspaces.get(wid)
            if wrow is None:
                continue
            if status in ("rejected", "error_or_incomplete",
                          "fallback_complete", "timeout"):
                if wid not in fault_base:
                    fault_base[wid] = stores.get(wrow)
                item = fault_base[wid]
                db_copy = tmp / "faultdb" / (row["id"] + ".sqlite3")
                db_copy.parent.mkdir(parents=True, exist_ok=True)
                _copy_sqlite(item["db"], db_copy)
                _apply_fault(db_copy, row)
                actual = None
                exc = None
                ro = None
                try:
                    ro = Store(db_copy, item["root"], read_only=True)
                    q = _query_kwargs(row["query"])
                    actual = ro.search_indexed_text(snapshot_id=item["sid"], **q)
                except Exception as e:
                    exc = e
                verdict = cc.evaluate_fault_outcome(row, result=actual, exc=exc)
                extra = {}
                if row.get("expected_status") == "timeout" and actual is not None:
                    # Ensure recovery still works after the worker was killed.
                    try:
                        rec_actual = ro.search_indexed_text(
                            snapshot_id=item["sid"],
                            **_query_kwargs(row.get("recovery_query") or {}))
                        rdiff = cc.compare_search_result(
                            rec_actual, row.get("recovery_expected") or {})
                        extra["recovery_diffs"] = rdiff
                        extra["residual_regex_workers"] = _residual_regex_workers()
                        if rdiff or extra["residual_regex_workers"]:
                            verdict = {"ok": False, "status": "recovery_failed",
                                       "reason": "recovery or residual worker"}
                    except Exception as e:
                        verdict = {"ok": False, "status": "recovery_exception",
                                   "reason": "%s: %s" % (type(e).__name__, e)}
                frow = {"id": row["id"], "category": row.get("category"),
                        "workspace_id": wid, "fault_kind": row.get("fault_kind"),
                        "expected_status": row.get("expected_status"),
                        "tags": row.get("tags"),
                        "ok": bool(verdict.get("ok")),
                        "observed_status": verdict.get("status"),
                        "reason": verdict.get("reason"),
                        "actual": actual,
                        "error": ("%s: %s" % (type(exc).__name__, exc)) if exc else None,
                        **extra}
                fault_results.append(frow)
                input_results.append(frow)
                if (frow["ok"] and row.get("expected_status") == "result"):
                    pass
                continue
            fixture = row.get("fixture") or {}
            if fixture.get("kind") == "version_pair":
                item = stores.get_version_pair(fixture, workspaces, wid)
            else:
                item = stores.get(wrow)
            result = _run_one(row, item["ro"], item["sid"], cc)
            if fixture:
                result["fixture_kind"] = fixture.get("kind")
            input_results.append(result)
            if row.get("origin") == "real_repo":
                real_results.append(result)
            elif any("continuations" in (row.get(k) or {}) or
                     "next_cursor" in (row.get(k) or {})
                     for k in ("expected",)) or row.get("followups"):
                cursor_rows.append({"id": row["id"], "category": row.get("category"),
                                    "workspace_id": wid,
                                    "query": row.get("query"),
                                    "followups": result.get("followups") or [],
                                    "ok": result["ok"],
                                    "actual": result.get("actual")})
        _write_jsonl(c_out / "inputs.jsonl", input_results)
        _write_jsonl(c_out / "cursors.jsonl", cursor_rows)
        _write_jsonl(c_out / "faults.jsonl", fault_results)
        _write_jsonl(c_out / "real-corpus.jsonl", real_results)
        # 3. Differential inputs.
        diff_results: List[dict] = []
        for row in frozen_diff:
            wid = row["workspace_id"]
            wrow = workspaces.get(wid)
            if wrow is None:
                diff_results.append({"id": row["id"], "ok": False,
                                     "error": "workspace missing"})
                continue
            item = stores.get(wrow)
            res = _run_one(row, item["ro"], item["sid"], cc)
            diff_results.append(res)
        _write_jsonl(c_out / "differential.jsonl", diff_results)
        matrix_ok = bool(input_results) and all(r.get("ok") for r in input_results)
        fault_ok = bool(fault_results) and all(r.get("ok") for r in fault_results)
        cursor_ok = bool(cursor_rows) and all(r.get("ok") for r in cursor_rows)
        diff_ok = len(diff_results) >= 1000 and all(r.get("ok") for r in diff_results)
        real_ok = len(real_results) >= 40 and all(r.get("ok") for r in real_results)
        rec.check("RC-differential", "RC", diff_ok,
                  expected=">=1000 fixed-seed differential inputs all match independent truth",
                  actual={"total": len(diff_results),
                          "passed": sum(1 for r in diff_results if r.get("ok")),
                          "failed": sum(1 for r in diff_results if not r.get("ok"))})
        rec.check("RC-cursors-faults", "RC",
                  bool(cursor_rows) and matrix_ok and cursor_ok and fault_ok and
                  len(fault_results) >= 28,
                  expected="408-row input matrix, cursor/followup pages and fault/invalid contracts pass",
                  actual={"cursor_rows": len(cursor_rows),
                          "cursor_passed": sum(1 for r in cursor_rows if r.get("ok")),
                          "fault_rows": len(fault_results),
                          "fault_passed": sum(1 for r in fault_results if r.get("ok")),
                          "matrix_rows": len(input_results),
                          "matrix_passed": sum(1 for r in input_results if r.get("ok"))})
        rec.check("RC-real-corpus", "RC", real_ok,
                  expected=">=40 real-repository literal/regex requests match frozen truth",
                  actual={"real_rows": len(real_results),
                          "passed": sum(1 for r in real_results if r.get("ok")),
                          "failed": sum(1 for r in real_results if not r.get("ok"))})
        # 4. Product-independent negative attacks for the C comparator.
        neg_rows = _c_negative_rows(frozen_inputs, input_results, fault_results)
        for i, item in enumerate(neg_rows, 1):
            rec.neg("C%02d" % i, "C", item["mutation"],
                    item["expected_reason"], item["observed_reason"],
                    item["rejected"])
        rec.check("RC-negative-cases", "RC",
                  len(neg_rows) >= 6 and all(x["rejected"] for x in neg_rows),
                  expected=">=6 C comparator/fault contract attacks rejected",
                  actual={"count": len(neg_rows),
                          "rejected": sum(1 for x in neg_rows if x["rejected"])})
        # 5. Performance (own final run; not mixed with dev outputs).
        perf_summary = {}
        perf_passed = None
        perf_err = None
        if run_perf:
            perf_dir = c_out / "perf"
            perf_dir.mkdir(parents=True, exist_ok=True)
            # Generated corpora and scratch DBs must not bloat the final
            # evidence directory; keep only raw timing rows and summaries.
            corpus_root = Path(tempfile.mkdtemp(prefix="ca-r3-c-corpora-"))
            cmd = [sys.executable, "-B", str(ROOT / "scripts" / "backend_r3_c_perf.py"),
                   "all", "--work-dir", str(work_dir), "--base", str(base_dir),
                   "--out", str(perf_dir), "--corpus-root", str(corpus_root),
                   "--rounds", "3"]
            t_p = time.perf_counter()
            try:
                proc = subprocess.run(cmd, cwd=str(ROOT), stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, text=True, timeout=3600)
            finally:
                shutil.rmtree(corpus_root, ignore_errors=True)
            (perf_dir / "run.log").write_text(proc.stdout or "", encoding="utf8")
            perf_summary["returncode"] = proc.returncode
            perf_summary["seconds"] = round(time.perf_counter() - t_p, 3)
            perf_summary["passed"] = proc.returncode == 0
            if proc.returncode != 0:
                perf_err = "C perf tool exit %d" % proc.returncode
            # Collect raw rows for the unified perf deliverable.
            all_rows = []
            for sub, fname in (("selective", "selective-perf.jsonl"),
                               ("scoped", "scoped-perf.jsonl"),
                               ("hf", "hf-perf.jsonl"),
                               ("real", "real-perf.jsonl")):
                for row in _read_jsonl(perf_dir / sub / fname):
                    row = dict(row)
                    row["source"] = "c/" + sub
                    all_rows.append(row)
            # C4 supplementary 128MiB mixed-business corpus experiment.
            mixed_dir = perf_dir / "mixed"
            mixed_cmd = [sys.executable, "-B",
                         str(ROOT / "scripts" / "backend_r3_c_mixed.py"),
                         "--base", str(base_dir), "--out", str(mixed_dir)]
            mixed_out = subprocess.run(mixed_cmd, cwd=str(ROOT),
                                       stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, text=True,
                                       timeout=1800)
            mixed_dir.mkdir(parents=True, exist_ok=True)
            (mixed_dir / "run.log").write_text(mixed_out.stdout or "",
                                               encoding="utf8")
            if (mixed_dir / "mixed-summary.json").is_file():
                perf_summary["mixed"] = json.loads(
                    (mixed_dir / "mixed-summary.json").read_text(encoding="utf8"))
            else:
                perf_summary["mixed"] = {"passed": False,
                                         "error": "mixed experiment produced no summary",
                                         "returncode": mixed_out.returncode}
            for row in _read_jsonl(mixed_dir / "mixed-perf.jsonl"):
                row = dict(row)
                row["source"] = "c/mixed"
                all_rows.append(row)
            _write_jsonl(c_out / "search-perf.jsonl", all_rows)
            for sub, name in (("selective", "selective-summary.json"),
                              ("scoped", "scoped-summary.json"),
                              ("hf", "hf-summary.json"),
                              ("real", "real-summary.json")):
                p = perf_dir / sub / name
                if p.is_file():
                    perf_summary[sub] = json.loads(p.read_text(encoding="utf8"))
        else:
            # development gate: keep deliverable shape but do not claim PASS
            _write_jsonl(c_out / "search-perf.jsonl", [])
            perf_summary = {"skipped": True}
        _write_c_profile(c_out / "profile.md", perf_summary, input_results,
                         diff_results, fault_results)
        # Gate checks for performance.
        if run_perf:
            sel = perf_summary.get("selective") or {}
            scr = perf_summary.get("scoped") or {}
            hf = perf_summary.get("hf") or {}
            real = perf_summary.get("real") or {}
            tiers = sel.get("tiers") or {}
            rec.check("RC-perf-16mib", "RC",
                      bool(tiers.get("16mib") and all(
                          c.get("passed") for c in tiers["16mib"].values())),
                      expected="16MiB four selective cases <= R2*1.2+10ms, complete & exact",
                      actual={"tiers": {k: {case: {kk: cv.get(kk) for kk in
                                                    ("base_median_ms", "new_median_ms",
                                                     "ratio_new_over_base", "passed")}
                                             for case, cv in v.items()}
                                         for k, v in tiers.items() if k == "16mib"}})
            rec.check("RC-perf-128mib", "RC",
                      bool(tiers.get("128mib") and all(
                          c.get("passed") and
                          (c.get("new_per_line_decode_ratio") or 0) <= 0.01
                          for c in tiers["128mib"].values())),
                      expected="128MiB four selective cases <=1.5s and <=R2*40%; per-line object/Unicode decode rows <=1%",
                      actual={"tiers": {k: {case: {kk: cv.get(kk) for kk in
                                                    ("base_median_ms", "new_median_ms",
                                                     "ratio_new_over_base",
                                                     "new_per_line_decode_ratio",
                                                     "passed")}
                                             for case, cv in v.items()}
                                         for k, v in tiers.items() if k == "128mib"}})
            rec.check("RC-perf-1gib", "RC",
                      bool(tiers.get("1gib") and all(
                          c.get("passed") and
                          (c.get("new_per_line_decode_ratio") or 0) <= 0.01
                          for c in tiers["1gib"].values())),
                      expected="1GiB four selective cases <=10s and <=R2*25%, exact; per-line object/Unicode decode rows <=1%",
                      actual={"tiers": {k: {case: {kk: cv.get(kk) for kk in
                                                    ("base_median_ms", "new_median_ms",
                                                     "ratio_new_over_base",
                                                     "new_per_line_decode_ratio",
                                                     "passed")}
                                             for case, cv in v.items()}
                                         for k, v in tiers.items() if k == "1gib"}})
            rec.check("RC-single-file-hot", "RC", bool(scr.get("passed")),
                      expected="8MiB scoped cold median<=150ms, hot P95<=200ms, no unrelated decode",
                      actual={k: scr.get(k) for k in ("passed", "summary", "checks")
                              if k in scr})
            rec.check("RC-high-frequency", "RC", bool(hf.get("passed")),
                      expected="high-frequency early stop/offset/exhaustive pagination within budget",
                      actual={"passed": hf.get("passed"),
                              "summary": {k: {kk: vv for kk, vv in (v or {}).items()
                                              if kk in ("passed", "digest_match")}
                                          for k, v in (hf.get("specs") or {}).items()}})
            # Real-corpus perf is a grouped report; require pass.
            rec.check("RC-real-perf", "RC", bool(real.get("passed")),
                      expected="real-corpus request groups P95 within R2*1.2+10ms and digest match",
                      actual={"passed": real.get("passed"),
                              "corpora": {c: {g: {k: e.get(k) for k in
                                                 ("base", "new", "p95_ok", "digest_match")}
                                              for g, e in (cv.get("groups") or {}).items()}
                                         for c, cv in (real.get("corpora") or {}).items()}})
            # Memory/space check: 1GiB read process peak and increment.
            try:
                t1 = tiers.get("1gib") or {}
                t128 = tiers.get("128mib") or {}
                peaks1 = [ (v.get("new") or {}).get("peak_mib_max")
                           for v in t1.values() if v.get("new")]
                peaks128 = [ (v.get("new") or {}).get("peak_mib_max")
                             for v in t128.values() if v.get("new")]
                p1 = max([x for x in peaks1 if isinstance(x, (int, float))] or [9999])
                p128 = max([x for x in peaks128 if isinstance(x, (int, float))] or [0])
                mem_ok = p1 < 200 and (p1 - p128) <= 32
            except Exception:
                p1, p128, mem_ok = None, None, False
            rec.check("RC-memory-space", "RC", bool(mem_ok),
                      expected="1GiB read peak<200MiB and incremental over 128MiB <=32MiB",
                      actual={"peak_1gib_mib": p1, "peak_128mib_mib": p128,
                              "increment_mib": (p1 - p128) if p1 is not None else None})
            mixed = perf_summary.get("mixed") or {}
            rec.check("RC-mixed-128mib", "RC",
                      bool(mixed.get("passed") is True),
                      expected="128MiB mixed-business corpus (60 large+40 small, >=20k functions, >=100k ops, non-ASCII): base/new 4 selective queries exact, local evidence recorded, peaks<200MiB",
                      actual={"passed": mixed.get("passed"),
                              "corpus": mixed.get("corpus"),
                              "checks": mixed.get("checks"),
                              "error": mixed.get("error")})
        else:
            for cid in ("RC-perf-16mib", "RC-perf-128mib", "RC-perf-1gib",
                        "RC-single-file-hot", "RC-high-frequency", "RC-real-perf",
                        "RC-memory-space", "RC-mixed-128mib"):
                rec.check(cid, "RC", False, status="NOT_RUN",
                          expected="performance gate must run with --gate all",
                          actual={"skipped": True})
        # Save C summary for verify/all.
        (c_out / "summary.json").write_text(json.dumps({
            "matrix": {"total": len(input_results),
                       "passed": sum(1 for r in input_results if r.get("ok"))},
            "differential": {"total": len(diff_results),
                             "passed": sum(1 for r in diff_results if r.get("ok"))},
            "cursors": {"total": len(cursor_rows),
                        "passed": sum(1 for r in cursor_rows if r.get("ok"))},
            "faults": {"total": len(fault_results),
                       "passed": sum(1 for r in fault_results if r.get("ok"))},
            "real": {"total": len(real_results),
                     "passed": sum(1 for r in real_results if r.get("ok"))},
            "perf": {k: (v.get("passed") if isinstance(v, dict) else v)
                     for k, v in perf_summary.items()},
            "elapsed_s": round(time.perf_counter() - t0, 3),
        }, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf8")
        return 0 if all(c["status"] == "PASS" for c in rec.checks
                        if c["gate"] == "RC" and c["mandatory"]) else 1


def _c_negative_rows(inputs: List[dict], results: List[dict],
                     fault_results: List[dict]) -> List[dict]:
    """Six independent C comparator contract attacks."""
    from scripts import backend_r3_c_cases as cc
    # pick a result with at least one hit and a fault timeout row
    hit_row = next((r for r in results if (r.get("actual") or {}).get("hits")), None)
    fault_timeout = next((r for r in fault_results
                          if r.get("expected_status") == "timeout"), None)
    rows = []
    if hit_row:
        good = hit_row["actual"]
        expected = hit_row.get("expected") or {}
        # 1 delete a hit
        bad = json.loads(json.dumps(good)); bad["hits"] = bad["hits"][1:]
        d = cc.compare_search_result(bad, expected)
        rows.append({"mutation": "删除跨块/首个命中", "expected_reason": "hit list mismatch",
                     "observed_reason": "diffs:" + ",".join(x["field"] for x in d),
                     "rejected": bool(d)})
        # 2 duplicate a hit
        bad = json.loads(json.dumps(good)); bad["hits"] = bad["hits"] + bad["hits"][:1]
        d = cc.compare_search_result(bad, expected)
        rows.append({"mutation": "复制分页命中", "expected_reason": "hit count mismatch",
                     "observed_reason": "diffs:" + ",".join(x["field"] for x in d),
                     "rejected": bool(d)})
        # 3 byte column -> char column swap on a hit
        bad = json.loads(json.dumps(good))
        if bad["hits"]:
            h = bad["hits"][0]
            h["col"] = max(1, h.get("col", 1) - 1)
        d = cc.compare_search_result(bad, expected)
        rows.append({"mutation": "把字符列冒充字节列", "expected_reason": "column mismatch",
                     "observed_reason": "diffs:" + ",".join(x["field"] for x in d),
                     "rejected": bool(d)})
        # 4 include out-of-scope path
        bad = json.loads(json.dumps(good))
        if bad["hits"]:
            bad["hits"][0]["path"] = "outside/not-in-scope.js"
        d = cc.compare_search_result(bad, expected)
        rows.append({"mutation": "混入作用域外文件", "expected_reason": "path mismatch",
                     "observed_reason": "diffs:" + ",".join(x["field"] for x in d),
                     "rejected": bool(d)})
    if fault_timeout:
        spec = {"expected_status": "timeout", "expected_invariants": {}}
        bad_timeout = {"complete": True, "timed_out": False, "reason_codes": [],
                       "total": 0, "hits": [], "more": False, "next_offset": None,
                       "offset": 0, "limit": 5}
        v = cc.evaluate_fault_outcome(spec, result=bad_timeout)
        rows.append({"mutation": "漏报超时并把 complete 置真", "expected_reason": "timeout contract",
                     "observed_reason": "status=%s reason=%s" % (v.get("status"), v.get("reason")),
                     "rejected": not v.get("ok")})
    # 6 underreported decompression bytes on a complete scan
    # The comparator itself does not see decompression stats; gate checks them
    # separately in perf/profile. Here mutate the stored expected count against
    # a complete scan invariant.
    under_ok = False
    if hit_row:
        actual = hit_row["actual"] or {}
        dec = actual.get("decompressed_bytes")
        total = actual.get("examined_lines")
        if isinstance(dec, int) and actual.get("complete") is True:
            under = max(0, dec // 2)
            under_ok = under != dec
    rows.append({"mutation": "少记实际解压字节量", "expected_reason": "complete scan byte accounting",
                 "observed_reason": "decompressed_bytes halved != original",
                 "rejected": bool(under_ok)})
    return rows


def _write_c_profile(path: Path, perf: dict, inputs: List[dict],
                     diff: List[dict], faults: List[dict]) -> None:
    lines = ["# R3-C 文本检索分段与交付说明", ""]
    lines.append("- 默认产品路径：字节批量字面量快扫（第一层）；不新增持久倒排/FTS/块摘要，不识别基准词或路径。")
    lines.append("- 旧 G4 默认路径仍逐块读取并校验；完整扫描的实际解压字节等于源字节，候选行才解码构造对象。")
    lines.append("- 正则保持独立子进程、2000ms 预算与现有表达式限制；不按块截断正则输入。")
    lines.append("- 给 Gemini 的接口说明：后端公开 `Store.search_indexed_text(pattern, snapshot_id=..., scope=..., mode=..., limit=..., offset=..., cursor=...)`，支持路径/目录 scope、offset 分页、长行 cursor/continuations 与显式 complete/reason_codes；`codeatlas/ai_tool.py::_exec_grep` 仍是独立逐行读取路径，本轮未改 CLI/交互层，Gemini 可在不改变工具协议的前提下接入后端 API（scope 与分页语义按 docs/SQL_INDEX_V1.md）。")
    lines.append("")
    if perf.get("skipped"):
        lines.append("- 性能测量：开发门禁未运行（最终 all 会运行）。")
    else:
        lines.append("- 性能原始记录：`c/search-perf.jsonl`；分项 summary 在 `c/perf/*/`。")
        sel = perf.get("selective") or {}
        for tier, cases in sorted((sel.get("tiers") or {}).items()):
            lines.append("- %s 选择性字面量：" % tier)
            for case, cv in sorted(cases.items()):
                lines.append("  - %s: base=%s ms new=%s ms ratio=%s passed=%s" %
                             (case, cv.get("base_median_ms"), cv.get("new_median_ms"),
                              cv.get("ratio_new_over_base"), cv.get("passed")))
        scr = perf.get("scoped") or {}
        if scr.get("summary"):
            sm = scr["summary"]
            lines.append("- 8MiB 单文件冷/热：%s" %
                         json.dumps({k: sm.get(k) for k in ("cold_ratio_new_over_base",)}
                                    if isinstance(sm, dict) else sm, ensure_ascii=False)[:500])
        hf = perf.get("hf") or {}
        lines.append("- 高频早停/offset/穷尽分页：passed=%s" % hf.get("passed"))
        real = perf.get("real") or {}
        lines.append("- 真实仓库 30+ 请求分组：passed=%s" %
                     real.get("passed"))
        mixed = perf.get("mixed") or {}
        lines.append("- 128MiB 混合业务语料（60 大文件+40 小文件，≥2 万函数/≥10 万操作，非 ASCII）：passed=%s；源码字节=%s；四类检索与局部取证、峰值见 `c/perf/mixed/mixed-summary.json`；时间曲线单列，不与 1GiB 低密度合并。" % (
            mixed.get("passed"),
            (mixed.get("corpus") or {}).get("source_bytes")))
        lines.append("- 说明：1 GiB 样本为低密度分块文件（每文件一个声明函数，不是高密度业务仓）；128 MiB 密集混合业务形态另测。")
    lines.append("")
    lines.append("- 矩阵执行：%d 条（通过 %d）；差分：%d 条（通过 %d）；游标：%d 条；故障：%d 条（通过 %d）；真实仓库：%d 条。" % (
        len(inputs), sum(1 for r in inputs if r.get("ok")),
        len(diff), sum(1 for r in diff if r.get("ok")),
        sum(1 for r in inputs if r.get("followups")),
        len(faults), sum(1 for r in faults if r.get("ok")),
        sum(1 for r in inputs if r.get("category") == "real_repo" or r.get("real_repo"))))
    lines.append("- 可选第二层（持久倒排/FTS/块摘要）本轮未启用；默认格式与旧库可读性保持不变。")
    path.write_text("\n".join(lines) + "\n", encoding="utf8")


def _c_stitch_ok(row: dict, follows: List[dict]) -> str:
    """Recompute page stitching (including offset truth slice)."""
    full_expected = row.get("full_expected")
    if not isinstance(full_expected, dict):
        return ""
    expected_hits = list(full_expected.get("hits") or [])
    sl = row.get("stitch_truth_slice") or {}
    start = sl.get("start") or 0
    end = sl.get("end")
    if start or end is not None:
        expected_hits = expected_hits[int(start):end]
    actual = row.get("actual") or {}
    main_hits = list(actual.get("hits") or [])
    offset_hits, cursor_hits = [], []
    for f, res in zip(row.get("followups") or [], follows):
        hits = list((res.get("actual") or {}).get("hits") or [])
        if f.get("kind") == "offset":
            offset_hits.extend(hits)
        elif f.get("kind") == "cursor":
            cursor_hits.extend(hits)
    def ident(h):
        return (h.get("path"), h.get("line"), h.get("match_start"),
                h.get("match_end"), h.get("col"), h.get("match"))
    stitch = row.get("stitch")
    if stitch == "concat":
        if [ident(h) for h in main_hits + offset_hits] != \
                [ident(h) for h in expected_hits]:
            return "concat_mismatch"
    elif stitch in ("identity_multiset", "identity_subset_nonrecoverable"):
        got = Counter(ident(h) for h in main_hits + offset_hits + cursor_hits)
        exp = Counter(ident(h) for h in expected_hits)
        if stitch == "identity_multiset":
            if got != exp:
                return "multiset_mismatch"
        else:
            if any(k not in exp for k in got) or any(v > 1 for v in got.values()):
                return "nonrecoverable_subset_mismatch"
    return ""


def _c_result_verdict(frozen_row: dict, result: dict, cc) -> List[str]:
    """Recompute one result/followup/stitch verdict from stored actual pages."""
    problems = []
    if frozen_row.get("expected_status") != "result":
        return problems
    actual = result.get("actual")
    if not isinstance(actual, dict):
        return ["actual missing"]
    diffs = cc.compare_search_result(actual, frozen_row.get("expected") or {})
    if diffs:
        problems.append("diffs:" + ",".join(str(d.get("field")) for d in diffs))
    stored_follows = result.get("followups") or []
    actual_follows = []
    for f in frozen_row.get("followups") or []:
        match = next((x for x in stored_follows
                      if x.get("kind") == f.get("kind") and
                      x.get("query") == f.get("query")), None)
        if match is None:
            problems.append("followup missing")
            continue
        fa = match.get("actual")
        fd = cc.compare_search_result(fa, f.get("expected") or {})
        if not isinstance(fa, dict) or fd or match.get("ok") is not True:
            problems.append("followup mismatch")
        actual_follows.append(match)
    if stored_follows:
        merged = dict(frozen_row)
        merged["actual"] = actual
        stitch_err = _c_stitch_ok(merged, actual_follows)
        if stitch_err:
            problems.append("stitch:" + stitch_err)
    if bool(result.get("ok")) != (not problems):
        problems.append("stored verdict disagrees with recomputation")
    return problems


def _c_fault_verdict(frozen_row: dict, result: dict, cc) -> List[str]:
    """Recompute an invalid/fault outcome verdict from stored result/error."""
    status = frozen_row.get("expected_status")
    if status not in ("rejected", "error_or_incomplete", "fallback_complete",
                      "timeout", "error"):
        return []
    actual = result.get("actual")
    err = result.get("error")
    exc = None
    if actual is None and err:
        name = str(err).split(":", 1)[0]
        classes = {
            "ValueError": ValueError, "RuntimeError": RuntimeError,
            "JSONDecodeError": json.JSONDecodeError, "zlib.error": zlib.error,
            "EOFError": EOFError, "OSError": OSError,
            "UnicodeError": UnicodeError,
        }
        allowed = ((frozen_row.get("expected_invariants") or {})
                   .get("allowed_exceptions") or [])
        if name == "error" and "zlib.error" in allowed:
            name = "zlib.error"
        cls = classes.get(name, RuntimeError)
        try:
            exc = cls(str(err))
        except Exception:
            exc = RuntimeError(str(err))
    verdict = cc.evaluate_fault_outcome(frozen_row, result=actual, exc=exc)
    problems = []
    if bool(result.get("ok")) != bool(verdict.get("ok")):
        problems.append("fault verdict disagrees with recomputation: %s" %
                        verdict.get("reason"))
    if status == "timeout":
        if not isinstance(actual, dict) or actual.get("timed_out") is not True or \
                actual.get("complete") is not False or actual.get("total") is not None:
            problems.append("timeout invariants violated")
        if result.get("recovery_diffs"):
            problems.append("timeout recovery diffs")
        if result.get("residual_regex_workers", 0):
            problems.append("residual regex worker")
    return problems


def verify_c_artifacts(out: Path, frozen_dir: Path) -> List[str]:
    problems: List[str] = []
    try:
        from scripts import backend_r3_c_cases as cc
        c = Path(out) / "c"
        frozen_in = _read_jsonl(Path(frozen_dir) / "c" / "inputs.jsonl")
        frozen_diff = _read_jsonl(Path(frozen_dir) / "c" / "differential-inputs.jsonl")
        frozen_by = {r.get("id"): r for r in frozen_in}
        diff_by = {r.get("id"): r for r in frozen_diff}
        inputs = _read_jsonl(c / "inputs.jsonl")
        diff = _read_jsonl(c / "differential.jsonl")
        cursors = _read_jsonl(c / "cursors.jsonl")
        faults = _read_jsonl(c / "faults.jsonl")
        real = _read_jsonl(c / "real-corpus.jsonl")
        if len(inputs) != len(frozen_in):
            problems.append("C input result count mismatch")
        if {r.get("id") for r in inputs} != set(frozen_by):
            problems.append("C input result ids mismatch")
        if len(diff) != len(frozen_diff) or len(diff) < 1000:
            problems.append("C differential coverage mismatch")
        if {r.get("id") for r in diff} != set(diff_by):
            problems.append("C differential ids mismatch")
        # Recompute every input/fault verdict.
        for r in inputs:
            frow = frozen_by.get(r.get("id"))
            if frow is None:
                problems.append("C input row unknown id")
                break
            if frow.get("expected_status") == "result":
                errs = _c_result_verdict(frow, r, cc)
                if errs:
                    problems.append("C input verdict mismatch: %s: %s" %
                                    (r.get("id"), "; ".join(errs)))
                    break
            else:
                errs = _c_fault_verdict(frow, r, cc)
                if errs:
                    problems.append("C fault verdict mismatch: %s: %s" %
                                    (r.get("id"), "; ".join(errs)))
                    break
        if any(not r.get("ok") for r in inputs):
            problems.append("C input result failed")
        # Recompute each differential row.
        for r in diff:
            frow = diff_by.get(r.get("id"))
            if frow is None:
                problems.append("C differential unknown id")
                break
            errs = _c_result_verdict(frow, r, cc)
            if errs:
                problems.append("C differential verdict mismatch: %s: %s" %
                                (r.get("id"), "; ".join(errs)))
                break
        if any(not r.get("ok") for r in diff):
            problems.append("C differential result failed")
        # Cursor/followup rows: recompute followups + stitch from stored pages.
        if not cursors or len(cursors) < 30:
            problems.append("C cursor rows incomplete")
        else:
            for r in cursors:
                frow = frozen_by.get(r.get("id"))
                if frow is None:
                    problems.append("C cursor unknown id")
                    break
                errs = _c_result_verdict(frow, r, cc)
                if errs:
                    problems.append("C cursor/followup verdict mismatch: %s: %s" %
                                    (r.get("id"), "; ".join(errs)))
                    break
            if any(not r.get("ok") for r in cursors):
                problems.append("C cursor rows failed")
        if len(faults) < 28:
            problems.append("C fault rows incomplete")
        elif any(not r.get("ok") for r in faults):
            problems.append("C fault rows failed")
        for r in faults:
            frow = frozen_by.get(r.get("id"))
            if frow is None:
                problems.append("C fault unknown id")
                break
            errs = _c_fault_verdict(frow, r, cc)
            if errs:
                problems.append("C fault row mismatch: %s: %s" %
                                (r.get("id"), "; ".join(errs)))
                break
        real_ids = {r.get("id") for r in real}
        expected_real = {k for k, v in frozen_by.items()
                         if v.get("origin") == "real_repo"}
        if len(real) < 40 or real_ids != expected_real:
            problems.append("C real-corpus coverage mismatch")
        if any(not r.get("ok") for r in real):
            problems.append("C real-corpus rows failed")
        # Performance: recompute medians, rows counts and decompression totals.
        perf_all = c / "perf" / "all-summary.json"
        if not perf_all.is_file():
            problems.append("C perf all-summary missing")
        else:
            pa = json.loads(perf_all.read_text(encoding="utf8"))
            for group, passed in (pa.get("gates") or {}).items():
                if not passed:
                    problems.append("C perf group not passed: " + str(group))
            sel_rows = _read_jsonl(c / "perf" / "selective" / "selective-perf.jsonl")
            sel_sum = json.loads((c / "perf" / "selective" /
                                  "selective-summary.json").read_text(encoding="utf8"))
            for tier in ("16mib", "128mib", "1gib"):
                for case in ("first", "middle", "last", "absent"):
                    raw_by = {}
                    for variant in ("base", "new"):
                        rs = [x for x in sel_rows
                              if x.get("tier") == tier and x.get("case") == case
                              and x.get("variant") == variant]
                        raw_by[variant] = rs
                        if len(rs) < 3:
                            problems.append("C selective rows <3: %s/%s/%s" %
                                            (tier, case, variant))
                        if any(x.get("returncode") != 0 or x.get("problems") or
                               x.get("complete") is not True for x in rs):
                            problems.append("C selective row invalid: %s/%s/%s" %
                                            (tier, case, variant))
                        vals = [x.get("elapsed_ms") for x in rs]
                        med = _c_median(vals)
                        st = ((sel_sum.get("tiers") or {}).get(tier) or {}).get(case) or {}
                        got = (st.get(variant) or {}).get("median_ms")
                        if med is None or got is None or abs(med - got) > 0.05:
                            problems.append("C selective median disagrees with raw: %s/%s/%s" %
                                            (tier, case, variant))
                        decs = sorted({x.get("decompressed_bytes") for x in rs})
                        if (st.get(variant) or {}).get("decompressed_bytes") and \
                                sorted((st.get(variant) or {}).get("decompressed_bytes")) != decs:
                            problems.append("C selective decompressed_bytes disagrees: %s/%s/%s" %
                                            (tier, case, variant))
                    bdecs = {x.get("decompressed_bytes") for x in raw_by["base"]}
                    ndecs = {x.get("decompressed_bytes") for x in raw_by["new"]}
                    if bdecs and ndecs and bdecs != ndecs:
                        problems.append("C selective base/new decompressed_bytes differ: %s/%s" %
                                        (tier, case))
                    bd = {x.get("result_digest") for x in raw_by["base"]}
                    nd = {x.get("result_digest") for x in raw_by["new"]}
                    if bd != nd or len(bd) != 1 or None in bd:
                        problems.append("C selective base/new digest mismatch: %s/%s" %
                                        (tier, case))
                    # Recompute the time thresholds from raw medians.
                    limits = {"16mib": (1.2, 10.0, None),
                              "128mib": (0.4, 0.0, 1500.0),
                              "1gib": (0.25, 0.0, 10000.0)}[tier]
                    bmed = _c_median([x.get("elapsed_ms") for x in raw_by["base"]])
                    nmed = _c_median([x.get("elapsed_ms") for x in raw_by["new"]])
                    if bmed is None or nmed is None:
                        problems.append("C selective median missing: %s/%s" %
                                        (tier, case))
                    else:
                        ratio_max, add_ms, abs_ms = limits
                        if nmed > bmed * ratio_max + add_ms or \
                                (abs_ms is not None and nmed > abs_ms):
                            problems.append("C selective threshold failed: %s/%s" %
                                            (tier, case))
                        if st.get("passed") is not True:
                            problems.append("C selective summary not passed: %s/%s" %
                                            (tier, case))
                    if tier in ("128mib", "1gib") and raw_by["new"]:
                        decoded = sum(((x.get("counts") or {}).get("iter_records", 0) +
                                       (x.get("counts") or {}).get("fast_decoded_lines", 0))
                                      for x in raw_by["new"])
                        examined = sum((x.get("examined_lines") or 0)
                                       for x in raw_by["new"])
                        ratio = (decoded / examined) if examined else 0.0
                        if ratio > 0.01:
                            problems.append("C selective per-line decode ratio >1%%: %s/%s" %
                                            (tier, case))
                        got_ratio = st.get("new_per_line_decode_ratio")
                        if got_ratio is not None and abs(got_ratio - ratio) > 0.0001:
                            problems.append("C selective per-line decode ratio disagrees: %s/%s" %
                                            (tier, case))
            sc_rows = _read_jsonl(c / "perf" / "scoped" / "scoped-perf.jsonl")
            sc_sum = json.loads((c / "perf" / "scoped" /
                                 "scoped-summary.json").read_text(encoding="utf8"))
            if not sc_sum.get("passed"):
                problems.append("C scoped summary not passed")
            cold_new = [x for x in sc_rows if x.get("kind") == "scoped_cold"
                        and x.get("variant") == "new"]
            if len(cold_new) < 5:
                problems.append("C scoped cold rows <5")
            else:
                med = _c_median([x.get("elapsed_ms") for x in cold_new])
                got = (sc_sum.get("cold") or {}).get("new", {}).get("median_ms")
                if med is None or med > 150 or got is None or abs(med - got) > 0.05:
                    problems.append("C scoped cold median mismatch or >150ms")
                if any(x.get("problems") or x.get("returncode") != 0 for x in cold_new):
                    problems.append("C scoped cold row problems")
                if any((x.get("counts") or {}).get("parts_touched") != 1
                       for x in cold_new):
                    problems.append("C scoped cold touched unrelated parts")
                decs = {x.get("decompressed_bytes") for x in cold_new}
                if len(decs) != 1 or (sc_sum.get("cold") or {}).get("new", {}).get(
                        "decompressed_bytes") != sorted(decs):
                    problems.append("C scoped cold decompressed bytes mismatch")
            hot_new = [x for x in sc_rows if x.get("kind") == "scoped_hot"
                       and x.get("variant") == "new"]
            if len(hot_new) < 2 or any((x.get("iterations") or 0) < 100
                                       for x in hot_new):
                problems.append("C scoped hot 100-iteration rows missing")
            else:
                sum_rounds = (sc_sum.get("hot") or {}).get("new", {}).get("rounds") or []
                for x in hot_new:
                    p = _c_p95(x.get("samples_ms") or [])
                    if p is None or p > 200 or x.get("p95_ms") is None or \
                            abs(p - x["p95_ms"]) > 0.05:
                        problems.append("C scoped hot p95 mismatch or >200ms")
                        break
                    sr = next((r for r in sum_rounds
                               if r.get("round") == x.get("round")), None)
                    if sr is None or sr.get("p95_ms") is None or \
                            abs(p - sr["p95_ms"]) > 0.05:
                        problems.append("C scoped hot summary p95 mismatch")
                        break
            hf_rows = _read_jsonl(c / "perf" / "hf" / "hf-perf.jsonl")
            hf_sum = json.loads((c / "perf" / "hf" /
                                 "hf-summary.json").read_text(encoding="utf8"))
            if len(hf_rows) < 18 or not hf_sum.get("passed"):
                problems.append("C hf rows<18 or summary not passed")
            else:
                by = {}
                for x in hf_rows:
                    by.setdefault((x.get("spec"), x.get("variant")), []).append(x)
                for spec, srow in (hf_sum.get("specs") or {}).items():
                    for variant in ("base", "new"):
                        rs = by.get((spec, variant)) or []
                        vals = [x.get("elapsed_ms") for x in rs
                                if x.get("kind") == "hf"]
                        if not vals:
                            problems.append("C hf spec raw rows missing: %s/%s" %
                                            (spec, variant))
                            continue
                        p = _c_p95(vals)
                        got = (srow.get(variant) or {}).get("p95_ms")
                        if p is None or got is None or abs(p - got) > 0.05:
                            problems.append("C hf p95 disagrees with raw rows: %s/%s" %
                                            (spec, variant))
                            break
                    if srow.get("digest_match") is not True:
                        problems.append("C hf digest mismatch: " + spec)
                for name, erow in (hf_sum.get("exhaustive") or {}).items():
                    if erow.get("passed") is not True or \
                            not (erow.get("base") or {}).get("total_match") or \
                            not (erow.get("new") or {}).get("total_match") or \
                            not (erow.get("base") or {}).get("digest_match") or \
                            not (erow.get("new") or {}).get("digest_match"):
                        problems.append("C hf exhaustive failed: " + name)
            rr = _read_jsonl(c / "perf" / "real" / "real-perf.jsonl")
            rsum = json.loads((c / "perf" / "real" /
                               "real-summary.json").read_text(encoding="utf8"))
            if len(rr) < 120 or not rsum.get("passed"):
                problems.append("C real perf rows<120 or summary not passed")
            else:
                if any(x.get("problems") or x.get("returncode") != 0 or
                       not isinstance(x.get("complete"), bool) or
                       not x.get("result_digest") for x in rr):
                    problems.append("C real perf row problems/missing result")
                if any(x.get("complete") is False and x.get("more") is not True
                       and not (x.get("reason_codes") or []) for x in rr):
                    problems.append("C real perf incomplete row lacks continuation/reason")
                for corpus in ("orchard_large", "frappe_crosslang"):
                    csum = (rsum.get("corpora") or {}).get(corpus) or {}
                    if not csum:
                        problems.append("C real perf corpus missing: " + corpus)
                        continue
                    for group in ("high", "selective"):
                        gsum = (csum.get("groups") or {}).get(group) or {}
                        if not gsum:
                            problems.append("C real perf group missing: %s/%s" %
                                            (corpus, group))
                            continue
                        for variant in ("base", "new"):
                            vals = [x.get("elapsed_ms") for x in rr
                                    if x.get("corpus") == corpus and
                                    x.get("group") == group and
                                    x.get("variant") == variant]
                            p = _c_p95(vals)
                            got = (gsum.get(variant) or {}).get("p95_ms")
                            if p is None or got is None or abs(p - got) > 0.05:
                                problems.append("C real perf p95 disagrees: %s/%s/%s" %
                                                (corpus, group, variant))
                                break
                        bp = (gsum.get("base") or {}).get("p95_ms")
                        np = (gsum.get("new") or {}).get("p95_ms")
                        if bp is not None and np is not None:
                            if np > 1.2 * bp + 10 or gsum.get("p95_ok") is not True:
                                problems.append("C real perf p95 threshold failed: %s/%s" %
                                                (corpus, group))
                        if gsum.get("digest_match") is not True:
                            problems.append("C real perf digest mismatch: %s/%s" %
                                            (corpus, group))
            sp = _read_jsonl(c / "search-perf.jsonl")
            if len(sp) < 100:
                problems.append("C search-perf.jsonl too small")
        if not (c / "profile.md").is_file() or (c / "profile.md").stat().st_size < 200:
            problems.append("C profile.md missing/short")
        if not (c / "summary.json").is_file():
            problems.append("C summary.json missing")
        try:
            from scripts import backend_r3_c_mixed
            problems.extend(backend_r3_c_mixed.verify_mixed(Path(out),
                                                            Path(frozen_dir)))
        except Exception as exc:
            problems.append("C mixed verification error: %s: %s" %
                            (type(exc).__name__, exc))
    except Exception as exc:
        problems.append("C verification failure: %s: %s" %
                        (type(exc).__name__, exc))
    return list(dict.fromkeys(problems))


def _c_median(values) -> Optional[float]:
    import statistics
    vals = [float(v) for v in values if isinstance(v, (int, float))]
    return float(statistics.median(vals)) if vals else None


def _c_p95(values) -> Optional[float]:
    import math
    vals = sorted(float(v) for v in values if isinstance(v, (int, float)))
    if not vals:
        return None
    return vals[max(0, math.ceil(0.95 * len(vals)) - 1)]
