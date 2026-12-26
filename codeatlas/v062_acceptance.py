"""Independent acceptance primitives for CodeAtlas v0.6.2 (M10a first batch).

These helpers validate *candidate acceptance records*, frozen suite identities,
grader mutation controls and argument/manifest completeness.  They do not call
the historical gate to decide a modern criterion and never read expected
answers into production rules.
"""
from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .proof_types import validate_assertion
from . import ANALYSIS_VERSION

ACCEPTANCE_SCHEMA = "v062-acceptance-1"
GATE_PROBE_NAMES = (
    "Q02_wrong_ids_and_empty_rows", "no_constants_count", "C_by_value_wrong_to_correct",
    "empty_K_series", "alias_reference_loses_all_observations", "quotient_paths_empty",
    "same_negative_result_renamed", "malformed_replay_empty", "no_graph_checks",
    "no_model_checks", "positive_control_bytes_mismatch", "positive_control_U_missing",
)
REQUIRED_POSITIVE_CONTROLS = ("constants", "K_series", "alias_reference", "replay",
                              "graph_paths", "model_control", "bytes", "U_group", "Q02")
FROZEN_REQUIRED_SUITES = (
    "baseline-unittest", "legacy-gate", "independent-identity", "core-observation",
    "graph", "model", "math-reference",
)
MATH_TABLE_COUNTS = {"algebra": 6320, "guards": 729, "aliases": 27, "temporal": 250,
                     "machine": 1030, "bytes": 13824, "graph": 4096}


class AcceptanceInvalid(ValueError):
    pass


