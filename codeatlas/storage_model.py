"""Common storage-state kernel for alias-conditioned fields and object lifecycles.

This module separates five identities used by the T29–T32 work:
object/instance, storage location (field or byte interval), storage state
(versioned content), value result, and the operation that read/wrote it.

It is a pure, frontend-neutral model: Python/assembly frontends can feed
observed accesses and explicit alias/layout/lifetime evidence here without
inventing proofs from parameter names or numeric address equality.  Synthetic
scenarios for T29 and T31 exercise the same interface.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple


def _merge_condition_results(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Collapse per-branch results into an unconditional or conditional value."""
    if rows and all(r.get("value") == rows[0].get("value")
                    and r.get("provider") == rows[0].get("provider")
                    and r.get("source_value") == rows[0].get("source_value")
                    for r in rows):
        first = dict(rows[0])
        first["conditional"] = False
        first["branches"] = []
        return first
    return {
        "value": None, "provider": None, "source_value": None,
        "conditional": True,
        "branches": [dict(r) for r in rows],
    }


class FieldAliasStore:
    """Equal-width, non-overlapping object-field accesses under alias constraints.

    ``alias`` is one of ``"same"``, ``"disjoint"`` or ``"unknown"``.  With
    ``unknown``, both a shared-instance branch and a distinct-instances branch
    are maintained; reads return conditional values each tied to its actual
    providing write.  A distinct branch is only used when an explicit disjoint
    constraint is supplied — distinct parameter names are never evidence.
    """

    CONDITIONS = {"same": "same_object", "disjoint": "distinct_objects"}

    def __init__(self, alias: str = "unknown", refs: Sequence[str] = ("p", "q"),
                 field_name: str = "fuel", entry_value: Any = 10):
        if alias not in ("same", "disjoint", "unknown"):
            raise ValueError("alias must be same/disjoint/unknown")
        self.alias = alias
        self.refs = list(refs)
        self.field = field_name
        self.entry_value = entry_value
        self._seq = 0
        self._state_seq = 0
        self.events: List[Dict[str, Any]] = []
        self._branches: List[Dict[str, Any]] = []
        if alias == "same":
            branches = [(self.CONDITIONS["same"], {r: "obj:p" for r in self.refs})]
        elif alias == "disjoint":
            branches = [(self.CONDITIONS["disjoint"], {r: "obj:" + r for r in self.refs})]
        else:
            branches = [(self.CONDITIONS["same"], {r: "obj:p" for r in self.refs}),
                        (self.CONDITIONS["disjoint"], {r: "obj:" + r for r in self.refs})]
        for cond, mapping in branches:
            contents = {uid: {} for uid in set(mapping.values())}
            for uid in contents:
                self._state_seq += 1
                contents[uid][self.field] = {
                    "value": entry_value, "entry_value": entry_value,
                    "state": "entry:%s:%s" % (uid, self.field),
                    "provider": "entry:%s:%s" % (uid, self.field),
                    "write_op": None, "state_version": 1,
                }
            self._branches.append({"condition": cond, "mapping": mapping,
                                   "objects": contents})

    def _next(self, prefix: str) -> str:
        self._seq += 1
        return "%s%d" % (prefix, self._seq)

    def write(self, ref: str, value: Any, op: Optional[str] = None,
              field_name: Optional[str] = None) -> Dict[str, Any]:
        """Write to ``ref.field``; return per-branch providers, prior and new states."""
        fname = field_name or self.field
        op = op or self._next("w")
        rows: List[Dict[str, Any]] = []
        for branch in self._branches:
            uid = branch["mapping"][ref]
            slot = branch["objects"][uid].get(fname)
            if slot is None:
                self._state_seq += 1
                slot = {"value": self.entry_value, "entry_value": self.entry_value,
                        "state": "entry:%s:%s" % (uid, fname),
                        "provider": "entry:%s:%s" % (uid, fname),
                        "write_op": None, "state_version": 1}
                branch["objects"][uid][fname] = slot
            pre_value = slot["value"]
            pre_state = slot["state"]
            self._state_seq += 1
            post_state = "%s:%s:%s" % (uid, fname, self._state_seq)
            new_slot = {"value": value, "entry_value": slot.get("entry_value"),
                        "state": post_state, "provider": op, "write_op": op,
                        "pre_state": pre_state, "pre_value": pre_value,
                        "state_version": int(slot.get("state_version") or 0) + 1}
            branch["objects"][uid][fname] = new_slot
            delta = (value - pre_value) if isinstance(value, (int, float)) and isinstance(pre_value, (int, float)) else None
            row = {"condition": branch["condition"], "object": uid, "field": fname,
                   "pre_value": pre_value, "pre_state": pre_state,
                   "value": value, "post_state": post_state, "provider": op,
                   "delta": delta, "direction": ("increase" if delta is not None and delta > 0 else
                                                 "decrease" if delta is not None and delta < 0 else
                                                 "unchanged" if delta == 0 else "unknown")}
            rows.append(row)
            self.events.append({"kind": "write", "branch": branch["condition"],
                                "object": uid, "field": fname, "value": value,
                                "op": op, "pre_state": pre_state, "post_state": post_state})
        return {"op": op, "ref": ref, "branches": rows,
                "conditional": len(rows) > 1,
                **({"pre_value": None} if len(rows) > 1 else {
                    k: rows[0][k] for k in ("pre_value", "pre_state", "post_state", "delta",
                                            "direction", "provider")})}

    def read(self, ref: str, op: Optional[str] = None,
             field_name: Optional[str] = None) -> Dict[str, Any]:
        """Read ``ref.field`` as a fresh read result; provider points to a write."""
        fname = field_name or self.field
        op = op or self._next("r")
        rows: List[Dict[str, Any]] = []
        for branch in self._branches:
            uid = branch["mapping"][ref]
            slot = branch["objects"][uid][fname]
            rows.append({"condition": branch["condition"], "object": uid, "field": fname,
                         "value": slot["value"], "provider": slot["provider"],
                         "source_value": slot["value"],
                         "state": slot["state"], "read_op": op})
            self.events.append({"kind": "read", "branch": branch["condition"],
                                "object": uid, "field": fname, "value": slot["value"],
                                "op": op, "state": slot["state"],
                                "provider": slot["provider"]})
        merged = _merge_condition_results(rows)
        merged.update({"read_op": op, "ref": ref, "field": fname,
                       "read_result": "%s:%s#%s" % (ref, fname, op)})
        return merged

    def state_of(self, ref: str, field_name: Optional[str] = None) -> Dict[str, Any]:
        fname = field_name or self.field
        rows = []
        for branch in self._branches:
            uid = branch["mapping"][ref]
            slot = branch["objects"][uid][fname]
            rows.append({"condition": branch["condition"], "object": uid,
                         "field": fname, "value": slot["value"],
                         "state": slot["state"], "provider": slot["provider"]})
        return _merge_condition_results(rows)


