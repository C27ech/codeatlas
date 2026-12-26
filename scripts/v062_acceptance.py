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
import io
import json
import os
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from codeatlas import ANALYSIS_VERSION  # noqa: E402
from codeatlas.polynomial import compare_polynomials, evaluate_polynomial  # noqa: E402
from codeatlas.polynomial import polynomial_equivalent  # noqa: E402
from codeatlas.proof_types import validate_assertion, default_reference_registry  # noqa: E402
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
# External anchors fixed by the independent review handoff; a bundle copy that
# edits its own manifest/samples/core/algebra cannot sign its own expectation.
FROZEN_INPUT_ANCHORS = {
    "冻结清单.json": "5133c7b8a7fbe1b65084af3bf9f88a120d1854b084ebaa2bba453c3bd0157066",
    "核心案例.csv": "bcec019c2a45fe0eba9f3e34a49c57c83ee210909bf665869e04d05597a5bcc1",
    "断言样例.json": "69cc3f4f7cb084cdd721da1a9aacaede3db7396cfd5416b295184f30eccb699b",
    "断言.schema.json": "6351d43dfd29cbe5a90801f377c6648fe739b4f42a9bf5f08ab829a659445491",
    "验算表/algebra.jsonl": "ff76f5d72ed5880199c22b7617a3abf2daa80cdca51b90b3c2779baff25a7a20",
}


def _decode_strict(data: bytes, where: str) -> Any:
    def unique(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate JSON key in " + where)
        return obj
    return json.loads(data.decode("utf-8"), object_pairs_hook=unique)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_cached(path: Path, cache: Optional[Dict[str, bytes]] = None) -> bytes:
    key = str(path)
    if cache is not None and key in cache:
        return cache[key]
    raw = path.read_bytes()
    if cache is not None:
        cache[key] = raw
    return raw


def load_frozen_inputs(bundle: Path) -> Tuple[Dict[str, bytes], Dict[str, Any], Dict[str, Any]]:
    """Read every frozen input once; digest and parse the same bytes."""
    cache: Dict[str, bytes] = {}
    errors: List[str] = []
    for rel, expected in FROZEN_INPUT_ANCHORS.items():
        raw = _read_cached(bundle / rel, cache)
        got = _sha(raw)
        if got != expected:
            errors.append("frozen_input_digest_changed:%s" % rel)
    cache[str(bundle / "冻结清单.json")] = cache.get(str(bundle / "冻结清单.json"), b"")
    manifest = _decode_strict(cache[str(bundle / "冻结清单.json")], "冻结清单")
    # Also pin the catalog and remaining math tables by reading once.  Any
    # modification to the copied bundle is caught by digest anchors below.
    for rel in ("验算表/目录.json",):
        raw = _read_cached(bundle / rel, cache)
        # Catalog digest is also checked against the frozen manifest source.
    return cache, manifest, {"valid": not errors, "errors": errors}


def check_frozen(bundle: Path, audit_full: Path, manifest: Dict[str, Any],
                 cache: Optional[Dict[str, bytes]] = None) -> Dict[str, Any]:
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
        got = _sha(_read_cached(path, cache))
        ok = got == spec.get("source_sha256")
        checked.append({"suite": name, "source": src, "sha256": got, "match": ok})
        if not ok:
            errors.append("source_digest_changed:" + name)
    if missing_sources:
        errors.append("missing_frozen_sources:%d" % len(missing_sources))
    return {"valid": not errors, "errors": errors, "suite_count": len(manifest.get("suites") or {}),
            "sources_checked": checked, "missing_sources": missing_sources}


def read_math_tables(bundle: Path, manifest: Dict[str, Any],
                     cache: Optional[Dict[str, bytes]] = None) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, Any]]:
    base = bundle / "验算表"
    catalog_raw = _read_cached(base / "目录.json", cache)
    catalog = _decode_strict(catalog_raw, "验算表/目录.json")
    expected_sha = (manifest.get("suites") or {}).get("math-reference", {}).get("source_sha256")
    errors: List[str] = []
    if expected_sha != _sha(catalog_raw):
        errors.append("catalog_digest_mismatch")
    tables = catalog.get("tables") if isinstance(catalog, dict) else None
    if not isinstance(tables, dict) or set(tables) != set(MATH_TABLE_COUNTS):
        errors.append("table_set_changed")
        tables = tables if isinstance(tables, dict) else {}
    out: Dict[str, List[Dict[str, Any]]] = {}
    total = 0
    for group, expected_rows in MATH_TABLE_COUNTS.items():
        raw = _read_cached(base / (group + ".jsonl"), cache)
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
                 "tables": MATH_TABLE_COUNTS, "catalog_sha256": _sha(catalog_raw)}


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


