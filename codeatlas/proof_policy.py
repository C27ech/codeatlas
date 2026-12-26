"""Read-only proof eligibility and legacy-rule quarantine (v0.6.2 M0).

The stored snapshot is never rewritten.  Consumers that ask for current proof
facts receive a projected view in which risk-bearing legacy records stay
readable but carry ``legacy_rule_unverified``/``proof_eligible=false`` and can
no longer be presented as new proved claims, tags, equivalence families or
search proofs.  Independent current roots remain eligible.
"""
from __future__ import annotations

import copy
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from . import ANALYSIS_VERSION, RULES_VERSION
from .proof_types import resolve_independent_roots

LEGACY_RULE_UNVERIFIED = "legacy_rule_unverified"
LEGACY_UNKNOWN_BASIS = "legacy_unknown"


def _version_tuple(text: Any) -> Tuple[int, ...]:
    raw = str(text or "")
    if raw.startswith("ca-"):
        raw = raw[3:]
    parts: List[int] = []
    for piece in raw.replace("-", ".").split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        if digits:
            parts.append(int(digits))
    return tuple(parts)


def _older_or_equal(version: Any, ceiling: Any) -> bool:
    a, b = _version_tuple(version), _version_tuple(ceiling)
    if not a or not b:
        return False
    n = max(len(a), len(b))
    return a + (0,) * (n - len(a)) <= b + (0,) * (n - len(b))


# Registered risk windows.  The risk ids are stable so downstream can cache
# invalidation by (rule_id, risk_id) instead of by display title.
LEGACY_RISKS: List[Dict[str, Any]] = [
    {
        "risk_id": "legacy-risk:M1-polynomial-canonical-form",
        "rule_id": "rule:B06/B09", "versions": "<=ca-2026.12.13",
        "affected_domains": ["int", "u32", "math_int", "u32_mod"],
        "affected_predicates": ["normal_return", "return_scale", "strict_decrease",
                                "returns_double", "returns_zero", "returns_constant"],
        "affected_tags": ["returns_double", "returns_zero", "returns_constant", "returns_input",
                          "conditional_result", "pure_candidate"],
        "affected_derived": ["poly_signature", "structure.value_equivalence", "EQUIV_FOR",
                             "search.proved"],
        "reason": "旧判等分别给左右原子编号，且先判零后模归一；旧快照中的代数证明须按当前规范项表重建。",
    },
    {
        "risk_id": "legacy-risk:M2-boolean-guards",
        "rule_id": "rule:B08/B09", "versions": "<=ca-2026.12.13",
        "affected_domains": ["int", "u32"],
        "affected_predicates": ["normal_return", "strict_decrease", "return_scale"],
        "affected_tags": ["conditional_result"], "affected_derived": ["guards"],
        "reason": "旧布尔条件解析按字符拆条件且缺可行性交；旧快照条件支持不直接当新证明。",
    },
    {
        "risk_id": "legacy-risk:M3-python-builtins-scope",
        "rule_id": "rule:B03/B05/B07", "versions": "<=ca-2026.12.13",
        "affected_domains": ["int", "u32"],
        "affected_predicates": ["normal_return", "strict_decrease", "return_scale"],
        "affected_tags": ["returns_double", "returns_zero", "returns_constant"],
        "affected_derived": ["builtin_fold", "scope_resolution"],
        "reason": "旧前端 abs/双重否定/遮蔽与作用域折叠可改变返回值。",
    },
    {
        "risk_id": "legacy-risk:M4-state-provider",
        "rule_id": "rule:F02/F09", "versions": "<=ca-2026.12.13",
        "affected_domains": ["int", "u32"],
        "affected_predicates": ["strict_decrease", "normal_return"],
        "affected_tags": ["clamp_decrement", "strict_decrease"],
        "affected_derived": ["storage_evidence", "usage.storage_evidence", "packets.storage_evidence"],
        "reason": "旧状态提供者/时间基准与联合条件存在混用；旧证据可读但不得作为当前确定来源。",
    },
    {
        "risk_id": "legacy-risk:M5-machine-semantics",
        "rule_id": "rule:C01/C02", "versions": "<=ca-2026.12.13",
        "affected_domains": ["u32"],
        "affected_predicates": ["normal_return", "return_scale", "strict_decrease"],
        "affected_tags": ["assembly", "returns_double", "returns_constant"],
        "affected_derived": ["asm_value", "cmp_flags"],
        "reason": "旧机器比较/移位/部分写语义仅覆盖有限样例；旧汇编证明不得直接沿用。",
    },
]


