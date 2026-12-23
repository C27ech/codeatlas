"""Common storage-state kernel for alias-conditioned fields and object lifecycles.

Five identities are kept separate: object/instance, storage location (field or
byte interval), storage state (versioned content), read/result value, and the
operation that actually read/wrote.  Conditional branches are explicit joint
states, not independent marginal sets.  Synthetic T29/T31 scenarios exercise
the same interface a frontend can feed with observed accesses and explicit
alias/layout/lifetime evidence.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple


def _merge_condition_results(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Keep every branch's condition/object/state; extract only common value/provider.

    Equal values and providers never erase branch-specific object or state
    identities.  Callers that need a definite value must check ``conditional``
    or the branch set.
    """
    if len(rows) == 1:
        out = dict(rows[0])
        out["conditional"] = False
        out["branches"] = []
        return out
    all_same_value = all(r.get("value") == rows[0].get("value") for r in rows)
    all_same_provider = all(r.get("provider") == rows[0].get("provider") for r in rows)
    out: Dict[str, Any] = {
        "conditional": True,
        "branches": [dict(r) for r in rows],
        "value": rows[0].get("value") if all_same_value else None,
        "provider": rows[0].get("provider") if all_same_provider else None,
    }
    for key in ("read_op", "ref", "field"):
        if all(r.get(key) == rows[0].get(key) for r in rows):
            out[key] = rows[0].get(key)
    if all(r.get("source_value") == rows[0].get("source_value") for r in rows):
        out["source_value"] = rows[0].get("source_value")
    return out