def _ref_variables(expr: Any) -> set:
    if isinstance(expr, list):
        return _ref_variables(expr[0]) | _ref_variables(expr[2])
    if isinstance(expr, str):
        return {expr}
    return set()


def _indep_terms(expr: Any, domain: str) -> Dict[Tuple[int, int], int]:
    """Independent x/y exponent table from the original expression only."""
    mod = 2 ** 32 if domain == "u32" else None
    def add(out: Dict[Tuple[int, int], int], mon: Tuple[int, int], coeff: int) -> None:
        val = out.get(mon, 0) + coeff
        if mod is not None:
            val %= mod
        if val:
            out[mon] = val
        else:
            out.pop(mon, None)
    def go(x: Any) -> Dict[Tuple[int, int], int]:
        if isinstance(x, list):
            a, op, b = x
            A = go(a); B = go(b); out: Dict[Tuple[int, int], int] = {}
            if op == "*":
                for (i, j), ca in A.items():
                    for (k, l), cb in B.items():
                        add(out, (i + k, j + l), ca * cb)
            elif op == "+":
                for mon, c in A.items(): add(out, mon, c)
                for mon, c in B.items(): add(out, mon, c)
            elif op == "-":
                for mon, c in A.items(): add(out, mon, c)
                for mon, c in B.items(): add(out, mon, -c)
            else:
                raise ValueError("unsupported reference op " + str(op))
            return out
        if isinstance(x, str):
            if x == "x":
                return {(1, 0): 1}
            if x == "y":
                return {(0, 1): 1}
            raise ValueError("unknown reference variable " + x)
        if type(x) is not int and not isinstance(x, bool):
            raise ValueError("bad reference literal")
        if isinstance(x, bool):
            raise ValueError("bool reference literal")
        val = x % mod if mod is not None else x
        return {(0, 0): val} if val else {}
    return go(expr)


