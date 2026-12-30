#!/usr/bin/env python3
"""One-command R3 final verifier wrapper.

Runs the unchanged legacy G0–G5 suite, the candidate historical replay and
check_delta, the R3 all gate and its independent verify, preserving every raw
log in the requested new output directory.  Exits non-zero if any hard step
fails; it never overwrites an existing evidence directory.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
R3 = ROOT / "research" / "DS_BACKEND_R3_388f870"


def run_step(name: str, cmd, *, out_dir: Path, timeout: float) -> dict:
    log_path = out_dir / (name + ".log")
    started = time.perf_counter()
    try:
        proc = subprocess.run([str(x) for x in cmd], cwd=str(ROOT),
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, timeout=timeout)
        rc = proc.returncode
        text = proc.stdout or ""
        timed_out = False
    except subprocess.TimeoutExpired as exc:
        rc = None
        text = exc.stdout.decode("utf8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        timed_out = True
    log_path.write_text(text + "\nEXIT_CODE=%s\n" % rc, encoding="utf8")
    row = {"step": name, "command": " ".join(str(x) for x in cmd),
           "returncode": rc, "timed_out": timed_out,
           "seconds": round(time.perf_counter() - started, 3),
           "log": log_path.name}
    print("[%s] %s (exit=%s, %.1fs)" %
          ("PASS" if rc == 0 and not timed_out else "FAIL", name, rc, row["seconds"]),
          flush=True)
    return row


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--work-dir", type=Path, required=True)
    ap.add_argument("--base", type=Path, required=True)
    ap.add_argument("--frozen", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--keep-going", action="store_true",
                    help="continue independent steps after a failure")
    ap.add_argument("--suite-timeout", type=float, default=1800)
    ap.add_argument("--legacy-timeout", type=float, default=7200)
    ap.add_argument("--r3-timeout", type=float, default=21600)
    args = ap.parse_args(argv)
    work = args.work_dir.resolve()
    base = args.base.resolve()
    frozen = args.frozen.resolve()
    out = args.out.resolve()
    if not work.is_dir():
        print("missing work dir", work, file=sys.stderr)
        return 2
    for p, name in ((base, "base runtime"), (frozen, "frozen inputs")):
        if not p.is_dir():
            print("missing %s: %s" % (name, p), file=sys.stderr)
            return 2
    if out.exists():
        print("refusing to overwrite existing evidence directory: %s" % out,
              file=sys.stderr)
        return 2
    out.mkdir(parents=True)
    legacy = out / "legacy"
    reference = out / "reference"
    r3_out = out / "r3"
    steps = []
    failed = False
    py = sys.executable

    def step(name, cmd, timeout):
        nonlocal failed
        row = run_step(name, cmd, out_dir=out, timeout=timeout)
        steps.append(row)
        if row["returncode"] != 0 or row["timed_out"]:
            failed = True
        return row

    row = step("suite-q", [py, "-B", "-m", "unittest", "discover", "-s", "tests", "-q"],
               args.suite_timeout)
    if failed and not args.keep_going:
        _write_summary(out, steps, False)
        return 1
    row = step("legacy-all", [py, "-B", "scripts/check_backend.py", "--gate", "all",
                              "--work-dir", str(work), "--out", str(legacy)],
               args.legacy_timeout)
    if row["returncode"] == 0 and not row["timed_out"]:
        step("legacy-verify", [py, "-B", "scripts/check_backend.py", "--gate", "verify",
                               "--input", str(legacy)], 1200)
    if failed and not args.keep_going:
        _write_summary(out, steps, False)
        return 1
    step("reference-replay", [py, "-B", str(R3 / "probe.py"), "--work-dir", str(work),
                              "--candidate", "--replay", str(reference),
                              "--suite-log", str(legacy / "suite.log")], 1800)
    if failed and not args.keep_going:
        _write_summary(out, steps, False)
        return 1
    rc = step("ra-compat", [py, "-B", str(R3 / "check_delta.py"),
                            "--input", str(reference)], 300)
    # check_delta writes JSON to stdout; capture its stdout in a stable file.
    raw = (out / "ra-compat.log").read_text(encoding="utf8")
    payload = raw.rsplit("\nEXIT_CODE=", 1)[0]
    (out / "ra-compat.json").write_text(payload + "\n", encoding="utf8")
    if (out / "ra-compat.json").stat().st_size and rc["returncode"] != 0:
        failed = True
    if failed and not args.keep_going:
        _write_summary(out, steps, False)
        return 1
    step("r3-all", [py, "-B", "scripts/check_backend_r3.py", "--gate", "all",
                    "--work-dir", str(work), "--base", str(base),
                    "--frozen", str(frozen), "--legacy", str(legacy),
                    "--reference", str(reference), "--out", str(r3_out)],
         args.r3_timeout)
    if failed and not args.keep_going:
        _write_summary(out, steps, False)
        return 1
    row = step("r3-verify", [py, "-B", "scripts/check_backend_r3.py", "--gate", "verify",
                             "--input", str(r3_out), "--frozen", str(frozen),
                             "--legacy", str(legacy), "--reference", str(reference)],
               1800)
    if row["returncode"] == 0 and not row["timed_out"]:
        try:
            shutil.copyfile(out / "r3-verify.log", r3_out / "verify.log")
        except Exception:
            pass
    _write_summary(out, steps, not failed and row["returncode"] == 0)
    return 0 if (not failed and row["returncode"] == 0) else 1


def _write_summary(out: Path, steps, ok: bool) -> None:
    (out / "run-summary.json").write_text(json.dumps(
        {"ok": bool(ok), "steps": steps}, ensure_ascii=False, indent=2,
        sort_keys=True) + "\n", encoding="utf8")


if __name__ == "__main__":
    raise SystemExit(main())