def risk_is_current(risk: Dict[str, Any], analysis_version: Any) -> bool:
    ceiling = str(risk.get("versions") or "").replace("<=", "")
    return _older_or_equal(analysis_version, ceiling)


def active_legacy_risks(analysis_version: Any) -> List[Dict[str, Any]]:
    return [copy.deepcopy(r) for r in LEGACY_RISKS if risk_is_current(r, analysis_version)]


def _binding_fields_ok(snapshot: Dict[str, Any]) -> bool:
    binding = snapshot.get("proof_binding")
    graph = snapshot.get("proof_graph")
    if not isinstance(binding, dict) or not isinstance(graph, dict):
        return False
    if graph.get("schema") != "proof-graph-1":
        return False
    if not (
        str(binding.get("schema") or "") == "proof-binding-1"
        and str(binding.get("analysis_version") or "") == str(ANALYSIS_VERSION)
        and str(snapshot.get("analysis_version") or "") == str(ANALYSIS_VERSION)
        and str(binding.get("snapshot_id") or "") == str(snapshot.get("id") or "")
        and str(binding.get("input_digest") or "") == str(snapshot.get("source_hash") or "")
    ):
        return False
    from .proof_finalize import proof_graph_digest
    expected = str(binding.get("proof_graph_digest") or "")
    return bool(expected) and expected == proof_graph_digest(graph)


def _proof_validation_errors(snapshot: Dict[str, Any]) -> List[str]:
    marked = snapshot.get("proof_validation_errors")
    if isinstance(marked, list) and marked:
        return [str(x) for x in marked]
    try:
        from .proof_finalize import proof_snapshot_validation_errors
        return proof_snapshot_validation_errors(snapshot, deep=False)
    except Exception as exc:
        return ["quick_validation_exception:" + type(exc).__name__]


def _valid_current_binding(snapshot: Dict[str, Any]) -> bool:
    if not _binding_fields_ok(snapshot):
        return False
    return not _proof_validation_errors(snapshot)

def _looks_like_artifact_snapshot(snapshot: Dict[str, Any]) -> bool:
    return any(k in snapshot for k in ("preprocess", "storage_evidence", "inventory", "rebuild",
                                       "proof_binding"))


