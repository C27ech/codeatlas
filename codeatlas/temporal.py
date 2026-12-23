"""Temporal comparison bases for field updates (T32).

Three bases are kept distinct:

* ``captured_read`` – the historical value read before an unknown call.
* ``pre_store_value`` – the field value immediately before this write.
  The design document calls this basis ``pre_write``; the reader accepts
  that alias and canonicalizes it to ``pre_store_value``.
* ``entry_exit`` – the field value at function entry versus the selected
  normal-return exit state.

The query helpers here never weaken a strict-decrease condition: callers that
ask for "who decreased the field" must request ``pre_store_value`` explicitly.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional

SCHEMA = "temporal-bases-1"
CANONICAL_BASES = ("captured_read", "pre_store_value", "entry_exit")
ALIASES = {"pre_write": "pre_store_value"}
ENTRY_EXIT_PREDICATES = {"entry_exit_strict_decrease", "entry_exit_non_increasing"}


def canonical_basis(name: Any) -> Optional[str]:
    """Map actual and design basis names to the canonical wire contract."""
    if name is None:
        return None
    text = str(name).strip()
    if not text:
        return None
    text = ALIASES.get(text, text)
    return text if text in CANONICAL_BASES else None


def claim_basis(claim: Dict[str, Any]) -> Optional[str]:
    """Return the canonical comparison basis for a claim (or None)."""
    if not isinstance(claim, dict):
        return None
    scope = claim.get("scope") if isinstance(claim.get("scope"), dict) else {}
    direct = canonical_basis(scope.get("comparison_basis"))
    if direct:
        return direct
    pred = str(claim.get("predicate") or "")
    if pred in ENTRY_EXIT_PREDICATES:
        return "entry_exit"
    if pred in ("strict_decrease", "non_increasing") and scope.get("comparison_basis") is None:
        # Legacy snapshots did not tag a basis; F02 write-direction claims were pre-store.
        return "pre_store_value"
    return None


def temporal_metadata(snapshot: Any) -> Dict[str, Any]:
    snap = snapshot if isinstance(snapshot, dict) else {}
    meta = snap.get("temporal_bases")
    if isinstance(meta, dict) and meta.get("schema") == SCHEMA:
        return dict(meta)
    return {"schema": SCHEMA, "status": "not_recorded",
            "canonical": list(CANONICAL_BASES), "aliases": dict(ALIASES),
            "note": "旧快照没有 temporal_bases 元数据；无 comparison_basis 的 F02 claim 视为 pre_store_value。"}


def _claim_field_entity(snapshot: Dict[str, Any], claim: Dict[str, Any]) -> Optional[str]:
    scope = claim.get("scope") if isinstance(claim.get("scope"), dict) else {}
    direct = scope.get("field_entity")
    if direct:
        return str(direct)
    ops = {o.get("id"): o for o in snapshot.get("operations") or [] if isinstance(o, dict)}
    op = ops.get(claim.get("subject"))
    if op:
        loc = op.get("location") if isinstance(op.get("location"), dict) else {}
        if loc.get("entity_id"):
            return str(loc["entity_id"])
    return None


def claims_by_basis(snapshot: Any, *, function: Optional[str] = None,
                    field_entity: Optional[str] = None,
                    basis: Optional[str] = None) -> Dict[str, List[Dict[str, Any]]]:
    """Group temporal claims by canonical basis.

    ``basis`` accepts a canonical name or the design alias ``pre_write``.
    Every returned claim has a synthetic ``canonical_basis`` field (a copy;
    the snapshot is not mutated). Filters are exact/conservative.
    """
    wanted = canonical_basis(basis) if basis is not None else None
    if basis is not None and wanted is None:
        raise ValueError("未知比较基准：%s（可用 captured_read / pre_store_value / pre_write / entry_exit）" % basis)
    snap = snapshot if isinstance(snapshot, dict) else {}
    out: Dict[str, List[Dict[str, Any]]] = {}
    for claim in snap.get("claims") or []:
        if not isinstance(claim, dict):
            continue
        cb = claim_basis(claim)
        if cb is None:
            continue
        if wanted and cb != wanted:
            continue
        scope = claim.get("scope") if isinstance(claim.get("scope"), dict) else {}
        if function and str(scope.get("entry") or "") != str(function):
            continue
        if field_entity:
            fe = _claim_field_entity(snap, claim)
            if fe != field_entity:
                continue
        item = dict(claim)
        item["canonical_basis"] = cb
        item["comparison_basis"] = cb
        out.setdefault(cb, []).append(item)
    for values in out.values():
        values.sort(key=lambda c: (str(c.get("predicate")), str(c.get("subject")), str(c.get("id"))))
    return out


def pre_write_claims(snapshot: Any, **kwargs: Any) -> List[Dict[str, Any]]:
    """Strict/pre-write claims only; design alias ``pre_write`` is accepted."""
    return claims_by_basis(snapshot, basis="pre_write", **kwargs).get("pre_store_value", [])


def entry_exit_claims(snapshot: Any, **kwargs: Any) -> List[Dict[str, Any]]:
    return claims_by_basis(snapshot, basis="entry_exit", **kwargs).get("entry_exit", [])
