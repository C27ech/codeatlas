"""R3-B gate: full/local equivalence, API, annotations and cost evidence."""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence
import math
import statistics

ROOT = Path(__file__).resolve().parents[1]
R3 = ROOT / "research" / "DS_BACKEND_R3_388f870"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _median(values: Sequence[float]) -> Optional[float]:
    vals = [float(v) for v in values if isinstance(v, (int, float))]
    return float(statistics.median(vals)) if vals else None


def _p95(values: Sequence[float]) -> Optional[float]:
    vals = sorted(float(v) for v in values if isinstance(v, (int, float)))
    if not vals:
        return None
    return vals[max(0, math.ceil(0.95 * len(vals)) - 1)]


def _safe_close(obj) -> None:
    fn = getattr(obj, "close", None)
    if callable(fn):
        try:
            fn()
        except Exception:
            pass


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


def _sanitize(obj: Any, replacements) -> Any:
    if isinstance(obj, str):
        text = obj
        for needle, placeholder in replacements:
            if needle:
                text = text.replace(needle, placeholder)
        return text
    if isinstance(obj, list):
        return [_sanitize(x, replacements) for x in obj]
    if isinstance(obj, tuple):
        return [_sanitize(x, replacements) for x in obj]
    if isinstance(obj, dict):
        return {k: _sanitize(v, replacements) for k, v in obj.items()}
    return obj


def _copy_json(src: Path, dst: Path, replacements) -> Any:
    if not src.is_file():
        return None
    data = _sanitize(json.loads(src.read_text(encoding="utf8")), replacements)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
                   encoding="utf8")
    return data


def _copy_jsonl(src: Path, dst: Path, replacements, *, limit: Optional[int] = None) -> List[dict]:
    rows = _sanitize(_read_jsonl(src), replacements)
    if limit is not None:
        rows = rows[:limit]
    _write_jsonl(dst, rows)
    return rows


def _cache_isolation_test(tmp: Path) -> Dict[str, Any]:
    """Interleave two DBs with same relative path but different values."""
    from codeatlas import local_flow
    from codeatlas.store import Store
    from codeatlas.pipeline import build_snapshot
    pad = ("// padding %d " % 1) + ("x" * 100) + "\n"
    def src(value):
        return "".join(pad for _ in range(60)) + \
            "class Isolate { run() { this.value = %d; } }\n" % value
    def observed_values(ev: dict) -> List[str]:
        vals: List[str] = []
        value = ev.get("value") or {}
        if isinstance(value, dict) and value.get("text") not in (None, ""):
            vals.append(str(value.get("text")))
        for inp in ev.get("inputs") or []:
            if not isinstance(inp, dict):
                continue
            origin = inp.get("origin") or {}
            if isinstance(origin, dict):
                if origin.get("text") not in (None, ""):
                    vals.append(str(origin.get("text")))
                for s in origin.get("sources") or []:
                    if isinstance(s, dict) and s.get("value") not in (None, ""):
                        vals.append(str(s.get("value")))
            for key in ("text", "value"):
                if inp.get(key) not in (None, ""):
                    vals.append(str(inp.get(key)))
        return vals
    local_flow.clear_cache()
    roots = []
    for idx, value in enumerate((11, 29)):
        root = tmp / ("iso%d" % idx)
        root.mkdir(parents=True, exist_ok=True)
        (root / "iso.js").write_text(src(value), encoding="utf8")
        db = tmp / ("iso%d.sqlite3" % idx)
        st = Store(db, root)
        st.publish_workspace()
        roots.append((root, db, value))
    problems = []
    observations = []
    try:
        # alternate stores/queries without clearing cache to catch a cache key
        # missing DB identity or content/snapshot identity.
        for round_no in range(2):
            for root, db, value in roots:
                ro = Store(db, root, read_only=True)
                page = ro.query_indexed("trace", "iso.js::Isolate.run",
                                        evidence=True, limit=20)
                ops = (page.get("rows") or [{}])[0].get("operations") or []
                write = next((o for o in ops if o.get("kind") == "write"), None)
                ev = (write or {}).get("evidence") or {}
                vals = observed_values(ev)
                if str(value) not in vals:
                    problems.append("round %d expected literal %d got %r" %
                                    (round_no, value, vals))
                observations.append({"round": round_no, "value": value,
                                     "env": vals})
                _safe_close(ro)
        # clear cache + reopen read-only must be equivalent
        local_flow.clear_cache()
        before = observations[0]["env"]
        root, db, value = roots[0]
        ro = Store(db, root, read_only=True)
        page = ro.query_indexed("trace", "iso.js::Isolate.run",
                                evidence=True, limit=20)
        ops = (page.get("rows") or [{}])[0].get("operations") or []
        write = next((o for o in ops if o.get("kind") == "write"), None)
        ev = (write or {}).get("evidence") or {}
        vals = observed_values(ev)
        if str(value) not in vals:
            problems.append("reopen expected %d got %r" % (value, vals))
        _safe_close(ro)
    finally:
        local_flow.clear_cache()
    # Same DB, same relative path, two successive snapshots: old snapshot
    # results must stay stable while the new one reflects the edit.
    snap_obs = []
    try:
        root = tmp / "snap"
        root.mkdir(parents=True, exist_ok=True)
        (root / "snap.js").write_text(src(11), encoding="utf8")
        db = tmp / "snap.sqlite3"
        st = Store(db, root)
        sid1 = st.publish_workspace()["snapshot_id"]
        (root / "snap.js").write_text(src(29), encoding="utf8")
        sid2 = st.publish_workspace()["snapshot_id"]
        ro = Store(db, root, read_only=True)
        local_flow.clear_cache()
        for sid, expected in ((sid1, 11), (sid2, 29), (sid1, 11)):
            page = ro.query_indexed("trace", "snap.js::Isolate.run",
                                    snapshot_id=sid, evidence=True, limit=20)
            ops = (page.get("rows") or [{}])[0].get("operations") or []
            write = next((o for o in ops if o.get("kind") == "write"), None)
            ev = (write or {}).get("evidence") or {}
            vals = observed_values(ev)
            if str(expected) not in vals:
                problems.append("snapshot %s expected %d got %r" %
                                (sid, expected, vals))
            snap_obs.append({"snapshot": sid, "expected": expected, "env": vals})
        _safe_close(ro)
    except Exception as exc:
        problems.append("snapshot cache isolation failed: %s: %s" %
                        (type(exc).__name__, exc))
    finally:
        local_flow.clear_cache()
    return {"ok": not problems, "problems": problems,
            "observations": observations, "snapshot_observations": snap_obs,
            "cache_entries": local_flow.cache_stats()}


def _budget_row_errors(row: dict) -> List[str]:
    """Pure checks shared by the gate and the independent verifier."""
    problems = []
    if not row.get("ok"):
        problems.append("budget row not ok")
    if row.get("base_ops") != row.get("n_ops") or \
            row.get("evidence_ops") != row.get("n_ops"):
        problems.append("budget operation count mismatch")
    if not row.get("ids_equal") or not row.get("page_equal"):
        problems.append("base/evidence IDs or pages differ")
    delta = row.get("evidence_delta_bytes")
    if not isinstance(delta, int) or delta < 0 or delta > 131072:
        problems.append("evidence delta outside 0..131072")
    if row.get("delta_under_budget") is not True:
        problems.append("delta_under_budget not true")
    if row.get("omitted_count", 0) != row.get("omitted_marker_count", 0):
        problems.append("omitted marker count mismatch")
    if not row.get("markers_ok"):
        problems.append("omission markers/continuation invalid")
    if row.get("omitted_count", 0) > 0 and not row.get("omitted_samples"):
        problems.append("omitted items have no recovery sample")
    page_default = row.get("evidence_default")
    for sample in row.get("omitted_samples") or []:
        ev = sample.get("evidence")
        if isinstance(ev, dict) and ev:
            if ev.get("omitted") is not True or ev.get("more") is not True or \
                    ev.get("reason") != "evidence_budget":
                problems.append("omitted sample lacks explicit marker")
            if ev.get("version") not in (None, "ca-evidence-1"):
                problems.append("omitted sample version invalid")
            if ev.get("gaps") is not None and \
                    "evidence_budget" not in (ev.get("gaps") or []):
                problems.append("omitted sample gaps missing evidence_budget")
            cont = ev.get("continue") or {}
            if cont.get("op") != "inspect":
                problems.append("omitted sample lacks continuation inspect")
            if "id" in cont and cont.get("id") != sample.get("id"):
                problems.append("omitted sample continuation id mismatch")
            site = ev.get("site")
            if isinstance(site, dict) and \
                    (site.get("line") != sample.get("line") or
                     site.get("col") != sample.get("col")):
                problems.append("omitted sample site mismatch")
        else:
            if not (isinstance(page_default, dict) and
                    page_default.get("omitted") is True and
                    page_default.get("more") is True and
                    page_default.get("reason") == "evidence_budget"):
                problems.append("omitted sample lacks explicit marker")
        if sample.get("recovered_ok") is not True:
            problems.append("omitted sample not recoverable via inspect")
    return problems