def t29_alias_scenarios() -> Dict[str, Any]:
    """Four fixed T29/T32-linked scenarios under same / disjoint / unknown alias."""
    out: Dict[str, Any] = {}
    for alias in ("same", "disjoint", "unknown"):
        # 1) p writes 1, q writes 2, read p.
        st = FieldAliasStore(alias, entry_value=10)
        w1 = st.write("p", 1, "write:p=1")
        w2 = st.write("q", 2, "write:q=2")
        r = st.read("p", "read:p")
        one = {"write_p": w1, "write_q": w2, "read_p": r}

        # 2) p entry 10, save old, q writes 1, p writes max(0, old-2)=8.
        st = FieldAliasStore(alias, entry_value=10)
        old = st.read("p", "read:old")
        wq = st.write("q", 1, "write:q=1")
        wp = st.write("p", max(0, 10 - 2), "write:p=max(0,old-2)")
        r2 = st.read("p", "read:exit")
        # 3) p entry 10, q writes 99, reread p and add 2.
        st = FieldAliasStore(alias, entry_value=10)
        wq = st.write("q", 99, "write:q=99")
        rr = st.read("p", "reread:p")
        if rr["conditional"]:
            # Branch-specific arithmetic on the reread value; the result rows
            # retain the provider of the reread value that actually supplied them.
            vals = [{"condition": b["condition"], "object": b["object"],
                     "value": b["value"] + 2, "read_value": b["value"],
                     "provider": b["provider"]} for b in rr["branches"]]
            three = {"write_q": wq, "reread": rr,
                     "result": {"conditional": True, "branches": vals,
                                "provider": None, "value": None}}
        else:
            new_val = rr["value"] + 2
            wp3 = st.write("p", new_val, "write:p=reread+2")
            r3 = st.read("p", "read:exit")
            three = {"write_q": wq, "reread": rr, "write_p": wp3,
                     "result": {"conditional": False, "value": r3["value"],
                                "provider": r3["provider"]}}

        # 4) p entry 10, reduce p to 8 (proof 10->8), then q writes 99.
        st = FieldAliasStore(alias, entry_value=10)
        first = st.write("p", 8, "write:p=8")
        wq = st.write("q", 99, "write:q=99")
        r4 = st.read("p", "read:p_after_q")
        if r4["conditional"]:
            net = {"conditional": True, "branches": [
                {"condition": b["condition"], "value": b["value"],
                 "entry_value": 10, "delta": b["value"] - 10,
                 "direction": "increase" if b["value"] > 10 else "decrease" if b["value"] < 10 else "unchanged",
                 "provider": b["provider"]} for b in r4["branches"]]}
        else:
            net = {"conditional": False, "value": r4["value"], "entry_value": 10,
                   "delta": r4["value"] - 10,
                   "direction": "increase" if r4["value"] > 10 else "decrease" if r4["value"] < 10 else "unchanged",
                   "provider": r4["provider"]}
        four = {"first_write": first, "write_q": wq, "final_read": r4, "net": net}
        out[alias] = {"alias_overwrite_read": one,
                      "prewrite_direction": {"old_read": old, "write_q": wq,
                                             "write_p": wp, "exit": r2,
                                             "prewrite_delta": (wp["delta"] if not wp["conditional"] else
                                                                [b["delta"] for b in wp["branches"]])},
                      "reread_plus": three,
                      "reduce_then_other_write": four}
    return out


