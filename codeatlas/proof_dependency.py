"""Finite, auditable proof-dependency settlement (v0.6.2 ch.27 §3.3).

Two related finite models share this kernel:
1. assertion dependency graphs (claims X/Y/Z, signed support groups, roots);
2. support-group prerequisite graphs (group ids, roots, premise group ids).

Nothing here reads source programs, calls a model or mutates the input graph.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

SCHEMA = "proof-dependency-1"


@dataclass
class DependencySettlement:
    decisions: Dict[str, str]
    finite_groups: List[str]
    conflict_groups: List[str]
    candidate_supports: Dict[str, List[str]]
    candidate_counters: Dict[str, List[str]]
    used_groups: List[str]
    roots: Dict[str, List[str]]
    cycles_removed: List[str]
    schema: str = SCHEMA

    def as_dict(self) -> Dict[str, Any]:
        return {
            "schema": self.schema, "decisions": dict(self.decisions),
            "finite_groups": list(self.finite_groups),
            "conflict_groups": list(self.conflict_groups),
            "candidate_supports": {k: list(v) for k, v in self.candidate_supports.items()},
            "candidate_counters": {k: list(v) for k, v in self.candidate_counters.items()},
            "used_groups": list(self.used_groups), "roots": {k: list(v) for k, v in self.roots.items()},
            "cycles_removed": list(self.cycles_removed),
        }


def _closure(claims: Sequence[str], active_roots: Set[str], groups: Sequence[Dict[str, Any]],
             blocked_targets: Set[str], blocked_groups: Set[str]) -> Dict[str, Any]:
    """Monotone forward closure: roots first, then prerequisites -> conclusion."""
    proved: Set[str] = set()
    refuted: Set[str] = set()
    used: List[str] = []
    used_set: Set[str] = set()
    supports: Dict[str, List[str]] = {c: [] for c in claims}
    counters: Dict[str, List[str]] = {c: [] for c in claims}
    changed = True
    while changed:
        changed = False
        for g in groups:
            gid = str(g.get("id") or "")
            target = str(g.get("target") or "")
            if not gid or gid in used_set or gid in blocked_groups or target in blocked_targets:
                continue
            roots = [str(x) for x in (g.get("roots") or [])]
            premises = [str(x) for x in (g.get("premises") or [])]
            if not roots and not premises:
                continue  # no explicit root or prerequisite: cannot self-start
            if any(r not in active_roots for r in roots):
                continue
            if any(p not in proved for p in premises):
                continue
            used_set.add(gid); used.append(gid); changed = True
            if target not in supports and target not in counters:
                pass
            direction = str(g.get("direction") or "+")
            if direction == "+":
                proved.add(target)
                supports.setdefault(target, []).append(gid)
            elif direction == "-":
                refuted.add(target)
                counters.setdefault(target, []).append(gid)
    return {"proved": proved, "refuted": refuted, "used": used,
            "used_set": used_set, "supports": supports, "counters": counters}


def settle_dependency_graph(claims: Sequence[str], active_roots: Iterable[str],
                            groups: Sequence[Dict[str, Any]]) -> DependencySettlement:
    """Settle one finite proof-dependency graph (claims + signed groups + roots).

    Steps from ch.27 §3.3:
    - candidate closure: all groups whose roots/premises are available in a
      direction (premises must be positive proved facts; a refutation never
      proves a premise);
    - conflict diagnosis: a claim with both positive and negative candidate
      derivations is conflict; every candidate group concluding it is recorded;
    - clean recomputation: remove conflicted claims and their groups, reset
      closure, and re-derive remaining claims (no within-round unblocking);
    - finite groups: only groups whose prerequisites can be re-derived while
      forbidding the group's own conclusion are admitted as independently
      justifiable support; cycle-only groups are retained as diagnostics and
      excluded from finite_groups.
    """
    claim_list = [str(c) for c in claims]
    claim_set = set(claim_list)
    roots = {str(r) for r in active_roots}
    normal_groups: List[Dict[str, Any]] = []
    seen_ids: Set[str] = set()
    for raw in groups:
        if not isinstance(raw, dict):
            continue
        gid = str(raw.get("id") or "")
        target = str(raw.get("target") or "")
        if not gid or gid in seen_ids or target not in claim_set:
            continue
        direction = str(raw.get("direction") or "+")
        if direction not in ("+", "-"):
            continue
        if not isinstance(raw.get("roots"), list) or not isinstance(raw.get("premises"), list):
            continue
        seen_ids.add(gid)
        normal_groups.append(raw)
    candidate = _closure(claim_list, roots, normal_groups, set(), set())
    conflicts = sorted((candidate["proved"] & candidate["refuted"]) & claim_set)
    group_by_id = {str(g["id"]): g for g in normal_groups}
    conflict_groups: Set[str] = set()
    for gid in candidate["used"]:
        g = group_by_id[gid]
        if g["target"] in conflicts:
            conflict_groups.add(gid)
    clean = _closure(claim_list, roots, normal_groups, set(conflicts), conflict_groups)
    # Independent-justification filter for finite_groups.
    finite: List[str] = []
    for gid in clean["used"]:
        g = group_by_id[gid]
        pre = _closure(claim_list, roots, normal_groups,
                       set(conflicts) | {str(g["target"])}, conflict_groups)
        if all(str(p) in pre["proved"] for p in (g.get("premises") or [])):
            finite.append(gid)
    cycle_removed = [gid for gid in clean["used"] if gid not in finite]
    decisions: Dict[str, str] = {}
    for c in claim_list:
        if c in conflicts:
            decisions[c] = "conflict"
        elif c in clean["proved"]:
            decisions[c] = "proved"
        elif c in clean["refuted"]:
            decisions[c] = "refuted"
        else:
            decisions[c] = "unknown"
    roots_by_claim: Dict[str, List[str]] = {}
    for c in sorted(claim_set):
        rs: Set[str] = set()
        for gid in finite:
            g = group_by_id[gid]
            if g["target"] == c:
                rs.update(str(r) for r in (g.get("roots") or []))
        roots_by_claim[c] = sorted(rs)
    return DependencySettlement(
        decisions=decisions, finite_groups=sorted(finite),
        conflict_groups=sorted(conflict_groups),
        candidate_supports={c: sorted(candidate["supports"].get(c, [])) for c in claim_list},
        candidate_counters={c: sorted(candidate["counters"].get(c, [])) for c in claim_list},
        used_groups=sorted(clean["used"]), roots=roots_by_claim,
        cycles_removed=sorted(cycle_removed))


def settle_support_groups(groups: Sequence[Dict[str, Any]], *,
                          unavailable_roots: Optional[Iterable[str]] = None,
                          corrupted_or_removed: Optional[Iterable[str]] = None,
                          expired_rules: Optional[Iterable[str]] = None,
                          current_rules: Optional[Dict[str, str]] = None,
                          unavailable_groups: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """Common support-group resolver used by both proof_types and proof_policy.

    A group is usable only when:
    - its lifecycle is active, it is not removed/quarantined;
    - its registered rule version is current (when a current table is given);
    - all of its direct roots are available; and
    - every named premise group is itself usable.
    A group with neither direct root nor premise cannot self-start.  Cycles
    without an independently rooted group never become usable.  A conclusion
    remains eligible iff at least one usable group survives.  All roots of a
    group are required, and a derived group inherits premise roots.
    """
    removed = {str(x) for x in (corrupted_or_removed or [])}
    removed.update({str(x) for x in (unavailable_groups or [])})
    unavailable = {str(x) for x in (unavailable_roots or [])} | removed
    expired = {str(x) for x in (expired_rules or [])}
    current = {str(k): str(v) for k, v in (current_rules or {}).items()}
    normalized: Dict[str, Dict[str, Any]] = {}
    rejected: List[Dict[str, Any]] = []
    for raw in groups:
        if not isinstance(raw, dict):
            continue
        gid = str(raw.get("id") or "")
        if not gid or gid in normalized or gid in removed:
            if gid and gid not in normalized:
                rejected.append({"id": gid, "reasons": ["removed_or_corrupted"]})
            continue
        reasons: List[str] = []
        lifecycle = str(raw.get("lifecycle", "active") or "active")
        if lifecycle != "active":
            reasons.append("inactive_lifecycle:" + lifecycle)
        rule_id = str(raw.get("rule_id") or "")
        if rule_id and rule_id in expired:
            reasons.append("expired_rule:" + rule_id)
        if rule_id and rule_id in current and str(raw.get("rule_version") or "") != current[rule_id]:
            reasons.append("stale_rule_version:" + rule_id)
        roots = [str(x) for x in (raw.get("root_ids") or [])]
        premises = [str(x) for x in (raw.get("premise_ids") or [])]
        if not roots and not premises:
            reasons.append("no_root_or_premise")
        if any(r in unavailable for r in roots):
            reasons.append("unavailable_root")
        if reasons:
            rejected.append({"id": gid, "reasons": reasons})
            continue
        normalized[gid] = {"id": gid, "roots": roots, "premises": premises}
    usable: Set[str] = set()
    roots_by_group: Dict[str, Set[str]] = {}
    changed = True
    while changed:
        changed = False
        for gid, g in normalized.items():
            if gid in usable:
                continue
            roots = g["roots"]
            premises = g["premises"]
            inherited: Set[str] = set()
            if premises:
                if not all(p in usable for p in premises):
                    continue
                for p in premises:
                    inherited.update(roots_by_group.get(p, set()))
                if not inherited:
                    continue
            if roots:
                own = {r for r in roots if r not in unavailable}
                if len(own) != len(set(roots)):
                    continue
                effective = own | inherited
            elif inherited:
                effective = inherited
            else:
                continue
            roots_by_group[gid] = effective
            usable.add(gid)
            changed = True
    # Missing premise groups: report on the parent group for diagnostics.
    for gid, g in normalized.items():
        if gid in usable:
            continue
        for p in g["premises"]:
            if p not in normalized or p in removed:
                rejected.append({"id": gid, "reasons": ["unresolved_premise:" + p]})
                break
    roots_out: Set[str] = set()
    for gid in usable:
        roots_out.update(roots_by_group.get(gid, set()))
    # Direct roots declaration compatibility: roots that are only group IDs
    # (legacy callers) are not reported unless they are real external roots.
    roots_out -= usable
    return {
        "schema": "support-resolution-1",
        "conclusion_groups": sorted(usable),
        "roots": sorted(roots_out),
        "rejected": rejected,
        "eligible": bool(usable and roots_out),
        "rule": "all_roots_and_premises_required; rooted_acyclic_closure",
    }


def observe_dependency_rows(rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Run the product finite kernel on raw graph inputs; never read expectations.

    Output is the public observation shape consumed by the independent checker:
    {id, decisions, finite_groups, conflict_groups}.  Input IDs are only keys
    and are never mapped to answers.
    """
    out: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for idx, raw in enumerate(rows):
        if not isinstance(raw, dict):
            raise ValueError("row %d: not an object" % (idx + 1))
        cid = raw.get("id")
        if type(cid) is not str or not cid or cid in seen:
            raise ValueError("row %d: missing or repeated id" % (idx + 1))
        seen.add(cid)
        claims = raw.get("claims")
        roots = raw.get("active_roots")
        groups = raw.get("groups")
        if not isinstance(claims, list) or not all(isinstance(c, str) and c for c in claims):
            raise ValueError("row %s: invalid claims" % cid)
        if not isinstance(roots, list) or not all(isinstance(r, str) and r for r in roots):
            raise ValueError("row %s: invalid active_roots" % cid)
        if not isinstance(groups, list) or not all(isinstance(g, dict) for g in groups):
            raise ValueError("row %s: invalid groups" % cid)
        if raw.get("model") not in ("M", "L"):
            raise ValueError("row %s: unknown finite model" % cid)
        settled = settle_dependency_graph(claims, roots, groups)
        out.append({"id": cid, "decisions": dict(settled.decisions),
                    "finite_groups": list(settled.finite_groups),
                    "conflict_groups": list(settled.conflict_groups)})
    return out