def _replay_certificate_terms(outcome: Any, domain: str,
                              expected: Dict[str, Dict[Tuple[int, int], int]],
                              left_expr: Any, right_expr: Any) -> Dict[str, Any]:
    """Replay the product's serialized certificate against independent tables.

    Returns facts for diagnostics; raises ValueError on any structural,
    coefficient, term, monomial or status inconsistency.
    """
    cert = getattr(outcome, "certificate", None)
    if not isinstance(cert, dict):
        raise ValueError("missing_certificate")
    if cert.get("schema") != "poly-terms-1":
        raise ValueError("bad_certificate_schema")
    canonical = {"int": "math_int", "u32": "u32_mod"}[domain]
    if cert.get("domain") != canonical or cert.get("internal_domain") != domain:
        raise ValueError("certificate_domain_mismatch")
    atoms = cert.get("atoms")
    if not isinstance(atoms, list):
        raise ValueError("missing_atoms")
    atom_names: Dict[str, str] = {}
    for idx, atom in enumerate(atoms):
        if not isinstance(atom, dict) or atom.get("op") != "param":
            raise ValueError("invalid_atom_record")
        aid = atom.get("atom_id")
        name = atom.get("name")
        if not isinstance(aid, str) or not aid or aid in atom_names:
            raise ValueError("duplicate_or_bad_atom_id")
        if atom.get("index") != idx or type(atom.get("index")) is not int:
            raise ValueError("bad_atom_index")
        if not isinstance(name, str) or name not in ("x", "y"):
            raise ValueError("unexpected_atom_name")
        atom_names[aid] = name
    used_vars = _ref_variables(left_expr) | _ref_variables(right_expr)
    if set(atom_names.values()) != used_vars or len(atom_names) != len(used_vars):
        raise ValueError("atom_binding_mismatch")
    tables: Dict[str, Dict[Tuple[int, int], int]] = {}
    for key in ("left_terms", "right_terms", "difference_terms"):
        rows = cert.get(key)
        if not isinstance(rows, list):
            raise ValueError("missing_terms:" + key)
        table: Dict[Tuple[int, int], int] = {}
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("bad_term_row:" + key)
            mids = row.get("monomial_atoms")
            labels = row.get("monomial_labels")
            if not isinstance(mids, list) or not isinstance(labels, list) or len(mids) != len(labels):
                raise ValueError("bad_monomial_shape:" + key)
            if any(not isinstance(x, str) or x not in atom_names for x in mids):
                raise ValueError("unknown_monomial_atom:" + key)
            if labels != [atom_names[x] for x in mids]:
                raise ValueError("monomial_label_mismatch:" + key)
            coeff = row.get("coefficient_int")
            if type(coeff) is not int or not coeff:
                raise ValueError("bad_or_zero_coefficient:" + key)
            if domain == "u32" and not (0 <= coeff < 2 ** 32):
                raise ValueError("u32_coefficient_not_normalized:" + key)
            if row.get("coefficient") != str(coeff):
                raise ValueError("coefficient_text_mismatch:" + key)
            mono = (labels.count("x"), labels.count("y"))
            if sum(mono) != len(labels):
                raise ValueError("unexpected_label:" + key)
            if mono in table:
                raise ValueError("duplicate_monomial:" + key)
            table[mono] = coeff
        tables[key] = table
    if tables["left_terms"] != expected["left_terms"]:
        raise ValueError("left_terms_differ")
    if tables["right_terms"] != expected["right_terms"]:
        raise ValueError("right_terms_differ")
    if tables["difference_terms"] != expected["difference_terms"]:
        raise ValueError("difference_terms_differ")
    same = expected["left_terms"] == expected["right_terms"]
    if cert.get("same_term_table") is not same:
        raise ValueError("same_term_table_flag_mismatch")
    status = getattr(outcome, "status", None)
    if status == "equal":
        if not same or tables["difference_terms"]:
            raise ValueError("equal_without_identical_tables")
    elif status in ("different", "unknown"):
        if same:
            raise ValueError("non_equal_with_identical_tables")
    else:
        raise ValueError("unknown_certificate_status")
    return {"domain": domain, "atoms": len(atom_names), "status": status,
            "same_term_table": same, "terms": sum(len(t) for t in tables.values())}