@dataclass
class LifetimeInstance:
    instance_id: str
    allocation_site: str
    address: Any
    lifetime_id: str
    layout: Optional[Dict[str, Tuple[int, int]]] = None
    candidate_layouts: List[Dict[str, Tuple[int, int]]] = field(default_factory=list)
    alive: bool = True
    initialized: Dict[int, int] = field(default_factory=dict)


class LifecycleModel:
    """Byte-level object storage with explicit instance lifetimes and layouts."""

    def __init__(self) -> None:
        self.instances: Dict[str, LifetimeInstance] = {}
        self.physical: Dict[int, Dict[str, Any]] = {}
        self.events: List[Dict[str, Any]] = []
        self._seq = 0
        self._lifetime_seq = 0
        self._state_seq = 0

    def allocate(self, instance_id: str, allocation_site: str, address: int, *,
                 layout: Optional[Dict[str, Tuple[int, int]]] = None,
                 candidate_layouts: Optional[List[Dict[str, Tuple[int, int]]]] = None,
                 lifetime_id: Optional[str] = None) -> LifetimeInstance:
        self._lifetime_seq += 1
        lt = lifetime_id or "lt:%s:%d" % (instance_id, self._lifetime_seq)
        inst = LifetimeInstance(instance_id=instance_id, allocation_site=allocation_site,
                                address=int(address), lifetime_id=lt,
                                layout=dict(layout) if layout is not None else None,
                                candidate_layouts=list(candidate_layouts or []))
        self.instances[instance_id] = inst
        self.events.append({"kind": "allocate", "instance": instance_id,
                            "site": allocation_site, "address": int(address),
                            "lifetime": lt})
        return inst

    def end_lifetime(self, instance_id: str) -> None:
        inst = self.instances[instance_id]
        inst.alive = False
        self.events.append({"kind": "end_lifetime", "instance": instance_id,
                            "lifetime": inst.lifetime_id, "address": inst.address})

    def _field_for(self, inst: LifetimeInstance, offset: int, width: int) -> Tuple[Optional[str], List[str]]:
        if inst.layout is not None:
            for fname, (lo, w) in inst.layout.items():
                if lo == offset and w == width:
                    return fname, []
            return None, []
        candidates = []
        for layout in inst.candidate_layouts:
            for fname, (lo, w) in layout.items():
                if lo == offset and w == width and fname not in candidates:
                    candidates.append(fname)
        return None, candidates

    def write(self, instance_id: str, offset: int, width: int, value: int, *,
              op: Optional[str] = None) -> Dict[str, Any]:
        inst = self.instances[instance_id]
        if not inst.alive:
            raise ValueError("cannot write through ended lifetime %s" % instance_id)
        self._seq += 1
        op = op or "write%d" % self._seq
        field_name, candidates = self._field_for(inst, offset, width)
        n = int(value) & ((1 << (8 * width)) - 1)
        for i in range(width):
            byte = (n >> (8 * i)) & 0xFF
            addr = inst.address + offset + i
            inst.initialized[addr] = byte
            self._state_seq += 1
            self.physical[addr] = {"byte": byte, "instance": instance_id,
                                   "lifetime": inst.lifetime_id, "site": inst.allocation_site,
                                   "field": field_name, "op": op,
                                   "state": "state:%s:%d" % (instance_id, self._state_seq),
                                   "offset": offset, "width": width, "source_byte": i}
        rec = {"kind": "write", "instance": instance_id, "site": inst.allocation_site,
               "lifetime": inst.lifetime_id, "address": inst.address + offset,
               "offset": offset, "width": width, "value": value,
               "field": field_name, "candidate_fields": candidates, "op": op}
        self.events.append(dict(rec))
        return rec

    def read(self, instance_id: str, offset: int, width: int, *,
             op: Optional[str] = None) -> Dict[str, Any]:
        inst = self.instances[instance_id]
        if not inst.alive:
            # Physical bytes remain observable for audit, but language-level
            # access through an ended lifetime is not a live object read.
            return {"status": "ended_lifetime", "value": None,
                    "initialized": False, "field": None, "candidates": [],
                    "offset": offset, "width": width}
        self._seq += 1
        op = op or "read%d" % self._seq
        field_name, candidates = self._field_for(inst, offset, width)
        initialized_bytes: List[int] = []
        missing: List[int] = []
        residuals: List[Dict[str, Any]] = []
        for i in range(width):
            addr = inst.address + offset + i
            phys = self.physical.get(addr)
            if addr in inst.initialized and phys is not None and phys.get("instance") == instance_id \
                    and phys.get("lifetime") == inst.lifetime_id:
                initialized_bytes.append(int(inst.initialized[addr]))
            else:
                missing.append(i)
                if phys is not None:
                    residuals.append({"byte_offset": i, "physical_address": addr,
                                      "residual_byte": phys.get("byte"),
                                      "previous_instance": phys.get("instance"),
                                      "previous_lifetime": phys.get("lifetime"),
                                      "previous_field": phys.get("field"),
                                      "previous_op": phys.get("op")})
        if not missing:
            value = sum(b << (8 * i) for i, b in enumerate(initialized_bytes))
            prov = []
            for i in range(width):
                addr = inst.address + offset + i
                ph = self.physical.get(addr) or {}
                prov.append({"byte_offset": i, "address": addr, "byte": ph.get("byte"),
                             "write_op": ph.get("op"), "write_state": ph.get("state"),
                             "instance": ph.get("instance"), "lifetime": ph.get("lifetime"),
                             "field": field_name, "source_byte": ph.get("source_byte")})
            status = "initialized"
        else:
            value = None
            prov = []
            status = "uninitialized" if len(missing) == width else "partially_uninitialized"
        rec = {"kind": "read", "instance": instance_id, "site": inst.allocation_site,
               "lifetime": inst.lifetime_id, "address": inst.address + offset,
               "offset": offset, "width": width, "op": op,
               "status": status, "initialized": not missing, "value": value,
               "field": field_name, "field_status": ("known" if field_name else ("candidate" if candidates else "unknown")),
               "candidates": candidates, "business_name": field_name if field_name and not missing else None,
               "provenance": prov, "missing_bytes": missing,
               "residual_bytes": residuals,
               "residual_from": sorted({str(r.get("previous_instance")) for r in residuals if r.get("previous_instance")})}
        self.events.append({k: rec.get(k) for k in ("kind", "instance", "site", "lifetime",
                                                   "offset", "width", "op", "status", "value",
                                                   "field", "candidates")})
        return rec

    def ambiguous_write(self, candidates: Sequence[str], offset: int, width: int,
                        value: int, *, op: Optional[str] = None) -> Dict[str, Any]:
        """Conditional update when two live instances' identity cannot be told apart."""
        self._seq += 1
        op = op or "ambig-write%d" % self._seq
        rows = []
        for target in candidates:
            inst = self.instances[target]
            rows.append({"condition": "target_instance == %s" % target,
                         "target": target, "address": inst.address + offset,
                         "offset": offset, "width": width, "value": value})
        self.events.append({"kind": "conditional_write", "candidates": list(candidates),
                            "offset": offset, "width": width, "value": value, "op": op})
        return {"conditional": True, "op": op, "branches": rows,
                "value": None, "provider": None}

    def ambiguous_read(self, candidates: Sequence[str], offset: int, width: int) -> Dict[str, Any]:
        rows = []
        for target in candidates:
            r = self.read(target, offset, width)
            rows.append({"condition": "object is %s" % target, "target": target,
                         "value": r.get("value"), "status": r.get("status"),
                         "field": r.get("field")})
        return {"conditional": True, "branches": rows, "value": None}

    def revoke_layout_mapping(self, instance_id: str) -> None:
        """Drop a promoted field layout so physical offsets remain without business names."""
        inst = self.instances[instance_id]
        if inst.layout is not None:
            inst.candidate_layouts.append(dict(inst.layout))
            inst.layout = None
        self.events.append({"kind": "revoke_layout", "instance": instance_id})

    def replay(self, events: Iterable[Dict[str, Any]]) -> "LifecycleModel":
        """Incrementally rebuild a model from recorded allocation/write/end events."""
        other = LifecycleModel()
        for ev in events:
            kind = ev.get("kind")
            if kind == "allocate":
                other.allocate(ev["instance"], ev.get("site", ""), int(ev.get("address", 0)),
                               lifetime_id=ev.get("lifetime"))
            elif kind == "write":
                other.write(ev["instance"], int(ev.get("offset", 0)), int(ev.get("width", 1)),
                            int(ev.get("value", 0)), op=ev.get("op"))
            elif kind == "end_lifetime":
                other.end_lifetime(ev["instance"])
        return other