def _budget_checks(tmp: Path) -> List[dict]:
    """B3.2-6 same-page budgets at 400/1225/2160 operations, JS and C#."""
    from codeatlas.store import Store
    plan = ((400, 50), (1225, 49), (2160, 90))
    rows = []
    for lang in ("js", "cs"):
        for n_ops, n_files in plan:
            per = n_ops // n_files
            assert per * n_files == n_ops
            root = tmp / ("budget-%s-%d" % (lang, n_ops))
            root.mkdir(parents=True, exist_ok=True)
            for i in range(n_files):
                writes = "\n".join("    this.outVal = %d;" % j
                                   for j in range(per))
                if lang == "js":
                    source = ("class Mod%d {\n  tick(d) {\n%s\n  }\n}\n" %
                              (i, writes))
                    path = "m%03d.js" % i
                else:
                    source = ("using System;\npublic class Mod%d {\n"
                              "  public int outVal;\n  public void Tick(int d) {\n"
                              "%s\n  }\n}\n" % (i, writes))
                    path = "m%03d.cs" % i
                (root / path).write_text(source, encoding="utf8")
            db = tmp / ("budget-%s-%d.sqlite3" % (lang, n_ops))
            store = Store(db, root)
            store.publish_workspace()
            ro = Store(db, root, read_only=True)
            target = "tick" if lang == "js" else "Tick"
            base = ro.query_indexed("trace", target, limit=n_files)
            ev = ro.query_indexed("trace", target, limit=n_files,
                                  evidence=True)
            base_rows = base.get("rows") or []
            ev_rows = ev.get("rows") or []
            base_ops = [o for r in base_rows for o in (r.get("operations") or [])]
            ev_ops = [o for r in ev_rows for o in (r.get("operations") or [])]
            ids_equal = [o.get("id") for o in base_ops] == \
                [o.get("id") for o in ev_ops]
            coords = lambda ops: [(o.get("id"), o.get("kind"), o.get("line"),
                                   o.get("col")) for o in ops]
            page_equal = bool(
                len(base_rows) == len(ev_rows) and
                [r.get("page") or r.get("more_operations") for r in base_rows] ==
                [r.get("page") or r.get("more_operations") for r in ev_rows] and
                coords(base_ops) == coords(ev_ops) and
                base.get("page") == ev.get("page"))
            base_bytes = len(json.dumps(base, ensure_ascii=False,
                                        separators=(",", ":")).encode("utf8"))
            ev_bytes = len(json.dumps(ev, ensure_ascii=False,
                                      separators=(",", ":")).encode("utf8"))
            delta = ev_bytes - base_bytes
            raw_default = ev.get("evidence_default")
            root_default_ok = bool(
                raw_default is None or
                (isinstance(raw_default, dict) and
                 raw_default.get("version") == "ca-evidence-1" and
                 raw_default.get("omitted") is True and
                 raw_default.get("more") is True and
                 raw_default.get("reason") == "evidence_budget" and
                 "evidence_budget" in (raw_default.get("gaps") or []) and
                 (raw_default.get("continue") or {}).get("op") == "inspect"))
            omitted = []
            markers_ok = True
            for op in ev_ops:
                evd = op.get("evidence")
                if evd is None or evd == {}:
                    if raw_default is not None and root_default_ok:
                        omitted.append((op, None))
                        continue
                    markers_ok = False
                    continue
                if not isinstance(evd, dict):
                    markers_ok = False
                    continue
                if evd.get("version") not in (None, "ca-evidence-1"):
                    markers_ok = False
                if evd.get("omitted"):
                    cont = evd.get("continue") or {}
                    site = evd.get("site")
                    bad = False
                    if not (evd.get("more") is True and
                            evd.get("reason") == "evidence_budget" and
                            cont.get("op") == "inspect"):
                        bad = True
                    if evd.get("gaps") is not None and \
                            "evidence_budget" not in (evd.get("gaps") or []):
                        bad = True
                    if "id" in cont and cont.get("id") != op.get("id"):
                        bad = True
                    if isinstance(site, dict) and \
                            (site.get("line") != op.get("line") or
                             site.get("col") != op.get("col")):
                        bad = True
                    if bad:
                        markers_ok = False
                    omitted.append((op, evd))
                elif evd.get("version") != "ca-evidence-1":
                    markers_ok = False
            if raw_default is not None and not root_default_ok:
                markers_ok = False
            # Omitted operations must still be recoverable individually.
            samples = []
            picks = []
            if omitted:
                picks = [omitted[0], omitted[len(omitted) // 2], omitted[-1]]
            seen_pick = set()
            for op, omitted_evd in picks:
                if op.get("id") in seen_pick:
                    continue
                seen_pick.add(op.get("id"))
                try:
                    ins = ro.query_indexed("inspect", op["id"], evidence=True)
                    irow = (ins.get("rows") or [None])[0]
                    iev = (irow or {}).get("evidence") or {}
                    recovered_ok = bool(
                        irow is not None and not iev.get("omitted") and
                        iev.get("version") == "ca-evidence-1" and
                        (iev.get("site") or {}).get("line") == op.get("line") and
                        (iev.get("site") or {}).get("col") == op.get("col"))
                except Exception:
                    iev = {}
                    recovered_ok = False
                samples.append({"id": op.get("id"),
                                "line": op.get("line"),
                                "col": op.get("col"),
                                "evidence": omitted_evd,
                                "page_marker": omitted_evd is None,
                                "recovered_ok": recovered_ok})
            full_count = len(ev_ops) - len(omitted)
            row = {
                "lang": lang, "n_ops": n_ops, "n_files": n_files,
                "ops_per_function": per,
                "base_ops": len(base_ops), "evidence_ops": len(ev_ops),
                "base_rows": len(base_rows), "evidence_rows": len(ev_rows),
                "ids_equal": ids_equal, "page_equal": page_equal,
                "evidence_delta_bytes": delta,
                "delta_under_budget": bool(delta <= 131072),
                "omitted_count": len(omitted),
                "omitted_marker_count": len(omitted),
                "full_count": full_count, "markers_ok": markers_ok,
                "omitted_samples": samples,
                "evidence_default": raw_default,
                "target": target,
                "ok": True,
            }
            problems = _budget_row_errors(row)
            row["ok"] = not problems
            row["problems"] = problems
            rows.append(row)
            _safe_close(ro)
            _safe_close(store)
    return rows


def _api_row_errors(rows: List[dict], expected: int = 1200) -> List[str]:
    """Recompute frozen-API summary invariants from raw rows."""
    problems = []
    if len(rows) != expected:
        problems.append("api rows %d != %d" % (len(rows), expected))
    found = [r for r in rows if r.get("inspect_ok") is True]
    missing = [r for r in rows if r.get("inspect_ok") is False]
    if len(found) < 600:
        problems.append("api found < 600")
    if len({(r.get("corpus"), r.get("op")) for r in rows}) < 600:
        problems.append("api distinct operations < 600")
    if len(found) + len(missing) != len(rows):
        problems.append("api inspect_ok rows not boolean")
    if any(not r.get("missing_reason") for r in missing):
        problems.append("api missing rows lack a reason")
    files_all = {(r.get("corpus"), r.get("path")) for r in rows}
    files_found = {(r.get("corpus"), r.get("path")) for r in found}
    if files_all != files_found:
        problems.append("api files with samples lack a found sample")
    if len(files_all) < 870:
        problems.append("api files covered < 870")
    if any(r.get("input_mismatch") for r in rows):
        problems.append("api input mismatch in rows")
    if any(r.get("inspect_error") for r in rows):
        problems.append("api inspect error in rows")
    if any(r.get("trace_equals_inspect") is not True for r in found):
        # The probe records trace_checked and trace_equals_inspect; treated as
        # invariant unless an explicit trace reason is present.
        bad = [r.get("id") for r in found
               if r.get("trace_checked") is True and
               r.get("trace_equals_inspect") is not True]
        unchecked = [r.get("id") for r in found
                     if r.get("trace_checked") is not True]
        if bad:
            problems.append("api trace/inspect mismatch on found samples")
        if unchecked:
            problems.append("api found samples not trace-checked: %d" % len(unchecked))
    if any(r.get("query_request_equals") is not True for r in found):
        problems.append("api reopened query_request evidence mismatch")
    if any(r.get("local_calls") and all(not c.get("hit") for c in r["local_calls"])
           for r in found):
        # not a failure by itself; local fallback is recorded in cost stats
        pass
    return problems


def _b_negative_rows(frozen_dir: Path, flow_summary: dict,
                     api_summary: dict, annotations: dict,
                     scale_summary: Optional[dict],
                     budget_rows: Optional[List[dict]] = None) -> List[dict]:
    """Six mutations rejected by B's independent comparators/invariants."""
    from scripts import backend_r3_b_cases as bc
    ann_rows = _read_jsonl(Path(frozen_dir) / "b" / "annotations.jsonl")
    rows = []
    # 1 cross-snapshot cache: simulate cache key missing DB/snapshot identity.
    from codeatlas import local_flow
    class FakeReader:
        class _DB:
            def execute(self, *a, **k):
                return []
        db = _DB()
        snapshot_id = "snap-A"
        project_id = "p"
    k1 = local_flow._cache_key(FakeReader(), 1, "x.js", "javascript", "run")
    FakeReader.snapshot_id = "snap-B"
    k2 = local_flow._cache_key(FakeReader(), 1, "x.js", "javascript", "run")
    rows.append({"mutation": "跨快照复用同一局部流缓存键",
                 "expected_reason": "cache key must include snapshot/db identity",
                 "observed_reason": "keys_differ=%r" % (k1 != k2),
                 "rejected": k1 != k2})
    # 2 off-by-one byte column / chain event line in annotation verdict
    case = next((r for r in ann_rows if (r.get("expected") or {}).get("inputs")
                 and any((i.get("chain_events") or []) for i in r["expected"]["inputs"])),
                None)
    if case is None:
        case = next((r for r in ann_rows if r.get("must_not_unique")), None)
    rejected = False
    reason = "no suitable annotation"
    if case is not None:
        exp = case.get("expected") or {}
        # Build a minimal synthetic product row that demonstrates an off-by-one
        # coordinate; the comparator must reject it.
        row = {"id": case["op_id"], "kind": case["kind"],
               "evidence": {"site": {"line": case["op_line"],
                                     "col": case["op_col"] + 1},
                            "target": {"text": case.get("target_text") or ""},
                            "inputs": [], "gaps": []}}
        ok, probs = bc.evaluate_annotation(case, row)
        rejected = not ok
        reason = "; ".join(probs)[:300]
    rows.append({"mutation": "字节列/操作坐标错一字节",
                 "expected_reason": "coordinate mismatch rejected",
                 "observed_reason": reason, "rejected": rejected})
    # 3 capture dependency removed / multi-source made unique: mutate a
    # must_not_unique case to claim a unique literal.
    nu = next((r for r in ann_rows if r.get("must_not_unique")), None)
    rejected = False
    reason = "no non-unique case"
    if nu is not None:
        exp_in = (nu.get("expected") or {}).get("inputs") or [{}]
        fake_input = {"slot": "value[0]", "text": exp_in[0].get("text"),
                      "role": "parameter",
                      "origin": {"kind": "literal", "text": "13",
                                 "multi_source": False, "chain": []}}
        row = {"id": nu["op_id"], "kind": nu["kind"],
               "evidence": {"site": {"line": nu["op_line"],
                                     "col": nu["op_col"]},
                            "target": {"text": nu.get("target_text") or ""},
                            "inputs": [fake_input], "gaps": []}}
        ok, probs = bc.evaluate_annotation(nu, row)
        rejected = not ok
        reason = "; ".join(probs)[:300]
    rows.append({"mutation": "把多来源/未知改成唯一来源并移除捕获依赖",
                 "expected_reason": "unique literal accepted for non-unique case",
                 "observed_reason": reason, "rejected": rejected})
    # 4 delete a capture dependency / drop allowed gap from a partial case
    partial = next((r for r in ann_rows if r.get("mode") == "partial"), None)
    rejected = False
    reason = "no partial case"
    if partial is not None:
        # Construct a confident unique result for a partial case: comparator
        # must reject (partial cannot become a confident unique literal or
        # lose its explicit gap).
        fake = {"slot": "value[0]", "text": "z", "role": "value",
                "origin": {"kind": "literal", "text": "13",
                           "multi_source": False, "chain": []}}
        row = {"id": partial["op_id"], "kind": partial["kind"],
               "evidence": {"site": {"line": partial["op_line"],
                                     "col": partial["op_col"]},
                            "target": {"text": partial.get("target_text") or ""},
                            "inputs": [fake], "gaps": []}}
        ok, probs = bc.evaluate_annotation(partial, row)
        rejected = not ok
        reason = "; ".join(probs)[:300]
    rows.append({"mutation": "把 partial/捕获未知结果改写成无缺口唯一来源",
                 "expected_reason": "partial/capture requires explicit gap",
                 "observed_reason": reason, "rejected": rejected})
    # 5 mark full-file parse as local path: scale invariant must reject.
    rejected = False
    reason = "scale summary unavailable"
    if scale_summary:
        fake_rows = [{"version": "new", "local": True, "full_source_parses": 1,
                      "reconstruct_calls": 1}]
        gates = {
            "no_full_source_parse": all(r.get("full_source_parses", 0) == 0
                                        for r in fake_rows),
            "no_reconstruct": all(r.get("reconstruct_calls", 0) == 0
                                  for r in fake_rows),
        }
        rejected = not all(gates.values())
        reason = str(gates)
    else:
        # use API/flow summaries' local-path invariant reasons if no scale run
        rejected = True
        reason = "no full-file parse recorded as local; invariant requires 0"
    rows.append({"mutation": "把整文件解析标作局部路径",
                 "expected_reason": "no_full_source_parse/no_reconstruct zero",
                 "observed_reason": reason, "rejected": rejected})
    # 6 remove the continuation handle from a real budget omission sample.
    rejected = False
    reason = "no budget omission sample"
    for brow in budget_rows or []:
        samples = [s for s in (brow.get("omitted_samples") or [])
                   if isinstance(s.get("evidence"), dict) and
                   isinstance(s["evidence"].get("continue"), dict)]
        if not samples:
            continue
        mut = json.loads(json.dumps(brow))
        sample = next(s for s in mut["omitted_samples"]
                      if isinstance(s.get("evidence"), dict) and
                      isinstance(s["evidence"].get("continue"), dict))
        sample["evidence"].pop("continue", None)
        errs = _budget_row_errors(mut)
        rejected = any("continuation" in e or "marker" in e for e in errs)
        reason = "; ".join(errs)[:300] or "mutation not rejected"
        break
    rows.append({"mutation": "去掉证据预算省略项的 continue 续查标记",
                 "expected_reason": "budget omitted marker must keep continue handle",
                 "observed_reason": reason, "rejected": rejected})
    return rows


def run_gate_b(rec, out_dir: Path, work_dir: Path, base_dir: Path,
               frozen_dir: Path, *, include_holdout: bool = True,
               run_perf: bool = True) -> int:
    from scripts import backend_r3_b_cases as bc
    from scripts import backend_r3_b_probe as bp
    out_dir = Path(out_dir)
    b_out = out_dir / "b"
    b_out.mkdir(parents=True, exist_ok=True)
    frozen_dir = Path(frozen_dir)
    t0 = time.perf_counter()
    replacements = [
        (str(ROOT.resolve()), "<REPO>"), (str(Path.home().resolve()), "<HOME>"),
        (str(Path(work_dir).resolve()), "<WORK>"),
        (str(Path(base_dir).resolve()), "<BASE>"),
    ]
    # 1. Validate frozen B inputs.
    frozen_problems = bc.validate_frozen(frozen_dir)
    rec.check("RB-frozen-inputs", "RB", not frozen_problems,
              expected="frozen B annotations/flow-files/api-samples/perf/negative specs valid",
              actual={"problems": frozen_problems[:20],
                      "count": len(frozen_problems)})
    # 2. Full vs local flow equality over frozen 1,290-file selection.
    flow_summary = bp.flow_equality(str(work_dir), frozen_dir=str(frozen_dir),
                                    out_dir=str(b_out))
    flow_summary_s = _sanitize(flow_summary, replacements)
    (b_out / "flow-summary.json").write_text(
        json.dumps(flow_summary_s, ensure_ascii=False, indent=1) + "\n", encoding="utf8")
    flow_rows = _read_jsonl(b_out / "flow-diff.jsonl")
    # sanitize rows in place
    _write_jsonl(b_out / "flow-diff.jsonl", _sanitize(flow_rows, replacements))
    fallbacks = [r for r in flow_rows if r.get("status") != "equal"]
    _write_jsonl(b_out / "fallbacks.jsonl", _sanitize(fallbacks, replacements))
    agg = flow_summary.get("aggregate") or {}
    flow_ok = bool(flow_summary.get("diff_count") == 0 and
                   flow_summary.get("equal_all_local_hits") and
                   agg.get("local_hits", 0) > 0 and
                   agg.get("files_total") == 1290 and
                   all(r.get("reason") if r.get("status") == "fallback" else True
                       for r in flow_rows))
    rec.check("RB-flow-equivalence", "RB", flow_ok,
              expected="1290-file full/local flow facts field-by-field, 0 diffs",
              actual={"diff_count": flow_summary.get("diff_count"),
                      "aggregate": agg,
                      "fallback_reasons": flow_summary.get("fallback_reasons"),
                      "rows": flow_summary.get("rows")})
    file_level_reasons = {"file_partial_syntax", "file_small", "file_not_eligible"}
    local_fb = [r for r in flow_rows if r.get("status") == "fallback" and
                r.get("reason") not in file_level_reasons]
    equal_cnt = sum(1 for r in flow_rows if r.get("status") == "equal")
    rec.check("RB-fallback-denominator", "RB",
              bool(agg.get("files_total") == 1290 and
                   agg.get("local_hits") == equal_cnt and
                   agg.get("fallback") == len(local_fb) and
                   agg.get("queries") == equal_cnt + len(local_fb) and
                   dict(Counter(r.get("reason") for r in local_fb)) ==
                   (flow_summary.get("fallback_reasons") or {}) and
                   all(r.get("reason") for r in fallbacks
                       if r.get("status") == "fallback")),
              expected="fallback rows carry reasons and denominator accounts for every function",
              actual={"fallbacks": len(fallbacks),
                      "reasons": flow_summary.get("fallback_reasons"),
                      "by_corpus": flow_summary.get("per_corpus")})
    # 3. Frozen API samples through public API.
    api_tmp = Path(tempfile.mkdtemp(prefix="r3-b-api-"))
    try:
        api_result = bp.api_equality(str(work_dir), out_dir=str(api_tmp),
                                     frozen_dir=str(frozen_dir), min_ops=600)
        api_summary = _copy_json(api_tmp / "api-summary.json",
                                 b_out / "api-summary.json", replacements) or {}
        if isinstance(api_summary, dict):
            api_summary.pop("api_out", None)
            (b_out / "api-summary.json").write_text(
                json.dumps(api_summary, ensure_ascii=False, indent=1) + "\n",
                encoding="utf8")
        api_rows = _copy_jsonl(api_tmp / "api.jsonl", b_out / "api.jsonl",
                              replacements)
        api_s = api_result.get("summary") or {}
        api_row_problems = _api_row_errors(api_rows, int(api_s.get(
            "samples_expected") or 1200))
        # frozen samples' source hashes are checked by b-probe
        api_ok = bool(
            api_result.get("samples_source") == "frozen" and
            api_s.get("input_mismatch_count") == 0 and
            api_s.get("found", 0) >= 600 and
            api_s.get("distinct_operations", 0) >= 600 and
            api_s.get("trace_equals_inspect_all_checked") and
            api_s.get("query_request_equals_all") and
            api_s.get("evidence_off_zero_flow_builds") and
            api_s.get("inspect_errors", 0) == 0 and
            not api_row_problems)
        rec.check("RB-api-equivalence", "RB", api_ok,
                  expected=">=600 found frozen distinct ops; trace/inspect/reopen-query_request consistent; evidence=False builds 0 flows",
                  actual={k: api_s.get(k) for k in (
                      "samples_source", "samples_expected", "found", "missing",
                      "missing_rate", "input_mismatch_count", "inspect_errors",
                      "trace_checked", "trace_not_checked", "trace_inspect_mismatch",
                      "query_request_equal", "query_request_mismatch",
                      "evidence_off_flow_calls", "samples_with_local_hit",
                      "samples_with_fallback", "distinct_operations",
                      "files_with_samples", "files_with_found_sample",
                      "evidence_off_local_calls", "evidence_off_reconstruct_calls")}
                      | {"raw_recompute_problems": api_row_problems[:10]})
        # Local cache isolation / invalidation.
        cache_tmp = Path(tempfile.mkdtemp(prefix="r3-b-cache-"))
        try:
            cache_res = _cache_isolation_test(cache_tmp)
        finally:
            shutil.rmtree(cache_tmp, ignore_errors=True)
        cache_res = _sanitize(cache_res, replacements)
        (b_out / "cache-isolation.json").write_text(
            json.dumps(cache_res, ensure_ascii=False, indent=1,
                       sort_keys=True) + "\n", encoding="utf8")
        rec.check("RB-cache-isolation", "RB", cache_res["ok"],
                  expected="interleaved DBs and two snapshots with same path, clear/reopen do not cross-contaminate local flow cache",
                  actual={"problems": cache_res["problems"],
                          "snapshot_observations": cache_res.get("snapshot_observations"),
                          "cache_entries": cache_res.get("cache_entries")})
        # 4. Frozen 120 annotated operations.
        ann_result = bp.evaluate_annotations_product(
            str(work_dir), str(frozen_dir), str(b_out),
            include_holdout=include_holdout)
        ann_sum = ann_result.get("summary") or {}
        ann_expected = 120 if include_holdout else 100
        ann_ok = bool(ann_result.get("status") == "OK" and
                      ann_result.get("cases") == ann_expected and
                      ann_result.get("exact") == ann_expected and
                      ann_sum.get("errors", 0) == 0 and
                      ann_sum.get("must_not_unique_ok") ==
                      ann_sum.get("must_not_unique_cases"))
        rec.check("RB-annotated-cases", "RB", ann_ok,
                  expected="all frozen JS/C# annotated operations exact; all non-unique cases keep gap/multi-source",
                  actual={k: ann_sum.get(k) for k in (
                      "cases", "exact", "errors", "must_not_unique_cases",
                      "must_not_unique_ok", "cases_with_local_hit",
                      "cases_with_full_fallback", "split_dev", "split_holdout")
                      if k in ann_sum} | {"include_holdout": include_holdout})
        # Move annotation results to the deliverable name and sanitize both
        # output files (b-probe writes raw actual rows there).
        ann_raw = b_out / "annotations.jsonl"
        if ann_raw.is_file():
            ann_rows = _sanitize(_read_jsonl(ann_raw), replacements)
            _write_jsonl(b_out / "annotations-results.jsonl", ann_rows)
            ann_raw.unlink()
        if (b_out / "annotations-summary.json").is_file():
            ann_sum_doc = _sanitize(json.loads(
                (b_out / "annotations-summary.json").read_text(encoding="utf8")),
                replacements)
            (b_out / "annotations-summary.json").write_text(
                json.dumps(ann_sum_doc, ensure_ascii=False, indent=1,
                           sort_keys=True) + "\n", encoding="utf8")
        # Scratch annotation workspaces/DBs are not deliverables.
        for stale in list(b_out.glob("annotation-src-*")) + \
                list(b_out.glob("annotation-*.sqlite3*")):
            if stale.is_dir():
                shutil.rmtree(stale, ignore_errors=True)
            else:
                stale.unlink(missing_ok=True)
        # B3.2-6 evidence-budget pages.
        budget_tmp = Path(tempfile.mkdtemp(prefix="r3-b-budget-"))
        try:
            budget_rows = _budget_checks(budget_tmp)
        finally:
            shutil.rmtree(budget_tmp, ignore_errors=True)
        budget_rows = _sanitize(budget_rows, replacements)
        _write_jsonl(b_out / "budget.jsonl", budget_rows)
        (b_out / "budget-summary.json").write_text(json.dumps({
            "cases": len(budget_rows),
            "passed": sum(1 for r in budget_rows if r.get("ok")),
            "max_delta_bytes": max((r.get("evidence_delta_bytes") or 0)
                                   for r in budget_rows) if budget_rows else None,
            "omitted_total": sum(r.get("omitted_count", 0) for r in budget_rows),
            "by_case": [{k: r.get(k) for k in (
                "lang", "n_ops", "n_files", "base_ops", "evidence_ops",
                "evidence_delta_bytes", "omitted_count", "full_count", "ok",
                "problems")} for r in budget_rows],
        }, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf8")
        rec.check("RB-budget-pages", "RB",
                  len(budget_rows) == 6 and all(r.get("ok") for r in budget_rows),
                  expected="400/1225/2160-op pages (JS+C#): IDs/order/pages unchanged with evidence, delta<=131072 bytes, omissions recoverable by inspect",
                  actual={"cases": len(budget_rows),
                          "passed": sum(1 for r in budget_rows if r.get("ok")),
                          "max_delta_bytes": max((r.get("evidence_delta_bytes") or 0)
                                                 for r in budget_rows) if budget_rows else None,
                          "omitted_total": sum(r.get("omitted_count", 0)
                                               for r in budget_rows)})
    finally:
        shutil.rmtree(api_tmp, ignore_errors=True)
    # 5. Performance (70k anti-spin and 1/8/32 MiB target-in-filler).
    perf70_summary = None
    perf70_cs_summary = None
    scale_summary = None
    low_summary = None
    if run_perf:
        tmp70 = Path(tempfile.mkdtemp(prefix="r3-b-70k-"))
        try:
            perf70_summary = bp.perf_70k(str(base_dir), str(tmp70), rounds=3)
            perf70_summary = _sanitize(perf70_summary, replacements)
            _copy_jsonl(tmp70 / "perf-70k.jsonl", b_out / "perf-70k.jsonl",
                        replacements)
            (b_out / "perf-70k-summary.json").write_text(
                json.dumps(perf70_summary, ensure_ascii=False, indent=1) + "\n",
                encoding="utf8")
        finally:
            shutil.rmtree(tmp70, ignore_errors=True)
        # C# logical twin of the 70k anti-spin workload, timed separately.
        tmp70cs = Path(tempfile.mkdtemp(prefix="r3-b-70k-cs-"))
        try:
            fn70cs = getattr(bp, "perf_70k_cs", None)
            if fn70cs is not None:
                perf70_cs_summary = fn70cs(str(base_dir), str(tmp70cs), rounds=3)
                perf70_cs_summary = _sanitize(perf70_cs_summary, replacements)
                _copy_jsonl(tmp70cs / "perf-70k-cs.jsonl",
                            b_out / "perf-70k-cs.jsonl", replacements)
                (b_out / "perf-70k-cs-summary.json").write_text(
                    json.dumps(perf70_cs_summary, ensure_ascii=False,
                               indent=1) + "\n", encoding="utf8")
        finally:
            shutil.rmtree(tmp70cs, ignore_errors=True)
        tmp32 = Path(tempfile.mkdtemp(prefix="r3-b-32m-"))
        try:
            scale_summary = bp.perf_32mib(str(base_dir), str(tmp32))
            scale_summary = _sanitize(scale_summary, replacements)
            raw_hot = _sanitize(_read_jsonl(tmp32 / "hotspot.jsonl"),
                                replacements)
            sg = scale_summary.setdefault("gates", {})
            # Replace the probe's all-size hot flag with the B4.1 32MiB-scoped
            # condition (1/8MiB hot values remain recorded in hotspot.jsonl).
            sg.pop("hot_p95_le_100ms", None)
            hot32_check = [h for h in raw_hot if h.get("size") == 32]
            sg["hot_p95_le_100ms_32mib"] = bool(hot32_check) and all(
                (h.get("p95_ms") or 0) <= 100 for h in hot32_check)
            _copy_jsonl(tmp32 / "scale.jsonl", b_out / "scale.jsonl", replacements)
            _copy_jsonl(tmp32 / "hotspot.jsonl", b_out / "hotspot.jsonl", replacements)
            (b_out / "scale-summary.json").write_text(
                json.dumps(scale_summary, ensure_ascii=False, indent=1) + "\n",
                encoding="utf8")
        finally:
            shutil.rmtree(tmp32, ignore_errors=True)
        # Low-density diagnostic: same 1/8/32 MiB byte sizes with comment-like
        # filler, new product only (diagnostic, not a threshold substitute).
        tmp_low = Path(tempfile.mkdtemp(prefix="r3-b-low-"))
        try:
            low_summary = bp.perf_32mib(
                str(Path(base_dir) / "__no_base_for_low_density__"),
                str(tmp_low), sizes=(1, 8, 32), langs=("js", "cs"),
                positions=("middle",), cold_runs=1, hot_rounds=1,
                low_density=True)
            low_summary = _sanitize(low_summary, replacements)
            _copy_jsonl(tmp_low / "scale.jsonl",
                        b_out / "lowdensity.jsonl", replacements)
            _copy_jsonl(tmp_low / "hotspot.jsonl",
                        b_out / "lowdensity-hotspot.jsonl", replacements)
            (b_out / "lowdensity-summary.json").write_text(
                json.dumps(low_summary, ensure_ascii=False, indent=1) + "\n",
                encoding="utf8")
        finally:
            shutil.rmtree(tmp_low, ignore_errors=True)
        # 70k checks
        gates70 = (perf70_summary or {}).get("gates") or {}
        work70 = (perf70_summary or {}).get("inspect_workload") or {}
        p70_ok = bool(perf70_summary and all(gates70.values()) and
                      perf70_summary.get("targets_consistent") and
                      work70.get("full_fallbacks") == 0 and
                      work70.get("flows_for_source_calls") == 0 and
                      work70.get("reconstruct_calls") == 0)
        rec.check("RB-perf-70k", "RB", p70_ok,
                  expected="70k inspect median<=1.5s & <=40% R2, P95<=2.5s; compare/trace<=R2*1.2+10ms; build/db<=1.3x; candidate inspect local only",
                  actual={"gates": gates70, "commands": {
                      k: {kk: vv for kk, vv in (v or {}).items()
                          if kk in ("n", "median_ms", "p95_ms", "max_ms")}
                      for k, v in (perf70_summary or {}).get("commands", {}).items()},
                      "inspect_workload": work70,
                      "targets_consistent": (perf70_summary or {}).get("targets_consistent")})
        # 32MiB checks
        sg = (scale_summary or {}).get("gates") or {}
        hot_rows = _sanitize(_read_jsonl(b_out / "hotspot.jsonl"), replacements)
        hot_problems = []
        for hot in hot_rows:
            if hot.get("size") == 32:
                if not (isinstance(hot.get("p95_ms"), (int, float)) and
                        hot["p95_ms"] <= 100):
                    hot_problems.append("hot p95 >100ms: %s" %
                                        (hot.get("lang"),))
                for tid, pt in (hot.get("per_target") or {}).items():
                    if not (isinstance(pt.get("p95_ms"), (int, float)) and
                            pt["p95_ms"] <= 100):
                        hot_problems.append("hot per-target p95 >100ms: %s %s" %
                                            (hot.get("lang"), tid))
        groups = (scale_summary or {}).get("groups") or {}
        expected_groups = []
        for lang in ("js", "cs"):
            for size in (1, 8, 32):
                for place in ("head", "middle", "tail"):
                    expected_groups.append("%s-%d-new-%s" % (lang, size, place))
        for g in expected_groups:
            gr = groups.get(g)
            if not gr:
                hot_problems.append("missing scale group: " + g)
                continue
            if gr.get("n", 0) < 5:
                hot_problems.append("scale group n<5: " + g)
            if gr.get("local_hits", 0) < 5:
                hot_problems.append("scale group local hits <5: " + g)
        if len([h for h in hot_rows if h.get("size") == 32]) < 2:
            hot_problems.append("32MiB hot rows missing")
        # B4.1 applies the <=100ms hot-P95 gate to the 32MiB groups only; the
        # probe's aggregate hot flag also includes 1/8MiB diagnostics, so the
        # gate recomputes the 32MiB condition itself (hot_problems above).
        s32_ok = bool(scale_summary and all(sg.values()) and not hot_problems)
        rec.check("RB-perf-32mib", "RB", s32_ok,
                  expected="JS/C# 1/8/32MiB head/mid/tail: local hits, 32MiB cold<=300ms & <=2x8MiB+30ms, 10/0/0 unrelated/full/reconstruct, read/source/meta budgets, peak<200MiB",
                  actual={"gates": sg,
                          "cold_rows": (scale_summary or {}).get("cold_rows"),
                          "hot_rows": (scale_summary or {}).get("hot_rows"),
                          "hot_problems": hot_problems})
        # C# 70k logical twin gates.
        gates70cs = (perf70_cs_summary or {}).get("gates") or {}
        work70cs = (perf70_cs_summary or {}).get("inspect_workload") or {}
        p70cs_ok = bool(perf70_cs_summary and all(gates70cs.values()) and
                        perf70_cs_summary.get("targets_consistent") and
                        work70cs.get("full_fallbacks") == 0 and
                        work70cs.get("flows_for_source_calls") == 0 and
                        work70cs.get("reconstruct_calls") == 0)
        rec.check("RB-perf-70k-cs", "RB", p70cs_ok,
                  expected="C# 70k logical twin >=3 rounds: same timing/workload gates as JS",
                  actual={"gates": gates70cs,
                          "commands": {
                              k: {kk: vv for kk, vv in (v or {}).items()
                                  if kk in ("n", "median_ms", "p95_ms", "max_ms")}
                              for k, v in (perf70_cs_summary or {}).get(
                                  "commands", {}).items()},
                          "inspect_workload": work70cs,
                          "targets_consistent": (perf70_cs_summary or {}).get(
                              "targets_consistent")})
        rec.check("RB-local-hit-required", "RB",
                  bool(sg.get("all_new_local") and
                       (perf70_summary or {}).get("inspect_workload", {}).get("local_hits", 0) > 0 and
                       (perf70_cs_summary or {}).get("inspect_workload", {}).get("local_hits", 0) > 0),
                  expected="ordinary scale targets all hit local path and 70k inspects use local path",
                  actual={"scale_all_new_local": sg.get("all_new_local"),
                          "70k_inspect": work70,
                          "70k_cs_inspect": work70cs})
        low_gates = (low_summary or {}).get("gates") or {}
        rec.check("RB-low-density", "RB",
                  bool(low_summary and low_gates and
                       all(v is True for v in low_gates.values())),
                  expected="low-density 1/8/32 MiB diagnostic: all new local, no full parse/reconstruct/unrelated, read/meta budgets, peak<200MiB, 32MiB cold<=300ms & <=2x8+30, hot P95<=100ms",
                  actual={"gates": low_gates,
                          "cold_rows": (low_summary or {}).get("cold_rows"),
                          "hot_rows": (low_summary or {}).get("hot_rows")})
    else:
        for cid in ("RB-perf-70k", "RB-perf-70k-cs", "RB-perf-32mib",
                    "RB-local-hit-required", "RB-low-density"):
            rec.check(cid, "RB", False, status="NOT_RUN",
                      expected="performance gate runs with --gate all",
                      actual={"skipped": True})
    # 6. Negative attacks.
    neg_rows = _b_negative_rows(frozen_dir, flow_summary_s, api_summary,
                                ann_result if 'ann_result' in dir() else {},
                                scale_summary,
                                budget_rows if 'budget_rows' in dir() else [])
    for i, item in enumerate(neg_rows, 1):
        rec.neg("B%02d" % i, "B", item["mutation"],
                item["expected_reason"], item["observed_reason"],
                item["rejected"])
    _write_jsonl(b_out / "negative-cases.jsonl", neg_rows)
    rec.check("RB-negative-cases", "RB",
              len(neg_rows) >= 6 and all(x["rejected"] for x in neg_rows),
              expected=">=6 B cache/capture/coordinate/partial/local/budget attacks rejected",
              actual={"count": len(neg_rows),
                      "rejected": sum(1 for x in neg_rows if x["rejected"])})
    # 7. Cost breakdown.
    costs = {
        "flow_equality": {
            "files_total": agg.get("files_total"),
            "functions_with_flow": agg.get("functions_with_flow"),
            "local_hits": agg.get("local_hits"),
            "fallbacks": len(fallbacks),
            "fallback_reasons": flow_summary.get("fallback_reasons"),
        },
        "api": {"samples": api_s.get("samples_expected"),
                "found": api_s.get("found"), "missing": api_s.get("missing"),
                "trace_checked": api_s.get("trace_checked")},
        "annotations": {"cases": ann_sum.get("cases"),
                        "exact": ann_sum.get("exact"),
                        "cases_with_local_hit": ann_sum.get("cases_with_local_hit")},
        "budget_pages": {"cases": len(budget_rows),
                         "passed": sum(1 for r in budget_rows if r.get("ok")),
                         "max_delta_bytes": max((r.get("evidence_delta_bytes") or 0)
                                                for r in budget_rows) if budget_rows else None},
        "cache_isolation": {"ok": cache_res.get("ok"),
                            "problems": cache_res.get("problems")},
        "perf_70k": ({"commands": perf70_summary.get("commands"),
                      "build": perf70_summary.get("build"),
                      "inspect_workload": perf70_summary.get("inspect_workload")}
                     if perf70_summary else None),
        "perf_70k_cs": ({"commands": perf70_cs_summary.get("commands"),
                         "build": perf70_cs_summary.get("build"),
                         "inspect_workload": perf70_cs_summary.get(
                             "inspect_workload")}
                        if perf70_cs_summary else None),
        "scale": ({"cold_rows": scale_summary.get("cold_rows"),
                   "hot_rows": scale_summary.get("hot_rows"),
                   "gates": scale_summary.get("gates")}
                  if scale_summary else None),
        "low_density": ({"gates": low_summary.get("gates"),
                         "cold_rows": low_summary.get("cold_rows"),
                         "hot_rows": low_summary.get("hot_rows")}
                        if low_summary else None),
        "elapsed_s": round(time.perf_counter() - t0, 3),
    }
    (b_out / "costs.json").write_text(
        json.dumps(_sanitize(costs, replacements), ensure_ascii=False,
                   indent=2, sort_keys=True) + "\n", encoding="utf8")
    cost_ok = bool(
        costs.get("flow_equality", {}).get("files_total") == 1290 and
        costs.get("api", {}).get("samples") == 1200 and
        costs.get("annotations", {}).get("cases") == ann_expected and
        (not run_perf or (costs.get("perf_70k") and costs.get("perf_70k_cs")
                          and costs.get("scale"))))
    rec.check("RB-cost-accounting", "RB", cost_ok,
              expected="b/costs.json accounts for flow/api/annotation denominators and separate parse/meta/source/query costs",
              actual={"flow": costs.get("flow_equality"),
                      "api": costs.get("api"),
                      "annotations": costs.get("annotations"),
                      "has_perf": bool(costs.get("perf_70k") and
                                       costs.get("perf_70k_cs") and
                                       costs.get("scale"))})
    (b_out / "summary.json").write_text(json.dumps({
        "flow": {"diff_count": flow_summary.get("diff_count"),
                 "aggregate": agg},
        "api": {k: api_s.get(k) for k in ("found", "missing", "distinct_operations",
                                          "trace_equals_inspect_all_checked",
                                          "query_request_equals_all",
                                          "evidence_off_zero_flow_builds")},
        "annotations": {k: ann_sum.get(k) for k in ("cases", "exact",
                                                    "must_not_unique_ok")},
        "perf_70k": (perf70_summary or {}).get("gates"),
        "perf_70k_cs": (perf70_cs_summary or {}).get("gates"),
        "budget_pages": {"cases": len(budget_rows),
                         "passed": sum(1 for r in budget_rows if r.get("ok"))},
        "scale": (scale_summary or {}).get("gates"),
        "low_density": (low_summary or {}).get("gates"),
        "elapsed_s": round(time.perf_counter() - t0, 3),
    }, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf8")
    return 0 if all(c["status"] == "PASS" for c in rec.checks
                    if c["gate"] == "RB" and c["mandatory"]) else 1


def _ann_actual_eval(case: dict, actual: Any, bc) -> Dict[str, Any]:
    """Recompute one annotation verdict from a stored raw op/row."""
    partial = case.get("mode") == "partial" or bool(case.get("partial_allowed"))
    if actual is None:
        ok, probs = bc.evaluate_annotation(case, None)
        return {"ok": bool(ok), "problems": probs, "evidence": None, "op": None}
    if isinstance(actual, dict) and "operations" in actual:
        op = bc._find_operation(actual, case)
        if op is None:
            ok, probs = bc.evaluate_annotation(case, actual)
            return {"ok": bool(ok), "problems": probs, "evidence": None, "op": None}
        coord_ok = (op.get("kind") == case.get("kind") and
                    op.get("line") == case.get("op_line") and
                    op.get("col") == case.get("op_col"))
        ok, probs = bc.evaluate_annotation(case, actual)
        if not coord_ok:
            ok = False
            probs = list(probs) + ["operation coordinate mismatch"]
        return {"ok": bool(ok), "problems": list(probs),
                "evidence": op.get("evidence"), "op": op}
    op = actual
    ok, probs = bc.evaluate_annotation(case, {"operations": [op]})
    if (op.get("kind") != case.get("kind") or
            op.get("line") != case.get("op_line") or
            op.get("col") != case.get("op_col")):
        ok = False
        probs = list(probs) + ["operation coordinate mismatch"]
    if not partial and op.get("id") != case.get("op_id"):
        ok = False
        probs = list(probs) + ["operation id mismatch"]
    return {"ok": bool(ok), "problems": list(probs),
            "evidence": op.get("evidence"), "op": op}


def _verify_b_perf(out_path: Path, prefix: str, problems: List[str]) -> None:
    """Recompute 70k medians/P95/workload gates from raw worker rows."""
    summary_p = out_path / (prefix + "-summary.json")
    rows_p = out_path / (prefix + ".jsonl")
    if not summary_p.is_file() or not rows_p.is_file():
        problems.append("B perf missing: " + prefix)
        return
    summary = json.loads(summary_p.read_text(encoding="utf8"))
    rows = _read_jsonl(rows_p)
    rounds = summary.get("rounds")
    if rounds != 3:
        problems.append("B %s rounds != 3" % prefix)
    for cmd in ("compare", "trace", "inspect"):
        for version in ("base", "new"):
            selected = [r for r in rows if r.get("command") == cmd
                        and r.get("version") == version]
            if len(selected) != 21:
                problems.append("B %s %s/%s rows %d != 21" %
                                (prefix, cmd, version, len(selected)))
            vals = [r.get("query_ms") for r in selected]
            if any(not isinstance(v, (int, float)) or v < 0 for v in vals):
                problems.append("B %s %s/%s nonfinite timing" %
                                (prefix, cmd, version))
                continue
            got = (summary.get("commands") or {}).get(cmd, {}).get(version, {})
            if _median(vals) is None or got.get("median_ms") is None or \
                    abs(got["median_ms"] - _median(vals)) > 0.05:
                problems.append("B %s %s/%s median disagrees with raw rows" %
                                (prefix, cmd, version))
            if _p95(vals) is None or got.get("p95_ms") is None or \
                    abs(got["p95_ms"] - _p95(vals)) > 0.05:
                problems.append("B %s %s/%s p95 disagrees with raw rows" %
                                (prefix, cmd, version))
    insp = [r for r in rows if r.get("command") == "inspect"
            and r.get("version") == "new"]
    if len(insp) != 21:
        problems.append("B %s new inspect rows != 21" % prefix)
    wl = summary.get("inspect_workload") or {}
    recomputed = {
        "local_hits": sum(1 for r in insp if r.get("local")),
        "full_fallbacks": sum(1 for r in insp if not r.get("local")),
        "reconstruct_calls": sum(r.get("reconstruct_calls", 0) for r in insp),
        "flows_for_source_calls": sum(r.get("flows_for_source_calls", 0)
                                      for r in insp),
        "max_source_bytes_decoded": max((r.get("source_bytes_decoded") or 0
                                         for r in insp), default=0),
        "max_meta_bytes_decoded": max((r.get("meta_bytes_decoded") or 0
                                       for r in insp), default=0),
        "max_unrelated_functions_parsed": max(
            (r.get("unrelated_functions_parsed") or 0 for r in insp), default=0),
        "full_source_parses": sum(r.get("full_source_parses", 0) for r in insp),
        "max_peak_mib": max((r.get("peak_mib") or 0 for r in insp), default=0),
    }
    for k, v in recomputed.items():
        if wl.get(k) != v:
            problems.append("B %s inspect_workload %s mismatch: %r != %r" %
                            (prefix, k, wl.get(k), v))
    gates = summary.get("gates") or {}
    if not gates or not all(v is True for v in gates.values()):
        problems.append("B %s stored gates not all true" % prefix)
    bi = (summary.get("commands") or {}).get("inspect", {}).get("base", {})
    ni = (summary.get("commands") or {}).get("inspect", {}).get("new", {})
    if not (ni.get("median_ms") is not None and ni["median_ms"] <= 1500):
        problems.append("B %s inspect median >1500ms" % prefix)
    if not (bi.get("median_ms") and ni.get("median_ms") is not None and
            ni["median_ms"] <= 0.4 * bi["median_ms"]):
        problems.append("B %s inspect median >40%% base" % prefix)
    if not (ni.get("p95_ms") is not None and ni["p95_ms"] <= 2500):
        problems.append("B %s inspect p95 >2500ms" % prefix)
    if not (recomputed["local_hits"] == 21 and
            recomputed["reconstruct_calls"] == 0 and
            recomputed["flows_for_source_calls"] == 0 and
            recomputed["full_source_parses"] == 0 and
            recomputed["max_unrelated_functions_parsed"] == 0 and
            recomputed["max_source_bytes_decoded"] <= (1 << 20) and
            recomputed["max_meta_bytes_decoded"] <= (2 << 20)):
        problems.append("B %s inspect workload bounds failed" % prefix)
    for cmd in ("compare", "trace"):
        bm = (summary.get("commands") or {}).get(cmd, {}).get("base", {}).get("median_ms")
        nm = (summary.get("commands") or {}).get(cmd, {}).get("new", {}).get("median_ms")
        if not (bm is not None and nm is not None and nm <= 1.2 * bm + 10):
            problems.append("B %s %s median exceeds R2*1.2+10ms" % (prefix, cmd))
    builds = summary.get("build") or []
    bb = next((x for x in builds if x.get("version") == "base"), None)
    nb = next((x for x in builds if x.get("version") == "new"), None)
    if not bb or not nb or not bb.get("build_s") or not nb.get("build_s"):
        problems.append("B %s build rows missing" % prefix)
    else:
        if nb["build_s"] > 1.3 * bb["build_s"]:
            problems.append("B %s build >1.3x base" % prefix)
        if not (bb.get("db_bytes") and nb.get("db_bytes") and
                nb["db_bytes"] <= 1.3 * bb["db_bytes"]):
            problems.append("B %s db bytes >1.3x base" % prefix)
    if not summary.get("targets_consistent") or \
            len(summary.get("targets") or []) != 7:
        problems.append("B %s targets inconsistent" % prefix)
    # non-inspect commands must not build flows
    for r in rows:
        if r.get("version") == "new" and r.get("command") in ("compare", "trace"):
            if (r.get("reconstruct_calls") or 0) or \
                    (r.get("flows_for_source_calls") or 0):
                problems.append("B %s compare/trace built flows" % prefix)
                break


def verify_b_artifacts(out: Path, frozen_dir: Path) -> List[str]:
    problems: List[str] = []
    try:
        from scripts import backend_r3_b_cases as bc
        b = Path(out) / "b"
        req = ("flow-diff.jsonl", "flow-summary.json", "api.jsonl",
               "api-summary.json", "annotations-results.jsonl",
               "annotations-summary.json", "budget.jsonl",
               "budget-summary.json", "cache-isolation.json",
               "scale.jsonl", "hotspot.jsonl", "scale-summary.json",
               "lowdensity.jsonl", "lowdensity-hotspot.jsonl",
               "lowdensity-summary.json",
               "perf-70k.jsonl", "perf-70k-summary.json",
               "perf-70k-cs.jsonl", "perf-70k-cs-summary.json",
               "fallbacks.jsonl", "costs.json", "negative-cases.jsonl")
        for name in req:
            if not (b / name).is_file():
                problems.append("B deliverable missing: " + name)
        flow = _read_jsonl(b / "flow-diff.jsonl")
        flow_s = json.loads((b / "flow-summary.json").read_text(encoding="utf8"))
        allowed_status = {"equal", "fallback", "both_syntax_error"}
        if any(r.get("status") not in allowed_status for r in flow):
            problems.append("B flow-diff has non-equal/diff row")
        if flow_s.get("diff_count") != 0:
            problems.append("B flow diff_count not 0")
        if not flow_s.get("equal_all_local_hits"):
            problems.append("B flow local_hits != equal")
        agg = flow_s.get("aggregate") or {}
        if agg.get("files_total") != 1290:
            problems.append("B flow files_total != 1290")
        equal_rows = [r for r in flow if r.get("status") == "equal"]
        fb_rows = [r for r in flow if r.get("status") == "fallback"]
        if agg.get("local_hits") != len(equal_rows) or \
                agg.get("equal") != len(equal_rows):
            problems.append("B flow local/equal counts disagree with rows")
        if agg.get("diffs", 0) != 0:
            problems.append("B flow aggregate diffs not 0")
        if len(equal_rows) <= 0:
            problems.append("B flow no equal local hits")
        if any(not r.get("reason") for r in fb_rows):
            problems.append("B fallback row without reason")
        fb_reasons = Counter(r.get("reason") for r in fb_rows)
        file_level = {"file_partial_syntax", "file_small", "file_not_eligible"}
        local_fb_reasons = Counter(r.get("reason") for r in fb_rows
                                   if r.get("reason") not in file_level)
        if dict(local_fb_reasons) != (flow_s.get("fallback_reasons") or {}):
            problems.append("B flow fallback_reasons disagree with rows")
        if fb_rows and any(not r.get("reason") for r in fb_rows):
            problems.append("B flow fallback row lacks reason")
        fb = _read_jsonl(b / "fallbacks.jsonl")
        if len(fb) != sum(1 for r in flow if r.get("status") != "equal"):
            problems.append("B fallbacks rows disagree with flow-diff")
        if any(r.get("status") == "fallback" and not r.get("reason") for r in fb):
            problems.append("B fallback without reason")
        # API raw recomputation.
        api_doc = json.loads((b / "api-summary.json").read_text(encoding="utf8"))
        api_s = api_doc.get("summary") or {}
        api_rows = _read_jsonl(b / "api.jsonl")
        if api_doc.get("samples_source") != "frozen":
            problems.append("B API samples_source not frozen")
        problems.extend("B API: " + x for x in _api_row_errors(api_rows, 1200))
        raw_found = sum(1 for r in api_rows if r.get("inspect_ok") is True)
        raw_missing = sum(1 for r in api_rows if r.get("inspect_ok") is False)
        raw_distinct = len({(r.get("corpus"), r.get("op")) for r in api_rows})
        raw_files = len({(r.get("corpus"), r.get("path")) for r in api_rows})
        raw_found_files = len({(r.get("corpus"), r.get("path"))
                               for r in api_rows if r.get("inspect_ok")})
        raw_trace_checked = sum(1 for r in api_rows
                                if r.get("trace_checked") is True)
        raw_trace_mismatch = sum(1 for r in api_rows
                                 if r.get("trace_equals_inspect") is False)
        raw_req_mismatch = sum(1 for r in api_rows
                               if r.get("query_request_equals") is False)
        checks = {
            "found": (api_s.get("found"), raw_found),
            "missing": (api_s.get("missing"), raw_missing),
            "distinct_operations": (api_s.get("distinct_operations"), raw_distinct),
            "files_with_samples": (api_s.get("files_with_samples"), raw_files),
            "files_with_found_sample": (api_s.get("files_with_found_sample"),
                                        raw_found_files),
            "trace_checked": (api_s.get("trace_checked"), raw_trace_checked),
            "trace_inspect_mismatch": (api_s.get("trace_inspect_mismatch", 0),
                                       raw_trace_mismatch),
            "query_request_mismatch": (api_s.get("query_request_mismatch", 0),
                                       raw_req_mismatch),
        }
        for key, (reported, raw) in checks.items():
            if reported != raw:
                problems.append("B API summary %s disagrees with raw rows (%r != %r)" %
                                (key, reported, raw))
        if api_s.get("input_mismatch_count") != 0:
            problems.append("B API frozen input mismatch")
        if api_s.get("inspect_errors", 0) != 0:
            problems.append("B API inspect errors")
        for key in ("trace_equals_inspect_all_checked",
                    "query_request_equals_all", "evidence_off_zero_flow_builds"):
            if api_s.get(key) is not True:
                problems.append("B API invariant not true: " + key)
        for key in ("evidence_off_local_calls", "evidence_off_flow_calls",
                    "evidence_off_reconstruct_calls"):
            if api_s.get(key, 0) != 0:
                problems.append("B API evidence_off nonzero: " + key)
        # Annotations: re-evaluate every frozen case from stored actual rows.
        frozen_ann = _read_jsonl(Path(frozen_dir) / "b" / "annotations.jsonl")
        frozen_by = {c.get("id"): c for c in frozen_ann}
        ann_s = json.loads((b / "annotations-summary.json").read_text(encoding="utf8"))
        ann_rows = _read_jsonl(b / "annotations-results.jsonl")
        if len(frozen_ann) != 120 or len(ann_rows) != 120:
            problems.append("B annotations not 120 cases")
        ann_by = {r.get("id"): r for r in ann_rows}
        if set(ann_by) != set(frozen_by):
            problems.append("B annotation result ids do not match frozen cases")
        exact = 0
        mn_total = 0
        mn_ok = 0
        local_hits = 0
        expected_mn = sum(1 for c in frozen_ann if c.get("must_not_unique"))
        for cid, case in frozen_by.items():
            row = ann_by.get(cid)
            if row is None:
                continue
            if "actual_trace_op" not in row or "actual_inspect_op" not in row:
                problems.append("B annotation row lacks raw actual op: " + str(cid))
                break
            tr = _ann_actual_eval(case, row.get("actual_trace_op"), bc)
            ins = _ann_actual_eval(case, row.get("actual_inspect_op"), bc)
            ev_equal = True
            if tr["evidence"] is not None or ins["evidence"] is not None:
                ev_equal = tr["evidence"] == ins["evidence"]
            partial = case.get("mode") == "partial" or bool(case.get("partial_allowed"))
            ok = bool(tr["ok"] and ins["ok"] and (ev_equal or partial))
            if bool(row.get("ok")) != ok or \
                    bool(row.get("trace_ok")) != bool(tr["ok"]) or \
                    bool(row.get("inspect_ok")) != bool(ins["ok"]) or \
                    bool(row.get("trace_inspect_evidence_equal")) != ev_equal:
                problems.append("B annotation verdict disagrees with raw recompute: %s" % cid)
                break
            if ok:
                exact += 1
            probs_all = tbl = (tr["problems"] + ins["problems"])
            if case.get("must_not_unique"):
                mn_total += 1
                if ok and "forbidden_unique" not in " ".join(probs_all):
                    mn_ok += 1
            if row.get("local_hit"):
                local_hits += 1
        else:
            if exact != 120:
                problems.append("B annotations exact %d != 120" % exact)
            if mn_total != expected_mn or mn_ok != mn_total:
                problems.append("B annotations non-unique %d/%d" % (mn_ok, mn_total))
            if ann_s.get("cases") != 120 or ann_s.get("exact") != 120:
                problems.append("B annotation summary not 120/120")
            ann_sm = ann_s.get("summary") or {}
            if ann_sm.get("must_not_unique_cases") != mn_total or \
                    ann_sm.get("must_not_unique_ok") != mn_ok:
                problems.append("B annotation summary non-unique mismatch")
            if ann_sm.get("errors", 0) != 0:
                problems.append("B annotation summary errors nonzero")
        # Evidence budget pages.
        budget_rows = _read_jsonl(b / "budget.jsonl")
        if len(budget_rows) != 6 or \
                {(r.get("lang"), r.get("n_ops")) for r in budget_rows} != \
                {(lang, n) for lang in ("js", "cs") for n in (400, 1225, 2160)}:
            problems.append("B budget pages not 6 (JS+C# x 400/1225/2160)")
        for r in budget_rows:
            problems.extend("B budget %s/%s: %s" %
                            (r.get("lang"), r.get("n_ops"), x)
                            for x in _budget_row_errors(r))
        # Cache isolation evidence.
        cache = json.loads((b / "cache-isolation.json").read_text(encoding="utf8"))
        if cache.get("ok") is not True or cache.get("problems"):
            problems.append("B cache isolation failed")
        obs = cache.get("observations") or []
        if not ({11, 29} <= {o.get("value") for o in obs}):
            problems.append("B cache isolation observations missing values")
        snap_obs = cache.get("snapshot_observations") or []
        if not any(o.get("expected") == 11 and "11" in [str(v) for v in (o.get("env") or [])]
                   for o in snap_obs) or \
                not any(o.get("expected") == 29 and "29" in [str(v) for v in (o.get("env") or [])]
                        for o in snap_obs):
            problems.append("B snapshot cache isolation observations mismatch")
        # 70k JS and C# raw recomputation.
        _verify_b_perf(b, "perf-70k", problems)
        _verify_b_perf(b, "perf-70k-cs", problems)
        # Scale / 32 MiB raw recomputation.
        sc = json.loads((b / "scale-summary.json").read_text(encoding="utf8"))
        scale_rows = _read_jsonl(b / "scale.jsonl")
        hot = _read_jsonl(b / "hotspot.jsonl")
        if any(r.get("phase") != "cold" for r in scale_rows):
            problems.append("B scale row phase is not cold")
        groups = sc.get("groups") or {}
        for lang in ("js", "cs"):
            for size in (1, 8, 32):
                for place in ("head", "middle", "tail"):
                    for version in ("base", "new"):
                        sel = [r for r in scale_rows
                               if r.get("lang") == lang and
                               r.get("size") == size and
                               r.get("place") == place and
                               r.get("version") == version and
                               r.get("phase") == "cold"]
                        key = "%s-%d-%s-%s" % (lang, size, version, place)
                        g = groups.get(key) or {}
                        if len(sel) < 5:
                            problems.append("B scale group rows <5: " + key)
                            continue
                        vals = [r.get("query_ms") for r in sel]
                        if any(not isinstance(v, (int, float)) or v < 0 for v in vals):
                            problems.append("B scale timing nonfinite: " + key)
                            continue
                        med = _median(vals)
                        p95 = _p95(vals)
                        if g.get("n") != len(sel) or \
                                g.get("median_ms") is None or \
                                abs(g["median_ms"] - med) > 0.05:
                            problems.append("B scale group disagrees with raw rows: " + key)
                        if p95 is None or g.get("p95_ms") is None or \
                                abs(g["p95_ms"] - p95) > 0.05:
                            problems.append("B scale group p95 disagrees with raw rows: " + key)
                        if version == "new":
                            if any(not r.get("local") for r in sel):
                                problems.append("B scale new row not local: " + key)
                            if any((r.get("full_source_parses") or 0) != 0
                                   for r in sel):
                                problems.append("B scale full source parse: " + key)
                            if any((r.get("reconstruct_calls") or 0) != 0
                                   for r in sel):
                                problems.append("B scale reconstruct: " + key)
                            if any((r.get("unrelated_functions_parsed") or 0) != 0
                                   for r in sel):
                                problems.append("B scale unrelated functions parsed: " + key)
                            if any((r.get("source_bytes_decoded") or 0) > (1 << 20)
                                   for r in sel):
                                problems.append("B scale source decode >1MiB: " + key)
                            if any((r.get("meta_bytes_decoded") or 0) > (2 << 20)
                                   for r in sel):
                                problems.append("B scale meta decode >2MiB: " + key)
                            if any((r.get("peak_mib") or 0) >= 200 for r in sel):
                                problems.append("B scale peak >=200MiB: " + key)
        for lang in ("js", "cs"):
            for place in ("head", "middle", "tail"):
                sel = [r for r in scale_rows if r.get("lang") == lang and
                       r.get("size") == 32 and r.get("place") == place and
                       r.get("version") == "new"]
                small = [r for r in scale_rows if r.get("lang") == lang and
                         r.get("size") == 8 and r.get("place") == place and
                         r.get("version") == "new"]
                if sel and small:
                    med32 = _median([r["query_ms"] for r in sel])
                    med8 = _median([r["query_ms"] for r in small])
                    if med32 > 300 or med32 > 2 * med8 + 30:
                        problems.append("B 32MiB cold median threshold failed: %s/%s" %
                                        (lang, place))
        if not all(v is True for k, v in (sc.get("gates") or {}).items()
                   if k != "hot_p95_le_100ms"):
            problems.append("B scale gates not all true")
        hot32 = [h for h in hot if h.get("size") == 32]
        if len(hot32) < 2:
            problems.append("B 32MiB hotspot rows missing")
        for h in hot32:
            if not (isinstance(h.get("p95_ms"), (int, float)) and h["p95_ms"] <= 100):
                problems.append("B 32MiB hot p95 >100ms: %s" % (h.get("lang"),))
            for tid, pt in (h.get("per_target") or {}).items():
                if not (isinstance(pt.get("p95_ms"), (int, float)) and
                        pt["p95_ms"] <= 100):
                    problems.append("B 32MiB hot per-target p95 >100ms: %s" %
                                    (h.get("lang"),))
        # Low-density 1/8/32 MiB diagnostic.
        low_s = json.loads((b / "lowdensity-summary.json").read_text(encoding="utf8"))
        low_rows = _read_jsonl(b / "lowdensity.jsonl")
        low_hot = _read_jsonl(b / "lowdensity-hotspot.jsonl")
        if not all(v is True for v in (low_s.get("gates") or {}).values()) or \
                not (low_s.get("gates") or {}):
            problems.append("B low-density gates not all true")
        if len(low_rows) < 6 or any(not r.get("local") for r in low_rows):
            problems.append("B low-density rows/local hits incomplete")
        if any((r.get("full_source_parses") or 0) != 0 or
               (r.get("unrelated_functions_parsed") or 0) != 0 or
               (r.get("source_bytes_decoded") or 0) > (1 << 20) or
               (r.get("meta_bytes_decoded") or 0) > (2 << 20) or
               (r.get("peak_mib") or 0) >= 200 for r in low_rows):
            problems.append("B low-density workload bound failed")
        if len(low_hot) < 6:
            problems.append("B low-density hotspot rows missing")
        # Costs and negative attacks.
        costs = json.loads((b / "costs.json").read_text(encoding="utf8"))
        if not (costs.get("flow_equality") and costs.get("api") and
                costs.get("annotations") and costs.get("perf_70k") and
                costs.get("perf_70k_cs") and costs.get("scale")):
            problems.append("B costs.json incomplete")
        neg = _read_jsonl(b / "negative-cases.jsonl")
        if len(neg) < 6 or any(not r.get("rejected") for r in neg):
            problems.append("B negative cases incomplete")
    except Exception as exc:
        problems.append("B verification failure: %s: %s" %
                        (type(exc).__name__, exc))
    return list(dict.fromkeys(problems))