def legacy_state(snapshot: Any) -> Dict[str, Any]:
    """Return the fail-closed isolation decision for one stored snapshot.

    Current proof status requires BOTH the exact registered analysis version
    AND a matching proof-binding record (run/snapshot/input digest).  A stale
    version, a future/unknown version, a re-labelled old snapshot, a missing
    version on a full artifact, or a forged per-claim/self flag is never
    promoted: it is projected read-only with legacy rules quarantined.
    Minimal synthetic unit fixtures with no analysis version and no artifact
    envelope remain unprojected for backward test compatibility only.
    """
    if not isinstance(snapshot, dict):
        return {"applies": False, "risks": [], "reason": "not_a_snapshot",
                "analysis_version": None, "binding_valid": False}
    explicit = snapshot.get(LEGACY_RULE_UNVERIFIED)
    version = snapshot.get("analysis_version")
    binding_fields_ok = _binding_fields_ok(snapshot)
    validation_errors = _proof_validation_errors(snapshot) if binding_fields_ok else []
    binding_ok = bool(binding_fields_ok and not validation_errors)
    if binding_ok and not explicit:
        return {"applies": False, "risks": [],
                "reason": "current_version_and_proof_binding", "analysis_version": version,
                "binding_valid": True, "validation_errors": []}
    if explicit:
        risks = [copy.deepcopy(r) for r in LEGACY_RISKS]
        reason = "explicit_legacy_rule_unverified"
    elif version is None:
        if _looks_like_artifact_snapshot(snapshot) and not binding_ok:
            risks = [copy.deepcopy(r) for r in LEGACY_RISKS]
            reason = "missing_analysis_version_on_artifact"
        else:
            return {"applies": False, "risks": [], "reason": "unversioned_synthetic_fixture",
                    "analysis_version": None, "binding_valid": False}
    elif str(version) != str(ANALYSIS_VERSION):
        if _older_or_equal(version, ANALYSIS_VERSION):
            risks = active_legacy_risks(version) or [copy.deepcopy(r) for r in LEGACY_RISKS]
        else:
            # Future/unknown version: never current unless exact registered
            # version plus valid proof binding above.
            risks = [copy.deepcopy(r) for r in LEGACY_RISKS]
        reason = "analysis_version_mismatch:" + str(version)
    elif validation_errors:
        # Structurally present binding/graph/digest but forward content,
        # certificates, settlement or projection disagree: fail closed.
        risks = [copy.deepcopy(r) for r in LEGACY_RISKS]
        reason = "proof_validation_failed:" + str(validation_errors[0])
        for r in risks:
            r["reason"] = reason
    elif not binding_ok:
        # Same version string but no matching proof binding: a relabelled or
        # old-unmarked snapshot cannot self-validate by its top-level field.
        # Only genuinely unversioned minimal test fixtures are exempt above.
        risks = [copy.deepcopy(r) for r in LEGACY_RISKS]
        reason = "missing_or_invalid_proof_binding"
    else:
        risks = [copy.deepcopy(r) for r in LEGACY_RISKS]
        reason = "legacy"
    applies = bool(risks)
    return {
        "applies": applies,
        "risks": [
            {"risk_id": r["risk_id"], "rule_id": r.get("rule_id"),
             "affected_predicates": r.get("affected_predicates") or [],
             "affected_tags": r.get("affected_tags") or [],
             "affected_derived": r.get("affected_derived") or [],
             "reason": r.get("reason")}
            for r in risks
        ],
        "reason": reason,
        "analysis_version": version,
        "binding_valid": binding_ok,
        "validation_errors": validation_errors if isinstance(validation_errors, list) else [],
    }


def _project_claim(claim: Dict[str, Any], risks: List[Dict[str, Any]],
                   analysis_version: Any) -> Dict[str, Any]:
    out = copy.deepcopy(claim)
    affected = []
    for r in risks:
        affected.append(r["risk_id"])
    if not affected:
        affected.append("legacy-risk:unclassified")
    if "legacy_original_strength" not in out:
        out["legacy_original_strength"] = out.get("strength")
    if "legacy_original_lifecycle" not in out:
        out["legacy_original_lifecycle"] = out.get("lifecycle")
    out[LEGACY_RULE_UNVERIFIED] = True
    prior = [str(x) for x in (out.get("legacy_risk_ids") or [])]
    out["legacy_risk_ids"] = sorted(set(prior + affected))
    out["proof_eligible"] = False
    out["lifecycle"] = "quarantined"
    if "proof_decision" in out:
        if "legacy_original_proof_decision" not in out:
            out["legacy_original_proof_decision"] = out.get("proof_decision")
        out["proof_decision"] = "unknown"
    if "proof_gap" in out:
        out["legacy_original_proof_gap"] = out.get("proof_gap")
    if out.get("strength") in ("proved", "verified", "conditional", "unverified", None, ""):
        # "unknown" is the only token search normalizes without substring alias.
        out["strength"] = "unknown"
    out["coverage"] = "not_recorded"
    if not out.get("gaps"):
        out["gaps"] = ["legacy_rule_unverified"]
    return out