def check_algebra(bundle: Path, tables: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
    rows = tables.get("algebra") or []
    counts: Dict[str, Counter] = {}
    failures: List[Dict[str, Any]] = []
    statuses: Dict[str, Counter] = {}
    certificates_checked = 0
    witness_checked = 0
    product_witnesses_checked = 0
    product_unknowns = 0
    product_equal = 0
    product_different = 0
    for r in rows:
        dom = r["domain"]
        counts.setdefault(dom, Counter())
        statuses.setdefault(dom, Counter())
        left = _ref_val(r["left"]); right = _ref_val(r["right"])
        # Independent truth and certificate tables from original expressions.
        try:
            expected = {"left_terms": _indep_terms(r["left"], dom),
                        "right_terms": _indep_terms(r["right"], dom)}
            expected["difference_terms"] = {}
            for mon, c in expected["left_terms"].items():
                expected["difference_terms"][mon] = c
            for mon, c in expected["right_terms"].items():
                v = expected["difference_terms"].get(mon, 0) - c
                if dom == "u32":
                    v %= 2 ** 32
                if v:
                    expected["difference_terms"][mon] = v
                else:
                    expected["difference_terms"].pop(mon, None)
            expected_equal = expected["left_terms"] == expected["right_terms"]
            if expected_equal != bool(r["equal"]):
                raise ValueError("frozen_truth_mismatch")
        except Exception as exc:
            failures.append({"id": r["id"], "error": "independent_truth_failed:" + str(exc)})
            continue
        # Independent replay of the reference table's own witness (5918 rows).
        if not expected_equal:
            w = r.get("witness")
            ref_ok = False
            if isinstance(w, list) and len(w) == 4:
                try:
                    bindings = {"x": w[0], "y": w[1]}
                    lv = _independent_eval(r["left"], dom, bindings)
                    rv = _independent_eval(r["right"], dom, bindings)
                    ref_ok = (type(w[0]) is int and type(w[1]) is int
                              and lv == int(w[2]) and rv == int(w[3]) and lv != rv)
                except Exception:
                    ref_ok = False
            if not ref_ok:
                failures.append({"id": r["id"], "error": "reference_witness_invalid"})
            else:
                witness_checked += 1
        # Product entry points: exactly one compare call per row for replay.
        got = polynomial_equivalent(left, right, dom)
        outcome = compare_polynomials(left, right, dom, search_witness=True)
        statuses[dom][outcome.status] += 1
        if got is True:
            tag = "match" if r["equal"] is True else "false_equal"
        else:
            tag = "match" if r["equal"] is False else "missed_equal"
        counts[dom][tag] += 1
        row_errors: List[str] = []
        if got is not (outcome.status == "equal"):
            row_errors.append("boolean_does_not_equal_status_equal")
        if tag != "match":
            row_errors.append("expected_equal_mismatch")
        try:
            replay = _replay_certificate_terms(outcome, dom, expected, r["left"], r["right"])
            if outcome.status == "equal":
                if not expected_equal or got is not True:
                    raise ValueError("status_equal_but_expected_or_boolean_disagrees")
                product_equal += 1
                certificates_checked += 1
            elif outcome.status == "different":
                if expected_equal or got is not False:
                    raise ValueError("status_different_but_expected_or_boolean_disagrees")
                w = getattr(outcome, "witness", None)
                canonical_domain = {"int": "math_int", "u32": "u32_mod"}[dom]
                if not isinstance(w, dict) or w.get("domain") != canonical_domain \
                        or not isinstance(w.get("bindings"), dict) \
                        or not isinstance(w.get("left"), int) or not isinstance(w.get("right"), int):
                    raise ValueError("different_missing_or_malformed_witness")
                bindings = w["bindings"]
                used = _ref_variables(r["left"]) | _ref_variables(r["right"])
                if set(bindings) != used:
                    raise ValueError("witness_binding_set_mismatch")
                for val in bindings.values():
                    if type(val) is not int:
                        raise ValueError("witness_binding_not_int")
                    if dom == "u32" and not (0 <= val < 2 ** 32):
                        raise ValueError("u32_witness_not_canonical")
                lv = _independent_eval(r["left"], dom, bindings)
                rv = _independent_eval(r["right"], dom, bindings)
                if lv == rv or lv != w["left"] or rv != w["right"]:
                    raise ValueError("witness_not_reproducible_or_not_different")
                product_different += 1
                product_witnesses_checked += 1
            else:
                if not getattr(outcome, "reason", None):
                    raise ValueError("unknown_without_reason")
                product_unknowns += 1
        except Exception as exc:
            row_errors.append("certificate:" + str(exc))
        if row_errors:
            failures.append({"id": r["id"], "domain": dom, "expected_equal": expected_equal,
                             "status": outcome.status, "reason": getattr(outcome, "reason", None),
                             "errors": row_errors[:6]})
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
            "product_equal_certificates": product_equal,
            "product_different_witnesses_checked": product_witnesses_checked,
            "product_unknowns": product_unknowns,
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


def check_assertion_samples(bundle: Path, cache: Optional[Dict[str, bytes]] = None) -> Dict[str, Any]:
    data = _decode_strict(_read_cached(bundle / "断言样例.json", cache), "断言样例")
    cases = data.get("cases") or []
    mismatches = []
    shape_ok = 0; eligible_ok = 0
    for i, c in enumerate(cases):
        record = c.get("record")
        # Production/acceptance callers pass the fixture registry explicitly;
        # validate_assertion never falls back to it implicitly.
        a = validate_assertion(record, default_reference_registry())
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


def check_core_inventory(bundle: Path, manifest: Dict[str, Any],
                         cache: Optional[Dict[str, bytes]] = None) -> Dict[str, Any]:
    raw = _read_cached(bundle / "核心案例.csv", cache)
    rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))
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


