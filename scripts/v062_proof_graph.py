#!/usr/bin/env python3
"""Run the product proof-dependency kernel on a finite input JSONL.

Only inputs are passed to the product kernel.  The independent checker in the
review/design bundle decides whether observations match; this script never
reads expected answers.
"""
from __future__ import annotations
import argparse, hashlib, json, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from codeatlas.proof_dependency import observe_dependency_rows

EXPECTED_INPUT_SHA = "fc3c65a3619226a3db2c75942fb50f38765ea27667a1eaae6730672e60e41707"

def strict_lines(raw: bytes, name: str):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate JSON key in " + name)
        return obj
    out = []
    for i, line in enumerate(raw.splitlines(), 1):
        if not line.strip():
            raise ValueError("%s row %d: empty line" % (name, i))
        out.append(json.loads(line.decode("utf-8"), object_pairs_hook=unique))
    return out

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", type=Path, required=True)
    ap.add_argument("--observed", type=Path, required=True)
    args = ap.parse_args()
    try:
        raw = args.input.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if args.input.name == "图输入.jsonl" and digest != EXPECTED_INPUT_SHA:
            raise ValueError("proof graph input digest differs from frozen input")
        rows = strict_lines(raw, args.input.name)
        observed = observe_dependency_rows(rows)
        args.observed.parent.mkdir(parents=True, exist_ok=True)
        args.observed.write_text("".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n" for row in observed),
                                 encoding="utf-8")
        summary = {"status": "observed", "input_rows": len(rows), "observed_rows": len(observed),
                   "input_sha256": digest,
                   "observed_sha256": hashlib.sha256(args.observed.read_bytes()).hexdigest(),
                   "kernel": "codeatlas.proof_dependency.settle_dependency_graph"}
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(json.dumps({"status": "invalid_run", "error": "%s: %s" % (type(exc).__name__, exc)},
                         ensure_ascii=False))
        return 2

if __name__ == "__main__":
    sys.exit(main())