class FieldAliasStore:
    """Equal-width object-field accesses under explicit alias constraints.

    ``alias`` is ``"same"``, ``"disjoint"`` or ``"unknown"``.  More than two
    reference names are explicitly unsupported (the complete equality-partition
    set is required before extending to three or more references).
    """
    CONDITIONS = {"same": "same_object", "disjoint": "distinct_objects"}

    def __init__(self, alias: str = "unknown", refs: Sequence[str] = ("p", "q"),
                 field_name: str = "fuel", entry_value: Any = 10):
        if alias not in ("same", "disjoint", "unknown"):
            raise ValueError("alias must be same/disjoint/unknown")
        if len(list(refs)) > 2:
            raise NotImplementedError(
                "FieldAliasStore 仅显式支持至多两个引用；三个及以上引用需要完整别名等价划分，当前不降级为全同址/全分离")
        self.alias = alias
        self.refs = list(refs)
        self.field = field_name
        self.entry_value = entry_value
        self._seq = 0
        self._used_ops: set = set()
        self.events: List[Dict[str, Any]] = []
        if alias == "same":
            branches = [(self.CONDITIONS["same"], {r: "obj:p" for r in self.refs})]
        elif alias == "disjoint":
            branches = [(self.CONDITIONS["disjoint"], {r: "obj:" + r for r in self.refs})]
        else:
            branches = [(self.CONDITIONS["same"], {r: "obj:p" for r in self.refs}),
                        (self.CONDITIONS["disjoint"], {r: "obj:" + r for r in self.refs})]
        self._branches: List[Dict[str, Any]] = []
        for cond, mapping in branches:
            objects: Dict[str, Dict[str, Any]] = {}
            for uid in set(mapping.values()):
                objects[uid] = {}
                objects[uid][self.field] = self._entry_slot(uid, self.field)
            self._branches.append({"condition": cond, "mapping": mapping,
                                   "objects": objects})

    def _entry_slot(self, uid: str, fname: str) -> Dict[str, Any]:
        has_entry = (fname == self.field)
        return {"value": self.entry_value if has_entry else None,
                "entry_value": self.entry_value if has_entry else None,
                "state": "entry:%s:%s" % (uid, fname),
                "provider": ("entry:%s:%s" % (uid, fname)) if has_entry else "uninitialized",
                "write_op": None, "state_version": 1, "initialized": has_entry}

    def _register_op(self, op: str) -> None:
        self._used_ops.add(str(op))
        digits = "".join(ch for ch in str(op) if ch.isdigit())
        if digits:
            self._seq = max(self._seq, int(digits))

    def _fresh_op(self, prefix: str) -> str:
        while True:
            self._seq += 1
            op = "%s%d" % (prefix, self._seq)
            if op not in self._used_ops:
                self._used_ops.add(op)
                return op

    def _slot(self, branch: Dict[str, Any], uid: str, fname: str) -> Dict[str, Any]:
        objs = branch["objects"].setdefault(uid, {})
        if fname not in objs:
            objs[fname] = self._entry_slot(uid, fname)
        return objs[fname]

    def _write_one(self, branch: Dict[str, Any], ref: str, value: Any, fname: str,
                   op: str) -> Dict[str, Any]:
        if ref not in branch["mapping"]:
            raise ValueError("unknown reference %r" % ref)
        uid = branch["mapping"][ref]
        slot = self._slot(branch, uid, fname)
        pre_value, pre_state = slot["value"], slot["state"]
        self._seq += 1
        post_state = "%s:%s:%s" % (uid, fname, self._seq)
        slot.update({"value": value, "state": post_state, "provider": op,
                     "write_op": op, "pre_state": pre_state, "pre_value": pre_value,
                     "state_version": int(slot.get("state_version") or 0) + 1,
                     "initialized": True})
        delta = ((value - pre_value) if isinstance(value, (int, float))
                 and isinstance(pre_value, (int, float)) else None)
        return {"condition": branch["condition"], "object": uid, "field": fname,
                "pre_value": pre_value, "pre_state": pre_state, "value": value,
                "post_state": post_state, "provider": op, "delta": delta,
                "direction": ("increase" if delta is not None and delta > 0 else
                              "decrease" if delta is not None and delta < 0 else
                              "unchanged" if delta == 0 else "unknown")}

    def write(self, ref: str, value: Any, op: Optional[str] = None,
              field_name: Optional[str] = None) -> Dict[str, Any]:
        fname = field_name or self.field
        if op is None:
            op = self._fresh_op("w")
        else:
            self._register_op(op)
        rows: List[Dict[str, Any]] = []
        for branch in self._branches:
            row = self._write_one(branch, ref, value, fname, op)
            rows.append(row)
            self.events.append({"kind": "write", "branch": branch["condition"],
                                "object": row["object"], "field": fname,
                                "value": value, "op": op, "pre_state": row["pre_state"],
                                "post_state": row["post_state"]})
        if len(rows) == 1:
            out = dict(rows[0]); out.update({"op": op, "ref": ref, "branches": [],
                                             "conditional": False})
            return out
        return {"op": op, "ref": ref, "branches": rows, "conditional": True,
                "value": None, "provider": None}

    def write_branches(self, ref: str, values_by_condition: Dict[str, Any],
                       op: Optional[str] = None, field_name: Optional[str] = None) -> Dict[str, Any]:
        """Write branch-specific values (e.g. reread+2) into each joint state."""
        fname = field_name or self.field
        if op is None:
            op = self._fresh_op("w")
        else:
            self._register_op(op)
        rows: List[Dict[str, Any]] = []
        for branch in self._branches:
            cond = branch["condition"]
            if cond not in values_by_condition:
                raise ValueError("missing branch value for %s" % cond)
            value = values_by_condition[cond]
            row = self._write_one(branch, ref, value, fname, op)
            rows.append(row)
            self.events.append({"kind": "write", "branch": cond,
                                "object": row["object"], "field": fname,
                                "value": value, "op": op, "pre_state": row["pre_state"],
                                "post_state": row["post_state"]})
        return {"op": op, "ref": ref, "branches": rows, "conditional": len(rows) > 1,
                "value": rows[0]["value"] if len({r["value"] for r in rows}) == 1 else None,
                "provider": rows[0]["provider"] if len({r["provider"] for r in rows}) == 1 else None}

    def _read_row(self, branch: Dict[str, Any], ref: str, fname: str,
                  op: str, include_state: bool = True) -> Dict[str, Any]:
        if ref not in branch["mapping"]:
            raise ValueError("unknown reference %r" % ref)
        uid = branch["mapping"][ref]
        objs = branch["objects"].get(uid, {})
        if fname not in objs:
            slot = self._entry_slot(uid, fname)  # do not mutate branch objects on read
        else:
            slot = objs[fname]
        row = {"condition": branch["condition"], "object": uid, "field": fname,
               "value": slot.get("value"), "provider": slot.get("provider"),
               "source_value": slot.get("value"), "state": slot.get("state"),
               "initialized": bool(slot.get("initialized")), "read_op": op}
        if not include_state:
            row.pop("state", None)
        return row

    def read(self, ref: str, op: Optional[str] = None,
             field_name: Optional[str] = None) -> Dict[str, Any]:
        fname = field_name or self.field
        if op is None:
            op = self._fresh_op("r")
        else:
            self._register_op(op)
        rows = [self._read_row(branch, ref, fname, op) for branch in self._branches]
        for row in rows:
            self.events.append({"kind": "read", "branch": row["condition"],
                                "object": row["object"], "field": fname,
                                "value": row["value"], "op": op, "state": row["state"],
                                "provider": row["provider"]})
        merged = _merge_condition_results(rows)
        merged.update({"read_op": op, "ref": ref, "field": fname,
                       "read_result": "%s:%s#%s" % (ref, fname, op)})
        return merged

    def state_of(self, ref: str, field_name: Optional[str] = None) -> Dict[str, Any]:
        fname = field_name or self.field
        rows = []
        for branch in self._branches:
            row = self._read_row(branch, ref, fname, "", include_state=True)
            row.pop("read_op", None)
            rows.append(row)
        return _merge_condition_results(rows)


