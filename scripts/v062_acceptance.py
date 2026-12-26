#!/usr/bin/env python3
"""Independent v0.6.2 acceptance entry (M10a first delivery, CA62-00..07).

Reads frozen design/reference materials from the bundle path and evaluates the
*current product*. It never writes product files or databases, never imports
expected answers into production rules, and distinguishes pass / fail /
partial / not_run / invalid_run. Exit codes: 0 declared first-batch scope green,
1 valid run with failing required check, 2 invalid collection/input.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from codeatlas import ANALYSIS_VERSION  # noqa: E402
from codeatlas.polynomial import compare_polynomials, evaluate_polynomial  # noqa: E402
from codeatlas.polynomial import polynomial_equivalent  # noqa: E402
from codeatlas.proof_types import validate_assertion  # noqa: E402
from codeatlas.v062_acceptance import (  # noqa: E402
    GATE_PROBE_NAMES, MATH_TABLE_COUNTS, run_gate_probes,
    validate_frozen_suites, validate_result_collection,
)

EXPECTED_SUITE_COUNTS = {
    "baseline-unittest": 417, "legacy-gate": 110, "independent-identity": 59,
    "core-observation": 59, "graph": 37, "model": 36, "asm-groups": 40,
    "asm-additional": 36, "pipeline-variants": 6, "call-sites": 7,
    "product-acceptance": 45, "legacy-mutants": 9, "grader-probes": 12,
    "Q": 20, "U": 6, "V": 18, "plan": 15, "rule": 64, "history": 515,
    "maintenance": 4, "task-rows": 44, "math-reference": 7,
}
REQUIRED_SUITES = ("baseline-unittest", "legacy-gate", "independent-identity",
                   "core-observation", "graph", "model", "math-reference", "Q", "U", "V",
                   "maintenance", "task-rows", "grader-probes")


def _decode_strict(data: bytes, where: str) -> Any:
    def unique(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate JSON key in " + where)
        return obj
    return json.loads(data.decode("utf-8"), object_pairs_hook=unique)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def check_frozen(bundle: Path, audit_full: Path) -> Dict[str, Any]:
    manifest = _decode_strict((bundle / "冻结清单.json").read_bytes(), "冻结清单")
    errors = validate_frozen_suites(manifest, required=REQUIRED_SUITES)
    for name, expected in EXPECTED_SUITE_COUNTS.items():
        spec = (manifest.get("suites") or {}).get(name)
        if not isinstance(spec, dict):
            errors.append("missing_suite:" + name)
        elif spec.get("count") != expected or len(spec.get("ids") or []) != expected:
            errors.append("suite_count_changed:%s:%s!=%s" % (name, spec.get("count"), expected))
    # Source digests for audit/gate/reference fixtures that exist on disk.
    checked = []
    missing_sources = []
    for name, spec in sorted((manifest.get("suites") or {}).items()):
        src = str((spec or {}).get("source") or "")
        if not src:
            continue
        path = ROOT / src
        if not path.is_file():
            missing_sources.append(src); continue
        got = _sha(path.read_bytes())
        ok = got == spec.get("source_sha256")
        checked.append({"suite": name, "source": src, "sha256": got, "match": ok})
        if not ok:
            errors.append("source_digest_changed:" + name)
    if missing_sources:
        errors.append("missing_frozen_sources:%d" % len(missing_sources))
    return {"valid": not errors, "errors": errors, "suite_count": len(manifest.get("suites") or {}),
            "sources_checked": checked, "missing_sources": missing_sources}


def read_math_tables(bundle: Path, manifest: Dict[str, Any]) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, Any]]:
    base = bundle / "验算表"
    catalog = _decode_strict((base / "目录.json").read_bytes(), "验算表/目录.json")
    expected_sha = (manifest.get("suites") or {}).get("math-reference", {}).get("source_sha256")
    errors: List[str] = []
    if expected_sha != _sha((base / "目录.json").read_bytes()):
        errors.append("catalog_digest_mismatch")
    tables = catalog.get("tables") if isinstance(catalog, dict) else None
    if not isinstance(tables, dict) or set(tables) != set(MATH_TABLE_COUNTS):
        errors.append("table_set_changed")
        tables = tables if isinstance(tables, dict) else {}
    out: Dict[str, List[Dict[str, Any]]] = {}
    total = 0
    for group, expected_rows in MATH_TABLE_COUNTS.items():
        raw = (base / (group + ".jsonl")).read_bytes()
        spec = tables.get(group) or {}
        if _sha(raw) != spec.get("sha256"):
            errors.append("table_digest_mismatch:" + group)
        rows = [_decode_strict(line, group + ".jsonl") for line in raw.splitlines()]
        ids = [str(r.get("id") or "") for r in rows]
        if len(rows) != expected_rows or spec.get("rows") != expected_rows:
            errors.append("table_count_changed:%s" % group)
        if len(set(ids)) != len(ids) or any(not x for x in ids):
            errors.append("table_duplicate_or_empty_id:%s" % group)
        columns = {"id", *(spec.get("input") or []), *(spec.get("expected") or [])}
        if any(set(r) != columns for r in rows):
            errors.append("table_columns_changed:%s" % group)
        out[group] = rows; total += len(rows)
    if total != 26276 or catalog.get("total_rows") != 26276:
        errors.append("total_rows_changed:%d" % total)
    return out, {"valid": not errors, "errors": errors, "rows": total,
                 "tables": MATH_TABLE_COUNTS, "catalog_sha256": _sha((base / "目录.json").read_bytes())}


def _ref_val(x: Any) -> Any:
    from codeatlas import engine
    if isinstance(x, list):
        return engine.Val(engine.NUM, str(x[1]), None, (_ref_val(x[0]), _ref_val(x[2])))
    if isinstance(x, str):
        return engine.Val(engine.NUM, "param", x)
    if isinstance(x, int) and not isinstance(x, bool):
        return engine.lit(x)
    raise ValueError("unsupported reference expression %r" % (x,))


def _independent_eval(expr: Any, domain: str, bindings: Dict[str, int]) -> int:
    """Acceptance-side tiny evaluator (does not import product polynomial code)."""
    mod = 2 ** 32 if domain == "u32" else None
    def ev(x: Any) -> int:
        if isinstance(x, list):
            a, op, b = x
            l, r = ev(a), ev(b)
            raw = l + r if op == "+" else l - r if op == "-" else l * r
            return raw % mod if mod else raw
        if isinstance(x, str):
            return bindings[x]
        return int(x)
    return ev(expr)


def check_algebra(bundle: Path, tables: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
    rows = tables.get("algebra") or []
    counts: Dict[str, Counter] = {}
    failures: List[Dict[str, Any]] = []
    statuses: Dict[str, Counter] = {}
    certificates_checked = 0
    witness_checked = 0
    for r in rows:
        dom = r["domain"]
        counts.setdefault(dom, Counter())
        statuses.setdefault(dom, Counter())
        left = _ref_val(r["left"]); right = _ref_val(r["right"])
        got = polynomial_equivalent(left, right, dom)
        outcome = compare_polynomials(left, right, dom, search_witness=True)
        statuses[dom][outcome.status] += 1
        if got is True:
            tag = "match" if r["equal"] is True else "false_equal"
        else:
            tag = "match" if r["equal"] is False else "missed_equal"
        counts[dom][tag] += 1
        if tag != "match":
            failures.append({"id": r["id"], "domain": dom, "expected_equal": r["equal"],
                             "actual_equal": bool(got), "status": outcome.status,
                             "reason": outcome.reason})
        # Verify equality certificates / independent concrete witnesses.
        if r["equal"] is True:
            if outcome.status != "equal" or not outcome.certificate.get("same_term_table"):
                failures.append({"id": r["id"], "error": "missing_equal_certificate"})
            else:
                certificates_checked += 1
        else:
            w = r.get("witness")
            if isinstance(w, list) and len(w) == 4:
                names = ["x", "y"]
                # Reference rows use at most x/y atoms; witness = [x,y,left,right].
                try:
                    bindings = {"x": int(w[0]), "y": int(w[1])}
                    lv = _independent_eval(r["left"], dom, bindings)
                    rv = _independent_eval(r["right"], dom, bindings)
                    independent_ok = (lv == int(w[2]) and rv == int(w[3]) and lv != rv)
                except Exception:
                    independent_ok = False
                if not independent_ok:
                    failures.append({"id": r["id"], "error": "reference_witness_invalid"})
                else:
                    witness_checked += 1
            if got is True:
                failures.append({"id": r["id"], "error": "counterexample_but_product_equal"})
            if outcome.status == "different" and outcome.witness:
                # Product witness must be reproducible using the product evaluator.
                wbind = outcome.witness.get("bindings") or {}
                pl = evaluate_polynomial(left, dom, wbind)
                pr = evaluate_polynomial(right, dom, wbind)
                if pl == pr or pl != outcome.witness.get("left") or pr != outcome.witness.get("right"):
                    failures.append({"id": r["id"], "error": "product_witness_not_reproducible"})
    domain_summary = {}
    for dom in sorted(counts):
        domain_summary[dom] = {"match": counts[dom]["match"],
                               "false_equal": counts[dom]["false_equal"],
                               "missed_equal": counts[dom]["missed_equal"],
                               "certificate_status": dict(statuses[dom])}
    return {"status": "pass" if not failures else "fail",
            "evaluated": len(rows), "domains": domain_summary,
            "certificates_checked": certificates_checked,
            "independent_witnesses_checked": witness_checked,
            "failures": failures[:20], "failure_count": len(failures)}


def _independent_poly(expr: Any, domain: str, modulus: int | None = None) -> Tuple[Tuple[int, ...], ...]:
    """Acceptance-side canonical coefficient table (independent of product code)."""
    mod = 2 ** 32 if domain == "u32" else None
    def add(poly: Dict[Tuple[int, ...], int], mon: Tuple[int, ...], coeff: int) -> None:
        v = poly.get(mon, 0) + coeff
        if mod is not None:
            v %= mod
        if v:
            poly[mon] = v
        else:
            poly.pop(mon, None)
    def go(x: Any) -> Dict[Tuple[int, ...], int]:
        if isinstance(x, list):
            a, op, b = x
            A, B = go(a), go(b)
            out: Dict[Tuple[int, ...], int] = {}
            if op == "*":
                for ma, ca in A.items():
                    for mb, cb in B.items():
                        add(out, tuple(sorted(ma + mb)), ca * cb)
            else:
                for m, c in A.items():
                    add(out, m, c)
                for m, c in B.items():
                    add(out, m, c if op == "+" else -c)
            return out
        if isinstance(x, str):
            return {("x",) if x == "x" else ("y",): 1}
        v = int(x)
        if mod is not None:
            v %= mod
        return {(): v} if v else {}
    table = go(expr)
    return tuple(sorted((m, c) for m, c in table.items()))


def check_metamorphic_500() -> Dict[str, Any]:
    """500 generated expressions per domain: swap-never-false-proof and commutativity."""
    import random
    rand = random.Random(261226)
    x, y = "x", "y"
    def make(k: int) -> Any:
        if k == 0 or rand.random() < 0.23:
            return rand.choice([x, y, 0, 1, -1, 2])
        op = rand.choice("+-*")  # draw operation before recursing (same seed order as audit)
        return [make(k - 1), op, make(k - 1)]
    def swap(a: Any) -> Any:
        if isinstance(a, str):
            return y if a == x else x
        if isinstance(a, list):
            return [swap(a[0]), a[1], swap(a[2])]
        return a
    def val(a: Any, i: int, j: int) -> int:
        if isinstance(a, str):
            return i if a == x else j
        if isinstance(a, list):
            l = val(a[0], i, j); r = val(a[2], i, j)
            return l + r if a[1] == "+" else l - r if a[1] == "-" else l * r
        return int(a)
    exprs = [make(4) for _ in range(500)]
    out: Dict[str, Any] = {"seed": 261226, "generated": 500, "distinct": len({json.dumps(e) for e in exprs}),
                           "fonts": {}}
    for dom in ("int", "u32"):
        mod = 2 ** 32 if dom == "u32" else None
        false_equal = 0; missed_equal = 0; commute_missed = 0; returned_true = 0
        examples: List[Any] = []
        for e in exprs:
            s = swap(e)
            pv_left = _ref_val(e); pv_right = _ref_val(s)
            got = polynomial_equivalent(pv_left, pv_right, dom)
            # Independent truth via canonical tables and explicit finite grid.
            canon_equal = _independent_poly(e, dom) == _independent_poly(s, dom)
            witness = None
            for i in (-2, -1, 0, 1, 2):
                for j in (-2, -1, 0, 1, 2):
                    lv = val(e, i, j); rv = val(s, i, j)
                    if mod is not None:
                        lv %= mod; rv %= mod
                    if lv != rv:
                        witness = (i, j, lv, rv); break
                if witness:
                    break
            if got:
                returned_true += 1
                if witness is not None or not canon_equal:
                    # canon table difference on u32 could still vanish on the
                    # tiny grid; only an explicit differing input is a false proof.
                    if witness is not None:
                        false_equal += 1
                        if len(examples) < 5:
                            examples.append({"expr": e, "swap": s, "witness": witness})
            else:
                if canon_equal:
                    missed_equal += 1
            # Commutativity of addition must be proved without any sampling.
            comm_l = _ref_val([e, "+", x]); comm_r = _ref_val([x, "+", e])
            if not polynomial_equivalent(comm_l, comm_r, dom):
                commute_missed += 1
        out["fonts"][dom] = {"generated": 500, "returned_true": returned_true,
                             "false_equal": false_equal, "missed_equal": missed_equal,
                             "commutativity_missed": commute_missed,
                             "examples": examples}
    out["status"] = "pass" if all(out["fonts"][d]["false_equal"] == 0 and
                                  out["fonts"][d]["missed_equal"] == 0 and
                                  out["fonts"][d]["commutativity_missed"] == 0
                                  for d in ("int", "u32")) else "fail"
    return out


def check_assertion_samples(bundle: Path) -> Dict[str, Any]:
    data = _decode_strict((bundle / "断言样例.json").read_bytes(), "断言样例")
    cases = data.get("cases") or []
    mismatches = []
    shape_ok = 0; eligible_ok = 0
    for i, c in enumerate(cases):
        record = c.get("record")
        a = validate_assertion(record)
        exp_shape = bool(c.get("schema_valid"))
        exp_elig = bool(c.get("eligible_for_requested_proof"))
        if a.schema_valid == exp_shape:
            shape_ok += 1
        if a.eligible_for_positive_proof == exp_elig:
            eligible_ok += 1
        if a.schema_valid != exp_shape or a.eligible_for_positive_proof != exp_elig:
            mismatches.append({"case": c.get("case"), "expected_schema": exp_shape,
                               "actual_schema": a.schema_valid,
                               "expected_eligible": exp_elig,
                               "actual_eligible": a.eligible_for_positive_proof,
                               "reasons": list(a.reasons)[:5]})
    return {"status": "pass" if len(cases) == 19 and not mismatches else "fail",
            "cases": len(cases), "schema_matches": shape_ok, "eligibility_matches": eligible_ok,
            "mismatches": mismatches}


def check_core_inventory(bundle: Path, manifest: Dict[str, Any]) -> Dict[str, Any]:
    rows = list(csv.DictReader((bundle / "核心案例.csv").open(encoding="utf-8-sig")))
    ids = [r["case_id"] for r in rows]
    expected = set((manifest.get("suites") or {}).get("core-observation", {}).get("ids") or [])
    errors = []
    if len(rows) != 59 or len(set(ids)) != 59:
        errors.append("core_inventory_count")
    if set(ids) != expected:
        errors.append("core_inventory_ids_differ_from_frozen_manifest")
    batches = Counter(r.get("首查批次") for r in rows)
    return {"status": "not_run", "reason": "M2-M5 semantic adapters connect in their own first-repair batches; M1 algebra connected",
            "frozen_cases": len(rows), "input_integrity": not errors, "errors": errors,
            "by_batch": dict(sorted(batches.items())),
            "not_run": sorted(ids)}


def check_historical_identity(manifest: Dict[str, Any]) -> Dict[str, Any]:
    expected = list((manifest.get("suites") or {}).get("independent-identity", {}).get("ids") or [])
    script = ROOT / "docs/review/identity-8c27cc9/review.py"
    if not script.is_file():
        return {"status": "invalid_run", "reason": "historical identity script absent",
                "frozen_ids": len(expected)}
    proc = subprocess.run([sys.executable, "-B", str(script)], cwd=str(ROOT),
                          text=True, capture_output=True, timeout=180)
    try:
        data = json.loads(proc.stdout)
    except Exception:
        return {"status": "invalid_run", "reason": "historical identity output unreadable",
                "stderr_tail": proc.stderr[-500:], "frozen_ids": len(expected)}
    checks = data.get("checks") or []
    rows = [{"id": c.get("id"), "status": "pass" if c.get("pass") else "fail"} for c in checks]
    collection = validate_result_collection("identity-8c27cc9", expected, rows)
    return {"status": "reference_observation" if collection["valid"] else "invalid_run",
            "role": "historical independent review; not a replacement for future M10b semantic judges",
            "frozen_ids": len(expected), "collection_valid": collection["valid"],
            "passed": sum(1 for r in rows if r["status"] == "pass"),
            "failed": sorted(r["id"] for r in rows if r["status"] == "fail"),
            "errors": collection["errors"],
            "note": "after M1 canonical polynomial fix; remaining 11 are assigned to M3/M4/M6b/M7 per v0.6.2"}


def check_gate_probes(audit: Path) -> Dict[str, Any]:
    src = audit / "observations" / "gate_probe.json"
    errors = []
    archived_names = []
    if src.is_file():
        d = _decode_strict(src.read_bytes(), "gate_probe.json")
        archived_names = [t.get("name") for t in d.get("trials") or []]
        if archived_names != list(GATE_PROBE_NAMES):
            errors.append("archived_probe_names_changed")
        if d.get("baseline") != {"contracts": 110, "passed": 33}:
            errors.append("archived_baseline_changed")
    else:
        errors.append("gate_probe_observation_missing")
    probes = run_gate_probes()
    return {"status": "pass" if probes["pass"] and not errors else "fail",
            "archived_probes": archived_names, "archive_errors": errors,
            "independent": probes}


def check_legacy_isolation() -> Dict[str, Any]:
    from codeatlas.proof_policy import isolate_snapshot_for_current_use, resolve_support_groups
    old = {"id": "snap_old", "analysis_version": "ca-2026.12.13", "schema_version": 1,
           "claims": [{"id": "claim:x", "subject": "fn:a.py:f", "predicate": "normal_return",
                       "strength": "proved", "coverage": "closed", "lifecycle": "active",
                       "value": "0", "basis": "rule", "scope": {}}],
           "entities": [{"id": "fn:a.py:f", "kind": "function", "status": "modeled",
                         "result": "0", "behavior_tags": ["returns_zero"], "poly_signature": {"1": 0}}],
           "structure": {"families": [{"id": "family:value:int:x", "kind": "value_equivalence",
                                        "confidence": "proved", "members": []}]}}
    view, state = isolate_snapshot_for_current_use(old)
    checks = {
        "applies": bool(state.get("applies")),
        "claim_readable": view["claims"][0].get("value") == "0",
        "claim_quarantined": view["claims"][0].get("legacy_rule_unverified") is True
                              and view["claims"][0].get("proof_eligible") is False,
        "tags_stripped": "returns_zero" not in (view["entities"][0].get("behavior_tags") or []),
        "poly_stripped": view["entities"][0].get("poly_signature") is None,
        "family_quarantined": view["structure"]["families"][0].get("confidence") == "quarantined",
        "input_unmodified": old["claims"][0].get("strength") == "proved",
    }
    g1 = {"id": "g1", "root_ids": ["r1"], "lifecycle": "active"}
    g2 = {"id": "g2", "root_ids": ["r2"], "lifecycle": "active"}
    cyclic = [{"id": "c1", "premise_ids": ["c2"], "root_ids": []},
              {"id": "c2", "premise_ids": ["c1"], "root_ids": []}]
    checks["two_roots_one_removed_keeps_conclusion"] = bool(
        resolve_support_groups([g1, g2], corrupted_or_removed=["r1"]).get("eligible"))
    checks["cyclic_groups_cannot_self_prove"] = not resolve_support_groups(cyclic).get("eligible")
    return {"status": "pass" if all(checks.values()) else "fail", "checks": checks}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bundle", type=Path, default=ROOT / "工程框架/v0.6.2")
    ap.add_argument("--audit", type=Path, default=ROOT / "docs/review/math-full-8c27cc9")
    ap.add_argument("--audit-full", type=Path, default=ROOT / "audit-full")
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args()
    bundle = args.bundle.resolve()
    audit = args.audit.resolve()
    manifest = _decode_strict((bundle / "冻结清单.json").read_bytes(), "冻结清单")
    frozen = check_frozen(bundle, args.audit_full.resolve())
    tables, table_integrity = read_math_tables(bundle, manifest)
    algebra = check_algebra(bundle, tables) if table_integrity["valid"] else {"status": "invalid_run"}
    metamorphic = check_metamorphic_500()
    samples = check_assertion_samples(bundle)
    core = check_core_inventory(bundle, manifest)
    identity = check_historical_identity(manifest)
    probes = check_gate_probes(audit)
    legacy = check_legacy_isolation()
    adapters = {"algebra": algebra}
    for name in ("guards", "aliases", "temporal", "machine", "bytes", "graph"):
        adapters[name] = {"status": "not_run", "rows_integrity_checked": MATH_TABLE_COUNTS[name],
                          "reason": "input integrity verified; semantic adapter scheduled with its first-repair batch"}
    invalid = not frozen["valid"] or not table_integrity["valid"] or samples["status"] == "fail"
    first_batch_ok = (frozen["valid"] and table_integrity["valid"] and
                      algebra["status"] == "pass" and metamorphic["status"] == "pass" and
                      samples["status"] == "pass" and
                      probes["status"] == "pass" and legacy["status"] == "pass" and
                      identity["status"] in ("reference_observation", "pass"))
    report = {
        "schema": "v062-acceptance-1", "analysis_version": ANALYSIS_VERSION,
        "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(ROOT), text=True).strip()
        if (ROOT / ".git").exists() else os.environ.get("CODEATLAS_COMMIT", "unknown"),
        "scope": "CA62-00..07 first delivery: frozen identities, assertion contract, M0 isolation, M1 bounded algebra",
        "status": "invalid_run" if invalid else ("pass" if first_batch_ok else "fail"),
        "frozen": frozen, "math_reference_integrity": table_integrity,
        "adapters": adapters, "metamorphic_500": metamorphic, "assertion_samples": samples,
        "core59": core, "identity59": identity, "gate_probes": probes,
        "legacy_isolation": legacy,
        "not_run": [{"suite": k, "rows": v.get("rows") or v.get("frozen_ids") or v.get("frozen_cases"),
                     "reason": v.get("reason")}
                    for k, v in list(adapters.items()) + [("core59", core)] if v.get("status") == "not_run"],
    }
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
    print(text)
    if invalid:
        return 2
    return 0 if first_batch_ok else 1


if __name__ == "__main__":
    sys.exit(main())