def isolate_snapshot_for_current_use(snapshot: Any) -> Tuple[Any, Dict[str, Any]]:
    """Project an old snapshot into a readable, non-propagating current view.

    Returns ``(view, isolation)``.  The input snapshot and stored database are
    not modified.  Current snapshots are returned unchanged.
    """
    state = legacy_state(snapshot)
    if not state["applies"]:
        return snapshot, state
    risks = [r for r in LEGACY_RISKS if any(x["risk_id"] == r["risk_id"] for x in state["risks"])]
    analysis_version = snapshot.get("analysis_version")
    view = dict(snapshot)  # shallow top-level; nested proof containers copied below
    # A legacy/quarantined view must not expose an active proof graph, its
    # settled decisions or summary as if they were current evidence.  Keep
    # only historical digests for audit; raw storage remains untouched.
    graph = snapshot.get("proof_graph")
    if isinstance(graph, dict):
        view["legacy_original_proof_graph_digest"] = graph.get("digest")
        view["legacy_original_proof_settlement"] = copy.deepcopy(graph.get("settlement"))
    view.pop("proof_graph", None)
    if isinstance(snapshot.get("proof_summary"), dict):
        view["proof_summary"] = {
            "schema": "proof-summary-legacy-isolation", "status": "quarantined",
            "reason": state.get("reason"),
            "proof_eligible": False,
            "note": "历史/校验失败视图：原证明图、判定与摘要仅为审计原文保留在 raw/历史字段，不得作为当前证明。",
        }
    view[LEGACY_RULE_UNVERIFIED] = True
    view["legacy_isolation"] = {
        "schema": "legacy-isolation-1", "risk_ids": [r["risk_id"] for r in risks],
        "analysis_version": analysis_version, "current_analysis_version": ANALYSIS_VERSION,
        "note": "旧库只读投影：原证据保留，风险规则派生不得作为当前证明；需按当前版本重建。",
    }
    # Claims: retain every original field historically, quarantine proof use.
    if isinstance(snapshot.get("claims"), list):
        view["claims"] = [_project_claim(c, risks, analysis_version)
                          if isinstance(c, dict) else c for c in snapshot.get("claims") or []]
    # Entities: strip proof tags/poly signatures from the current projection;
    # keep names/results/summaries readable for historical inspection.
    if isinstance(snapshot.get("entities"), list):
        ents: List[Any] = []
        for raw in snapshot.get("entities") or []:
            if not isinstance(raw, dict):
                ents.append(raw); continue
            e = copy.deepcopy(raw)
            if e.get("kind") == "function":
                if "legacy_original_behavior_tags" not in e:
                    e["legacy_original_behavior_tags"] = list(e.get("behavior_tags") or [])
                tags = [t for t in (e.get("behavior_tags") or [])
                        if t not in {"returns_double", "returns_zero", "returns_constant",
                                     "returns_input", "conditional_result", "pure_candidate",
                                     "strict_decrease", "clamp_decrement"}]
                e["behavior_tags"] = tags
                for _proof_key in ("proof_eligible", "proof_normal_return_assertion",
                                   "proof_factor_assertion", "proof_factor"):
                    if _proof_key in e:
                        e.setdefault("legacy_original_" + _proof_key, e.get(_proof_key))
                        e[_proof_key] = False if _proof_key == "proof_eligible" else None
                if e.get("poly_signature") and "legacy_original_poly_signature" not in e:
                    e["legacy_original_poly_signature"] = e.get("poly_signature")
                e["poly_signature"] = None
                # Keep historical values readable under legacy_original_* but do
                # not let old result expressions feed new numeric proof search.
                for _orig in ("result", "summary", "status", "normal_return"):
                    if _orig in e and ("legacy_original_" + _orig) not in e:
                        e["legacy_original_" + _orig] = e.get(_orig)
                e["result"] = None
                e["normal_return"] = None
                e["status"] = "legacy_unverified"
                if e.get("summary") and not str(e.get("summary")).startswith("[历史投影"):
                    e["summary"] = "[历史投影，需按当前规则重建] " + str(e.get("summary"))
                e[LEGACY_RULE_UNVERIFIED] = True
                e["proof_eligible"] = False
            ents.append(e)
        view["entities"] = ents
    # Relations: keep topology; quarantine proved equivalence/certainty links.
    if isinstance(snapshot.get("relations"), list):
        rels: List[Any] = []
        for raw in snapshot.get("relations") or []:
            if not isinstance(raw, dict):
                rels.append(raw); continue
            r = copy.deepcopy(raw)
            if r.get("type") in ("EQUIV_FOR", "SIMILAR_TO") or str(r.get("certainty")) in ("proved", "verified"):
                if r.get("type") == "EQUIV_FOR":
                    if "legacy_original_certainty" not in r:
                        r["legacy_original_certainty"] = r.get("certainty")
                    r["certainty"] = "quarantined"
                    r[LEGACY_RULE_UNVERIFIED] = True
                    r["proof_eligible"] = False
            rels.append(r)
        view["relations"] = rels
    # Structure projection: retain readable family shape, never proved current.
    if isinstance(snapshot.get("structure"), dict):
        st = copy.deepcopy(snapshot["structure"])
        for fam in st.get("families") or []:
            if not isinstance(fam, dict):
                continue
            if fam.get("kind") == "value_equivalence" or fam.get("confidence") == "proved":
                if "legacy_original_confidence" not in fam:
                    fam["legacy_original_confidence"] = fam.get("confidence")
                fam["confidence"] = "quarantined"
                fam[LEGACY_RULE_UNVERIFIED] = True
                fam["proof_eligible"] = False
                if not str(fam.get("shared_summary") or "").startswith("旧版数值等价族已被隔离"):
                    fam["shared_summary"] = ("旧版数值等价族已被隔离：不得作为当前证明；" +
                                             str(fam.get("shared_summary") or ""))
        view["structure"] = st
    # Preprocess copies (if any): do not let old proof/check projections look current.
    if isinstance(snapshot.get("preprocess"), dict):
        prep = copy.deepcopy(snapshot["preprocess"])
        prep[LEGACY_RULE_UNVERIFIED] = True
        prep["proof_eligible"] = False
        if isinstance(prep.get("manifest"), dict):
            prep["manifest"]["publish_state"] = "legacy_unverified"
        view["preprocess"] = prep
    if isinstance(snapshot.get("storage_evidence"), dict):
        se = copy.deepcopy(snapshot["storage_evidence"])
        se[LEGACY_RULE_UNVERIFIED] = True
        se["proof_eligible"] = False
        view["storage_evidence"] = se
    view["proof_eligible"] = False
    return view, state


def resolve_support_groups(groups: Sequence[Dict[str, Any]], *,
                           corrupted_or_removed: Optional[Iterable[str]] = None,
                           expired_rules: Optional[Iterable[str]] = None,
                           current_rules: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Compatibility entry delegating to the common rooted-closure kernel."""
    from .proof_dependency import settle_support_groups
    result = settle_support_groups(groups, corrupted_or_removed=corrupted_or_removed,
                                   expired_rules=expired_rules, current_rules=current_rules)
    result["surviving"] = list(result["conclusion_groups"])
    return result

def current_proof_eligible(record: Any, snapshot: Any = None) -> bool:
    """Consumer guard: legacy/quarantined/conflict/candidate never counts as proof."""
    if not isinstance(record, dict):
        return False
    if snapshot is not None and legacy_state(snapshot).get("applies"):
        return False
    if record.get("proof_eligible") is False:
        return False
    if record.get(LEGACY_RULE_UNVERIFIED) is True:
        return False
    if record.get("lifecycle") not in (None, "active"):
        return False
    return str(record.get("strength") or record.get("certainty") or "") in ("proved", "verified")