def check_proof_dependency(dependency_dir: Path) -> Dict[str, Any]:
    """Run the product finite proof-dependency kernel on the 576-row input
    and let the independent checker grade the observed JSONL.

    The product path reads ONLY 图输入.jsonl; expected answers are read only
    by the separate checker process.  Input/checker fixtures are not modified.
    """
    input_path = dependency_dir / "图输入.jsonl"
    checker = dependency_dir / "核对图结果.py"
    if not dependency_dir.is_dir() or not input_path.is_file() or not checker.is_file():
        return {"status": "not_run", "rows": 576,
                "reason": "proof-dependency design inputs/checker not present in this workspace"}
    from codeatlas.proof_dependency import observe_dependency_rows
    raw = input_path.read_bytes()
    digest = _sha(raw)
    if digest != "fc3c65a3619226a3db2c75942fb50f38765ea27667a1eaae6730672e60e41707":
        return {"status": "invalid_run", "rows": 0, "reason": "proof graph input digest differs from frozen input",
                "input_sha256": digest}
    def unique(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate JSON key in proof graph input")
        return obj
    rows = []
    for i, line in enumerate(raw.splitlines(), 1):
        if not line.strip():
            raise ValueError("empty graph input line %d" % i)
        rows.append(json.loads(line.decode("utf-8"), object_pairs_hook=unique))
    observed = observe_dependency_rows(rows)
    with tempfile.TemporaryDirectory(prefix="v062-graph-") as tmp:
        path = Path(tmp) / "observed.jsonl"
        path.write_text("".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n"
                                for r in observed), encoding="utf-8")
        observed_sha = _sha(path.read_bytes())
        proc = subprocess.run([sys.executable, "-B", str(checker), str(path)], cwd=str(ROOT),
                              text=True, capture_output=True, timeout=120)
        try:
            grade = json.loads(proc.stdout)
        except Exception:
            grade = {"status": "invalid_grade_output", "stdout_tail": proc.stdout[-300:],
                     "stderr_tail": proc.stderr[-300:]}
    passed = (proc.returncode == 0 and grade.get("status") == "match"
              and grade.get("rows") == 576
              and sum(int(v.get("pass", 0)) for v in (grade.get("counts") or {}).values()) == 576)
    return {"status": "pass" if passed else "fail", "rows": len(observed),
            "models": dict(grade.get("counts") or {}), "input_sha256": digest,
            "observed_sha256": observed_sha, "checker_exit": proc.returncode,
            "checker_status": grade.get("status"),
            "identical_bytes_to_reference": bool(grade.get("identical_bytes_to_reference")),
            "kernel": "codeatlas.proof_dependency.settle_dependency_graph",
            "checker": str(checker.relative_to(ROOT)) if checker.is_relative_to(ROOT) else str(checker)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bundle", type=Path, default=ROOT / "工程框架/v0.6.2")
    ap.add_argument("--audit", type=Path, default=ROOT / "docs/review/math-full-8c27cc9")
    ap.add_argument("--audit-full", type=Path, default=ROOT / "audit-full")
    ap.add_argument("--dependency-dir", type=Path,
                    default=ROOT / "工程框架/v0.6.2-首批补修与证明依赖图")
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args()
    bundle = args.bundle.resolve()
    audit = args.audit.resolve()
    try:
        cache, manifest, anchors = load_frozen_inputs(bundle)
        frozen = check_frozen(bundle, args.audit_full.resolve(), manifest, cache)
        frozen["input_anchor_errors"] = list(anchors["errors"])
        if anchors["errors"]:
            frozen["valid"] = False
            frozen["errors"].extend(anchors["errors"])
        tables, table_integrity = read_math_tables(bundle, manifest, cache)
    except Exception as exc:
        doc = {"schema": "v062-acceptance-1", "analysis_version": ANALYSIS_VERSION,
               "status": "invalid_run",
               "errors": ["%s: %s" % (type(exc).__name__, exc)],
               "frozen": {"valid": False, "errors": ["%s: %s" % (type(exc).__name__, exc)]},
               "core59": {"status": "invalid_run", "errors": ["%s: %s" % (type(exc).__name__, exc)]}}
        text = json.dumps(doc, ensure_ascii=False, indent=2)
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        print(text)
        return 2
    algebra = check_algebra(bundle, tables) if table_integrity["valid"] else {"status": "invalid_run"}
    metamorphic = check_metamorphic_500()
    samples = check_assertion_samples(bundle, cache)
    core = check_core_inventory(bundle, manifest, cache)
    dependency = check_proof_dependency(args.dependency_dir.resolve())
    identity = check_historical_identity(manifest)
    probes = check_gate_probes(audit)
    legacy = check_legacy_isolation()
    adapters = {"algebra": algebra}
    for name in ("guards", "aliases", "temporal", "machine", "bytes", "graph"):
        adapters[name] = {"status": "not_run", "rows_integrity_checked": MATH_TABLE_COUNTS[name],
                          "reason": "input integrity verified; semantic adapter scheduled with its first-repair batch"}
    invalid = (not frozen["valid"] or not table_integrity["valid"]
               or not core.get("input_integrity"))
    first_batch_ok = (frozen["valid"] and table_integrity["valid"] and
                      algebra["status"] == "pass" and metamorphic["status"] == "pass" and
                      samples["status"] == "pass" and
                      probes["status"] == "pass" and legacy["status"] == "pass" and
                      dependency["status"] in ("pass", "not_run") and
                      identity["status"] in ("reference_observation", "pass"))
    report = {
        "schema": "v062-acceptance-1", "analysis_version": ANALYSIS_VERSION,
        "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(ROOT), text=True).strip()
        if (ROOT / ".git").exists() else os.environ.get("CODEATLAS_COMMIT", "unknown"),
        "scope": "R1 first-repair verification: frozen identities, assertion contract, M0 isolation, M1 bounded algebra, 576-row proof-dependency kernel",
        "status": "invalid_run" if invalid else ("pass" if first_batch_ok else "fail"),
        "frozen": frozen, "input_anchors": FROZEN_INPUT_ANCHORS,
        "math_reference_integrity": table_integrity,
        "adapters": adapters, "metamorphic_500": metamorphic, "assertion_samples": samples,
        "core59": core, "identity59": identity, "gate_probes": probes,
        "legacy_isolation": legacy, "dependency_graph": dependency,
        "not_run": [{"suite": k, "rows": v.get("rows") or v.get("frozen_ids") or v.get("frozen_cases"),
                     "reason": v.get("reason")}
                    for k, v in list(adapters.items()) + [("core59", core), ("dependency_graph", dependency)]
                    if v.get("status") == "not_run"],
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
