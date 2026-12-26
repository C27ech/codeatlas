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


def legacy_state(snapshot: Any) -> Dict[str, Any]:
    """Return the isolation decision for one stored snapshot."""
    if not isinstance(snapshot, dict):
        return {"applies": False, "risks": [], "reason": "not_a_snapshot",
                "analysis_version": None}
    explicit = snapshot.get(LEGACY_RULE_UNVERIFIED)
    version = snapshot.get("analysis_version")
    risks: List[Dict[str, Any]] = []
    if isinstance(explicit, list) and explicit:
        risks = [r for r in LEGACY_RISKS]
    elif explicit is True:
        risks = active_legacy_risks(version) or [r for r in LEGACY_RISKS]
    elif version:
        risks = active_legacy_risks(version)
        if str(version) != str(ANALYSIS_VERSION) and not risks:
            # A future/different version is not automatically trusted as current;
            # only the exact registered current analysis version is current proof.
            if not _older_or_equal(ANALYSIS_VERSION, version):
                risks = [r for r in LEGACY_RISKS]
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
        "reason": ("旧分析版本或显式隔离标记：" + str(version)
                   if applies else "current_or_unmarked"),
        "analysis_version": version,
    }


def _claim_is_independent_current(claim: Dict[str, Any]) -> bool:
    """Explicit current independent support survives a legacy snapshot projection."""
    if not isinstance(claim, dict):
        return False
    if claim.get(LEGACY_RULE_UNVERIFIED) is False and \
            str(claim.get("rule_version") or RULES_VERSION) == str(RULES_VERSION) and \
            (claim.get("independent_root") is True or claim.get("current_analysis") is True):
        return True
    return False


def _project_claim(claim: Dict[str, Any], risks: List[Dict[str, Any]],
                   analysis_version: Any) -> Dict[str, Any]:
    out = copy.deepcopy(claim)
    if _claim_is_independent_current(out):
        out["proof_eligible"] = True
        out[LEGACY_RULE_UNVERIFIED] = False
        return out
    affected = []
    for r in risks:
        if not risk_is_current(r, analysis_version):
            continue
        # Rule/basis/version matching is conservative: legacy claimed proofs from
        # the affected generation remain readable but unverified.
        affected.append(r["risk_id"])
    if not affected and out.get("basis") not in ("rule", "model", "contract", None):
        affected.append("legacy-risk:unclassified-basis")
    if not affected:
        # Missing/unknown basis on a legacy snapshot is never promoted to current.
        affected.append("legacy-risk:legacy-basis-unknown")
    out["legacy_original_lifecycle"] = out.get("lifecycle")
    out["legacy_original_strength"] = out.get("strength")
    out[LEGACY_RULE_UNVERIFIED] = True
    out["legacy_risk_ids"] = sorted(set(affected))
    out["proof_eligible"] = False
    out["lifecycle"] = "quarantined"
    # Never present a legacy claim as a current proved claim; the original value
    # and summary remain readable as historical material.
    if out.get("strength") in ("proved", "verified", "conditional"):
        # Use a strength token search normalizes to unknown; "unverified"
        # must never alias into proved via substring matching.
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
                e["legacy_original_behavior_tags"] = list(e.get("behavior_tags") or [])
                tags = [t for t in (e.get("behavior_tags") or [])
                        if t not in {"returns_double", "returns_zero", "returns_constant",
                                     "returns_input", "conditional_result", "pure_candidate",
                                     "strict_decrease", "clamp_decrement"}]
                e["behavior_tags"] = tags
                if e.get("poly_signature"):
                    e["legacy_original_poly_signature"] = e.get("poly_signature")
                e["poly_signature"] = None
                # Keep historical values readable under legacy_original_* but do
                # not let old result expressions feed new numeric proof search.
                for _orig in ("result", "summary", "status", "normal_return"):
                    if _orig in e:
                        e["legacy_original_" + _orig] = e.get(_orig)
                e["result"] = None
                e["normal_return"] = None
                e["status"] = "legacy_unverified"
                if e.get("summary"):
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
                fam["legacy_original_confidence"] = fam.get("confidence")
                fam["confidence"] = "quarantined"
                fam[LEGACY_RULE_UNVERIFIED] = True
                fam["proof_eligible"] = False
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
    """Independent-root closure used by M0 and proof assertions.

    - A conclusion remains available if at least one complete active support
      group has an independent root unaffected by removals/expired rules.
    - Mutually dependent groups without a usable independent root do not prove
      each other.
    """
    removed = set(corrupted_or_removed or [])
    expired = set(expired_rules or [])
    current_rules = current_rules or {}
    usable: List[Dict[str, Any]] = []
    rejected: List[Dict[str, Any]] = []
    for g in groups:
        gid = str(g.get("id") or "")
        reasons: List[str] = []
        if gid in removed:
            reasons.append("removed_or_corrupted")
        if g.get("lifecycle", "active") != "active":
            reasons.append("inactive_lifecycle")
        rule_id = str(g.get("rule_id") or "")
        if rule_id in expired:
            reasons.append("expired_rule")
        if current_rules and rule_id in current_rules:
            if str(g.get("rule_version") or "") != str(current_rules[rule_id]):
                reasons.append("stale_rule_version")
        if reasons:
            rejected.append({"id": gid, "reasons": reasons}); continue
        usable.append(g)
    active_ids = {str(g.get("id")) for g in usable}
    usable_roots = resolve_independent_roots(usable, unavailable=removed)
    surviving: List[Dict[str, Any]] = []
    for g in usable:
        gid = str(g.get("id"))
        own_roots = [str(x) for x in (g.get("root_ids") or [])
                     if str(x) not in removed and str(x) not in active_ids]
        prem = [str(x) for x in (g.get("premise_ids") or [])]
        if own_roots or any(p in active_ids for p in prem):
            surviving.append(g)
        else:
            rejected.append({"id": gid, "reasons": ["no_independent_root"]})
    roots: Set[str] = set()
    for g in surviving:
        roots.update(str(x) for x in (g.get("root_ids") or [])
                     if str(x) not in removed and str(x) not in active_ids)
    return {
        "schema": "support-resolution-1",
        "conclusion_groups": [str(g.get("id")) for g in surviving],
        "roots": sorted(roots),
        "rejected": rejected,
        "eligible": bool(surviving and roots),
        "rule": "one_complete_independent_root_group_suffices",
    }


def current_proof_eligible(record: Any, snapshot: Any = None) -> bool:
    """Consumer guard: legacy/quarantined/conflict/candidate never counts as proof."""
    if not isinstance(record, dict):
        return False
    if snapshot is not None and legacy_state(snapshot).get("applies"):
        if record.get(LEGACY_RULE_UNVERIFIED) or record.get("legacy_origin"):
            return False
    if record.get("proof_eligible") is False:
        return False
    if record.get(LEGACY_RULE_UNVERIFIED) is True:
        return False
    if record.get("lifecycle") not in (None, "active"):
        return False
    return str(record.get("strength") or record.get("certainty") or "") in ("proved", "verified")