def t29_alias_scenarios() -> Dict[str, Any]:
    """Four fixed T29/T32-linked scenarios under same / disjoint / unknown alias."""
    out: Dict[str, Any] = {}
    for alias in ("same", "disjoint", "unknown"):
        # 1) p writes 1, q writes 2, read p.
        st = FieldAliasStore(alias, entry_value=10)
        w1 = st.write("p", 1, "write:p=1")
        w2 = st.write("q", 2, "write:q=2")
        r1 = st.read("p", "read:p")
        one = {"write_p": w1, "write_q": w2, "read_p": r1}

        # 2) p entry 10, save old, q writes 1, p writes max(0, old-2)=8.
        st = FieldAliasStore(alias, entry_value=10)
        old = st.read("p", "read:old")
        wq2 = st.write("q", 1, "write:q=1")
        wp2 = st.write("p", max(0, 10 - 2), "write:p=max(0,old-2)")
        r2 = st.read("p", "read:exit")
        two = {"old_read": old, "write_q": wq2, "write_p": wp2, "exit": r2,
               "prewrite_delta": (wp2["delta"] if not wp2.get("conditional")
                                  else [b["delta"] for b in wp2["branches"]])}

        # 3) p entry 10, q writes 99, reread p, add 2, branch-specific write p, reread exit.
        st = FieldAliasStore(alias, entry_value=10)
        wq3 = st.write("q", 99, "write:q=99")
        rr = st.read("p", "reread:p")
        if rr.get("conditional") and rr.get("branches"):
            values = {}
            for b in rr["branches"]:
                if not isinstance(b.get("value"), int):
                    raise ValueError("reread value for branch %s is unknown" % b.get("condition"))
                values[b["condition"]] = b["value"] + 2
            wp3 = st.write_branches("p", values, "write:p=reread+2")
        else:
            wp3 = st.write("p", rr["value"] + 2, "write:p=reread+2")
        r3 = st.read("p", "read:exit")
        three = {"write_q": wq3, "reread": rr, "write_p": wp3, "exit": r3, "result": r3}

        # 4) p entry 10, reduce p to 8 (proof 10->8), then q writes 99.
        st = FieldAliasStore(alias, entry_value=10)
        first = st.write("p", 8, "write:p=8")
        wq4 = st.write("q", 99, "write:q=99")
        r4 = st.read("p", "read:p_after_q")
        if r4.get("conditional") and r4.get("branches"):
            branches = []
            for b in r4["branches"]:
                delta = b["value"] - 10
                branches.append({
                    "condition": b["condition"], "value": b["value"], "entry_value": 10,
                    "delta": delta, "state": b.get("state"), "provider": b.get("provider"),
                    "direction": ("increase" if delta > 0 else "decrease" if delta < 0 else "unchanged"),
                })
            net = {"conditional": True, "branches": branches, "value": None, "provider": None}
        else:
            delta = r4["value"] - 10
            net = {"conditional": False, "value": r4["value"], "entry_value": 10,
                   "delta": delta, "provider": r4.get("provider"),
                   "direction": ("increase" if delta > 0 else "decrease" if delta < 0 else "unchanged")}
        four = {"first_write": first, "write_q": wq4, "final_read": r4, "net": net}
        out[alias] = {"alias_overwrite_read": one, "prewrite_direction": two,
                      "reread_plus": three, "reduce_then_other_write": four}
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


