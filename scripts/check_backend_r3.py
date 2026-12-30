#!/usr/bin/env python3
"""CodeAtlas backend R3 acceptance: freeze, A/B/C gates, all and verify.

The R3 work order keeps the old G0–G5 evaluator and its evidence read-only.
This evaluator freezes deterministic inputs and independent truth first, then
runs the three new gates against the current product and finally recomputes
the verdict from raw records without calling the product.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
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
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
R3 = ROOT / "research" / "DS_BACKEND_R3_388f870"
OLD = ROOT / "research" / "DS_BACKEND_388f870"
RUN_VERSION = "ds-backend-r3-1"
SEEDS = (621301, 621302, 621303)
FROZEN_VERSION = 1

# Required R3 hard checks.  Each gate records PASS/FAIL/BLOCKED/NOT_RUN; a
# missing or non-PASS mandatory check fails the batch.
REQUIRED = {
    "R0": [
        "R0-base-copy-86", "R0-base-hashes", "R0-corpus-hashes",
        "R0-reference-start-31391", "R0-start-threshold-fail",
        "R0-old-suite-763", "R0-frozen-manifest",
    ],
    "RA": [
        "RA-old-no-loss", "RA-old-thresholds", "RA-ledger-complete",
        "RA-owner-audit", "RA-strict-branches", "RA-controlled",
        "RA-strict-negatives", "RA-reverse-sample",
    ],
    "RB": [
        "RB-frozen-inputs", "RB-flow-equivalence", "RB-api-equivalence",
        "RB-annotated-cases", "RB-budget-pages", "RB-local-hit-required",
        "RB-fallback-denominator", "RB-perf-70k", "RB-perf-70k-cs",
        "RB-perf-32mib", "RB-low-density", "RB-cache-isolation", "RB-negative-cases",
        "RB-cost-accounting",
    ],
    "RC": [
        "RC-frozen-inputs", "RC-differential", "RC-cursors-faults",
        "RC-real-corpus", "RC-perf-1gib", "RC-perf-128mib", "RC-perf-16mib",
        "RC-single-file-hot", "RC-high-frequency", "RC-real-perf",
        "RC-memory-space", "RC-mixed-128mib", "RC-negative-cases",
    ],
    "RX": [
        "RX-legacy-all-verify", "RX-reference-replay", "RX-20k-budget",
        "RX-50k-budget", "RX-1gib-build-budget", "RX-70k-build-budget",
        "RX-real-corpus-budget", "RX-database-byte-budget",
        "RX-multiversion-rollback", "RX-python312-parity",
        "RX-zero-full-read-hooks", "RX-sql-plans", "RX-cross-consistency",
    ],
    "RV": [
        "RV-verify-recompute", "RV-verify-negative-24",
        "RV-traditional-negatives", "RV-inventory",
    ],
}


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def relpath(value: Path) -> str:
    try:
        return Path(value).resolve().relative_to(ROOT.resolve()).as_posix()
    except Exception:
        return Path(value).name


def json_dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"),
                      sort_keys=True)


def write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2,
                               sort_keys=True) + "\n", encoding="utf8")


def write_jsonl(path: Path, rows: Iterable[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf8") as fh:
        for row in rows:
            fh.write(json_dump(row) + "\n")


def read_json(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf8"))


def read_jsonl(path: Path) -> List[dict]:
    if not Path(path).is_file():
        return []
    return [json.loads(line) for line in
            Path(path).read_text(encoding="utf8").split("\n") if line.strip()]


def read_gzip_jsonl(path: Path) -> List[dict]:
    with gzip.open(path, "rt", encoding="utf8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def median(values: Sequence[float]) -> Optional[float]:
    vals = [float(v) for v in values if isinstance(v, (int, float))]
    return statistics.median(vals) if vals else None


def nearest_rank_p95(values: Sequence[float]) -> Optional[float]:
    vals = sorted(float(v) for v in values if isinstance(v, (int, float)))
    if not vals:
        return None
    return vals[max(0, math.ceil(0.95 * len(vals)) - 1)]


def finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(float(value))


def _load_probe():
    import importlib.util
    spec = importlib.util.spec_from_file_location("r3_probe_main", R3 / "probe.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _safe_diagnostic(message: str) -> str:
    return message.replace(str(ROOT), "<REPO>").replace(str(Path.home().resolve()), "<HOME>")


def _load_old_cb():
    from scripts import check_backend
    return check_backend


def _run(cmd: Sequence[str], *, cwd: Optional[Path] = None,
         timeout: float = 1200, env: Optional[Dict[str, str]] = None) -> dict:
    started = time.perf_counter()
    try:
        proc = subprocess.run(list(cmd), cwd=str(cwd or ROOT),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, timeout=timeout,
                              env=env)
        rc, out, err = proc.returncode, proc.stdout, proc.stderr
        timed_out = False
    except subprocess.TimeoutExpired as exc:
        rc = None
        out = exc.stdout.decode("utf8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        timed_out = True
    return {"command": " ".join(str(x) for x in cmd), "returncode": rc,
            "timed_out": timed_out, "seconds": round(time.perf_counter() - started, 4),
            "stdout": out, "stderr": err}


class Recorder:
    def __init__(self, out: Path, *, work_dir: Optional[Path] = None,
                 base_dir: Optional[Path] = None,
                 frozen_dir: Optional[Path] = None,
                 legacy_dir: Optional[Path] = None,
                 reference_dir: Optional[Path] = None):
        self.out = Path(out)
        self.work_dir = Path(work_dir) if work_dir else None
        self.base_dir = Path(base_dir) if base_dir else None
        self.frozen_dir = Path(frozen_dir) if frozen_dir else None
        self.legacy_dir = Path(legacy_dir) if legacy_dir else None
        self.reference_dir = Path(reference_dir) if reference_dir else None
        self.checks: List[dict] = []
        self.negative: List[dict] = []
        self.perf: List[dict] = []
        self.plans: List[dict] = []
        self.started = time.time()
        self.out.mkdir(parents=True, exist_ok=True)

    def check(self, cid: str, gate: str, passed: bool, *,
              expected: Any = None, actual: Any = None,
              evidence: Any = None, command: Optional[str] = None,
              status: Optional[str] = None,
              mandatory: bool = True) -> bool:
        state = status or ("PASS" if passed else "FAIL")
        row = {"id": cid, "gate": gate, "mandatory": bool(mandatory),
               "status": state, "expected": expected, "actual": actual,
               "evidence": evidence, "command": command}
        self.checks.append(row)
        print("[%s] %s: %s" % (state, cid, str(actual)[:220]), flush=True)
        return state == "PASS"

    def neg(self, nid: str, group: str, mutation: str,
            expected_reason: str, observed_reason: str,
            rejected: bool, exit_code: int = 0) -> None:
        self.negative.append({
            "id": nid, "group": group, "mutation": mutation,
            "expected_reason": expected_reason,
            "observed_reason": observed_reason,
            "rejected": bool(rejected), "exit_code": int(exit_code),
        })

    def gate_status(self) -> Dict[str, str]:
        out = {}
        for gate in ("R0", "RA", "RB", "RC", "RX", "RV"):
            rows = [c for c in self.checks if c["gate"] == gate]
            if not rows:
                out[gate] = "NOT_RUN"
            elif any(c["status"] == "FAIL" for c in rows):
                out[gate] = "FAIL"
            elif any(c["status"] == "BLOCKED" for c in rows):
                out[gate] = "BLOCKED"
            elif all(c["status"] == "PASS" for c in rows):
                out[gate] = "PASS"
            else:
                out[gate] = "FAIL"
        return out


# ---------------------------------------------------------------------------
# Environment / inventory
# ---------------------------------------------------------------------------

def _corpus_summary(work_dir: Path) -> dict:
    probe = _load_probe()
    probe.check_corpora(work_dir.resolve())
    out = {}
    for name, entry in json.loads((OLD / "corpora.json").read_text()).items():
        out[name] = {"files": entry["files"], "digest": entry["digest"]}
    return out


def _base_summary(base_dir: Path) -> dict:
    base = json.loads((R3 / "baseline.json").read_text())
    drift = []
    for rel, digest in base["source"].items():
        p = base_dir / rel
        if not p.is_file() or sha256_file(p) != digest:
            drift.append(rel)
    if drift:
        raise ValueError("base runtime differs from frozen R2 workspace: %r" %
                         drift[:8])
    return {"files": len(base["source"]), "digest": sha256_bytes(
        json.dumps(base["source"], sort_keys=True).encode()),
        "head": base["head"]}


def collect_environment(work_dir: Path, base_dir: Path) -> dict:
    from importlib.metadata import version, PackageNotFoundError
    pkgs = {}
    for name in ("tree-sitter", "tree-sitter-c-sharp", "tree-sitter-javascript",
                 "tree-sitter-c", "tree-sitter-python", "pycparser"):
        try:
            pkgs[name] = version(name)
        except PackageNotFoundError:
            pkgs[name] = None
    try:
        from tree_sitter import Language
        import tree_sitter_c_sharp as grammar
        abi = getattr(Language(grammar.language()), "abi_version", None) or \
            Language(grammar.language()).version
    except Exception:
        abi = None
    env = {
        "schema": 1,
        "product": "CodeAtlas backend R3",
        "run_version": RUN_VERSION,
        "platform": platform.platform(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "sqlite": sqlite3.sqlite_version,
        "packages": pkgs,
        "csharp_abi": abi,
        "seeds": list(SEEDS),
        "corpora": _corpus_summary(work_dir),
        "base": _base_summary(base_dir),
        "work_dir_label": "<WORK_DIR>",
        "base_label": "<BASE>",
        "limits": {
            "evidence_budget_bytes": 131072,
            "query_operations": 4096,
            "pairs": 64,
            "search_regex_budget_ms": 2000,
        },
    }
    return env


def inventory(base_dir: Path) -> dict:
    files = {}
    for root in (ROOT / "codeatlas", ROOT / "scripts", ROOT / "tests"):
        if not root.is_dir():
            continue
        for p in sorted(root.rglob("*")):
            if p.is_file() and "__pycache__" not in p.parts:
                files[relpath(p)] = sha256_file(p)
    doc = ROOT / "docs" / "SQL_INDEX_V1.md"
    if doc.is_file():
        files[relpath(doc)] = sha256_file(doc)
    base = json.loads((R3 / "baseline.json").read_text())
    base_files = set(base["source"])
    product_now = {k: v for k, v in files.items() if k.startswith("codeatlas/")}
    changed = sorted(k for k in product_now if k in base["source"]
                     and product_now[k] != base["source"][k])
    new = sorted(k for k in product_now if k not in base_files)
    return {
        "schema": 1,
        "files": files,
        "product_files": sorted(product_now),
        "changed_vs_r2": changed,
        "new_vs_r2": new,
        "worktree_dirty_entries": len(_git_status_lines()),
        "head": _git_head(),
        "baseline_head": base["head"],
    }


def _git_head() -> str:
    r = _run(["git", "rev-parse", "HEAD"], timeout=30)
    return (r["stdout"] or "").strip()


def _git_status_lines() -> List[str]:
    r = _run(["git", "status", "--porcelain=v1", "-uall"], timeout=60)
    return [x for x in (r["stdout"] or "").splitlines() if x.strip()]


# ---------------------------------------------------------------------------
# Artifact digest / signing
# ---------------------------------------------------------------------------

DIGEST_FILES = (
    "environment.json", "inventory.json", "STATE.md", "HANDOFF.md",
    "checks.jsonl", "negative.jsonl",
    "perf.jsonl", "plans.jsonl", "a/ledger.jsonl", "a/owners.jsonl",
    "a/strict-truth.jsonl", "a/strict-results.jsonl", "a/reverse.jsonl",
    "a/compat/operations.jsonl", "a/compat/counts.json",
    "a/compat/changes.json", "a/delta.json",
    "a/controlled.jsonl", "a/controlled-results.jsonl",
    "b/flow-diff.jsonl", "b/api.jsonl", "b/scale.jsonl", "b/hotspot.jsonl",
    "b/fallbacks.jsonl", "b/costs.json", "b/budget.jsonl",
    "b/budget-summary.json", "b/cache-isolation.json",
    "b/flow-summary.json", "b/api-summary.json",
    "b/annotations-results.jsonl", "b/annotations-summary.json",
    "b/perf-70k.jsonl", "b/perf-70k-summary.json",
    "b/perf-70k-cs.jsonl", "b/perf-70k-cs-summary.json",
    "b/scale-summary.json", "b/lowdensity.jsonl",
    "b/lowdensity-hotspot.jsonl", "b/lowdensity-summary.json",
    "b/negative-cases.jsonl", "b/summary.json",
    "c/inputs.jsonl", "c/differential.jsonl", "c/cursors.jsonl",
    "c/faults.jsonl", "c/search-perf.jsonl", "c/real-corpus.jsonl",
    "c/profile.md", "c/summary.json", "c/perf/all-summary.json",
    "c/perf/selective/selective-summary.json",
    "c/perf/scoped/scoped-summary.json", "c/perf/hf/hf-summary.json",
    "c/perf/real/real-summary.json", "c/perf/real/real-requests.json",
    "c/perf/mixed/mixed-summary.json", "c/perf/mixed/mixed-build.json",
    "c/perf/mixed/mixed-perf.jsonl",
    "cross/cases.jsonl", "cross/results.jsonl",
    "cross/rx-multiversion.jsonl", "cross/rx-python312.jsonl",
    "cross/rx-hooks.jsonl", "cross/rx-build-results.json",
    "rx/checks.json", "rx/gate-summary.json", "rx/legacy-reference.json",
)


def file_digests(out: Path, names: Iterable[str] = DIGEST_FILES) -> dict:
    return {name: sha256_file(out / name) for name in names
            if (out / name).is_file()}


def resign_output(out: Path) -> dict:
    """Recompute summary digests for independent verifier self-tests."""
    summary_path = out / "summary.json"
    summary = read_json(summary_path)
    summary["digests"] = file_digests(out)
    # Unlink first: self-test copies may be hardlinks to the original run.
    summary_path.unlink()
    write_json(summary_path, summary)
    return summary


# ---------------------------------------------------------------------------
# Freeze
# ---------------------------------------------------------------------------

def gate_freeze(out: Path, *, work_dir: Path, base_dir: Path) -> int:
    out.mkdir(parents=True, exist_ok=True)
    env = collect_environment(work_dir, base_dir)
    write_json(out / "environment.json", env)
    inputs = out / "inputs"
    inputs.mkdir(exist_ok=True)
    for src, dst in (
        (R3 / "operations.jsonl.gz", "operations.jsonl.gz"),
        (R3 / "misses.jsonl", "misses.jsonl"),
        (R3 / "counts.json", "counts.json"),
        (R3 / "ra-before.json", "ra-before.json"),
        (R3 / "scan-cost.json", "scan-cost.json"),
        (R3 / "baseline.json", "baseline.json"),
    ):
        shutil.copyfile(src, inputs / dst)
    frozen_files = {}
    # A controlled cases: generated independently from the product.
    try:
        from scripts import backend_r3_a
        cases = []
        for seed in SEEDS:
            cases.extend(backend_r3_a.generate_cases(seed))
        split = backend_r3_a.split_cases(cases)
        dev, holdout = split["dev"], split["holdout"]
        write_jsonl(out / "a" / "cases.jsonl", cases)
        split_doc = {"dev": [c["id"] for c in dev],
                     "holdout": [c["id"] for c in holdout],
                     "dev_count": len(dev), "holdout_count": len(holdout),
                     "holdout_fraction": round(len(holdout) / max(1, len(cases)), 4)}
        write_json(out / "a" / "split.json", split_doc)
        a_info = {"cases": len(cases), "dev": len(dev), "holdout": len(holdout),
                  "groups": dict(Counter(c.get("group") for c in cases)),
                  "holdout_fraction": split_doc["holdout_fraction"]}
    except Exception as exc:
        raise ValueError("cannot generate R3-A controlled cases: %s: %s" %
                         (type(exc).__name__, exc)) from exc
    # B/C frozen input generators live in their own modules so the main
    # evaluator stays readable.  They are independent of the product.
    b_info = {}
    c_info = {}
    try:
        from scripts import backend_r3_b_cases
        b_info = backend_r3_b_cases.freeze_b(out, work_dir, SEEDS)
    except Exception as exc:
        b_info = {"state": "NOT_RUN",
                  "reason": "backend_r3_b_cases unavailable: %s: %s" %
                            (type(exc).__name__, exc)}
    try:
        from scripts import backend_r3_c_cases
        c_info = backend_r3_c_cases.freeze_c(out, work_dir, SEEDS)
    except Exception as exc:
        c_info = {"state": "NOT_RUN",
                  "reason": "backend_r3_c_cases unavailable: %s: %s" %
                            (type(exc).__name__, exc)}
    # Cross cases generated by a-strict-style independent templates or by B/C.
    try:
        from scripts import backend_r3_cross_cases
        cross_info = backend_r3_cross_cases.freeze_cross(out, SEEDS)
    except Exception as exc:
        cross_info = {"state": "NOT_RUN",
                      "reason": "backend_r3_cross_cases unavailable: %s: %s" %
                                (type(exc).__name__, exc)}
    for p in sorted(out.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts:
            frozen_files[relpath(p)] = sha256_file(p)
    manifest = {
        "schema": FROZEN_VERSION,
        "run_version": RUN_VERSION,
        "seeds": list(SEEDS),
        "inputs": frozen_files,
        "counts": {"a": a_info, "b": b_info, "c": c_info, "cross": cross_info},
        "frozen_work_order_sha256": sha256_file(R3 / "SHA256SUMS"),
        "base_source_sha256": env["base"]["digest"],
        "corpora": env["corpora"],
        "old_reference_sha256": sha256_file(inputs / "operations.jsonl.gz"),
        "old_misses_sha256": sha256_file(inputs / "misses.jsonl"),
    }
    write_json(out / "manifest.json", manifest)
    print(json.dumps({"frozen": relpath(out), "counts": manifest["counts"]},
                     ensure_ascii=False, sort_keys=True), flush=True)
    return 0


# ---------------------------------------------------------------------------
# CLI (gates appended below)
# ---------------------------------------------------------------------------

def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--gate", required=True,
                    choices=["freeze", "a", "b", "c", "all", "verify"])
    ap.add_argument("--work-dir", type=Path)
    ap.add_argument("--base", type=Path)
    ap.add_argument("--frozen", type=Path)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--legacy", type=Path)
    ap.add_argument("--reference", type=Path)
    ap.add_argument("--input", type=Path)
    ap.add_argument("--skip-perf", action="store_true",
                    help="development only: skip heavy B/C/RX performance gates")
    args = ap.parse_args(argv)
    if args.gate == "freeze":
        if not args.work_dir or not args.base or not args.out:
            ap.error("freeze requires --work-dir --base --out")
        return gate_freeze(args.out, work_dir=args.work_dir.resolve(),
                           base_dir=args.base.resolve())
    if args.gate == "verify":
        if not args.input or not args.frozen:
            ap.error("verify requires --input --frozen")
        problems = verify_output(args.input, args.frozen, args.legacy, args.reference)
        for p in problems:
            print("VERIFY FAIL:", p, flush=True)
        if problems:
            print("VERIFY FAIL (%d problems)" % len(problems), flush=True)
            return 1
        print("VERIFY PASS: R3 raw records, frozen inputs and summary "
              "recomputed consistently", flush=True)
        return 0
    if not args.out or not args.work_dir or not args.base:
        ap.error("gate requires --work-dir --base --out")
    # Remaining gates are implemented in the companion modules appended
    # below; keep this entry point explicit so failures are visible.
    if args.gate == "a":
        return gate_a(Recorder(args.out, work_dir=args.work_dir,
                               base_dir=args.base, frozen_dir=args.frozen),
                      args.out, args.work_dir.resolve(), args.base.resolve(),
                      args.frozen.resolve() if args.frozen else None,
                      include_holdout=True)
    if args.gate == "b":
        return gate_b(Recorder(args.out, work_dir=args.work_dir,
                               base_dir=args.base, frozen_dir=args.frozen),
                      args.out, args.work_dir.resolve(), args.base.resolve(),
                      args.frozen.resolve() if args.frozen else None,
                      include_holdout=True, run_perf=not args.skip_perf)
    if args.gate == "c":
        return gate_c(Recorder(args.out, work_dir=args.work_dir,
                               base_dir=args.base, frozen_dir=args.frozen),
                      args.out, args.work_dir.resolve(), args.base.resolve(),
                      args.frozen.resolve() if args.frozen else None,
                      run_perf=not args.skip_perf)
    if args.gate == "all":
        return gate_all(args)
    ap.error("unsupported gate")


# The gate implementations and independent verifier are kept in the same
# module below for a self-contained single-file evaluator.


def _manifest(frozen_dir: Optional[Path]) -> dict:
    if frozen_dir is None:
        raise ValueError("--frozen is required")
    p = Path(frozen_dir) / "manifest.json"
    if not p.is_file():
        raise FileNotFoundError("frozen manifest missing: " + relpath(p))
    return read_json(p)


def _load_frozen_cases(frozen_dir: Path, name: str) -> List[dict]:
    p = Path(frozen_dir) / name
    return read_jsonl(p)


def _write_a_remaining(out_dir: Path, ledger: dict, owners: dict,
                       strict: dict, reverse: dict,
                       controlled: Optional[dict] = None) -> None:
    lines = ["# R3-A 剩余与裁决", ""]
    lines.append("## 历史失配台账")
    s = ledger["summary"]
    lines.append("- 旧失配总数：%d；R3 修复后命中：%d；仍余：%d。" %
                 (s["total_misses"], s["now_hit"], s["remaining"]))
    for k, v in sorted(s["by_primary_cause"].items()):
        lines.append("- `%s`: %d" % (k, v))
    for k, v in sorted(s["by_disposition"].items()):
        lines.append("- 处置 `%s`: %d" % (k, v))
    lines.append("")
    lines.append("## 归属争议")
    o = owners["summary"]
    lines.append("- 原始 81 条，另在新增循环分支后新暴露同坐标归属差异 %d 条；总审计 %d 条；声明范围一致 %d，不一致 %d。" %
                 (o.get("newly_surfaced_same_site", 0), o["total"],
                  o["range_match"], o["range_mismatch"]))
    for k, v in sorted(o["by_category"].items()):
        lines.append("- `%s`: %d" % (k, v))
    lines.append("")
    lines.append("## 严格四类分支口径")
    lines.append("- 独立真值 %d 条；匹配 %s；缺失 %s；额外 %s；错误 %d。" %
                 (strict["truth_rows"], strict["counts"]["matched"],
                  strict["missing"], strict["extra"], strict["errors"]))
    lines.append("- 召回：" + ", ".join(
        "%s=%s" % (k, ("%.4f" % v) if v is not None else "N/A")
        for k, v in strict["recall"].items()))
    lines.append("")
    lines.append("## 反向抽查")
    lines.append("- 抽样 %d 条（含 %d 条分支归属争议）；错误 %d。" %
                 (reverse["summary"]["sampled"],
                  reverse["summary"].get("branch_owner_disputes_included", 0),
                  reverse["summary"]["errors"]))
    lines.append("")
    cb_rem = Counter(c["primary_cause"] for c in ledger["rows"]
                     if not c["current_hit"])
    lines.append("## 未覆盖/未决（保留原状态）")
    for cause, n in sorted(cb_rem.items()):
        lines.append("- `%s`: %d" % (cause, n))
    if controlled:
        lines.append("")
        lines.append("## 受控集")
        lines.append("- 本次运行 %d 例，通过 %d，失败 %d；holdout %d。" %
                     (controlled.get("total", 0), controlled.get("passed", 0),
                      controlled.get("failed", 0),
                      controlled.get("holdout", 0)))
    (Path(out_dir) / "remaining.md").write_text("\n".join(lines) + "\n",
                                                encoding="utf8")


def _run_a_controlled(out_dir: Path, frozen_dir: Path, *,
                      include_holdout: bool = False) -> dict:
    """Run the frozen A controlled cases through the public query API.

    The implementation is supplied by ``scripts/backend_r3_a.py`` so the
    generator/truth and execution stay independent of the product frontend.
    """
    from scripts import backend_r3_a as a_mod
    cases = _load_frozen_cases(frozen_dir, "a/cases.jsonl")
    if not include_holdout:
        split = a_mod.split_cases(cases)
        cases = split["dev"] if isinstance(split, dict) else split[0]
    # The inline public-API runner keeps the raw observed operations with each
    # result so the independent verifier can recompute every verdict.
    if hasattr(a_mod, "evaluate_cases_public"):
        result = a_mod.evaluate_cases_public(cases)
    else:
        result = _run_a_controlled_inline(a_mod, cases)
    rows = result.get("rows") if isinstance(result, dict) else result
    a_dir = Path(out_dir) / "a"
    a_dir.mkdir(parents=True, exist_ok=True)
    write_jsonl(a_dir / "controlled-results.jsonl", rows)
    # Keep the input/expected list alongside the results for independent
    # verification (copy the selected subset, not the full freeze list).
    write_jsonl(a_dir / "controlled.jsonl", cases)
    if isinstance(result, dict):
        return result
    failed = sum(1 for r in rows if not r.get("ok"))
    return {"total": len(rows), "passed": len(rows) - failed, "failed": failed,
            "rows": rows, "holdout": 0}


def _run_a_controlled_inline(a_mod, cases: List[dict]) -> dict:
    """Fallback public-API controlled runner grouped per seed.

    The source/expected tables come from the frozen independent generator;
    only execution and trace collection use the product Store.
    """
    from codeatlas.store import Store
    rows: List[dict] = []
    by_seed: Dict[int, List[dict]] = defaultdict(list)
    for case in cases:
        by_seed[int(case.get("seed") or 0)].append(case)
    with tempfile.TemporaryDirectory(prefix="ca-r3-a-") as td:
        base = Path(td)
        for seed, group in sorted(by_seed.items()):
            root = base / ("seed-%s" % seed)
            root.mkdir(parents=True, exist_ok=True)
            for case in group:
                p = root / Path(*str(case["path"]).split("/"))
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(case["source"], encoding="utf8")
            db = root / "atlas.sqlite3"
            try:
                stw = Store(db, root)
                pub = stw.publish_workspace(allow_partial=True)
                sid = pub.get("snapshot_id")
            except Exception as exc:
                for case in group:
                    rows.append({"case_id": case["id"], "ok": False,
                                 "failures": ["publish: %s: %s" %
                                              (type(exc).__name__, exc)],
                                 "actual": [], "source_sha256":
                                     case.get("source_sha256")})
                continue
            ro = Store(db, root, read_only=True)
            for case in group:
                targets = list(case.get("query_targets") or [])
                if not targets and case.get("query_target"):
                    targets = [case["query_target"]]
                ops: List[dict] = []
                seen = set()
                failures: List[str] = []
                for target in targets:
                    try:
                        page = ro.query_indexed("trace", target,
                                                snapshot_id=sid, limit=100,
                                                evidence=True)
                        for r in page.get("rows") or []:
                            for op in r.get("operations") or []:
                                oid = op.get("id")
                                if oid not in seen:
                                    seen.add(oid)
                                    ops.append(op)
                    except Exception as exc:
                        failures.append("query %s: %s: %s" %
                                        (target, type(exc).__name__, exc))
                try:
                    verdict = a_mod.verify_product_case(case, ops)
                    if not verdict.get("ok"):
                        failures.extend(verdict.get("failures") or
                                        ["strict mismatch"])
                except Exception as exc:
                    failures.append("verify: %s: %s" %
                                    (type(exc).__name__, exc))
                rows.append({"case_id": case["id"], "ok": not failures,
                             "failures": failures, "actual": ops,
                             "source_sha256": case.get("source_sha256")})
    failed = sum(1 for r in rows if not r["ok"])
    return {"total": len(rows), "passed": len(rows) - failed,
            "failed": failed, "rows": rows,
            "holdout": sum(1 for c in cases if c.get("holdout"))}


def gate_a(rec: Recorder, out_dir: Path, work_dir: Path, base_dir: Path,
           frozen_dir: Optional[Path], *, include_holdout: bool = False) -> int:
    """A: historical compatibility, strict truth, owners, ledger and cases."""
    from scripts import backend_r3_history as hist
    from scripts import backend_r3_strict as strict_mod
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    a_dir = out_dir / "a"
    a_dir.mkdir(parents=True, exist_ok=True)
    manifest = _manifest(frozen_dir)
    t0 = time.perf_counter()
    snap = hist.build_product_snapshot(work_dir)
    comp = hist.run_compat(work_dir, a_dir, frozen_dir, None, snapshot=snap)
    delta = comp["delta"]
    rows = comp["rows"]
    owners = hist.build_owner_audit(work_dir, snap, frozen_dir, a_dir,
                                    replay_rows=rows)
    ledger = hist.build_ledger(work_dir, snap, frozen_dir, a_dir,
                               replay_rows=rows)
    reverse = hist.build_reverse(work_dir, snap, frozen_dir, a_dir,
                                 replay_rows=rows)
    # Independent strict truth for the four new branch kinds on the 881
    # historical failure files.
    src_root = work_dir / "orchard_large" / "workspace"
    strict = strict_mod.compare_branches(hist.failure_paths(), src_root, snap,
                                         a_dir, write_artifacts=True)

    ref_check = comp.get("reference_check")
    checks_rows = {r["id"]: r for r in rows}
    if ref_check is not None:
        old_ok = bool(ref_check.get("identity_equal")
                      and ref_check.get("old_starting_point") == 31391)
    else:
        old_ok = len(rows) == 32650
    rec.check("RA-old-no-loss", "RA",
              bool(delta.get("status") != "INVALID" and
                   delta.get("lost") == 0 and
                   delta.get("kept") == 31391 and old_ok),
              expected="32650 identities, kept 31391, lost 0",
              actual={"status": delta.get("status"), "matched": delta.get("matched"),
                      "kept": delta.get("kept"), "lost": delta.get("lost"),
                      "reference_check": ref_check})
    rec.check("RA-old-thresholds", "RA", delta.get("status") == "PASS",
              expected="check_delta PASS (four kinds + overall thresholds)",
              actual=delta)
    ledger_ok = (ledger["summary"]["total_misses"] == 1259 and
                 len({r["id"] for r in ledger["rows"]}) == 1259 and
                 all(r.get("primary_cause") and r.get("evidence")
                     for r in ledger["rows"]))
    rec.check("RA-ledger-complete", "RA", ledger_ok,
              expected="1259 unique misses, each with cause/evidence/action",
              actual=ledger["summary"])
    owners_ok = (owners["summary"]["original_misses"] == 81 and
                 owners["summary"]["range_mismatch"] == 0 and
                 owners["summary"].get("by_category", {}).get(
                     "owner_label_difference", 0) == 0 and
                 all(r["range_match"] for r in owners["rows"]))
    rec.check("RA-owner-audit", "RA", owners_ok,
              expected="81 original disputes + newly surfaced, all declaration ranges match",
              actual=owners["summary"])
    recall_ok = all(v is not None and v >= 0.97
                    for k, v in strict["recall"].items()
                    if k in ("foreach", "for", "while", "switch"))
    strict_ok = bool(strict["errors"] == 0 and recall_ok)
    rec.check("RA-strict-branches", "RA", strict_ok,
              expected="four-kind locatable recall>=97%, owner/control/test/condition/duplicate errors=0",
              actual={"errors": strict["errors"], "recall": strict["recall"],
                      "missing": strict["missing"], "extra": strict["extra"],
                      "counts": strict["counts"]})
    controlled = None
    try:
        controlled = _run_a_controlled(out_dir, frozen_dir or R3,
                                       include_holdout=include_holdout)
        c_ok = bool(controlled.get("total", 0) > 0 and
                    controlled.get("failed", 1) == 0)
        rec.check("RA-controlled", "RA", c_ok,
                  expected="all controlled cases pass strict independent comparison",
                  actual={k: controlled.get(k) for k in
                          ("total", "passed", "failed", "holdout", "by_family")
                          if k in controlled})
    except Exception as exc:
        rec.check("RA-controlled", "RA", False, status="BLOCKED",
                  expected="controlled runner available",
                  actual={"error": "%s: %s" % (type(exc).__name__, exc)})
    # Product-independent negative mutations against the strict comparator.
    neg_ok = False
    neg_actual: Any = None
    try:
        from scripts import backend_r3_a as a_mod
        if hasattr(a_mod, "negative_checks"):
            neg = a_mod.negative_checks(
                _load_frozen_cases(frozen_dir or R3, "a/cases.jsonl"))
            neg_rows = neg.get("rows") if isinstance(neg, dict) else neg
            for i, row in enumerate(neg_rows or [], 1):
                rec.neg("A%02d" % i, "A", row.get("mutation", ""),
                        row.get("expected_reason", "strict mismatch"),
                        row.get("observed_reason", ""),
                        bool(row.get("rejected")),
                        int(row.get("exit_code", 0)))
            neg_ok = bool(neg_rows) and len(neg_rows) >= 12 and all(
                r.get("rejected") for r in neg_rows)
            neg_actual = {"count": len(neg_rows or []),
                          "rejected": sum(1 for r in (neg_rows or [])
                                          if r.get("rejected"))}
    except Exception as exc:
        neg_actual = {"error": "%s: %s" % (type(exc).__name__, exc)}
    rec.check("RA-strict-negatives", "RA", neg_ok,
              expected=">=12 strict comparator mutations all rejected",
              actual=neg_actual)
    rev_ok = bool(reverse["summary"]["errors"] == 0 and
                  reverse["summary"].get("branch_dispute_failures", 1) == 0)
    rec.check("RA-reverse-sample", "RA", rev_ok,
              expected="reverse sample and branch owner disputes independently back-checkable, errors 0",
              actual=reverse["summary"])
    _write_a_remaining(a_dir, ledger, owners, strict, reverse, controlled)
    # Save a couple of compact summaries used by all/verify.
    write_json(a_dir / "summary.json", {
        "delta": delta, "ledger": ledger["summary"],
        "owners": owners["summary"], "strict": {
            "truth_rows": strict["truth_rows"], "errors": strict["errors"],
            "recall": strict["recall"], "missing": strict["missing"],
            "extra": strict["extra"], "counts": strict["counts"]},
        "reverse": reverse["summary"],
        "controlled": ({k: controlled.get(k) for k in
                        ("total", "passed", "failed", "holdout", "by_family")
                        if k in controlled} if controlled else None),
        "elapsed_s": round(time.perf_counter() - t0, 3),
    })
    return 0 if all(c["status"] == "PASS" for c in rec.checks
                    if c["gate"] == "RA" and c["mandatory"]) else 1



# ---------------------------------------------------------------------------
# Gate wrappers and all-gates orchestration
# ---------------------------------------------------------------------------

def gate_b(rec, out_dir: Path, work_dir: Path, base_dir: Path,
           frozen_dir: Optional[Path], *, include_holdout: bool = True,
           run_perf: bool = True) -> int:
    from scripts import backend_r3_b_gate
    if frozen_dir is None:
        raise ValueError("--frozen is required for gate b")
    return backend_r3_b_gate.run_gate_b(
        rec, out_dir, work_dir, base_dir, frozen_dir,
        include_holdout=include_holdout, run_perf=run_perf)


def gate_c(rec, out_dir: Path, work_dir: Path, base_dir: Path,
           frozen_dir: Optional[Path], *, run_perf: bool = True) -> int:
    from scripts import backend_r3_c_gate
    if frozen_dir is None:
        raise ValueError("--frozen is required for gate c")
    return backend_r3_c_gate.run_gate_c(
        rec, out_dir, work_dir, base_dir, frozen_dir, run_perf=run_perf)


def gate_cross(rec, out_dir: Path, frozen_dir: Path) -> int:
    from scripts import backend_r3_cross_cases as cross
    out_dir = Path(out_dir)
    cases = read_jsonl(Path(frozen_dir) / "cross" / "cases.jsonl")
    if not cases:
        raise ValueError("frozen cross cases missing")
    write_jsonl(out_dir / "cross" / "cases.jsonl", cases)
    result = cross.run_cross_cases(cases, out_dir / "cross")
    ok = bool(result.get("total", 0) >= 10 and
              result.get("failed", 1) == 0 and
              all(r.get("ok") for r in result.get("rows") or []))
    rec.check("RX-cross-consistency", "RX", ok,
              expected="10 cross cases (5 C# + 5 JS): A loop control, B evidence, C search roundtrip, version move/update and local-damage variants agree",
              actual={"total": result.get("total"), "passed": result.get("passed"),
                      "failed": result.get("failed"),
                      "failures": [{"case": r.get("case_id"),
                                    "failures": r.get("failures")}
                                   for r in result.get("rows") or []
                                   if not r.get("ok")][:10]})
    return 0 if ok else 1


def _r0_checks(rec, work_dir: Path, base_dir: Path,
               frozen_dir: Path, env: dict, manifest: dict) -> None:
    baseline = read_json(R3 / "baseline.json")
    expected_files = baseline.get("source") or {}
    missing, drift = [], []
    for rel, digest in expected_files.items():
        f = base_dir / rel
        if not f.is_file():
            missing.append(rel)
        elif sha256_file(f) != digest:
            drift.append(rel)
    rec.check("R0-base-copy-86", "R0",
              len(expected_files) == 86 and not missing,
              expected="86 R2 backend/script files copied unchanged under base",
              actual={"expected": len(expected_files), "missing": missing[:10],
                      "present": len(expected_files) - len(missing)})
    rec.check("R0-base-hashes", "R0",
              not drift and env.get("base", {}).get("digest") ==
              manifest.get("base_source_sha256"),
              expected="base file hashes match frozen baseline and manifest base digest",
              actual={"drift": drift[:10],
                      "base_digest": env.get("base", {}).get("digest"),
                      "manifest_base_digest": manifest.get("base_source_sha256")})
    corpora = env.get("corpora") or {}
    expected_corpora = read_json(OLD / "corpora.json")
    corpus_ok = bool(corpora and set(corpora) == set(expected_corpora) and
                     all(corpora[k].get("files") == v.get("files") and
                         corpora[k].get("digest") == v.get("digest")
                         for k, v in expected_corpora.items()) and
                     corpora == (manifest.get("corpora") or {}))
    rec.check("R0-corpus-hashes", "R0", corpus_ok,
              expected="all three mutated corpora match frozen file counts and digests",
              actual={"corpora": corpora,
                      "expected": {k: v.get("digest") for k, v in expected_corpora.items()}})
    # Starting reference replay (old product).
    start_dir = base_dir.parent / "reference"
    start_ok = False
    start_detail: Any = {"reference": str(start_dir.name)}
    try:
        old_rows, misses = _load_frozen_old(frozen_dir)
        start_rows = read_jsonl(start_dir / "operations.jsonl")
        delta = _recompute_delta(start_rows, old_rows)
        counts = read_json(start_dir / "counts.json")
        ra_start = read_json(base_dir.parent / "ra-start.json")
        start_ok = bool(len(start_rows) == 32650 and
                        delta.get("matched") == 31391 and
                        delta.get("lost") == 0 and
                        delta.get("new_four_total") == 0 and
                        delta.get("status") == "FAIL" and
                        counts.get("matched") == 31391 and
                        ra_start.get("status") == "FAIL" and
                        ra_start.get("matched") == 31391 and
                        ra_start.get("new_four_total") == 0)
        start_detail.update({"matched": delta.get("matched"),
                             "lost": delta.get("lost"),
                             "gains": delta.get("gains"),
                             "counts_matched": counts.get("matched")})
    except Exception as exc:
        start_detail["error"] = "%s: %s" % (type(exc).__name__, exc)
    rec.check("R0-reference-start-31391", "R0", start_ok,
              expected="starting R2 reference replay: 32,650 facts, 31,391 matched, 0 gains/loss",
              actual=start_detail)
    fail_ok = False
    fail_detail: Any = {}
    try:
        ra_start = read_json(base_dir.parent / "ra-start.json")
        failed = set(ra_start.get("failed") or [])
        fail_ok = bool(ra_start.get("status") == "FAIL" and
                       {"foreach", "for", "while", "switch",
                        "four_kind_total", "overall"} <= failed)
        fail_detail = {"status": ra_start.get("status"),
                       "failed": sorted(failed)}
    except Exception as exc:
        fail_detail = {"error": "%s: %s" % (type(exc).__name__, exc)}
    rec.check("R0-start-threshold-fail", "R0", fail_ok,
              expected="pre-change R2 replay fails all four R3 branch thresholds and overall",
              actual=fail_detail)
    head_ok = False
    suite_ok = False
    suite_detail: Any = {}
    try:
        start_head = (base_dir.parent / "start-head.txt").read_text(
            encoding="utf8").strip()
        head_ok = start_head == baseline.get("head")
        suite_log = (base_dir.parent / "start-suite.log").read_text(
            encoding="utf8", errors="replace")
        baseline_lines = [l for l in (R3 / "baseline-tests.txt").read_text(
            encoding="utf8").splitlines() if l.strip()]
        suite_ok = bool("Ran 763 tests" in suite_log and
                        "\nOK" in suite_log and
                        len(baseline_lines) == 763 and
                        len(set(baseline_lines)) == 763 and
                        (base_dir.parent / "start-files.txt").is_file())
        suite_detail = {"ran_763": "Ran 763 tests" in suite_log,
                        "ok": "\nOK" in suite_log,
                        "baseline_ids": len(baseline_lines),
                        "head_matches": head_ok}
    except Exception as exc:
        suite_detail = {"error": "%s: %s" % (type(exc).__name__, exc)}
    rec.check("R0-old-suite-763", "R0", suite_ok and head_ok,
              expected="pre-change worktree HEAD recorded and old suite 763 tests OK; frozen 763-ID baseline intact",
              actual=suite_detail)
    frozen_problems = _verify_frozen(frozen_dir)
    counts = manifest.get("counts") or {}
    c_counts = (counts.get("c") or {}).get("counts") or {}
    frozen_ok = bool(not frozen_problems and
                     manifest.get("run_version") == RUN_VERSION and
                     set(manifest.get("seeds") or []) == set(SEEDS) and
                     (counts.get("a") or {}).get("cases") == 570 and
                     (counts.get("b") or {}).get("annotations", {}).get("total") == 120 and
                     c_counts.get("inputs") == 408 and
                     c_counts.get("differential") == 1080 and
                     (counts.get("cross") or {}).get("cases") == 10)
    rec.check("R0-frozen-manifest", "R0", frozen_ok,
              expected="frozen manifest hashes, old ledger/split, A=570 B=120 C=408/1080 cross=10 all intact",
              actual={"problems": frozen_problems[:10],
                      "manifest_counts": {
                          "a": (counts.get("a") or {}).get("cases"),
                          "b": ((counts.get("b") or {}).get("annotations") or {}).get("total"),
                          "c_inputs": c_counts.get("inputs"),
                          "c_differential": c_counts.get("differential"),
                          "cross": (counts.get("cross") or {}).get("cases")}})


def _clean_legacy_negative(row: dict) -> dict:
    obs = row.get("observed_reason")
    if obs is None:
        observed = row.get("observed_reasons")
        if isinstance(observed, list):
            obs = "; ".join(str(x) for x in observed)
        else:
            obs = observed
    return {
        "id": row.get("id"),
        "group": "legacy",
        "gate": row.get("gate"),
        "mutation": row.get("mutation"),
        "expected_reason": row.get("expected_reason") or row.get("expected_reasons") or "",
        "observed_reason": obs or "",
        "rejected": bool(row.get("rejected")),
        "exit_code": int(row.get("exit_code") or 0),
    }


def _state_text(summary: dict, rec: Recorder) -> str:
    gates = summary.get("gates") or {}
    lines = ["# R3 状态", ""]
    lines.append("- 运行版本：`%s`；SEEDS=%s。" %
                 (RUN_VERSION, ",".join(str(s) for s in SEEDS)))
    lines.append("- 门禁：" + "，".join("%s=%s" % (g, gates.get(g)) for g in
                                     ("R0", "RA", "RB", "RC", "RX", "RV")) + "。")
    lines.append("- 必交检查：%d 项；总检查行：%d；负例行：%d；性能行：%d；计划行：%d。" % (
        summary.get("required_check_count", 0),
        summary.get("record_counts", {}).get("checks", 0),
        summary.get("record_counts", {}).get("negative", 0),
        summary.get("record_counts", {}).get("perf", 0),
        summary.get("record_counts", {}).get("plans", 0)))
    checks = read_jsonl(Path(rec.out) / "checks.jsonl")
    failing = [c.get("id") for c in checks if c.get("mandatory") and
               c.get("status") != "PASS"]
    if failing:
        lines.append("- 未通过项：" + "，".join(failing[:30]))
    else:
        lines.append("- 所有必交检查均为 PASS。")
    lines.append("")
    lines.append("## 边界与保留项")
    lines.append("- A：历史失配 1,259 条全部登记；残余 95 条按 ledger 主因保留，见 `a/remaining.md`。")
    lines.append("- B：完整/局部等价、1,290 文件与 API 样本、120 标注、70k JS/C#、32MiB 目标、低密度诊断与预算分页均以原始记录为准；回退逐条记 `b/fallbacks.jsonl`。")
    lines.append("- C：默认路径为第一层字节批量字面量扫描；未启用持久倒排/FTS/块摘要。1 GiB 样本是低密度生成语料；真实仓库与 128 MiB 混合业务语料另列（`c/perf/mixed/`）。")
    lines.append("- RX：Python 3.9 参考环境；3.12+ABI14/ABI15 状态以 `cross/rx-python312.jsonl` 为准；若某环境缺失为 BLOCKED，不伪造。")
    lines.append("- 唯一复跑命令：在仓库根执行 `python3 -B scripts/run_backend_r3.py --work-dir \"$W\" --base \"$OUT/base\" --frozen \"$OUT/frozen\" --out \"<新目录>\"`。")
    lines.append("- 详细交接与 Gemini 接入见 `HANDOFF.md`；本文件与所有证据不含机器绝对路径。")
    return "\n".join(lines) + "\n"


def _handoff_text(inv: dict) -> str:
    changed = inv.get("changed_vs_r2") or []
    new = inv.get("new_vs_r2") or []
    lines = ["# R3 交接", ""]
    lines.append("## 变更摘要")
    lines.append("- 产品底层：`codeatlas/frontends/tree_frontend.py`、`syntax_index.py`、`partitions.py`、`evidence.py`、`syntax_index.py` 增加循环/switch 控制事实与证据透传；`codeatlas/local_flow.py` 增加按函数局部流事实与缓存；`codeatlas/read_services.py`、`source_blocks.py` 增加字节批量字面量扫描与损坏/缺块显式报错。")
    lines.append("- 新增独立验收：`scripts/check_backend_r3.py`、`scripts/run_backend_r3.py`、`scripts/backend_r3_*.py`；新增测试 `tests/test_backend_r3_*.py` 及 `tests/test_backend_review_r3_search.py`。")
    lines.append("- 未改：交互层（`ai_tool.py`、`cli.py`、`web_cli.py`、`index_browse.py`、`web/**`）、旧测试、旧验收器、旧证据、冻结工单/材料、工程框架；未 git add/commit/push。")
    lines.append("")
    lines.append("## 公开文件清单（相对仓库根）")
    lines.append("### 变更")
    lines.extend("- `%s`" % x for x in changed)
    lines.append("### 新增")
    lines.extend("- `%s`" % x for x in new)
    lines.append("")
    lines.append("## Gemini 接入说明")
    lines.append("- 后端公开入口：`Store.search_indexed_text(pattern, *, snapshot_id=None, scope=\"\", mode=\"literal\", limit=18, offset=0, cursor=None)`；支持路径/目录 scope、offset 分页、长行 `cursor/continuations`、显式 `complete/reason_codes`；正则仍在独立子进程 2,000ms 预算运行。")
    lines.append("- 现有 `codeatlas/ai_tool.py::_exec_grep` 的 CLI/模型工具协议未改，本轮未接交互层；Gemini 可在不改协议的前提下调用后端 API（scope 与分页语义见 `docs/SQL_INDEX_V1.md`）。")
    lines.append("- `Store.query_indexed(\"trace\"|\"inspect\", target, evidence=True)` 的 `evidence.control` 为兼容扩展（循环阶段/区域/标签）；`evidence=True` 受 128 KiB 请求预算约束，省略项带 `omitted/more/reason/continue`。")
    lines.append("")
    lines.append("## 未完成/边界")
    lines.append("- A：95 条历史失配保留（归属差异/旧核验偏差/产品未恢复等），详见 `a/remaining.md`；do/switch 表达式等扩展能力仅按支持级别记录。")
    lines.append("- B：局部路径仅在满足安全条件时启用；回退原因逐条落盘；`evidence=False`/检索/目录列举不主动建流；低密度 1/8/32MiB 仅作诊断，不替代 18 组目标/填充硬门槛。")
    lines.append("- C：未启用可选第二层（持久倒排/FTS/块摘要）；默认路径保持完整逐块扫描计数；128MiB 混合业务语料（60 大文件+40 小文件、20,000 函数、140,000 操作、非 ASCII）单列于 `c/perf/mixed/`，不与 1GiB 低密度混合。")
    lines.append("- RX：若 ABI15 环境不可用，相关项为 BLOCKED；3.12 环境实测结果在 `cross/rx-python312.jsonl`。")
    lines.append("")
    lines.append("## 唯一复跑命令")
    lines.append("在仓库根执行：")
    lines.append("```sh")
    lines.append("python3 -B scripts/run_backend_r3.py --work-dir \"$W\" --base \"$OUT/base\" --frozen \"$OUT/frozen\" --out \"<新目录>\"")
    lines.append("```")
    lines.append("运行前需已按 README 完成 `OUT/base`、`OUT/reference` 与 `OUT/frozen` 的冻结；包装器会依次运行旧测试/旧 G0–G5、baseline replay、R3 all 与独立 verify，并保留原始日志。")
    return "\n".join(lines) + "\n"


def _persist_root(out: Path, rec: Recorder, inv: dict, started: float,
                  extra: Optional[dict] = None) -> dict:
    write_jsonl(out / "checks.jsonl", rec.checks)
    write_jsonl(out / "negative.jsonl", rec.negative)
    for name in ("perf.jsonl", "plans.jsonl"):
        if not (out / name).is_file():
            write_jsonl(out / name, [])
    gates = rec.gate_status()
    summary = {
        "schema": "ds-backend-r3-summary-1",
        "run_version": RUN_VERSION,
        "head": _git_head(),
        "gates": gates,
        "required_check_count": sum(len(v) for v in REQUIRED.values()),
        "required_checks": {k: list(v) for k, v in REQUIRED.items()},
        "record_counts": {
            "checks": len(rec.checks), "negative": len(rec.negative),
            "perf": len(read_jsonl(out / "perf.jsonl")),
            "plans": len(read_jsonl(out / "plans.jsonl")),
        },
        "environment": {"python": platform.python_version(),
                        "platform": platform.platform(),
                        "seeds": list(SEEDS)},
        "inventory": {"changed_vs_r2": len(inv.get("changed_vs_r2") or []),
                      "new_vs_r2": len(inv.get("new_vs_r2") or [])},
    }
    if extra:
        summary.update(extra)
    # Write STATE/HANDOFF before signing digests.
    (out / "STATE.md").write_text(_state_text(summary, rec), encoding="utf8")
    (out / "HANDOFF.md").write_text(_handoff_text(inv), encoding="utf8")
    summary["digests"] = file_digests(out)
    write_json(out / "summary.json", summary)
    return summary


def _link_or_copy(src: str, dst: str) -> str:
    try:
        os.link(src, dst)
        return dst
    except OSError:
        return shutil.copy2(src, dst)


def _copy_tree_links(src: Path, dst: Path) -> None:
    shutil.copytree(src, dst, copy_function=_link_or_copy)


def _write_mut_jsonl(path: Path, rows: List[dict]) -> None:
    if path.exists():
        path.unlink()
    write_jsonl(path, rows)


def _write_mut_json(path: Path, obj: Any) -> None:
    if path.exists():
        path.unlink()
    write_json(path, obj)


def _selftest_mutations(old_rows: Dict[str, dict]):
    """Return 24 (id, group, mutation, expected_key, fn) verifier attacks."""
    def mut_a1(co: Path, cl: Path):
        p = co / "a" / "compat" / "operations.jsonl"
        rows = read_jsonl(p)
        oh = next(r for r in rows if r.get("hit") and old_rows[r["id"]].get("hit"))
        nm = next(r for r in rows if not r.get("hit") and not old_rows[r["id"]].get("hit"))
        oh["hit"] = False
        nm["hit"] = True
        _write_mut_jsonl(p, rows)
    def mut_a2(co: Path, cl: Path):
        p = co / "a" / "owners.jsonl"
        rows = read_jsonl(p)
        rows[0]["range_match"] = False
        _write_mut_jsonl(p, rows)
    def mut_a3(co: Path, cl: Path):
        p = co / "a" / "strict-results.jsonl"
        rows = read_jsonl(p)
        done = False
        for r in rows:
            prod = r.get("product") or {}
            conds = prod.get("condition") or []
            if conds:
                if isinstance(conds[0], dict):
                    conds[0]["taken"] = not bool(conds[0].get("taken"))
                else:
                    conds[0] = "not (" + str(conds[0]) + ")"
                done = True
                break
        if not done:
            raise RuntimeError("no condition to mutate")
        _write_mut_jsonl(p, rows)
    def mut_a4(co: Path, cl: Path):
        p = co / "a" / "controlled-results.jsonl"
        rows = read_jsonl(p)
        done = False
        for r in rows:
            for op in r.get("actual") or []:
                ev = (op.get("evidence") or {})
                ctrl = ev.get("control") or {}
                regs = ctrl.get("regions") or {}
                if "update" in regs:
                    regs.pop("update")
                    done = True
                    break
                if ctrl.get("kind") in ("for", "while") and "condition" in regs:
                    regs.pop("condition")
                    done = True
                    break
            if done:
                break
        if not done:
            raise RuntimeError("no loop phase to drop")
        _write_mut_jsonl(p, rows)
    def mut_a5(co: Path, cl: Path):
        p = co / "a" / "strict-results.jsonl"
        rows = read_jsonl(p)
        for r in rows:
            prod = r.get("product")
            if prod:
                prod["test"] = str(prod.get("test") or "") + " || false"
                break
        else:
            raise RuntimeError("no strict product test")
        _write_mut_jsonl(p, rows)
    def mut_a6(co: Path, cl: Path):
        p = co / "a" / "compat" / "operations.jsonl"
        rows = read_jsonl(p)
        rows[1] = json.loads(json.dumps(rows[0]))
        _write_mut_jsonl(p, rows)
    def mut_b1(co: Path, cl: Path):
        p = co / "b" / "cache-isolation.json"
        doc = read_json(p)
        for ob in doc.get("snapshot_observations") or []:
            if ob.get("expected") == 29:
                ob["env"] = ["11"]
                break
        else:
            raise RuntimeError("no snapshot observation")
        _write_mut_json(p, doc)
    def _ann_rows(co):
        p = co / "b" / "annotations-results.jsonl"
        return p, read_jsonl(p)
    def mut_b2(co: Path, cl: Path):
        p, rows = _ann_rows(co)
        for r in rows:
            op = r.get("actual_trace_op")
            if isinstance(op, dict):
                op["col"] = int(op.get("col") or 0) + 1
                break
        else:
            raise RuntimeError("no actual trace op")
        _write_mut_jsonl(p, rows)
    def mut_b3(co: Path, cl: Path):
        p, rows = _ann_rows(co)
        ordered = ([r for r in rows
                    if r.get("group") == "closures_local_functions"] +
                   [r for r in rows if r.get("group") != "closures_local_functions"])
        for r in ordered:
            if isinstance(r.get("actual_trace_op"), dict):
                ev = r["actual_trace_op"].get("evidence") or {}
                ins = ev.get("inputs") or []
                if len(ins) >= 1:
                    ins.pop()
                    if not ins:
                        ev["gaps"] = list(ev.get("gaps") or []) + ["evidence_removed"]
                    break
        else:
            raise RuntimeError("no closure annotation")
        _write_mut_jsonl(p, rows)
    def mut_b4(co: Path, cl: Path):
        p, rows = _ann_rows(co)
        for r in rows:
            if r.get("must_not_unique") and isinstance(r.get("actual_trace_op"), dict):
                ev = r["actual_trace_op"].get("evidence") or {}
                ins = ev.get("inputs") or []
                slot = (ins[0].get("slot") if ins and isinstance(ins[0], dict)
                        else "value[0]")
                ev["inputs"] = [{
                    "slot": slot, "text": "13", "role": "value",
                    "origin": {"kind": "literal", "text": "13",
                               "multi_source": False, "sources": []},
                }]
                ev["value"] = {"kind": "literal", "text": "13"}
                ev["gaps"] = []
                break
        else:
            raise RuntimeError("no multi-source annotation")
        _write_mut_jsonl(p, rows)
    def mut_b5(co: Path, cl: Path):
        p = co / "b" / "perf-70k.jsonl"
        rows = read_jsonl(p)
        for r in rows:
            if r.get("version") == "new" and r.get("command") == "inspect":
                r["full_source_parses"] = int(r.get("full_source_parses") or 0) + 1
                break
        else:
            raise RuntimeError("no new inspect row")
        _write_mut_jsonl(p, rows)
    def mut_b6(co: Path, cl: Path):
        p = co / "b" / "budget.jsonl"
        rows = read_jsonl(p)
        for r in rows:
            samples = [s for s in (r.get("omitted_samples") or [])
                       if isinstance(s.get("evidence"), dict) and
                       isinstance(s["evidence"].get("continue"), dict)]
            if samples:
                samples[0]["evidence"].pop("continue", None)
                break
        else:
            raise RuntimeError("no omitted budget sample")
        _write_mut_jsonl(p, rows)
    def mut_c1(co: Path, cl: Path):
        p = co / "c" / "differential.jsonl"
        rows = read_jsonl(p)
        for r in rows:
            hits = (r.get("actual") or {}).get("hits") or []
            if r.get("ok") and hits:
                (r["actual"])["hits"] = hits[1:]
                break
        else:
            raise RuntimeError("no differential hits")
        _write_mut_jsonl(p, rows)
    def mut_c2(co: Path, cl: Path):
        p = co / "c" / "cursors.jsonl"
        rows = read_jsonl(p)
        for r in rows:
            for f in r.get("followups") or []:
                hits = (f.get("actual") or {}).get("hits") or []
                if hits:
                    hits.append(json.loads(json.dumps(hits[0])))
                    break
            else:
                continue
            break
        else:
            raise RuntimeError("no cursor followup hits")
        _write_mut_jsonl(p, rows)
    def mut_c3(co: Path, cl: Path):
        p = co / "c" / "faults.jsonl"
        rows = read_jsonl(p)
        for r in rows:
            if r.get("expected_status") == "timeout" and isinstance(r.get("actual"), dict):
                r["actual"]["complete"] = True
                r["actual"]["timed_out"] = False
                break
        else:
            raise RuntimeError("no timeout fault row")
        _write_mut_jsonl(p, rows)
    def mut_c4(co: Path, cl: Path):
        p = co / "c" / "inputs.jsonl"
        rows = read_jsonl(p)
        for r in rows:
            hits = (r.get("actual") or {}).get("hits") or []
            if r.get("ok") and hits:
                hits[0]["col"] = max(1, int(hits[0].get("col") or 1) - 1)
                break
        else:
            raise RuntimeError("no input hits")
        _write_mut_jsonl(p, rows)
    def mut_c5(co: Path, cl: Path):
        p = co / "c" / "differential.jsonl"
        rows = read_jsonl(p)
        for r in rows:
            hits = (r.get("actual") or {}).get("hits") or []
            if r.get("ok") and hits:
                hits[0]["path"] = "outside/not-in-scope.js"
                break
        else:
            raise RuntimeError("no differential hits")
        _write_mut_jsonl(p, rows)
    def mut_c6(co: Path, cl: Path):
        p = co / "c" / "perf" / "selective" / "selective-perf.jsonl"
        rows = read_jsonl(p)
        for r in rows:
            if r.get("variant") == "new" and isinstance(r.get("decompressed_bytes"), int):
                r["decompressed_bytes"] = max(0, r["decompressed_bytes"] // 2)
                break
        else:
            raise RuntimeError("no selective new row")
        _write_mut_jsonl(p, rows)
    def mut_s1(co: Path, cl: Path):
        p = cl / "baseline-tests.txt"
        lines = [l for l in p.read_text(encoding="utf8").splitlines() if l.strip()]
        if not lines:
            raise RuntimeError("legacy baseline tests empty")
        p.unlink()
        p.write_text("\n".join(lines[1:]) + "\n", encoding="utf8")
        # Also drop one executed baseline test record so both the frozen
        # 626-ID manifest and the actual suite execution disagree.
        suite = cl / "suite.log"
        if suite.is_file():
            slines = suite.read_text(encoding="utf8").splitlines()
            gone = False
            kept = []
            for line in slines:
                if not gone and " ... ok" in line and line.strip().startswith("test_"):
                    gone = True
                    continue
                kept.append(line)
            if gone:
                suite.unlink()
                suite.write_text("\n".join(kept) + "\n", encoding="utf8")
    def mut_s2(co: Path, cl: Path):
        p = co / "b" / "perf-70k.jsonl"
        rows = read_jsonl(p)
        cand = [r for r in rows if r.get("version") == "new" and
                r.get("command") == "inspect"]
        victim = max(cand, key=lambda r: r.get("query_ms") or 0)
        rows.remove(victim)
        _write_mut_jsonl(p, rows)
    def mut_s3(co: Path, cl: Path):
        p = co / "b" / "scale.jsonl"
        rows = read_jsonl(p)
        for r in rows:
            if r.get("version") == "new" and r.get("phase") == "cold":
                r["phase"] = "hot"
                break
        else:
            raise RuntimeError("no scale cold row")
        _write_mut_jsonl(p, rows)
    def mut_s4(co: Path, cl: Path):
        p = co / "perf.jsonl"
        rows = read_jsonl(p)
        for r in rows:
            if r.get("gate") == "RX" and r.get("kind") == "build_pair_run":
                b = dict(r.get("bytes") or {})
                b["persistent_bytes"] = int(b.get("persistent_bytes") or 0) + 1048576
                r["bytes"] = b
                break
        else:
            raise RuntimeError("no RX build row")
        _write_mut_jsonl(p, rows)
    def mut_s5(co: Path, cl: Path):
        p = co / "perf.jsonl"
        rows = read_jsonl(p)
        rx = [r for r in rows if r.get("gate") == "RX" and
              r.get("kind") == "build_pair_run"]
        if len(rx) < 2:
            raise RuntimeError("no RX build rows")
        rx[0]["variant"], rx[1]["variant"] = rx[1].get("variant"), rx[0].get("variant")
        _write_mut_jsonl(p, rows)
    def mut_s6(co: Path, cl: Path):
        p = co / "b" / "scale.jsonl"
        rows = read_jsonl(p)
        rows = [r for r in rows if r.get("lang") != "cs"]
        _write_mut_jsonl(p, rows)
        sp = co / "b" / "scale-summary.json"
        doc = read_json(sp)
        doc["groups"] = {k: v for k, v in (doc.get("groups") or {}).items()
                         if not str(k).startswith("cs-")}
        for k in list((doc.get("gates") or {})):
            doc["gates"][k] = True
        _write_mut_json(sp, doc)
    return [
        ("V01", "A", "删旧命中并新增另一条补偿总数", "A historical", mut_a1),
        ("V02", "A", "替换同名属主（声明范围不符）", "A owners", mut_a2),
        ("V03", "A", "交换条件方向（taken 取反）", "A strict", mut_a3),
        ("V04", "A", "丢失循环阶段 update/condition", "A controlled", mut_a4),
        ("V05", "A", "改测试表达式不改坐标", "A strict", mut_a5),
        ("V06", "A", "复用同一事实替代遗漏", "A compat", mut_a6),
        ("V07", "B", "跨快照缓存混用", "B snapshot cache", mut_b1),
        ("V08", "B", "字节列错一字节", "B annotation", mut_b2),
        ("V09", "B", "删除捕获依赖输入", "B annotation", mut_b3),
        ("V10", "B", "把多来源改唯一", "B annotation", mut_b4),
        ("V11", "B", "把整文件解析标作局部", "B perf-70k", mut_b5),
        ("V12", "B", "去掉预算省略续查标记", "B budget", mut_b6),
        ("V13", "C", "删除跨块命中", "C differential", mut_c1),
        ("V14", "C", "重复分页命中", "C cursor", mut_c2),
        ("V15", "C", "漏报超时并设完整", "C fault", mut_c3),
        ("V16", "C", "字符列冒充字节列", "C input", mut_c4),
        ("V17", "C", "混入作用域外文件", "C differential", mut_c5),
        ("V18", "C", "少记实际解压量", "C selective", mut_c6),
        ("V19", "S", "删原测试 ID", "baseline test", mut_s1),
        ("V20", "S", "删最慢一轮", "B perf-70k", mut_s2),
        ("V21", "S", "热查顶替冷查", "B scale", mut_s3),
        ("V22", "S", "只计主库少计旁路", "persistent", mut_s4),
        ("V23", "S", "调换基线与候选身份", "order", mut_s5),
        ("V24", "S", "漏一整个语言后改汇总为 PASS", "B scale", mut_s6),
    ]


def _run_rv_selftests(out: Path, frozen: Path, legacy: Optional[Path],
                      reference: Optional[Path], old_rows: Dict[str, dict]):
    # A pre-existing failure with a similar message is not proof that a
    # mutation was detected. Keep the independent baseline gate mandatory.
    prior = set(verify_output(out, frozen, legacy, reference, require_selftests=False))
    rows = []
    with tempfile.TemporaryDirectory(prefix=".r3-rv-selftest-",
                                     dir=str(out.parent)) as td:
        base_tmp = Path(td)
        for vid, group, mutation, expected_key, fn in _selftest_mutations(old_rows):
            work = base_tmp / vid
            co = work / "out"
            cl = work / "legacy"
            try:
                _copy_tree_links(out, co)
                if legacy is not None:
                    _copy_tree_links(Path(legacy), cl)
                fn(co, cl)
                resign_output(co)
                problems = verify_output(co, frozen, cl if legacy is not None else None,
                                         reference, require_selftests=False)
                expected_hits = [p for p in problems
                                 if p not in prior and expected_key.lower() in p.lower()]
                rejected = bool(expected_hits)
                observed = _safe_diagnostic("; ".join(expected_hits[:3] or problems[:3]))[:500]
                exit_code = 1 if rejected else 0
            except Exception as exc:
                rejected = False
                observed = _safe_diagnostic("selftest error: %s: %s" % (type(exc).__name__, exc))
                exit_code = 0
            rows.append({"id": vid, "group": group, "mutation": mutation,
                         "expected_reason": expected_key,
                         "observed_reason": observed, "rejected": rejected,
                         "exit_code": exit_code})
            shutil.rmtree(work, ignore_errors=True)
    return rows


def gate_all(args) -> int:
    out = Path(args.out).resolve()
    work_dir = Path(args.work_dir).resolve()
    base_dir = Path(args.base).resolve()
    frozen_dir = Path(args.frozen).resolve() if args.frozen else None
    legacy_dir = Path(args.legacy).resolve() if args.legacy else None
    reference_dir = Path(args.reference).resolve() if args.reference else None
    if out.exists() and any(out.iterdir()):
        print("ERROR: --out must be a fresh directory", file=sys.stderr)
        return 2
    for label, val in (("--work-dir", work_dir), ("--base", base_dir),
                       ("--frozen", frozen_dir), ("--legacy", legacy_dir),
                       ("--reference", reference_dir)):
        if val is None or not Path(val).exists():
            print("ERROR: %s missing/invalid" % label, file=sys.stderr)
            return 2
    run_perf = not bool(getattr(args, "skip_perf", False))
    out.mkdir(parents=True, exist_ok=True)
    started = time.time()
    manifest = _manifest(frozen_dir)
    env = collect_environment(work_dir, base_dir)
    write_json(out / "environment.json", env)
    inv = inventory(base_dir)
    write_json(out / "inventory.json", inv)
    rec = Recorder(out, work_dir=work_dir, base_dir=base_dir,
                   frozen_dir=frozen_dir, legacy_dir=legacy_dir,
                   reference_dir=reference_dir)
    try:
        _r0_checks(rec, work_dir, base_dir, frozen_dir, env, manifest)
    except Exception as exc:
        rec.check("R0-base-copy-86", "R0", False, status="BLOCKED",
                  expected="R0 checks", actual={"error": "%s: %s" % (type(exc).__name__, exc)})
    try:
        gate_a(rec, out, work_dir, base_dir, frozen_dir, include_holdout=True)
    except Exception as exc:
        rec.check("RA-controlled", "RA", False, status="BLOCKED",
                  expected="gate A completed",
                  actual={"error": "%s: %s" % (type(exc).__name__, exc)})
    try:
        gate_b(rec, out, work_dir, base_dir, frozen_dir,
               include_holdout=True, run_perf=run_perf)
    except Exception as exc:
        rec.check("RB-flow-equivalence", "RB", False, status="BLOCKED",
                  expected="gate B completed",
                  actual={"error": "%s: %s" % (type(exc).__name__, exc)})
    try:
        gate_c(rec, out, work_dir, base_dir, frozen_dir, run_perf=run_perf)
    except Exception as exc:
        rec.check("RC-frozen-inputs", "RC", False, status="BLOCKED",
                  expected="gate C completed",
                  actual={"error": "%s: %s" % (type(exc).__name__, exc)})
    try:
        gate_cross(rec, out, frozen_dir)
    except Exception as exc:
        rec.check("RX-cross-consistency", "RX", False, status="BLOCKED",
                  expected="cross gate completed",
                  actual={"error": "%s: %s" % (type(exc).__name__, exc)})
    try:
        from scripts import backend_r3_rx as rx
        rx.run_gate_rx(rec, out, work_dir, base_dir, frozen_dir,
                       legacy_dir, reference_dir, run_perf=run_perf, rounds=3)
    except Exception as exc:
        for cid in REQUIRED["RX"]:
            if not any(c.get("id") == cid for c in rec.checks):
                rec.check(cid, "RX", False, status="BLOCKED",
                          expected="RX gate completed",
                          actual={"error": "%s: %s" % (type(exc).__name__, exc)})
    # Merge legacy 26 tamper checks + 16 G0 mutations from the real legacy run.
    legacy_neg = []
    try:
        if legacy_dir is not None:
            legacy_neg = [_clean_legacy_negative(r)
                          for r in read_jsonl(Path(legacy_dir) / "negative.jsonl")]
    except Exception:
        legacy_neg = []
    existing_ids = {r.get("id") for r in rec.negative}
    for row in legacy_neg:
        if row.get("id") not in existing_ids:
            rec.negative.append(row)
            existing_ids.add(row.get("id"))
    t_ids = {r.get("id") for r in rec.negative
             if str(r.get("id", "")).startswith("T")}
    g0_ids = {r.get("id") for r in rec.negative if r.get("gate") == "G0"}
    rec.check("RV-traditional-negatives", "RV",
              len(t_ids) >= 26 and len(g0_ids) >= 16 and
              all(r.get("rejected") for r in rec.negative
                  if str(r.get("id", "")).startswith("T") or
                  r.get("gate") == "G0"),
              expected="legacy 26 tamper + 16 G0 negative self-tests preserved and rejected",
              actual={"tamper": len(t_ids), "g0": len(g0_ids)})
    inv_drift = [rel for rel, digest in (inv.get("files") or {}).items()
                 if not (ROOT / rel).is_file() or
                 sha256_file(ROOT / rel) != digest]
    rec.check("RV-inventory", "RV",
              bool(inv.get("files")) and not inv_drift,
              expected="product/evaluator inventory hashes match current working tree",
              actual={"files": len(inv.get("files") or {}),
                      "drift": inv_drift[:10]})
    # Baseline must pass before V rows exist; this proves the 24 mutations are
    # not rejected merely because the verifier was already failing.
    baseline = _persist_root(out, rec, inv, started)
    baseline_problems = verify_output(out, frozen_dir, legacy_dir,
                                      reference_dir, require_selftests=False)
    rec.check("RV-verify-recompute", "RV", not baseline_problems,
              expected="unmodified evidence recomputes cleanly before V rows",
              actual={"baseline_problems": [_safe_diagnostic(p) for p in baseline_problems[:30]],
                      "gates": baseline.get("gates")})
    try:
        old_rows, _misses = _load_frozen_old(frozen_dir)
        v_rows = _run_rv_selftests(out, frozen_dir, legacy_dir,
                                   reference_dir, old_rows)
    except Exception as exc:
        v_rows = []
        print("RV selftest harness error: %s: %s" %
              (type(exc).__name__, exc), file=sys.stderr)
    rec.negative.extend(v_rows)
    v_ok = bool(len(v_rows) == 24 and
                all(r.get("rejected") for r in v_rows) and
                {r.get("id") for r in v_rows} == {"V%02d" % i for i in range(1, 25)})
    rec.check("RV-verify-negative-24", "RV", v_ok,
              expected="24 independent mutations (A/B/C/S x6) rejected with expected reasons after digest resign",
              actual={"total": len(v_rows),
                      "rejected": sum(1 for r in v_rows if r.get("rejected")),
                      "failures": [{"id": r.get("id"),
                                    "expected": r.get("expected_reason"),
                                    "observed": r.get("observed_reason")}
                                   for r in v_rows if not r.get("rejected")][:10]})
    summary = _persist_root(out, rec, inv, started,
                            extra={"verify_baseline_ok": not baseline_problems})
    final_problems = verify_output(out, frozen_dir, legacy_dir,
                                   reference_dir, require_selftests=True)
    log_lines = ["# R3 独立 verify 结果", ""]
    log_lines.append("- baseline (no V rows): %s" %
                     ("PASS" if not baseline_problems else "FAIL"))
    log_lines.append("- final (with V rows): %s" %
                     ("PASS" if not final_problems else "FAIL"))
    for p in final_problems:
        log_lines.append("- FAIL: " + _safe_diagnostic(str(p)))
    (out / "verify.log").write_text("\n".join(log_lines) + "\n", encoding="utf8")
    print("GATES:", json.dumps(summary.get("gates"), ensure_ascii=False),
          flush=True)
    print("DIGESTS:", len(summary.get("digests") or {}), flush=True)
    print("VERIFY:", "PASS" if not final_problems else
          "FAIL (%d): %s" % (len(final_problems), final_problems[:5]), flush=True)
    return 0 if (not final_problems and
                 all(c.get("status") == "PASS" for c in rec.checks
                     if c.get("mandatory"))) else 1


# ---------------------------------------------------------------------------
# Independent verification helpers
# ---------------------------------------------------------------------------

OLD_MINIMUM = {"foreach": 886, "for": 126, "while": 64, "switch": 55}


def _load_frozen_old(frozen_dir: Path) -> Tuple[Dict[str, dict], List[dict]]:
    old_rows = {}
    with gzip.open(Path(frozen_dir) / "inputs" / "operations.jsonl.gz",
                   "rt", encoding="utf8") as fh:
        for line in fh:
            if line.strip():
                r = json.loads(line)
                old_rows[r["id"]] = r
    misses = read_jsonl(Path(frozen_dir) / "inputs" / "misses.jsonl")
    return old_rows, misses


def _recompute_delta(rows: List[dict], old_rows: Dict[str, dict]) -> dict:
    """Recompute the historical compatibility score from raw rows."""
    if len(old_rows) != 32650 or len(rows) != 32650:
        raise ValueError("wrong fact inventory")
    seen, added, lost = set(), [], []
    totals, hits, missed, nearby, owners = (Counter() for _ in range(5))
    gains = Counter()
    for row in rows:
        uid = row.get("id")
        if not isinstance(uid, str) or uid in seen or uid not in old_rows:
            raise ValueError("bad/duplicate fact id")
        seen.add(uid)
        old = old_rows[uid]
        for key in ("path", "n", "line", "col", "kind", "branch"):
            if row.get(key) != old.get(key):
                raise ValueError("identity drift " + str(uid))
        if type(row.get("hit")) is not bool or type(row.get("same_site")) is not int:
            raise ValueError("bad flag type")
        label = row.get("branch") or row.get("kind")
        totals[label] += 1
        if row["hit"]:
            hits[label] += 1
            if not old.get("hit"):
                added.append(uid)
                gains[label] += 1
        else:
            if old.get("hit"):
                lost.append(uid)
            missed[label] += 1
            if row.get("same_site"):
                nearby[label] += 1
                if not row.get("same_owner"):
                    owners[label] += 1
    if seen != set(old_rows):
        raise ValueError("fact coverage changed")
    four = {k: gains[k] for k in OLD_MINIMUM}
    bad = [k for k, lower in OLD_MINIMUM.items() if four[k] < lower]
    if sum(four.values()) < 1140:
        bad.append("four_kind_total")
    branches = sum(v for k, v in hits.items() if k not in ("call", "write"))
    if sum(hits.values()) < 32531:
        bad.append("overall")
    if branches < 7043:
        bad.append("branches")
    if lost:
        bad.append("historical_loss")
    return {
        "scope": "RA_historical_only",
        "status": "FAIL" if bad else "PASS",
        "failed": bad,
        "required_by_kind": dict(OLD_MINIMUM),
        "gains": four,
        "new_four_total": sum(four.values()),
        "kept": sum(1 for r in old_rows.values() if r.get("hit")) - len(lost),
        "lost": len(lost),
        "matched": sum(hits.values()),
        "branches": branches,
        "truth": dict(totals), "hits": dict(hits), "misses": dict(missed),
        "missed_with_same_coordinates": dict(nearby),
        "same_coordinates_owner_mismatch": dict(owners),
        "gained": len(added),
    }


def _verify_frozen(frozen_dir: Path) -> List[str]:
    problems = []
    manifest_path = Path(frozen_dir) / "manifest.json"
    if not manifest_path.is_file():
        return ["frozen manifest missing"]
    try:
        manifest = read_json(manifest_path)
        frozen_resolved = Path(frozen_dir).resolve()
        for rel, digest in (manifest.get("inputs") or {}).items():
            # ``freeze`` records repo-relative paths so the manifest carries
            # no machine absolute paths.  Accept either that form or a path
            # relative to the frozen directory, but never escape the set.
            cand = Path(frozen_dir) / rel
            if not cand.is_file():
                repo_cand = ROOT / rel
                if repo_cand.is_file():
                    cand = repo_cand
            try:
                inside = frozen_resolved in cand.resolve().parents
            except Exception:
                inside = False
            if not cand.is_file() or not inside:
                problems.append("frozen input missing: " + rel)
            elif sha256_file(cand) != digest:
                problems.append("frozen input digest changed: " + rel)
        old_rows, misses = _load_frozen_old(frozen_dir)
        if len(old_rows) != 32650:
            problems.append("frozen old ledger fact count != 32650")
        if sum(1 for r in old_rows.values() if r.get("hit")) != 31391:
            problems.append("frozen old ledger hit count != 31391")
        if len(misses) != 1259:
            problems.append("frozen misses count != 1259")
        if len({r["id"] for r in misses}) != 1259:
            problems.append("frozen misses duplicate IDs")
        if any(r["id"] not in old_rows or old_rows[r["id"]].get("hit")
               for r in misses):
            problems.append("frozen misses do not denote old misses")
        ra_before = read_json(Path(frozen_dir) / "inputs" / "ra-before.json")
        if ra_before.get("status") != "FAIL" or set(ra_before.get("failed") or []) != {
                "foreach", "for", "while", "switch", "four_kind_total", "overall"}:
            problems.append("frozen starting threshold failure not reproduced")
        cases = read_jsonl(Path(frozen_dir) / "a" / "cases.jsonl")
        if len(cases) < 120:
            problems.append("frozen A controlled cases < 120")
        if len({c["id"] for c in cases}) != len(cases):
            problems.append("frozen A controlled case IDs duplicate")
        split = read_json(Path(frozen_dir) / "a" / "split.json")
        if split.get("holdout_count", 0) < 1:
            problems.append("frozen A holdout split missing")
        if len(split.get("dev", [])) + len(split.get("holdout", [])) != len(cases):
            problems.append("frozen A split does not cover cases")
    except Exception as exc:
        problems.append("frozen verification failure: %s: %s" %
                        (type(exc).__name__, exc))
    return problems


def _verify_legacy(legacy_dir: Optional[Path]) -> List[str]:
    if legacy_dir is None:
        return ["legacy evidence directory not supplied"]
    p = Path(legacy_dir)
    if not (p / "summary.json").is_file():
        return ["legacy summary missing"]
    problems = []
    try:
        summary = read_json(p / "summary.json")
        gates = summary.get("gates") or {}
        for g in ("G0", "G1", "G2", "G3", "G4", "G5"):
            if gates.get(g) != "PASS":
                problems.append("legacy gate not PASS: " + g)
        suite = summary.get("suite") or {}
        if not (isinstance(suite.get("ran"), int) and suite.get("ran") >= 763 and
                suite.get("ok") is True
                and suite.get("skipped") == 0 and suite.get("failed") == 0
                and suite.get("errors") == 0 and suite.get("exit_code") == 0):
            problems.append("legacy suite not >=763/ok")
        # New R3 tests extend the suite; every one of the frozen 763 legacy
        # test IDs must still execute and pass in the actual legacy suite log.
        try:
            log_text = (p / "suite.log").read_text(encoding="utf8", errors="replace")
            from scripts.backend_r3_rx import _rx_parse_suite_log
            parsed = _rx_parse_suite_log(log_text)
            executed_ok = {tid for tid, status in parsed["statuses"].items() if status == "ok"}
            if parsed["duplicates"]:
                problems.append("legacy suite log has duplicate test IDs")
            expected_old = [l.strip() for l in
                            (R3 / "baseline-tests.txt").read_text(
                                encoding="utf8").splitlines() if l.strip()]
            missing_old = [tid for tid in expected_old
                           if tid not in executed_ok]
            if len(expected_old) != 763:
                problems.append("frozen 763-test list changed")
            elif missing_old:
                problems.append("legacy suite log missing old test IDs: %r" %
                                missing_old[:8])
        except Exception as exc:
            problems.append("legacy suite log verification error: %s: %s" %
                            (type(exc).__name__, exc))
        if (summary.get("baseline_tests") or {}).get("passed") != 626:
            problems.append("legacy baseline 626 registry mismatch")
        cb = _load_old_cb()
        legacy_problems = cb.verify_output(p)
        if legacy_problems:
            problems.extend("legacy verify: " + str(x) for x in legacy_problems[:20])
    except Exception as exc:
        problems.append("legacy verification error: %s: %s" %
                        (type(exc).__name__, exc))
    return problems


def _verify_reference(reference_dir: Optional[Path], frozen_dir: Path,
                      strict_only: bool = True) -> List[str]:
    if reference_dir is None:
        return ["reference replay directory not supplied"]
    p = Path(reference_dir)
    if not (p / "operations.jsonl").is_file():
        return ["reference operations missing"]
    old_rows, _misses = _load_frozen_old(frozen_dir)
    try:
        rows = read_jsonl(p / "operations.jsonl")
        delta = _recompute_delta(rows, old_rows)
    except Exception as exc:
        return ["reference replay invalid: %s: %s" % (type(exc).__name__, exc)]
    problems = []
    if delta["status"] != "PASS":
        problems.append("reference check_delta status not PASS: %r" %
                        (delta["failed"],))
    if delta["lost"] != 0:
        problems.append("reference replay lost old matches")
    try:
        counts = read_json(p / "counts.json")
        changes = read_json(p / "changes.json")
        expected_counts = {
            "facts": 32650, "matched": delta["matched"], "truth": delta["truth"],
            "hits": delta["hits"], "misses": delta["misses"],
            "missed_with_same_coordinates": delta["missed_with_same_coordinates"],
            "same_coordinates_owner_mismatch":
                delta["same_coordinates_owner_mismatch"],
            "gained": delta["gained"], "lost": delta["lost"],
        }
        if counts != expected_counts:
            problems.append("reference counts.json mismatch with recomputation")
        if changes.get("lost") != []:
            problems.append("reference changes lost not empty")
    except Exception as exc:
        problems.append("reference counts/changes invalid: %s" % exc)
    return problems


def _strict_row_errors(truth: dict, product: Optional[dict],
                       product_span: Optional[list]) -> List[str]:
    """Independent comparison of one stored strict truth/product pair."""
    if truth is None:
        return ["extra_without_truth"] if product is not None else []
    if product is None:
        return ["missing"]
    errors = []
    if product.get("branch_kind") != truth.get("kind"):
        errors.append("kind")
    if product.get("line") != truth.get("line") or \
            product.get("col") != truth.get("col"):
        errors.append("position")
    if product_span != truth.get("owner_range"):
        errors.append("owner_range")
    from scripts.backend_r3_strict import _callee_parts, _conditions_match
    if _callee_parts(str(product.get("test") or "")) != \
            _callee_parts(str(truth.get("test") or "")):
        errors.append("test")
    if not _conditions_match(truth.get("outer_conditions") or [],
                             product.get("condition") or []):
        errors.append("conditions")
    ctrl = product.get("control")
    expected = truth.get("control") or {}
    if not isinstance(ctrl, dict):
        errors.append("control_missing")
    else:
        if ctrl.get("kind") != expected.get("kind"):
            errors.append("control.kind")
        if _callee_parts(str(ctrl.get("test") or "")) != \
                _callee_parts(str(expected.get("test") or "")):
            errors.append("control.test")
        if ctrl.get("head") != expected.get("head"):
            errors.append("control.head")
        if ctrl.get("regions") != expected.get("regions"):
            errors.append("control.regions")
        for flag in ("zero_iterations", "condition_absent",
                     "condition_repeated", "first_entry"):
            if bool(ctrl.get(flag)) != bool(expected.get(flag)):
                errors.append("control." + flag)
        if expected.get("head") == "switch" and \
                ctrl.get("labels") != expected.get("labels"):
            errors.append("control.labels")
    return errors


def _verify_a_artifacts(out: Path, frozen_dir: Path) -> List[str]:
    problems = []
    old_rows, misses = _load_frozen_old(frozen_dir)
    miss_ids = {m["id"] for m in misses}
    a = out / "a"
    # --- historical replay
    try:
        rows = read_jsonl(a / "compat" / "operations.jsonl")
        delta = _recompute_delta(rows, old_rows)
        if delta["status"] != "PASS":
            problems.append("A historical delta not PASS: %r" % (delta["failed"],))
        stored_delta = read_json(a / "delta.json")
        for key in ("status", "failed", "gains", "new_four_total", "kept",
                    "lost", "matched", "branches"):
            if stored_delta.get(key) != delta.get(key):
                problems.append("A delta.json %s mismatch" % key)
        counts = read_json(a / "compat" / "counts.json")
        expected_counts = {
            "facts": 32650, "matched": delta["matched"], "truth": delta["truth"],
            "hits": delta["hits"], "misses": delta["misses"],
            "missed_with_same_coordinates": delta["missed_with_same_coordinates"],
            "same_coordinates_owner_mismatch":
                delta["same_coordinates_owner_mismatch"],
            "gained": delta["gained"], "lost": delta["lost"],
        }
        if counts != expected_counts:
            problems.append("A compat counts.json mismatch")
        changes = read_json(a / "compat" / "changes.json")
        if changes.get("lost") != []:
            problems.append("A compat changes.json lost old matches")
        by_id = {r["id"]: r for r in rows}
    except Exception as exc:
        by_id = {}
        problems.append("A compat replay invalid: %s" % exc)
    # --- ledger
    try:
        ledger = read_jsonl(a / "ledger.jsonl")
        if len(ledger) != 1259 or {r.get("id") for r in ledger} != miss_ids:
            problems.append("A ledger does not cover all 1259 frozen misses")
        for r in ledger:
            if not r.get("primary_cause") or not r.get("evidence"):
                problems.append("A ledger row lacks cause/evidence: %s" %
                                r.get("id"))
                break
            cur = by_id.get(r.get("id"))
            if cur is not None:
                if bool(r.get("current_hit")) != bool(cur.get("hit")):
                    problems.append("A ledger current_hit disagrees with replay")
                    break
        c = Counter(r.get("primary_cause") for r in ledger)
        if any(k in (None, "") for k in c):
            problems.append("A ledger empty primary cause")
    except Exception as exc:
        problems.append("A ledger invalid: %s" % exc)
    # --- owners
    try:
        owners = read_jsonl(a / "owners.jsonl")
        orig_ids = {m["id"] for m in misses
                    if m.get("same_site") and not m.get("same_owner")}
        got_orig = {r.get("id") for r in owners
                    if r.get("in_original_misses")}
        if len(orig_ids) != 81 or not orig_ids <= got_orig:
            problems.append("A owners audit missing original 81 disputes")
        if any(not r.get("range_match") for r in owners):
            problems.append("A owners audit range mismatch")
        if any(r.get("category") == "owner_label_difference" for r in owners):
            problems.append("A owners audit has unexplained owner label difference")
        if any(r.get("old_decl_range") != r.get("independent_decl_range")
               for r in owners):
            problems.append("A owners old_decl_range disagrees with independent")
    except Exception as exc:
        problems.append("A owners audit invalid: %s" % exc)
    # --- strict branch truth/results
    try:
        truth_rows = read_jsonl(a / "strict-truth.jsonl")
        result_rows = read_jsonl(a / "strict-results.jsonl")
        if not truth_rows or not result_rows:
            problems.append("A strict truth/results empty")
        truth_by_id = {}
        counts = {k: Counter() for k in
                  ("truth", "matched", "missing", "extra", "owner_errors",
                   "control_errors", "test_errors", "condition_errors")}
        result_ids = set()
        matched_product_ids = set()
        truth_ids_in_results = set()
        errors = 0
        four = ("foreach", "for", "while", "switch")
        for r in result_rows:
            rid = r.get("id")
            if rid in result_ids:
                problems.append("A strict result duplicate id")
                break
            result_ids.add(rid)
            truth = r.get("truth")
            product = r.get("product")
            kind = (truth or product or {}).get("kind") or \
                (product or {}).get("branch_kind")
            if truth is not None:
                counts["truth"][kind] += 1
                truth_ids_in_results.add(rid)
            if product is not None and truth is not None:
                counts["matched"][kind] += 1
                pid = product.get("id")
                if pid in matched_product_ids:
                    problems.append("A strict results reuse one product op")
                    break
                matched_product_ids.add(pid)
                errs = _strict_row_errors(truth, product, r.get("product_span"))
                if errs:
                    errors += 1
                if r.get("status") != ("PASS" if not errs else "FAIL"):
                    problems.append("A strict result status mismatch")
                    break
                if r.get("errors") and sorted(r["errors"]) != sorted(errs):
                    problems.append("A strict result errors disagree with recompute")
                    break
                for e in errs:
                    base = e.split(".")[0]
                    key = {"owner_range": "owner_errors", "test": "test_errors",
                           "conditions": "condition_errors"}.get(base, "control_errors")
                    counts[key][kind] += 1
            elif product is None and truth is not None:
                counts["missing"][kind] += 1
                errors += 1
                if r.get("status") != "MISSING":
                    problems.append("A strict missing row status mismatch")
                    break
            else:
                counts["extra"][kind or "?"] += 1
                errors += 1
                if r.get("status") != "EXTRA":
                    problems.append("A strict extra row status mismatch")
                    break
        # truth file must agree with result-embedded truths
        for tr in truth_rows:
            tid = tr.get("id")
            if tid not in truth_ids_in_results:
                problems.append("A strict truth row missing from results")
                break
            match = next((r.get("truth") for r in result_rows
                          if r.get("id") == tid), None)
            if match is None or any(match.get(k) != tr.get(k)
                                    for k in ("kind", "line", "col", "test",
                                              "owner_range", "control",
                                              "outer_conditions")):
                problems.append("A strict truth file disagrees with results")
                break
        if len(truth_rows) != sum(1 for r in result_rows if r.get("truth")):
            problems.append("A strict truth count mismatch")
        recall = {}
        for k in four:
            total = counts["truth"][k]
            hit = counts["matched"][k] - counts["owner_errors"][k] - \
                counts["control_errors"][k] - counts["test_errors"][k] - \
                counts["condition_errors"][k]
            recall[k] = (hit / total) if total else None
            if total and recall[k] < 0.97:
                problems.append("A strict recall below 97%% for %s" % k)
        if errors or counts["owner_errors"] or counts["control_errors"] or \
                counts["test_errors"] or counts["condition_errors"]:
            problems.append("A strict branch errors not zero")
    except Exception as exc:
        problems.append("A strict artifacts invalid: %s: %s" %
                        (type(exc).__name__, exc))
    # --- controlled cases
    try:
        cases = read_jsonl(a / "controlled.jsonl")
        results = read_jsonl(a / "controlled-results.jsonl")
        frozen_cases = read_jsonl(Path(frozen_dir) / "a" / "cases.jsonl")
        frozen_by = {c["id"]: c for c in frozen_cases}
        if len(cases) < 120:
            problems.append("A controlled result cases below minimum")
        res_by = {r.get("case_id") or r.get("id"): r for r in results}
        if len(res_by) != len(results) or set(res_by) != {c["id"] for c in cases}:
            problems.append("A controlled results do not cover cases")
        if not {c["id"] for c in cases} <= set(frozen_by):
            problems.append("A controlled cases are not from frozen inputs")
        # The final all gate runs the complete frozen set (dev+holdout).
        if set(frozen_by) != set(res_by):
            problems.append("A controlled final results do not cover all frozen cases")
        try:
            from scripts import backend_r3_a as a_mod
            for r in results:
                cid = r.get("case_id") or r.get("id")
                case = frozen_by.get(cid)
                if case is None:
                    problems.append("A controlled result unknown case")
                    break
                if r.get("source_sha256") and \
                        r["source_sha256"] != case.get("source_sha256"):
                    problems.append("A controlled result source digest mismatch")
                    break
                verdict = a_mod.verify_product_case(case, r.get("actual") or [])
                if bool(verdict.get("ok")) != bool(r.get("ok")):
                    problems.append("A controlled verdict mismatch: " + str(cid))
                    break
                if not verdict.get("ok"):
                    problems.append("A controlled case fails strict recompute: " +
                                    str(cid))
                    break
        except Exception as exc:
            problems.append("A controlled recompute failed: %s: %s" %
                            (type(exc).__name__, exc))
    except Exception as exc:
        problems.append("A controlled artifacts invalid: %s: %s" %
                        (type(exc).__name__, exc))
    # --- reverse
    try:
        rev = read_jsonl(a / "reverse.jsonl")
        if len(rev) < 600:
            problems.append("A reverse sample below 600")
        if any(not r.get("ok") for r in rev):
            problems.append("A reverse sample has failed rows")
        disputes = [r for r in rev
                    if r.get("origin") == "branch_owner_dispute"]
        if len(disputes) < 16:
            problems.append("A reverse branch owner disputes below 16")
    except Exception as exc:
        problems.append("A reverse invalid: %s" % exc)
    return problems


def _verify_common(out: Path, frozen_dir: Path,
                   require_selftests: bool = True) -> List[str]:
    problems: List[str] = []
    required_files = (
        "STATE.md", "HANDOFF.md", "environment.json", "inventory.json",
        "checks.jsonl", "negative.jsonl", "perf.jsonl", "plans.jsonl",
        "summary.json", "a/ledger.jsonl", "a/owners.jsonl",
        "a/strict-truth.jsonl", "a/strict-results.jsonl", "a/reverse.jsonl",
        "a/remaining.md", "b/flow-diff.jsonl", "b/api.jsonl", "b/scale.jsonl",
        "b/hotspot.jsonl", "b/fallbacks.jsonl", "b/costs.json",
        "c/inputs.jsonl", "c/differential.jsonl", "c/cursors.jsonl",
        "c/faults.jsonl", "c/search-perf.jsonl", "c/real-corpus.jsonl",
        "c/profile.md", "cross/cases.jsonl", "cross/results.jsonl",
    )
    for name in required_files:
        if not (out / name).is_file():
            problems.append("required deliverable missing: " + name)
    if not (out / "summary.json").is_file():
        return problems
    try:
        summary = read_json(out / "summary.json")
        digests = summary.get("digests") or {}
        if not digests:
            problems.append("summary digests empty")
        for name, digest in digests.items():
            p = out / name
            if not p.is_file() or sha256_file(p) != digest:
                problems.append("artifact digest mismatch: " + name)
        for name in ("STATE.md", "HANDOFF.md", "environment.json",
                     "inventory.json", "checks.jsonl", "negative.jsonl",
                     "perf.jsonl", "plans.jsonl"):
            if name not in digests:
                problems.append("digest inventory missing file: " + name)
        checks = read_jsonl(out / "checks.jsonl")
        by_id = {}
        for c in checks:
            cid = c.get("id")
            if not cid or cid in by_id:
                problems.append("duplicate/invalid check id: %r" % cid)
                continue
            by_id[cid] = c
        for gate, ids in REQUIRED.items():
            for cid in ids:
                if cid not in by_id:
                    problems.append("required check missing: " + cid)
                elif by_id[cid].get("status") != "PASS":
                    problems.append("required check not PASS: %s=%r" %
                                    (cid, by_id[cid].get("status")))
        for c in checks:
            if c.get("mandatory") and c.get("status") not in ("PASS",):
                if c.get("id") not in ():
                    problems.append("mandatory check not PASS: %s=%r" %
                                    (c.get("id"), c.get("status")))
        gates = summary.get("gates") or {}
        for gate in ("R0", "RA", "RB", "RC", "RX", "RV"):
            expected = "PASS"
            rows = [c for c in checks if c.get("gate") == gate]
            if not rows:
                recomputed = "NOT_RUN"
            elif any(c.get("status") == "FAIL" for c in rows):
                recomputed = "FAIL"
            elif any(c.get("status") == "BLOCKED" for c in rows):
                recomputed = "BLOCKED"
            else:
                recomputed = "PASS"
            if gates.get(gate) != recomputed:
                problems.append("summary gate %s mismatch: %r != %r" %
                                (gate, gates.get(gate), recomputed))
            if recomputed != "PASS":
                problems.append("gate not PASS: %s=%s" % (gate, recomputed))
        required_count = sum(len(v) for v in REQUIRED.values())
        if summary.get("required_check_count") != required_count:
            problems.append("summary required check count mismatch")
        record_counts = summary.get("record_counts") or {}
        expected_counts = {
            "checks": len(checks),
            "negative": len(read_jsonl(out / "negative.jsonl")),
            "perf": len(read_jsonl(out / "perf.jsonl")),
            "plans": len(read_jsonl(out / "plans.jsonl")),
        }
        for k, v in expected_counts.items():
            if record_counts.get(k) != v:
                problems.append("record_counts %s mismatch" % k)
        # no absolute workspace/root paths in persisted evidence
        forbidden = [str(ROOT), str(Path.home().resolve())]
        for name in digests:
            p = out / name
            if not p.is_file():
                continue
            text = p.read_text(encoding="utf8", errors="replace")
            for needle in forbidden:
                if needle and needle in text:
                    problems.append("absolute path leaked in " + name)
                    break
        if not require_selftests:
            # Selftest baseline is written before V rows exist; do not let
            # missing selftest rows mask semantic mutations.
            skip = {"RV-verify-negative-24", "RV-verify-recompute"}
            problems = [p for p in problems
                        if not any("required check missing: " + cid in p
                                   for cid in skip)]
    except Exception as exc:
        problems.append("common verification failure: %s: %s" %
                        (type(exc).__name__, exc))
    return problems


def _verify_rv_artifacts(out: Path, require_selftests: bool = True) -> List[str]:
    problems: List[str] = []
    try:
        neg = read_jsonl(out / "negative.jsonl")
        if not neg:
            return ["negative.jsonl empty"]
        ids = [r.get("id") for r in neg]
        if len(ids) != len(set(ids)):
            problems.append("negative.jsonl duplicate ids")
        groups = Counter(r.get("group") for r in neg)
        # Old 26 tamper checks + 16 G0 mutations are preserved in the merged
        # negative ledger (they are also checked through the legacy run).
        for i in range(1, 27):
            tid = "T%02d" % i
            row = next((r for r in neg if r.get("id") == tid), None)
            if row is None or not row.get("rejected"):
                problems.append("legacy tamper self-test missing/not rejected: " + tid)
        legacy_g0 = [r for r in neg if r.get("gate") == "G0" or
                     str(r.get("id", "")).startswith("G0")]
        if len(legacy_g0) < 16 or any(not r.get("rejected") for r in legacy_g0):
            problems.append("legacy G0 negative rows incomplete")
        min_groups = {"A": 12, "B": 6, "C": 6}
        if require_selftests:
            min_groups["S"] = 6
        for g, minimum in min_groups.items():
            rows = [r for r in neg if r.get("group") == g]
            if len(rows) < minimum or any(not r.get("rejected") for r in rows):
                problems.append("negative group %s incomplete/not rejected" % g)
            if any(not r.get("expected_reason") or not r.get("observed_reason")
                   for r in rows):
                problems.append("negative group %s lacks reason" % g)
        rv_rows = [r for r in neg if r.get("group") == "RV" or
                   (str(r.get("id", "")).startswith("V") and
                    len(str(r.get("id", ""))) == 3)]
        if require_selftests:
            if len(rv_rows) < 24 or any(not r.get("rejected") for r in rv_rows):
                problems.append("RV verify selftests <24 or not all rejected")
            if not {r.get("id") for r in rv_rows} >= {
                    "V%02d" % i for i in range(1, 25)}:
                problems.append("RV selftest ids V01..V24 incomplete")
        # inventory cross-check
        inv = read_json(out / "inventory.json")
        files = inv.get("files") or {}
        if not files:
            problems.append("inventory files empty")
        else:
            drift = [rel for rel, digest in files.items()
                     if not (ROOT / rel).is_file() or sha256_file(ROOT / rel) != digest]
            if drift:
                problems.append("inventory drift: %r" % drift[:5])
        # STATE/HANDOFF must be concise and not carry old missing baseline list
        state = (out / "STATE.md").read_text(encoding="utf8", errors="replace")
        if len(state) > 200000:
            problems.append("STATE.md unreasonably large")
        if "baseline_missing" in state and "baseline_missing=[]" not in state:
            problems.append("STATE.md retains baseline failure list")
    except Exception as exc:
        problems.append("RV verification failure: %s: %s" %
                        (type(exc).__name__, exc))
    return problems


def _verify_b_artifacts(out: Path, frozen_dir: Path) -> List[str]:
    try:
        from scripts import backend_r3_b_gate
        return backend_r3_b_gate.verify_b_artifacts(out, frozen_dir)
    except Exception as exc:
        return ["B verifier failed: %s: %s" % (type(exc).__name__, exc)]


def _verify_c_artifacts(out: Path, frozen_dir: Path) -> List[str]:
    try:
        from scripts import backend_r3_c_gate
        return backend_r3_c_gate.verify_c_artifacts(out, frozen_dir)
    except Exception as exc:
        return ["C verifier failed: %s: %s" % (type(exc).__name__, exc)]


def _verify_cross_artifacts(out: Path, frozen_dir: Path) -> List[str]:
    problems = []
    try:
        cases = read_jsonl(out / "cross" / "cases.jsonl")
        results = read_jsonl(out / "cross" / "results.jsonl")
        if len(cases) < 10:
            problems.append("cross cases < 10")
        if len(results) != len(cases):
            problems.append("cross results do not cover cases")
        if any(not r.get("ok") for r in results):
            problems.append("cross results have failures")
        for lang in ("csharp", "javascript"):
            rows = [r for r in results if r.get("language") == lang]
            if len(rows) < 5:
                problems.append("cross results language <5: " + lang)
            if sum(1 for r in rows if "local_damage" in (r.get("checked") or [])) < 2:
                problems.append("cross local-damage cases <2: " + lang)
    except Exception as exc:
        problems.append("cross artifacts invalid: %s: %s" %
                        (type(exc).__name__, exc))
    return problems


def verify_output(input_dir: Path, frozen_dir: Path,
                  legacy_dir: Optional[Path] = None,
                  reference_dir: Optional[Path] = None,
                  *, require_selftests: bool = True) -> List[str]:
    """Independently recompute the R3 verdict from raw records.

    Never calls the product engine; only standard parsing and stored raw
    records/frozen manifests are inspected.
    """
    out = Path(input_dir)
    frozen = Path(frozen_dir)
    problems: List[str] = []
    problems.extend(_verify_frozen(frozen))
    problems.extend(_verify_common(out, frozen, require_selftests))
    if legacy_dir is not None:
        problems.extend(_verify_legacy(legacy_dir))
    if reference_dir is not None:
        problems.extend(_verify_reference(reference_dir, frozen))
    problems.extend(_verify_a_artifacts(out, frozen))
    problems.extend(_verify_b_artifacts(out, frozen))
    problems.extend(_verify_c_artifacts(out, frozen))
    problems.extend(_verify_cross_artifacts(out, frozen))
    try:
        from scripts import backend_r3_rx as rx
        rx_verifier = getattr(rx, "verify_rx_artifacts", None)
        if rx_verifier is not None:
            problems.extend(rx_verifier(out, frozen, legacy_dir, reference_dir))
        else:
            problems.append("RX verifier unavailable")
    except Exception as exc:
        problems.append("RX verifier failed: %s: %s" %
                        (type(exc).__name__, exc))
    problems.extend(_verify_rv_artifacts(out, require_selftests))
    # Deduplicate preserving order.
    return list(dict.fromkeys(problems))


if __name__ == "__main__":
    raise SystemExit(main())
