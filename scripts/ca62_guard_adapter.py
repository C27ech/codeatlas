#!/usr/bin/env python3
"""CA62-08 JSONL adapter: guard conditions in, compatibility/entailment out.

Usage:
  python3 -B scripts/ca62_guard_adapter.py \
      --input docs/review/r1-dedc9e3/guard-inputs.jsonl \
      --output /tmp/guards-observed.jsonl

Each output row has exactly ``id``, ``compatible``, ``left_implies_right``;
the last two are JSON booleans.  ``--explain`` optionally writes one diagnostic
record per row (outcome, vacuous/infeasible/unknown/over_budget status, model
counts, witnesses) so empty antecedents and unknown conditions remain
reportable without changing the three-key answer contract.

Input rows need a non-empty string ``id`` and ``left`` / ``right`` conditions.
A condition is a three-character ``*01`` pattern over a, b, c (the 729-row
input schema) or one of the extended forms documented in
``codeatlas/ca62_guards.py``.  Only the input path is read; IDs are copied
through and never used to look anything up.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from codeatlas.ca62_guards import (GuardInputError, analyze_pair, explain_record,
                                   public_row)


def _strict_object(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    obj: Dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key {key!r}")
        obj[key] = value
    return obj


def load_rows(path: str) -> List[Tuple[int, Dict[str, Any]]]:
    """Read answer-free JSONL rows as (line number, object), preserving order."""
    text = Path(path).read_text(encoding="utf-8")
    rows: List[Tuple[int, Dict[str, Any]]] = []
    seen = set()
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line, object_pairs_hook=_strict_object)
        except (json.JSONDecodeError, ValueError) as exc:
            raise GuardInputError(f"{path}:{lineno}: invalid JSON: {exc}") from exc
        if not isinstance(obj, dict):
            raise GuardInputError(f"{path}:{lineno}: each row must be a JSON object")
        row_id = obj.get("id")
        if not isinstance(row_id, str) or not row_id:
            raise GuardInputError(f"{path}:{lineno}: each row needs a non-empty string 'id'")
        if row_id in seen:
            raise GuardInputError(f"{path}:{lineno}: duplicate id {row_id!r}")
        seen.add(row_id)
        rows.append((lineno, obj))
    return rows


def _condition(row: Dict[str, Any], side: str) -> Any:
    """Missing/null condition means opaque unknown, never the empty conjunction."""
    if side not in row or row[side] is None:
        return {"op": "unknown"}
    return row[side]


def _serialize(records: List[Dict[str, Any]]) -> str:
    return "".join(
        json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        for record in records
    )


def main(argv: Any = None) -> int:
    parser = argparse.ArgumentParser(
        description="CA62-08 guard compatibility/entailment JSONL adapter")
    parser.add_argument("--input", required=True,
                        help="answer-free guard input JSONL")
    parser.add_argument("--output",
                        help="answer JSONL path (omit or '-' for stdout)")
    parser.add_argument("--explain",
                        help="optional diagnostics JSONL path (status, feasibility, witnesses)")
    args = parser.parse_args(argv)

    try:
        input_path = Path(args.input).resolve()
        file_targets = []
        for option, value in (("--output", args.output), ("--explain", args.explain)):
            if value and value != "-":
                target = Path(value).resolve()
                if target == input_path:
                    raise GuardInputError(f"{option} must not overwrite the input file")
                file_targets.append(target)
        if len(file_targets) == 2 and file_targets[0] == file_targets[1]:
            raise GuardInputError("--output and --explain must use different files")
        if args.explain == "-" and (not args.output or args.output == "-"):
            raise GuardInputError(
                "--explain '-' needs a file --output so the two streams do not mix")

        rows = load_rows(args.input)
        decisions = []
        for lineno, row in rows:
            try:
                decision = analyze_pair(_condition(row, "left"), _condition(row, "right"))
            except GuardInputError as exc:
                raise GuardInputError(
                    f"{args.input}:{lineno} (id {row['id']!r}): {exc}") from exc
            decisions.append((row["id"], decision))

        answer_text = _serialize(
            [public_row(row_id, decision) for row_id, decision in decisions])
        if not args.output or args.output == "-":
            sys.stdout.write(answer_text)
        else:
            Path(args.output).write_text(answer_text, encoding="utf-8")

        if args.explain:
            detail_text = _serialize(
                [explain_record(row_id, decision) for row_id, decision in decisions])
            if args.explain == "-":
                sys.stdout.write(detail_text)
            else:
                Path(args.explain).write_text(detail_text, encoding="utf-8")
    except (OSError, GuardInputError) as exc:
        print(f"ca62_guard_adapter: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