class LifecycleModel:
    """Byte-level object storage with explicit lifetimes, layouts and conditional joint states."""

    def __init__(self) -> None:
        self.instances: Dict[str, LifetimeInstance] = {}
        self._branches: List[Dict[str, Any]] = [
            {"condition": None, "initialized": {}, "physical": {}, "last_choice": None}
        ]
        self.events: List[Dict[str, Any]] = []
        self._seq = 0
        self._lifetime_seq = 0
        self._state_seq = 0
        self._used_ops: set = set()

    def _register_op(self, op: str) -> None:
        self._used_ops.add(str(op))
        digits = "".join(ch for ch in str(op) if ch.isdigit())
        if digits:
            self._seq = max(self._seq, int(digits))

    def _fresh_op(self, prefix: str) -> str:
        while True:
            self._seq += 1
            op = "%s%d" % (prefix, self._seq)
            if op not in self._used_ops:
                self._used_ops.add(op)
                return op

    @property
    def physical(self) -> Dict[int, Dict[str, Any]]:
        """Primary deterministic/physical view (first joint state)."""
        return self._branches[0]["physical"]

    def allocate(self, instance_id: str, allocation_site: str, address: int, *,
                 layout: Optional[Dict[str, Tuple[int, int]]] = None,
                 candidate_layouts: Optional[List[Dict[str, Tuple[int, int]]]] = None,
                 lifetime_id: Optional[str] = None) -> LifetimeInstance:
        self._lifetime_seq += 1
        lt = lifetime_id or "lt:%s:%d" % (instance_id, self._lifetime_seq)
        norm_layout = ({str(k): (int(v[0]), int(v[1])) for k, v in layout.items()}
                       if layout is not None else None)
        norm_candidates = [
            {str(k): (int(v[0]), int(v[1])) for k, v in cand.items()}
            for cand in (candidate_layouts or [])
        ]
        inst = LifetimeInstance(instance_id=instance_id, allocation_site=allocation_site,
                                address=int(address), lifetime_id=lt, layout=norm_layout,
                                candidate_layouts=norm_candidates)
        self.instances[instance_id] = inst
        ev = {"kind": "allocate", "instance": instance_id, "site": allocation_site,
              "address": int(address), "lifetime": lt, "layout": norm_layout,
              "candidate_layouts": norm_candidates}
        self.events.append(ev)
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
        candidates: List[str] = []
        for layout in inst.candidate_layouts:
            for fname, (lo, w) in layout.items():
                if lo == offset and w == width and fname not in candidates:
                    candidates.append(fname)
        return None, candidates

    def _write_branch(self, branch: Dict[str, Any], inst: LifetimeInstance,
                      offset: int, width: int, value: int, op: str) -> Dict[str, Any]:
        field_name, candidates = self._field_for(inst, offset, width)
        n = int(value) & ((1 << (8 * width)) - 1)
        for i in range(width):
            byte = (n >> (8 * i)) & 0xFF
            addr = inst.address + offset + i
            branch["initialized"][addr] = byte
            self._state_seq += 1
            branch["physical"][addr] = {
                "byte": byte, "instance": inst.instance_id,
                "lifetime": inst.lifetime_id, "site": inst.allocation_site,
                "field": field_name, "op": op,
                "state": "state:%s:%d" % (inst.instance_id, self._state_seq),
                "offset": offset, "width": width, "source_byte": i,
            }
        return {"kind": "write", "instance": inst.instance_id,
                "site": inst.allocation_site, "lifetime": inst.lifetime_id,
                "address": inst.address + offset, "offset": offset, "width": width,
                "value": value, "field": field_name, "candidate_fields": candidates,
                "op": op, "branch": branch.get("condition"),
                "initialized": sorted(range(offset, offset + width))}

    def write(self, instance_id: str, offset: int, width: int, value: int, *,
              op: Optional[str] = None) -> Dict[str, Any]:
        if instance_id not in self.instances or not self.instances[instance_id].alive:
            raise ValueError("cannot write through ended/unknown lifetime %s" % instance_id)
        inst = self.instances[instance_id]
        if op is None:
            op = self._fresh_op("write")
        else:
            self._register_op(op)
        rec: Optional[Dict[str, Any]] = None
        for branch in self._branches:
            rec = self._write_branch(branch, inst, offset, width, value, op)
        assert rec is not None
        event = dict(rec)
        event.pop("branch", None)
        event["kind"] = "write"
        event["initialized"] = sorted({i for b in self._branches for i in b["initialized"]})
        self.events.append(event)
        return rec

    def _read_branch(self, branch: Dict[str, Any], inst: LifetimeInstance,
                     offset: int, width: int, op: str) -> Dict[str, Any]:
        field_name, candidates = self._field_for(inst, offset, width)
        initialized_bytes: List[int] = []
        missing: List[int] = []
        residuals: List[Dict[str, Any]] = []
        prov: List[Dict[str, Any]] = []
        init_bytes = branch["initialized"]
        phys_map = branch["physical"]
        for i in range(width):
            addr = inst.address + offset + i
            phys = phys_map.get(addr)
            if addr in init_bytes and phys is not None and phys.get("instance") == inst.instance_id \
                    and phys.get("lifetime") == inst.lifetime_id:
                initialized_bytes.append(int(init_bytes[addr]))
                prov.append({"byte_offset": i, "address": addr, "byte": phys.get("byte"),
                             "write_op": phys.get("op"), "write_state": phys.get("state"),
                             "instance": phys.get("instance"), "lifetime": phys.get("lifetime"),
                             "field": field_name, "source_byte": phys.get("source_byte")})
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
            status = "initialized"
        else:
            value = None
            status = "uninitialized" if len(missing) == width else "partially_uninitialized"
        return {"kind": "read", "instance": inst.instance_id, "site": inst.allocation_site,
                "lifetime": inst.lifetime_id, "address": inst.address + offset,
                "offset": offset, "width": width, "op": op, "status": status,
                "initialized": not missing, "value": value,
                "field": field_name,
                "field_status": ("known" if field_name else ("candidate" if candidates else "unknown")),
                "candidates": candidates,
                "business_name": field_name if field_name and not missing else None,
                "provenance": prov, "missing_bytes": missing,
                "residual_bytes": residuals,
                "residual_from": sorted({str(r.get("previous_instance")) for r in residuals
                                         if r.get("previous_instance")})}

    def read(self, instance_id: str, offset: int, width: int, *,
             op: Optional[str] = None) -> Dict[str, Any]:
        if instance_id not in self.instances:
            raise ValueError("unknown instance %s" % instance_id)
        inst = self.instances[instance_id]
        if not inst.alive:
            return {"status": "ended_lifetime", "value": None, "initialized": False,
                    "field": None, "candidates": [], "offset": offset, "width": width,
                    "instance": instance_id, "provenance": [], "residual_bytes": [],
                    "residual_from": []}
        if op is None:
            op = self._fresh_op("read")
        else:
            self._register_op(op)
        rows = [self._read_branch(branch, inst, offset, width, op) for branch in self._branches]
        for branch, row in zip(self._branches, rows):
            row["condition"] = branch["condition"]
            self.events.append({k: row.get(k) for k in ("instance", "site", "lifetime", "offset",
                                                       "width", "op", "status", "value", "field",
                                                       "candidates")} | {"kind": "read"})
        if len(rows) == 1:
            return rows[0]
        top = dict(rows[0])
        top.update({"conditional": True, "branches": rows, "value": None,
                    "business_name": None, "provenance": [], "residual_bytes": [],
                    "missing_bytes": sorted({m for r in rows for m in r.get("missing_bytes") or []})})
        if all(r.get("value") == rows[0].get("value") for r in rows):
            top["value"] = rows[0].get("value")
        top["status"] = rows[0].get("status") if all(r.get("status") == rows[0].get("status") for r in rows) else "conditional"
        return top

    def ambiguous_write(self, candidates: Sequence[str], offset: int, width: int,
                        value: int, *, op: Optional[str] = None,
                        record: bool = True) -> Dict[str, Any]:
        """Conditional write that actually updates one joint state per live target."""
        live = [c for c in candidates if c in self.instances and self.instances[c].alive]
        if not live:
            raise ValueError("no live candidate instances for conditional write")
        if op is None:
            op = self._fresh_op("ambiguous-write")
        else:
            self._register_op(op)
        new_branches: List[Dict[str, Any]] = []
        rows: List[Dict[str, Any]] = []
        for branch in self._branches:
            for target in live:
                inst = self.instances[target]
                # Snapshot this branch before updating the selected instance.
                pre = self._read_branch(branch, inst, offset, width, op)
                target_cond = "target_instance == %s" % target
                cond = target_cond if not branch.get("condition") else "%s and %s" % (branch["condition"], target_cond)
                nb = {"condition": cond,
                      "initialized": dict(branch["initialized"]),
                      "physical": {a: dict(c) for a, c in branch["physical"].items()},
                      "last_choice": target}
                row = self._write_branch(nb, inst, offset, width, value, op)
                nb["condition"] = cond
                new_branches.append(nb)
                rows.append({"condition": cond, "target": target,
                             "address": inst.address + offset, "offset": offset,
                             "width": width, "value": value, "op": op,
                             "pre_value": pre.get("value"),
                             "pre_status": pre.get("status"),
                             "pre_branch_condition": branch.get("condition"),
                             "post_state": row.get("branch") or nb["condition"]})
        self._branches = new_branches
        if record:
            ev = {"kind": "conditional_write", "candidates": list(live), "offset": offset,
                  "width": width, "value": value, "op": op}
            self.events.append(ev)
        return {"conditional": True, "op": op, "branches": rows, "value": None,
                "provider": None}

    def ambiguous_read(self, candidates: Sequence[str], offset: int, width: int, *,
                       same_reference: bool = False) -> Dict[str, Any]:
        """Read one of the candidate instances; ``same_reference`` follows the last chosen target."""
        live = [c for c in candidates if c in self.instances and self.instances[c].alive]
        if not live:
            raise ValueError("no live candidate instances for conditional read")
        rows: List[Dict[str, Any]] = []
        for branch in self._branches:
            targets = live
            if same_reference and branch.get("last_choice") in live:
                targets = [branch["last_choice"]]
            for target in targets:
                rec = self._read_branch(branch, self.instances[target], offset, width, "")
                tcond = "object is %s" % target
                cond = tcond if not branch.get("condition") else "%s and %s" % (branch["condition"], tcond)
                rows.append({"condition": cond, "target": target, "value": rec.get("value"),
                             "status": rec.get("status"), "field": rec.get("field"),
                             "instance": target})
        return {"conditional": True, "branches": rows, "value": None}

    def revoke_layout_mapping(self, instance_id: str) -> None:
        """Drop a promoted field layout; retain it as a candidate and keep physical bytes."""
        inst = self.instances[instance_id]
        if inst.layout is not None:
            inst.candidate_layouts.append(dict(inst.layout))
            inst.layout = None
        self.events.append({"kind": "revoke_layout", "instance": instance_id})

    def replay(self, events: Iterable[Dict[str, Any]]) -> "LifecycleModel":
        """Incrementally rebuild joint states, layouts, revocations and op counters."""
        other = LifecycleModel()
        evs = list(events)
        for ev in evs:
            kind = ev.get("kind")
            if ev.get("op"):
                other._register_op(ev["op"])
            if kind == "allocate":
                other.allocate(ev["instance"], ev.get("site", ""), int(ev.get("address", 0)),
                               layout=ev.get("layout"), candidate_layouts=ev.get("candidate_layouts"),
                               lifetime_id=ev.get("lifetime"))
            elif kind == "write":
                other.write(ev["instance"], int(ev.get("offset", 0)), int(ev.get("width", 1)),
                            int(ev.get("value", 0)), op=ev.get("op"))
            elif kind == "end_lifetime":
                if ev["instance"] in other.instances:
                    other.end_lifetime(ev["instance"])
            elif kind == "conditional_write":
                other.ambiguous_write(list(ev.get("candidates") or []),
                                      int(ev.get("offset", 0)), int(ev.get("width", 1)),
                                      int(ev.get("value", 0)), op=ev.get("op"), record=False)
            elif kind == "revoke_layout":
                if ev["instance"] in other.instances:
                    other.revoke_layout_mapping(ev["instance"])
        for ev in evs:
            if ev.get("op"):
                other._register_op(ev["op"])
        return other