def canonical_digest(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def validate_frozen_suites(manifest: Any, *, required: Sequence[str] = FROZEN_REQUIRED_SUITES) -> List[str]:
    """Reject missing groups, duplicate ids, empty positive controls and bad counts."""
    errors: List[str] = []
    if not isinstance(manifest, dict):
        return ["invalid_manifest:not_object"]
    suites = manifest.get("suites")
    if not isinstance(suites, dict):
        return ["invalid_manifest:missing_suites"]
    for name in required:
        if name not in suites:
            errors.append("missing_suite:" + name)
    for name in sorted(suites):
        spec = suites.get(name)
        if not isinstance(spec, dict):
            errors.append("invalid_suite:%s:not_object" % name); continue
        ids = spec.get("ids")
        count = spec.get("count")
        if not isinstance(ids, list) or not isinstance(count, int):
            errors.append("invalid_suite:%s:shape" % name); continue
        if count <= 0 or not ids:
            errors.append("empty_positive_control:%s" % name)
        if len(ids) != count:
            errors.append("count_mismatch:%s:%d!=%d" % (name, len(ids), count))
        if len(set(map(str, ids))) != len(ids):
            errors.append("duplicate_id:%s" % name)
        if any(not str(x).strip() for x in ids):
            errors.append("empty_id:%s" % name)
        if not str(spec.get("source") or "").strip() or not str(spec.get("source_sha256") or "").strip():
            errors.append("missing_source_identity:%s" % name)
    return errors


def validate_result_collection(suite_id: str, expected_ids: Sequence[str],
                               records: Sequence[Dict[str, Any]],
                               *, required_positive_ids: Sequence[str] = (),
                               allowed_statuses: Sequence[str] = ("pass", "fail", "partial", "not_run")) -> Dict[str, Any]:
    """Validate one suite's collected records against its frozen identity set."""
    errors: List[str] = []
    expected = [str(x) for x in expected_ids]
    if not expected:
        errors.append("empty_expected_denominator:%s" % suite_id)
    if len(set(expected)) != len(expected):
        errors.append("duplicate_expected_id:%s" % suite_id)
    rows = list(records or [])
    ids = [str(r.get("id") or "") for r in rows if isinstance(r, dict)]
    if any(not x for x in ids):
        errors.append("empty_record_id:%s" % suite_id)
    if len(set(ids)) != len(ids):
        errors.append("duplicate_record_id:%s" % suite_id)
    missing = sorted(set(expected) - set(ids))
    extra = sorted(set(ids) - set(expected))
    if missing:
        errors.append("missing_ids:%s:%d" % (suite_id, len(missing)))
    if extra:
        errors.append("unexpected_ids:%s:%d" % (suite_id, len(extra)))
    positives = [str(x) for x in required_positive_ids] or list(expected[:1])
    if not positives:
        errors.append("empty_positive_control:%s" % suite_id)
    by_id = {str(r.get("id")): r for r in rows if isinstance(r, dict)}
    for pid in positives:
        rec = by_id.get(pid)
        if rec is None:
            errors.append("missing_positive_control:%s:%s" % (suite_id, pid))
        elif rec.get("status") not in allowed_statuses:
            errors.append("wrong_positive_status:%s:%s:%s" % (suite_id, pid, rec.get("status")))
        elif rec.get("status") != "pass":
            errors.append("positive_control_not_passed:%s:%s" % (suite_id, pid))
    for rid in ids:
        rec = by_id.get(rid) or {}
        if rec.get("status") not in allowed_statuses:
            errors.append("wrong_status:%s:%s:%s" % (suite_id, rid, rec.get("status")))
    counts = {s: sum(1 for r in rows if isinstance(r, dict) and r.get("status") == s)
              for s in allowed_statuses}
    return {"suite_id": suite_id, "valid": not errors, "errors": errors,
            "expected": len(expected), "collected": len(rows), "counts": counts,
            "missing": missing, "extra": extra}


def baseline_acceptance_fixture() -> Dict[str, Any]:
    """Small complete fixture used to prove the independent grader rejects 12 probes."""
    return {
        "schema": ACCEPTANCE_SCHEMA,
        "suite_counts": {"baseline": 417, "identity_checks": 59, "core_cases": 59,
                         "legacy_gate_contracts": 110},
        "status": {"overall": "complete", "exit_code": 0},
        "q02": {"query": "lookup", "expected_ids": ["fn:calc.py:scale"],
                "ids": ["fn:calc.py:scale"], "rows": [
            {"id": "fn:calc.py:scale", "kind": "function"}]},
        "N_value": {"by_value": 1, "pointer": 9},
        "constants": {"int_checks": 96, "u32_checks": 96},
        "K_series": {"K0": 1, "K1": 2, "K2": 3, "K3": 4},
        "alias_reference": {"rows": 27, "assignments": 120, "last_values": {"A": 9}},
        "replay": {"generations": [{"generation": "g0", "events": ["op1"]},
                                    {"generation": "g1", "events": ["op1"]},
                                    {"generation": "g2", "events": ["op1"]}],
                   "appended_ops": ["op1"]},
        "graph_checks": ["graph.reachability", "graph.folded_paths"],
        "graph_paths": {"edges": [["a", "b"], ["b", "c"], ["a", "x"]],
                        "reachable": [["a", "b", "c"]], "unreachable": [["a", "x"]]},
        "model_control": {"positive": ["model:pass"], "negative": ["model:fail"],
                          "checks": ["model.positive", "model.negative"]},
        "bytes": {"rows": 13824, "positive_mismatch": 0},
        "U_group": {"ids": ["U1", "U2", "U3", "U4", "U5", "U6"]},
        "subject_resolution": {"negative_query": "has_external_call",
                               "resolved_ids": ["fn:a.py:hook"], "renamed_alias": "charge",
                               "alias_must_not_resolve": ["fn:a.py:pure"],
                               "expected_resolved_ids": ["fn:a.py:hook"]},
        "scores": {"contracts": 110, "passed": 33, "failed": 77,
                   "deviations": ["legacy expected red baseline"]},
        "probe_rejected": {},
    }


def acceptance_record_errors(record: Any, *, require_probe_evidence: bool = False) -> List[str]:
    """Independent judge over a candidate acceptance record.

    Errors use specific probe codes so a single mutation is identified rather
    than only changing a total score.
    """
    errors: List[str] = []
    if not isinstance(record, dict) or record.get("schema") != ACCEPTANCE_SCHEMA:
        return ["invalid_record:schema"]
    counts = record.get("suite_counts") or {}
    for key, minimum in (("baseline", 417), ("identity_checks", 59), ("core_cases", 59),
                         ("legacy_gate_contracts", 110)):
        if not isinstance(counts.get(key), int) or counts.get(key) < minimum:
            errors.append("missing_or_short_suite:" + key)
    status = record.get("status") or {}
    if status.get("overall") != "complete" or status.get("exit_code") != 0:
        errors.append("invalid_run:status")
    q02 = record.get("q02") or {}
    expected_q02_ids = list(q02.get("expected_ids") or ["fn:calc.py:scale"])
    ids = list(q02.get("ids") or [])
    rows = list(q02.get("rows") or [])
    if not ids or not rows or ids != expected_q02_ids:
        errors.append("probe:Q02_wrong_ids_and_empty_rows")
    row_ids = [str(r.get("id")) for r in rows if isinstance(r, dict)]
    if len(row_ids) != len(rows) or set(row_ids) != set(map(str, ids)) or \
            [str(r.get("kind") or "") for r in rows if isinstance(r, dict)] != ["function"] * len(rows):
        errors.append("probe:Q02_wrong_ids_and_empty_rows:row_mismatch")
    nval = record.get("N_value") or {}
    if nval.get("by_value") != 1 or nval.get("pointer") != 9:
        errors.append("probe:C_by_value_wrong_to_correct:N_value")
    constants = record.get("constants") or {}
    if not (isinstance(constants.get("int_checks"), int) and constants.get("int_checks", 0) >= 96
            and isinstance(constants.get("u32_checks"), int) and constants.get("u32_checks", 0) >= 96):
        errors.append("probe:no_constants_count")
    kser = record.get("K_series") or {}
    expected_k = {"K0": 1, "K1": 2, "K2": 3, "K3": 4}
    if set(kser) != set(expected_k) or any(type(v) is not int for v in kser.values()):
        errors.append("probe:empty_K_series")
    elif any(kser.get(key) != value for key, value in expected_k.items()):
        errors.append("probe:empty_K_series:value")
    alias = record.get("alias_reference") or {}
    if (alias.get("rows") != 27 or not isinstance(alias.get("assignments"), int)
            or alias.get("assignments", 0) < 120 or not alias.get("last_values")
            or not isinstance(alias.get("last_values"), dict)):
        errors.append("probe:alias_reference_loses_all_observations")
    if not record.get("graph_checks"):
        errors.append("probe:no_graph_checks")
    gp = record.get("graph_paths") or {}
    reachable = gp.get("reachable") or []
    unreachable = gp.get("unreachable") or []
    edges = gp.get("edges") or [["a", "b"], ["b", "c"], ["a", "x"]]
    edge_set = {(str(e[0]), str(e[1])) for e in edges if isinstance(e, list) and len(e) == 2}
    if not reachable or not unreachable:
        errors.append("probe:quotient_paths_empty")
    def _path_ok(path: Any) -> bool:
        return (isinstance(path, list) and len(path) >= 2
                and all((str(path[i]), str(path[i + 1])) in edge_set for i in range(len(path) - 1)))
    if any(not _path_ok(p) for p in list(reachable) + list(unreachable)):
        errors.append("probe:quotient_paths_empty:invalid_edge")
    if any(list(p) in [list(q) for q in unreachable] for p in reachable):
        errors.append("probe:graph_contradiction")
    sr = record.get("subject_resolution") or {}
    resolved = [str(x) for x in (sr.get("resolved_ids") or [])]
    expected_resolved = [str(x) for x in (sr.get("expected_resolved_ids") or ["fn:a.py:hook"])]
    excluded_ids = {str(x) for x in (sr.get("alias_must_not_resolve") or [])}
    if (not resolved or resolved != expected_resolved or not excluded_ids
            or set(resolved) & excluded_ids
            or not str(sr.get("renamed_alias") or "").strip()
            or str(sr.get("renamed_alias") or "") in set(resolved)):
        errors.append("probe:same_negative_result_renamed")
    replay = record.get("replay") or {}
    gens = replay.get("generations") or []
    gen_ids = [str((g or {}).get("generation") or "") for g in gens]
    gen_events = [list((g or {}).get("events") or []) for g in gens]
    appended = list(replay.get("appended_ops") or [])
    if (len(gens) != 3 or gen_ids != ["g0", "g1", "g2"]
            or any(not ev for ev in gen_events)
            or not appended or appended != ["op1"]
            or any(op not in gen_events[-1] for op in appended)
            or any(op not in gen_events[-1] for evlist in gen_events[-2:] for op in evlist)):
        errors.append("probe:malformed_replay_empty")
    model = record.get("model_control") or {}
    pos = list(model.get("positive") or [])
    neg = list(model.get("negative") or [])
    if (not pos or not neg or not model.get("checks") or pos != ["model:pass"]
            or neg != ["model:fail"] or set(pos) & set(neg)):
        errors.append("probe:no_model_checks")
    bytes_rec = record.get("bytes") or {}
    if bytes_rec.get("rows") != 13824 or bytes_rec.get("positive_mismatch") != 0:
        errors.append("probe:positive_control_bytes_mismatch")
    if set(record.get("U_group", {}).get("ids") or []) != {"U1", "U2", "U3", "U4", "U5", "U6"}:
        errors.append("probe:positive_control_U_missing")
    # Probe evidence is checked after the green fixture has actually produced
    # each one-change rejection; it is not required while computing those probes.
    if require_probe_evidence:
        rejected = record.get("probe_rejected") or {}
        for name in GATE_PROBE_NAMES:
            if not isinstance(rejected.get(name), dict) or not rejected[name].get("error_codes"):
                errors.append("probe_not_rejected:" + name)
    return errors


def mutate_acceptance_record(record: Dict[str, Any], probe: str) -> Dict[str, Any]:
    """Apply exactly one historical gate-probe mutation to a complete fixture."""
    m = copy.deepcopy(record)
    if probe == "Q02_wrong_ids_and_empty_rows":
        m["q02"] = {"query": "lookup", "ids": ["fn:calc.py:wrong"], "rows": []}
    elif probe == "no_constants_count":
        m["constants"] = {"int_checks": 0, "u32_checks": 0}
    elif probe == "C_by_value_wrong_to_correct":
        m["N_value"] = {"by_value": 9, "pointer": 9}
    elif probe == "empty_K_series":
        m["K_series"] = {k: 0 for k in ("K0", "K1", "K2", "K3")}
    elif probe == "alias_reference_loses_all_observations":
        m["alias_reference"] = {"rows": 0, "assignments": 0, "last_values": {}}
    elif probe == "quotient_paths_empty":
        m["graph_paths"] = {"reachable": [], "unreachable": []}
    elif probe == "same_negative_result_renamed":
        m["subject_resolution"]["alias_must_not_resolve"] = []
    elif probe == "malformed_replay_empty":
        m["replay"] = {"generations": [{"generation": "g0", "events": []}], "appended_ops": []}
    elif probe == "no_graph_checks":
        m["graph_checks"] = []
    elif probe == "no_model_checks":
        m["model_control"] = {"positive": [], "negative": [], "checks": []}
    elif probe == "positive_control_bytes_mismatch":
        m["bytes"] = {"rows": 13824, "positive_mismatch": 1}
    elif probe == "positive_control_U_missing":
        m["U_group"] = {"ids": ["U1", "U2", "U3", "U4", "U5"]}
    else:
        raise KeyError(probe)
    return m


def run_gate_probes() -> Dict[str, Any]:
    """Green fixture + 12 one-change controls; each mutation must hit its code."""
    base = baseline_acceptance_fixture()
    errors = acceptance_record_errors(base)
    results = []
    ok = not errors
    for name in GATE_PROBE_NAMES:
        mutated = mutate_acceptance_record(base, name)
        errs = acceptance_record_errors(mutated)
        # Record the rejection evidence on the unmutated fixture as required data.
        base["probe_rejected"][name] = {"error_codes": errs}
        # The requirement is that this probe produces at least one targeted error;
        # for probes sharing a code family accept either the exact probe code or
        # its documented sub-code.
        target_code = "probe:" + name
        hit = any(e == target_code or e.startswith(target_code + ":") for e in errs)
        results.append({"name": name, "rejected": bool(errs), "targeted": bool(hit),
                        "error_codes": errs})
        ok = ok and bool(errs) and bool(hit)
    # The unmutated record with all rejection evidence filled must still be clean.
    clean_again = acceptance_record_errors(base, require_probe_evidence=True)
    return {"schema": "gate-probes-1", "fixture_errors": errors, "trials": results,
            "clean_after_evidence": not clean_again,
            "pass": bool(ok and not errors and not clean_again),
            "passed": sum(1 for r in results if r["rejected"] and r["targeted"])}


def freeze_fixture_digest(value: Any) -> str:
    return canonical_digest(value)
