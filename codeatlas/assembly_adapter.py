"""Map assembly frontend results into the shared relation graph and evidence model.

The assembly frontend owns instruction semantics and yields per-build function
results with real addresses. This adapter keeps source and artifact identities
separate (`asm:<build>:<symbol>`), attaches actual transfers to instruction
operations, records context-specific callbacks through inlined `apply`, and
emits normal-return / transfer / effect claims. It never invents an `apply`
call for an optimised build and never claims a value proof outside u32.
"""
from __future__ import annotations

import ast
import re
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .builder import _source_evidence, _sha, _short, _span_dict

ARCH_LABELS = {"x86_64": "x86-64", "arm64": "ARM64"}


def _hex(addr: Optional[int], fallback: Optional[str] = None) -> Optional[str]:
    if fallback:
        return fallback
    return f"0x{addr:x}" if isinstance(addr, int) else None


def _asm_id(bid: str, name: str) -> str:
    return f"asm:{bid}:{name}"


def _strip_underscore(name: Optional[str]) -> Optional[str]:
    if name and name.startswith("_"):
        return name[1:]
    return name


def _poly_from_text(result: Optional[str], numeric_params: Iterable[str], domain: str = "u32") -> Optional[Dict[str, int]]:
    """Compute a polynomial normal form for simple assembly result expressions.

    Handles literals and +,-,*. Conditions, max/min and opaque tokens return None.
    """
    if not result:
        return None
    text = str(result).strip()
    if not re.fullmatch(r"[A-Za-z0-9_()+\-* \t]+", text):
        return None
    if "?" in text or "max(" in text or "min(" in text or "$r" in text:
        return None
    try:
        node = ast.parse(text, mode="eval").body
    except SyntaxError:
        return None
    numeric = set(numeric_params)
    mod = 2 ** 32 if domain == "u32" else None

    def add(poly: Dict[Tuple[str, ...], int], mon: Tuple[str, ...], coef: int) -> None:
        val = poly.get(mon, 0) + coef
        if mod is not None:
            val %= mod
        if val:
            poly[mon] = val
        else:
            poly.pop(mon, None)

    def walk(n: ast.AST) -> Dict[Tuple[str, ...], int]:
        if isinstance(n, ast.Expression):
            return walk(n.body)
        if isinstance(n, ast.Constant) and type(n.value) is int:
            c = n.value % mod if mod is not None else n.value
            return {(): c} if c else {}
        if isinstance(n, ast.Name) and n.id in numeric:
            return {(n.id,): 1}
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub):
            return {m: (-c) % mod if mod is not None else -c for m, c in walk(n.operand).items()}
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.UAdd):
            return walk(n.operand)
        if isinstance(n, ast.BinOp) and isinstance(n.op, (ast.Add, ast.Sub, ast.Mult)):
            a, b = walk(n.left), walk(n.right)
            if isinstance(n.op, ast.Mult):
                out: Dict[Tuple[str, ...], int] = {}
                for m, x in a.items():
                    for k, y in b.items():
                        add(out, tuple(sorted(m + k)), x * y)
                return out
            out = dict(a)
            for m, c in b.items():
                add(out, m, c if isinstance(n.op, ast.Add) else -c)
            return out
        raise ValueError("not polynomial")

    try:
        poly = walk(node)
    except (ValueError, TypeError):
        return None
    sig: Dict[str, int] = {}
    for mon, coef in poly.items():
        if not mon:
            key = "1"
        else:
            counts: Dict[str, int] = {}
            for nm in mon:
                counts[nm] = counts.get(nm, 0) + 1
            key = "*".join(f"{nm}^{counts[nm]}" if counts[nm] > 1 else nm for nm in sorted(counts))
        if coef:
            sig[key] = coef
    if not sig:
        sig["1"] = 0
    return sig


def _normalise_op_kind(kind: Any) -> str:
    k = str(kind or "compute").lower()
    return {"load": "read", "store": "write", "memory": "compute"}.get(k, k)


def _fallback_span(fr: Dict[str, Any], raw: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    fspan = dict(fr.get("span") or {})
    if raw is None:
        return {
            "start_line": fspan.get("start_line", 1), "start_col": fspan.get("start_col", 1),
            "end_line": fspan.get("start_line", 1), "end_col": fspan.get("start_col", 1),
            "start_offset": 0, "end_offset": 0,
            **{k: fspan[k] for k in ("address", "address_hex", "section") if k in fspan},
        }
    line = raw.get("line") or fspan.get("start_line", 1)
    col = raw.get("col") or 2
    label = str(raw.get("label") or "")
    sp: Dict[str, Any] = {
        "start_line": line, "start_col": col, "end_line": line,
        "end_col": col + max(1, len(label)), "start_offset": 0, "end_offset": 0,
    }
    addr = raw.get("address")
    if addr is not None:
        sp["address"] = addr
        sp["address_hex"] = raw.get("address_hex") or _hex(addr)
    sp["section"] = "__TEXT,__text"
    return sp


def _ensure_unknown(builder: Any, *, op: Dict[str, Any], name: str, summary: str,
                    suffix: str = "") -> str:
    uid = f"unknown:{op['id']}" + (f":{suffix}" if suffix else "")
    if uid in builder.entity_by_id:
        return uid
    builder.add_entity({
        "id": uid, "kind": "unknown_target", "name": name,
        "qualified_name": f"{name} · 未闭合转移目标", "path": op["path"],
        "file_id": op["file_id"], "language": "assembly", "span": op["span"],
        "summary": summary, "behavior_tags": ["unknown_target"], "structure_tags": [],
        "for_operation": op["id"], "caller": op.get("function"),
    })
    return uid


class _AsmIntegrator:
    def __init__(self, builder: Any):
        self.b = builder
        self.build_functions: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self.op_at: Dict[Tuple[str, str, int], Dict[str, Any]] = {}
        self.op_at_hex: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        self.ops_at_line: Dict[Tuple[str, str, int], List[Dict[str, Any]]] = {}
        self.fn_meta: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.build_diags: List[Dict[str, Any]] = []
        self.value_graph_builds: List[Dict[str, Any]] = []
        self.value_graph_counts: Dict[str, int] = {"values": 0, "states": 0, "locations": 0,
                                                   "uses": 0, "defs": 0, "reads": 0, "writes": 0,
                                                   "flows_to": 0}

    # -------- creation --------
    def integrate_build(self, item: Dict[str, Any]) -> None:
        b = self.b
        meta = item.get("meta") or {}
        analysis = item.get("analysis") or {}
        if not isinstance(analysis, dict) or not isinstance(analysis.get("functions"), dict):
            return
        ab = analysis.get("build") or {}
        bid = str(ab.get("id") or meta.get("id") or "build")
        arch = str(meta.get("architecture") or "")
        if not arch or arch == "unknown":
            arch = str(ab.get("architecture") or "unknown")
        opt = str(meta.get("optimization") or "")
        if not opt or opt == "unknown":
            opt = str(ab.get("optimization") or "unknown")
        arch_label = ARCH_LABELS.get(arch, arch.upper())
        asm_rel = meta.get("file_path") or meta.get("assembly") or ab.get("assembly") or ""
        file_id = b.path_file_id.get(asm_rel)
        listing_rel = meta.get("listing_path") or meta.get("listing")
        listing_file_id = b.path_file_id.get(listing_rel) if listing_rel else None
        source_rel = meta.get("source") or ab.get("source")
        source_verified = bool(meta.get("source_verified"))
        source_file_id = b.path_file_id.get(source_rel) if (source_rel and source_verified) else None
        source_program = b.source_programs.get(source_rel) if (source_rel and source_verified) else None
        obj_hash = meta.get("object_hash") or ab.get("object_hash") or ""
        source_hash = meta.get("measured_source_hash") or meta.get("source_hash") or ab.get("source_hash") or ""
        build_entry = {
            "id": bid, "label": f"{arch_label} · {opt}", "architecture": arch,
            "optimization": opt, "file_id": file_id, "listing_file_id": listing_file_id,
            "object_hash": obj_hash, "object_hash_short": obj_hash[:12],
            "source_file_id": source_file_id, "source_hash": source_hash,
            "manifest_source_hash": meta.get("manifest_source_hash") or source_hash,
            "source_hash_matches": bool(meta.get("source_hash_matches", source_verified)),
            "object_hash_matches": bool(meta.get("object_hash_matches", True)),
            "source_verified": source_verified,
            "compiler": meta.get("compiler") or ab.get("compiler") or "unknown",
            "flags": meta.get("flags") or ab.get("flags") or "",
            "section": ab.get("section") or "__TEXT,__text",
            "is_default": arch == "arm64" and opt == "O2",
            "functions": [],
        }
        b.builds.append(build_entry)
        b.build_info[bid] = build_entry
        self.build_functions[bid] = {}
        fs = analysis.get("functions") or {}
        for fname, fr in fs.items():
            if not isinstance(fr, dict):
                continue
            entity = self._make_entity(bid, arch, opt, fname, fr, meta, analysis, asm_rel, file_id)
            self.build_functions[bid][fname] = {"fr": fr, "entity": entity, "ops": []}
            self.fn_meta[(bid, fname)] = {"fr": fr, "entity": entity}
        # Operations for each function (so cross-function context maps exist).
        for fname in list(self.build_functions[bid]):
            self._make_function_ops(bid, fname)
        # Optional value/state version extension: registers and fixed stack slots.
        for fname in list(self.build_functions[bid]):
            try:
                self._make_value_graph(bid, fname)
            except Exception as exc:
                self.build_diags.append({
                    "severity": "warning", "code": "asm-value-graph-error",
                    "path": asm_rel, "line": 1,
                    "message": "函数 %s 的值版本扩展生成失败，基础汇编分析保留：%s: %s" % (
                        fname, type(exc).__name__, exc),
                })
        # Relations, contexts, claims.
        for fname in list(self.build_functions[bid]):
            self._make_function_relations(bid, fname)
        for fname in list(self.build_functions[bid]):
            self._make_function_claims(bid, fname)
        # Build function listing and source mapping.
        for fname, data in self.build_functions[bid].items():
            ent = data["entity"]
            build_entry["functions"].append({
                "name": fname, "entity_id": ent["id"],
                "entry_address": ent.get("entry_address"), "entry_hex": ent.get("entry_hex"),
            })
            if source_program is not None and fname in source_program.functions:
                src_ent_id = b.fn_id_by_path_name.get((source_rel, fname))
                if src_ent_id:
                    b.add_relation(
                        "MAPS_TO", src_ent_id, ent["id"],
                        label=f"源码 {fname} → 制品 {build_entry['label']}",
                        certainty="proved", span=ent["span"],
                        scope={"build_id": bid, "source_hash": source_hash, "object_hash": obj_hash},
                        qualifiers={"basis": "manifest source mapping + identical symbol",
                                    "source_file": source_rel, "optimization": opt,
                                    "architecture": arch, "source_hash": source_hash},
                    )
        build_entry["functions"].sort(key=lambda f: (f.get("entry_address") is None, f.get("entry_address") or 0, f["name"]))

    def _make_entity(self, bid: str, arch: str, opt: str, fname: str, fr: Dict[str, Any],
                     meta: Dict[str, Any], analysis: Dict[str, Any], asm_rel: str,
                     file_id: Optional[str]) -> Dict[str, Any]:
        b = self.b
        eid = _asm_id(bid, fname)
        raw_params = fr.get("params") or []
        params: List[Dict[str, Any]] = []
        for p in raw_params:
            if isinstance(p, dict):
                params.append({"name": p.get("name") or "arg", "kind": p.get("kind") or "num",
                               "type": p.get("kind") or "num", "register": p.get("register")})
        numeric_params = [p["name"] for p in params if p.get("kind") in ("num", "bool")]
        poly_sig = _poly_from_text(fr.get("result"), numeric_params, "u32")
        tags = list(fr.get("tags") or fr.get("behavior_tags") or [])
        effects = fr.get("effects") or []
        calls = fr.get("calls") or []
        transfers = fr.get("transfers") or []
        contexts = fr.get("call_contexts") or []
        status = fr.get("status") or "unknown"
        result = fr.get("result")
        if status == "unknown":
            if "unknown" not in tags:
                tags.append("unknown")
        if effects:
            for t in ("has_external_call", "has_calls"):
                if t not in tags:
                    tags.append(t)
            if any(e.get("when") for e in effects):
                if "has_conditional_external_call" not in tags:
                    tags.append("has_conditional_external_call")
            if any(not e.get("when") for e in effects):
                if "has_unconditional_external_call" not in tags:
                    tags.append("has_unconditional_external_call")
        if calls and "has_calls" not in tags:
            tags.append("has_calls")
        if transfers and "has_transfers" not in tags:
            tags.append("has_transfers")
        if any(t.get("target_kind") in ("tail_call", "tail_jump") for t in transfers):
            if "tail_transfer" not in tags:
                tags.append("tail_transfer")
        if any(t.get("condition") for t in transfers):
            if "conditional_target" not in tags:
                tags.append("conditional_target")
        if result and "?" in str(result) and "conditional_result" not in tags:
            tags.append("conditional_result")
        if poly_sig == {"x": 2} and "returns_double" not in tags:
            tags.append("returns_double")
        if isinstance(result, str) and result.strip() == "0" and "returns_zero" not in tags:
            tags.append("returns_zero")
        if isinstance(result, str) and re.fullmatch(r"\d+", result.strip()) and "returns_constant" not in tags:
            tags.append("returns_constant")
        if (status == "modeled" and not effects and not (fr.get("exceptions") or [])
                and not (fr.get("reads") or fr.get("writes")) and "pure_candidate" not in tags):
            tags.append("pure_candidate")
        if any(r.get("target") is None for r in transfers + calls + contexts) and "unknown_target" not in tags:
            tags.append("unknown_target")
        if tags and tags[-1] == "partial":
            pass
        structure_tags: List[str] = []
        ops = fr.get("operations") or []
        kinds = {o.get("kind") for o in ops}
        if kinds & {"select", "branch"}:
            structure_tags.append("select")
        else:
            structure_tags.append("no_select")
        if kinds & {"transfer"} or transfers:
            structure_tags.append("transfer")
        if calls:
            structure_tags.append("calls")
        else:
            structure_tags.append("leaf")
        fspan = dict(fr.get("span") or _fallback_span(fr))
        for key in ("address", "address_hex"):
            if key not in fspan and key in fr:
                fspan[key] = fr[key]
        metrics = {
            "cyclomatic": 1 + sum(1 for o in ops if o.get("kind") in ("branch", "select", "transfer")),
            "branches": sum(1 for o in ops if o.get("kind") in ("branch", "select")),
            "calls": len(calls), "external_calls": len(effects),
            "reads": len(fr.get("reads") or []), "writes": len(fr.get("writes") or []),
            "unknowns": len(fr.get("unknowns") or []) + sum(1 for o in ops if o.get("kind") == "unknown"),
            "lines": max(1, int(fspan.get("end_line", 1)) - int(fspan.get("start_line", 1)) + 1),
        }
        signature = "(" + ", ".join(f"{p['name']}: {p['kind']}" + (f" [{p['register']}]" if p.get("register") else "")
                                     for p in params) + ") -> " + str(fr.get("result_kind") or "num")
        entity = {
            "id": eid, "kind": "function", "name": fname,
            "qualified_name": f"{bid}::{fname}", "path": asm_rel or (b.inputs.asm_builds[0].get("file_path", "") if getattr(b.inputs, "asm_builds", None) else ""),
            "file_id": file_id, "language": "assembly", "domain": str((analysis.get("build") or {}).get("domain") or "u32"),
            "span": fspan, "signature": signature,
            "params": params, "return_kind": fr.get("result_kind") or "num",
            "status": status, "result": result,
            "normal_return": result if status != "unknown" else None,
            "summary": fr.get("summary") or f"{ARCH_LABELS.get(arch, arch)} {opt} 函数 {fname}",
            "behavior_tags": tags, "structure_tags": structure_tags,
            "metrics": metrics, "poly_signature": poly_sig,
            "call_count": 0, "caller_count": 0, "is_entry_candidate": True,
            "build_id": bid, "architecture": arch, "optimization": opt,
            "entry_address": fr.get("entry_address"), "entry_hex": fr.get("entry_hex") or _hex(fr.get("entry_address")),
            "claim_ids": [],
            "assumptions": list(fr.get("assumptions") or []),
        }
        entity["path"] = asm_rel
        b.add_entity(entity)
        b.asm_fn_by_build_name[(bid, fname)] = eid
        return entity

    def _new_op(self, bid: str, fname: str, fr: Dict[str, Any], raw: Dict[str, Any], seq: int) -> Dict[str, Any]:
        b = self.b
        ent = self.fn_meta[(bid, fname)]["entity"]
        kind = _normalise_op_kind(raw.get("kind"))
        addr = raw.get("address")
        ahex = raw.get("address_hex") or _hex(addr)
        key = ahex or f"L{raw.get('line') or 1}"
        op_id = f"op:asm:{bid}:{fname}:{key}:{kind}:{seq}"
        label = str(raw.get("label") or kind)
        detail = str(raw.get("detail") or "")
        cond = list(raw.get("condition") or [])
        sp = _fallback_span(fr, raw)
        op: Dict[str, Any] = {
            "id": op_id, "kind": kind, "entity_id": ent["id"], "function": fname,
            "path": ent["path"], "file_id": ent["file_id"], "language": "assembly",
            "span": sp, "line": raw.get("line") or sp["start_line"],
            "col": raw.get("col") or sp["start_col"], "label": label, "detail": detail,
            "condition": cond, "strength": "unknown" if kind == "unknown" else ("conditional" if cond else "proved"),
            "evidence_ids": [], "callee_name": None, "callee_entity": None,
            "targets": [], "target_closure": "closed", "call_kind": None,
            "result": None, "effect": kind == "unknown", "args": [], "param_map": {},
            "binding_scope": {"entry": fname, "context": "assembly"},
            "address": addr, "address_hex": ahex, "build_id": bid,
            "location": None, "field_entity": None, "value": raw.get("value"),
            "old_value": None, "new_value": None, "role_labels": [], "arg_origins": [],
        }
        if raw.get("targets"):
            names = [t if isinstance(t, str) else (t.get("name") or t.get("target")) for t in raw.get("targets") or []]
            op["targets"] = [self._target_entry(bid, n, cond if len(names) == 1 else [], raw, fname)
                             for n in names if n]
        if kind == "transfer":
            op["target_closure"] = raw.get("target_closure") or "conditional"
            op["call_kind"] = raw.get("transfer_kind") or raw.get("target_kind") or "tail_call"
        if kind == "select":
            op["target_closure"] = raw.get("target_closure") or ("conditional" if op["targets"] else "closed")
        return op

    def _target_entry(self, bid: str, name: Any, condition: List[str], raw: Optional[Dict[str, Any]] = None,
                      fname: Optional[str] = None) -> Dict[str, Any]:
        target = _strip_underscore(str(name)) if name is not None else None
        ent_id = self.b.asm_fn_by_build_name.get((bid, target)) if target else None
        return {"entity_id": ent_id, "name": target or str(name), "condition": list(condition or []),
                "certainty": "conditional" if condition else "proved"}

    def _make_function_ops(self, bid: str, fname: str) -> None:
        b = self.b
        data = self.build_functions[bid][fname]
        fr, ent = data["fr"], data["entity"]
        ops: List[Dict[str, Any]] = []
        seq_by_addr_kind: Dict[Tuple[Any, str], int] = defaultdict(int)

        def add_op(raw: Dict[str, Any]) -> Dict[str, Any]:
            kind = _normalise_op_kind(raw.get("kind"))
            key = (raw.get("address_hex") or _hex(raw.get("address")), kind)
            # Multiple operations at the same address/kind get increasing sequence numbers.
            seq_by_addr_kind[key] += 1
            op = self._new_op(bid, fname, fr, raw, seq_by_addr_kind[key])
            ops.append(op)
            b.operations.append(op)
            b.op_by_id[op["id"]] = op
            if raw.get("address") is not None:
                self.op_at[(bid, fname, int(raw["address"]))] = op
                self.op_at_hex[(bid, fname, str(raw.get("address_hex") or _hex(raw["address"])))] = op
            try:
                line_no = int(raw.get("line") or 0)
            except (TypeError, ValueError):
                line_no = 0
            if line_no > 0:
                self.ops_at_line.setdefault((bid, fname, line_no), []).append(op)
            return op

        for raw in fr.get("operations") or []:
            if isinstance(raw, dict):
                add_op(raw)
        # Calls absent from the operation stream are synthesized.
        for call in fr.get("calls") or []:
            addr = call.get("address")
            target_op = None
            if addr is not None:
                for op in ops:
                    if op.get("address") == addr and op["kind"] in ("call", "transfer"):
                        target_op = op
                        break
            if target_op is None:
                target_op = add_op({"kind": "call", "address": addr,
                                    "address_hex": call.get("address_hex"),
                                    "line": call.get("line"), "label": "call",
                                    "detail": "间接/直接调用"})
            target_op["kind"] = "call" if target_op["kind"] != "transfer" else target_op["kind"]
            target_op["callee_name"] = _strip_underscore(call.get("target")) or call.get("callee_name") or "?"
            target_op["call_kind"] = call.get("kind") or ("direct" if call.get("target") else "callback")
            if call.get("condition"):
                target_op["condition"] = list(call.get("condition") or [])
                target_op["strength"] = "conditional"
            if call.get("target") and self.b.asm_fn_by_build_name.get((bid, _strip_underscore(call.get("target")))):
                target_op["callee_entity"] = self.b.asm_fn_by_build_name[(bid, _strip_underscore(call.get("target")))]
                target_op["targets"] = [{"entity_id": target_op["callee_entity"], "name": _strip_underscore(call.get("target")),
                                         "condition": list(call.get("condition") or []),
                                         "certainty": "conditional" if call.get("condition") else "proved"}]
                target_op["target_closure"] = "conditional" if call.get("condition") else "closed"
            else:
                target_op["target_closure"] = "open"
                target_op["effect"] = True
            target_op["result"] = None
        # Attach transfers to the operation at the actual transfer address.
        transfers = fr.get("transfers") or []
        grouped: Dict[Any, List[Dict[str, Any]]] = defaultdict(list)
        for t in transfers:
            grouped[t.get("address") if t.get("address") is not None else t.get("address_hex")].append(t)
        for addr_key, items in grouped.items():
            target_op = None
            if isinstance(addr_key, int):
                target_op = self.op_at.get((bid, fname, addr_key))
            else:
                target_op = self.op_at_hex.get((bid, fname, str(addr_key)))
            if target_op is None:
                first = items[0]
                target_op = add_op({"kind": "transfer", "address": first.get("address"),
                                    "address_hex": first.get("address_hex"), "line": first.get("line"),
                                    "label": "transfer", "detail": "间接转移"})
            # Merge targets with their real branch conditions.
            existing: Dict[Tuple[Optional[str], str], Dict[str, Any]] = {}
            for t in target_op.get("targets") or []:
                existing[(t.get("entity_id"), t.get("name"))] = t
            for t in items:
                name = t.get("target") or t.get("callee_name") or "未知目标"
                name = _strip_underscore(name) if t.get("target") else str(name)
                ent_id = self.b.asm_fn_by_build_name.get((bid, name)) if t.get("target") else None
                cond = list(t.get("condition") or [])
                key = (ent_id, name)
                if key in existing:
                    existing[key]["condition"] = sorted(set(existing[key].get("condition", []) + cond))
                    existing[key]["certainty"] = "conditional" if existing[key]["condition"] else "proved"
                else:
                    existing[key] = {"entity_id": ent_id, "name": name, "condition": cond,
                                     "certainty": "conditional" if cond else "proved"}
            target_op["targets"] = list(existing.values())
            conds: List[str] = []
            for t in target_op["targets"]:
                for c in t.get("condition", []):
                    if c not in conds:
                        conds.append(c)
            if conds:
                target_op["condition"] = conds
                target_op["strength"] = "conditional"
            target_op["target_closure"] = "open" if any(t.get("entity_id") is None for t in target_op["targets"]) else "conditional"
            if any(t.get("entity_id") is None for t in target_op["targets"]):
                target_op["effect"] = True
            tk = next((t.get("target_kind") for t in items if t.get("target_kind")), None)
            if tk:
                target_op["call_kind"] = tk
            if target_op["kind"] == "select":
                pass
        # Unknown operations from explicit unknowns are represented if not already present.
        for idx, u in enumerate(fr.get("unknowns") or []):
            msg = u if isinstance(u, str) else (u.get("message") or u.get("reason") or "未解语义")
            if not any(o["kind"] == "unknown" and msg in (o.get("detail") or "") for o in ops):
                add_op({"kind": "unknown", "address": None, "line": ent["span"].get("start_line", 1),
                        "label": f"未解：{_short(msg, 60)}", "detail": msg, "condition": []})
        data["ops"] = ops

    def _op_at(self, bid: str, fname: str, address: Any, address_hex: Any = None,
               line: Any = None, prefer_kinds: Optional[Sequence[str]] = None) -> Optional[Dict[str, Any]]:
        if isinstance(address, int):
            op = self.op_at.get((bid, fname, address))
            if op:
                return op
        if address_hex:
            op = self.op_at_hex.get((bid, fname, str(address_hex)))
            if op:
                return op
        # Independent assembly text has no machine addresses: use the stable
        # (file, function, source line, instruction occurrence) key, never a
        # fabricated numeric address.
        if line is not None and address is None and not address_hex:
            try:
                line_no = int(line)
            except (TypeError, ValueError):
                line_no = 0
            cands = list(self.ops_at_line.get((bid, fname, line_no), []))
            if prefer_kinds:
                for kind in prefer_kinds:
                    hit = next((c for c in cands if c.get("kind") == kind), None)
                    if hit is not None:
                        return hit
            if cands:
                # Prefer transfer/call operations when a line has multiple ops.
                for kind in ("transfer", "call", "select", "branch"):
                    hit = next((c for c in cands if c.get("kind") == kind), None)
                    if hit is not None:
                        return hit
                return cands[0]
        return None

    # -------- optional value/state version extension (vg-1) --------
    def _trace_op(self, bid: str, fname: str, op_info: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not isinstance(op_info, dict):
            return None
        if op_info.get("function") not in (None, fname):
            return None
        line = op_info.get("line")
        address = op_info.get("address")
        ahex = _hex(address) if address is not None else None
        return self._op_at(bid, fname, address, ahex, line=line)

    @staticmethod
    def _vg_cert(status: str, guards: Any = None) -> str:
        if status == "unknown":
            return "unknown"
        if guards:
            return "conditional"
        return "proved"

    def _make_value_graph(self, bid: str, fname: str) -> None:
        """Publish register/stack value versions, storage states and dataflow edges.

        The payload is optional and additive: older snapshots simply do not have
        these entities/relations. Relations use the shared v1 vocabulary
        (DEFINES/USES/FLOWS_TO/READS/WRITES/VERSION_OF/CONTENT/STATE_IN/STATE_OUT)
        and qualifiers carry widths, bit ranges and path guards.
        """
        b = self.b
        data = self.build_functions[bid].get(fname) or {}
        fr = data.get("fr") or {}
        ent = data.get("entity")
        if not ent:
            return
        vg = fr.get("value_graph")
        if not isinstance(vg, dict) or vg.get("schema") != "vg-1":
            return
        values = [v for v in (vg.get("values") or []) if isinstance(v, dict) and v.get("token")]
        states = [v for v in (vg.get("states") or []) if isinstance(v, dict) and v.get("token")]
        locations = [v for v in (vg.get("locations") or []) if isinstance(v, dict) and v.get("key")]
        if not (values or states or locations):
            return
        fn_id = ent["id"]
        meta = self.fn_meta.get((bid, fname), {})
        path = ent.get("path") or (fr.get("span") or {}).get("path") or ""
        build_entry = b.build_info.get(bid) or {}
        arch = str(build_entry.get("architecture") or ent.get("architecture") or "unknown")
        opt = str(build_entry.get("optimization") or ent.get("optimization") or "unknown")
        arch_label = ARCH_LABELS.get(arch, arch.upper())
        fspan = fr.get("span") or ent.get("span") or {}
        f_start = int(fspan.get("start_line") or 1)
        col_default = 1

        def vg_id(prefix: str, token: str) -> str:
            return "%s:asm:%s:%s:%s" % (prefix, bid, fname, token)

        def loc_id(key: str) -> str:
            return vg_id("loc", key)

        def val_id(token: str) -> str:
            return vg_id("val", token)

        def state_id(token: str) -> str:
            return vg_id("state", token)

        def span_at(line: Any, address: Any = None) -> Dict[str, Any]:
            ln = int(line) if isinstance(line, int) and line > 0 else f_start
            sp: Dict[str, Any] = {"start_line": ln, "start_col": col_default,
                                  "end_line": ln, "end_col": col_default + 1,
                                  "start_offset": 0, "end_offset": 0}
            if isinstance(address, int):
                sp["address"] = address
                sp["address_hex"] = _hex(address)
            elif isinstance(address, str) and address:
                sp["address"] = address
            return sp

        def location_of(line: Any, address: Any) -> Dict[str, Any]:
            ln = int(line) if isinstance(line, int) and line > 0 else f_start
            loc: Dict[str, Any] = {"path": path, "line": ln, "col": col_default,
                                   "end_line": ln, "end_col": col_default + 1,
                                   "label": "%s:%d" % (path, ln)}
            if isinstance(address, int):
                loc["address"] = address
                loc["address_hex"] = _hex(address)
            return loc

        def scope_for(guards: Any = None, **extra: Any) -> Dict[str, Any]:
            sc: Dict[str, Any] = {"entry": fname, "build_id": bid, "function": fname}
            sc.update(extra)
            return sc

        # Location entities: registers / fixed private stack slots.
        for loc in locations:
            key = str(loc.get("key"))
            eid = loc_id(key)
            if eid in b.entity_by_id:
                continue
            space = str(loc.get("space") or "unknown")
            width = int(loc.get("width") or (int(loc.get("size") or 0) * 8))
            name = str(loc.get("name") or key)
            summary = str(loc.get("summary") or ("寄存器 " + name if space == "register" else "私有栈槽 " + name))
            b.add_entity({
                "id": eid, "kind": "storage_location", "name": name,
                "qualified_name": "%s::%s::%s" % (bid, fname, key),
                "path": path, "file_id": None, "language": "assembly",
                "build_id": bid, "architecture": arch, "optimization": opt,
                "function": fname, "function_entity_id": fn_id, "scope": {"entry": fname},
                "space": space, "register": loc.get("register"), "offset": loc.get("offset"),
                "size": loc.get("size"), "width": width, "location_key": key,
                "span": span_at(f_start), "location": location_of(f_start, None),
                "summary": summary, "behavior_tags": ["storage_location", space],
                "structure_tags": ["vg-1", "storage_location"], "metrics": {"width": width},
                "call_count": 0, "caller_count": 0, "is_entry_candidate": False,
                "claim_ids": [], "synthetic": True, "extension": "vg-1",
            })

        def_reg: Dict[str, str] = {}
        def_slot: Dict[str, Any] = {}
        for d in vg.get("defs") or []:
            if isinstance(d, dict) and d.get("value"):
                def_reg.setdefault(str(d["value"]), str(d.get("register") or ""))
                def_slot.setdefault(str(d["value"]), d.get("slot"))
        # Value-version entities.
        for rec in values:
            token = str(rec.get("token"))
            eid = val_id(token)
            if eid in b.entity_by_id:
                continue
            line = rec.get("line")
            address = rec.get("address")
            reg = def_reg.get(token) or ""
            segs = [s for s in (rec.get("segments") or []) if isinstance(s, dict)]
            name = (("%s#%s" % (reg, token)) if reg else token)
            b.add_entity({
                "id": eid, "kind": "value_version", "name": name,
                "qualified_name": "%s::%s::%s" % (bid, fname, token),
                "path": path, "file_id": None, "language": "assembly",
                "build_id": bid, "architecture": arch, "optimization": opt,
                "function": fname, "function_entity_id": fn_id, "token": token,
                "value_kind": rec.get("kind"), "value": rec.get("value"),
                "width": rec.get("width"), "status": rec.get("status") or "modeled",
                "entry": bool(rec.get("entry")), "segments": segs,
                "derived_from": [val_id(str(t)) for t in (rec.get("derived_from") or []) if t],
                "defined_by_operation": None, "defined_by_line": line,
                "guards": list(rec.get("guards") or []), "note": rec.get("note") or "",
                "span": span_at(line, address), "location": location_of(line, address),
                "summary": "值版本 %s = %s（%d 位，%s）%s" % (
                    token, rec.get("value"), int(rec.get("width") or 0), rec.get("kind") or "value",
                    ("；段来源 " + "、".join("%d..%d←%s" % (s.get("start"), s.get("end"), s.get("source"))
                                             for s in segs[:6])) if segs else ""),
                "behavior_tags": ["value_version", str(rec.get("kind") or "value")],
                "structure_tags": ["vg-1", "value"], "segments_count": len(segs),
                "metrics": {"width": int(rec.get("width") or 0), "segments": len(segs)},
                "call_count": 0, "caller_count": 0, "is_entry_candidate": False,
                "claim_ids": [], "synthetic": True, "extension": "vg-1",
            })

        # State-version entities.
        for rec in states:
            token = str(rec.get("token"))
            eid = state_id(token)
            if eid in b.entity_by_id:
                continue
            lkey = str(rec.get("location") or "")
            line = rec.get("line")
            address = rec.get("address")
            content = rec.get("content")
            state_kind = rec.get("kind") or "write"
            b.add_entity({
                "id": eid, "kind": "state_version", "name": "%s@%d" % (lkey, int(rec.get("version") or 0)),
                "qualified_name": "%s::%s::%s" % (bid, fname, token),
                "path": path, "file_id": None, "language": "assembly",
                "build_id": bid, "architecture": arch, "optimization": opt,
                "function": fname, "function_entity_id": fn_id, "token": token,
                "defined_by_line": rec.get("line"), "defined_by_operation": None,
                "location_id": loc_id(lkey), "location_key": lkey, "version": rec.get("version"),
                "state_kind": state_kind, "content_value_id": val_id(str(content)) if content else None,
                "content_token": content, "status": rec.get("status") or "unknown",
                "guards": list(rec.get("guards") or []), "note": rec.get("note") or "",
                "span": span_at(line, address), "location": location_of(line, address),
                "summary": "状态版本 %s#%d（%s）：%s" % (
                    lkey, int(rec.get("version") or 0), state_kind,
                    ("内容来自值版本 %s" % content) if content else "内容未知"),
                "behavior_tags": ["state_version", str(state_kind)],
                "structure_tags": ["vg-1", "state"], "metrics": {"version": int(rec.get("version") or 0)},
                "call_count": 0, "caller_count": 0, "is_entry_candidate": False,
                "claim_ids": [], "synthetic": True, "extension": "vg-1",
            })

        # Relations: state → location / content.
        for rec in states:
            token = str(rec.get("token"))
            eid = state_id(token)
            st_op = self._trace_op(bid, fname, rec.get("op"))
            if st_op is not None and eid in b.entity_by_id:
                b.entity_by_id[eid]["defined_by_operation"] = st_op["id"]
                if not rec.get("line"):
                    b.entity_by_id[eid]["defined_by_line"] = st_op.get("line")
            lkey = str(rec.get("location") or "")
            guards = rec.get("guards") or []
            cert = self._vg_cert(str(rec.get("status") or "unknown"), guards)
            sp = span_at(rec.get("line"), rec.get("address"))
            b.add_relation(
                "VERSION_OF", eid, loc_id(lkey), label="状态版本属于存储位置 %s" % lkey,
                certainty="proved", span=sp, condition=list(guards),
                scope=scope_for(version=rec.get("version"), state_kind=rec.get("kind")),
                qualifiers={"version": rec.get("version"), "state_kind": rec.get("kind"),
                            "status": rec.get("status")},
                evidence_ids=[],
            )
            if rec.get("content"):
                b.add_relation(
                    "CONTENT", eid, val_id(str(rec["content"])),
                    label="状态内容 = 值版本 %s" % rec["content"],
                    certainty=cert, span=sp, condition=list(guards),
                    scope=scope_for(version=rec.get("version"), state_kind=rec.get("kind")),
                    qualifiers={"version": rec.get("version"), "status": rec.get("status")},
                    evidence_ids=[],
                )

        # Relations per value: DEFINES, FLOWS_TO.
        for rec in values:
            token = str(rec.get("token"))
            eid = val_id(token)
            guards = rec.get("guards") or []
            cert = self._vg_cert(str(rec.get("status") or "modeled"), guards)
            op = self._trace_op(bid, fname, rec.get("op"))
            sp = span_at(rec.get("line"), rec.get("address"))
            if op is not None and not rec.get("entry"):
                b.add_relation(
                    "DEFINES", op["id"], eid,
                    label="定义值版本 %s = %s" % (token, rec.get("value")),
                    certainty=cert, span=op.get("span") or sp, condition=list(guards),
                    scope=scope_for(slot=def_slot.get(token), width=rec.get("width"),
                                    value_kind=rec.get("kind")),
                    qualifiers={"slot": def_slot.get(token), "register": def_reg.get(token),
                                "width": rec.get("width"), "value_kind": rec.get("kind"),
                                "segments": rec.get("segments") or []},
                    evidence_ids=[],
                )
                # Keep a backlink on the value entity for query convenience.
                self.value_graph_counts["defs"] += 1
                ve = b.entity_by_id.get(eid)
                if ve is not None:
                    ve["defined_by_operation"] = op["id"]
                    ve["defined_by_line"] = op.get("line")
                    ve["defined_at"] = op.get("location") or location_of(op.get("line"), op.get("address"))
            for src_token in rec.get("derived_from") or []:
                src_eid = val_id(str(src_token))
                if src_eid == eid or src_eid not in b.entity_by_id:
                    continue
                b.add_relation(
                    "FLOWS_TO", src_eid, eid,
                    label="值流：%s → %s（%s）" % (src_token, token, rec.get("kind") or "derive"),
                    certainty=cert, span=sp, condition=list(guards),
                    scope=scope_for(op=op["id"] if op else None, line=rec.get("line")),
                    qualifiers={"via": rec.get("kind") or "derive", "width": rec.get("width"),
                                "segments": rec.get("segments") or []},
                    evidence_ids=[],
                )
                self.value_graph_counts["flows_to"] += 1

        # USES / READS / STATE_IN.
        for u in vg.get("uses") or []:
            if not isinstance(u, dict):
                continue
            op = self._trace_op(bid, fname, u.get("op"))
            tok = str(u.get("value") or "")
            if op is None or val_id(tok) not in b.entity_by_id:
                continue
            guards = u.get("guards") or []
            ve = b.entity_by_id.get(val_id(tok)) or {}
            cert = self._vg_cert(str(ve.get("status") or "modeled"), guards)
            b.add_relation(
                "USES", op["id"], val_id(tok),
                label="使用值版本 %s（%s 位，输入槽 %s）" % (tok, u.get("bits"), u.get("slot")),
                certainty=cert, span=op.get("span") or span_at(u.get("op", {}).get("line")),
                condition=list(guards),
                scope=scope_for(input_slot=u.get("slot"), bits=u.get("bits")),
                qualifiers={"input_slot": u.get("slot"), "slot": u.get("slot"),
                            "register": u.get("register"), "bits": u.get("bits"),
                            "width": u.get("width"), "operand_order": u.get("slot")},
                evidence_ids=[],
            )
            self.value_graph_counts["uses"] += 1

        for r in vg.get("reads") or []:
            if not isinstance(r, dict):
                continue
            op = self._trace_op(bid, fname, r.get("op"))
            lkey = str(r.get("location") or "")
            if op is None or loc_id(lkey) not in b.entity_by_id:
                continue
            guards = r.get("guards") or []
            st_tok = str(r.get("state") or "")
            val_tok = str(r.get("value") or "")
            se = b.entity_by_id.get(state_id(st_tok)) if st_tok else None
            cert = self._vg_cert(str((se or {}).get("status") or "unknown"), guards)
            b.add_relation(
                "READS", op["id"], loc_id(lkey),
                label="读取 %s（%s 位）" % (lkey, r.get("bits")),
                certainty=cert, span=op.get("span") or span_at(r.get("op", {}).get("line")),
                condition=list(guards),
                scope=scope_for(space=r.get("space"), state=state_id(st_tok) if st_tok else None,
                                width=r.get("bits")),
                qualifiers={"space": r.get("space"), "register": r.get("register"),
                            "offset": r.get("offset"), "size": r.get("size"),
                            "bits": r.get("bits"), "width": r.get("width"),
                            "state": state_id(st_tok) if st_tok else None,
                            "value": val_id(val_tok) if val_tok else None},
                evidence_ids=[],
            )
            if st_tok and state_id(st_tok) in b.entity_by_id:
                b.add_relation(
                    "STATE_IN", op["id"], state_id(st_tok),
                    label="读取前状态 %s" % st_tok,
                    certainty=cert, span=op.get("span") or span_at(r.get("op", {}).get("line")),
                    condition=list(guards),
                    scope=scope_for(space=r.get("space"), bits=r.get("bits")),
                    qualifiers={"space": r.get("space"), "register": r.get("register"),
                                "offset": r.get("offset"), "size": r.get("size"),
                                "bits": r.get("bits")},
                    evidence_ids=[],
                )
            self.value_graph_counts["reads"] += 1

        # WRITES / STATE_OUT.
        for w in vg.get("writes") or []:
            if not isinstance(w, dict):
                continue
            op = self._trace_op(bid, fname, w.get("op"))
            lkey = str(w.get("location") or "")
            if op is None or loc_id(lkey) not in b.entity_by_id:
                continue
            guards = w.get("guards") or []
            out_tok = str(w.get("state_out") or "")
            in_tok = str(w.get("state_in") or "")
            val_tok = str(w.get("value") or "")
            se = b.entity_by_id.get(state_id(out_tok)) if out_tok else None
            cert = self._vg_cert(str((se or {}).get("status") or "unknown"), guards)
            b.add_relation(
                "WRITES", op["id"], loc_id(lkey),
                label="写入 %s（%s 位）" % (lkey, w.get("bits")),
                certainty=cert, span=op.get("span") or span_at(w.get("op", {}).get("line")),
                condition=list(guards),
                scope=scope_for(space=w.get("space"), state_in=state_id(in_tok) if in_tok else None,
                                state_out=state_id(out_tok) if out_tok else None, width=w.get("bits")),
                qualifiers={"space": w.get("space"), "register": w.get("register"),
                            "offset": w.get("offset"), "size": w.get("size"),
                            "bits": w.get("bits"), "width": w.get("width"),
                            "state_in": state_id(in_tok) if in_tok else None,
                            "state_out": state_id(out_tok) if out_tok else None,
                            "value": val_id(val_tok) if val_tok else None},
                evidence_ids=[],
            )
            if out_tok and state_id(out_tok) in b.entity_by_id:
                b.add_relation(
                    "STATE_OUT", op["id"], state_id(out_tok),
                    label="写入后状态 %s" % out_tok,
                    certainty=cert, span=op.get("span") or span_at(w.get("op", {}).get("line")),
                    condition=list(guards),
                    scope=scope_for(space=w.get("space"), bits=w.get("bits")),
                    qualifiers={"space": w.get("space"), "register": w.get("register"),
                                "offset": w.get("offset"), "size": w.get("size"),
                                "bits": w.get("bits")},
                    evidence_ids=[],
                )
            self.value_graph_counts["writes"] += 1

        self.value_graph_counts["locations"] += len(locations)
        self.value_graph_counts["values"] += len(values)
        self.value_graph_counts["states"] += len(states)
        self.value_graph_builds.append({"build_id": bid, "architecture": arch,
                                        "optimization": opt, "function": fname,
                                        "values": len(values), "states": len(states),
                                        "locations": len(locations)})

    def _make_function_relations(self, bid: str, fname: str) -> None:
        b = self.b
        data = self.build_functions[bid][fname]
        fr, ent = data["fr"], data["entity"]
        fn_id = ent["id"]

        # Direct calls (actual call instructions in this function body).
        for call in fr.get("calls") or []:
            op = self._op_at(bid, fname, call.get("address"), call.get("address_hex"),
                             line=call.get("line"), prefer_kinds=("call",))
            if op is None:
                continue
            target_name = _strip_underscore(call.get("target")) if call.get("target") else None
            cond = list(call.get("condition") or [])
            if target_name and (bid, target_name) in b.asm_fn_by_build_name:
                target_id = b.asm_fn_by_build_name[(bid, target_name)]
                b.add_relation(
                    "CALLS", op["id"], target_id,
                    label=f"{'经内联回调调用' if call.get('kind') == 'callback' else '调用'} {target_name}",
                    certainty="conditional" if cond else "proved", span=op["span"], condition=cond,
                    scope={"entry": fname, "build_id": bid},
                    qualifiers={"call_kind": call.get("kind") or "direct", "address": call.get("address"),
                                "address_hex": call.get("address_hex"), "caller": fname},
                    evidence_ids=[],
                )
                b.call_edges.append({"caller": fn_id, "target": target_id, "entry": fname,
                                     "guards": cond, "call_kind": call.get("kind") or "direct",
                                     "op_id": op["id"], "line": op.get("line")})
            else:
                name = target_name or call.get("callee_name") or "未知目标"
                uid = _ensure_unknown(b, op=op, name=name,
                                      summary=call.get("reason") or "间接调用目标未闭合；保留已知调用点与缺口")
                b.add_relation(
                    "MAY_CALL", op["id"], uid, label=f"可能调用 {name}（目标未闭合）",
                    certainty="unknown", span=op["span"], condition=cond,
                    scope={"entry": fname, "build_id": bid},
                    qualifiers={"call_kind": call.get("kind") or "callback",
                                "candidates": call.get("candidates") or [],
                                "entries": call.get("entries") or [], "open": True},
                    evidence_ids=[],
                )
                op["target_closure"] = "open"
                op["effect"] = True

        # Actual transfers in this function body. `entries` tells which entry contexts
        # share the target and condition; one edge is recorded per entry.
        for t in fr.get("transfers") or []:
            op = self._op_at(bid, fname, t.get("address"), t.get("address_hex"),
                             line=t.get("line"), prefer_kinds=("transfer", "call"))
            if op is None:
                continue
            entries = list(t.get("entries") or [fname])
            via = list(t.get("via") or [fname])
            cond = list(t.get("condition") or [])
            target_name = _strip_underscore(t.get("target")) if t.get("target") else None
            target_id = b.asm_fn_by_build_name.get((bid, target_name)) if target_name else None
            target_kind = t.get("target_kind") or t.get("kind") or "transfer"
            qualifiers = {"target_kind": target_kind, "via": via, "closure": t.get("closure") or "conditional",
                          "address": t.get("address"), "address_hex": t.get("address_hex"),
                          "callsites": t.get("callsites") or [], "caller": fname}
            for entry in entries:
                if target_id:
                    b.add_relation(
                        "TRANSFERS_TO", op["id"], target_id,
                        label=f"{'尾转移' if target_kind == 'tail_call' else '转移'}至 {target_name}",
                        certainty="conditional" if (cond or target_kind == "callback") else "proved",
                        span=op["span"], condition=cond,
                        scope={"entry": entry, "build_id": bid, "via": via},
                        qualifiers=qualifiers, evidence_ids=[],
                    )
                else:
                    name = target_name or t.get("callee_name") or "未知目标"
                    uid = _ensure_unknown(b, op=op, name=name,
                                          summary="间接转移目标未闭合；仅保留选择条件与已知输入")
                    b.add_relation(
                        "TRANSFERS_TO", op["id"], uid, label=f"转移至未定目标（{name}）",
                        certainty="unknown", span=op["span"], condition=cond,
                        scope={"entry": entry, "build_id": bid, "via": via},
                        qualifiers={**qualifiers, "open": True}, evidence_ids=[],
                    )
            if target_id:
                b.call_edges.append({"caller": fn_id, "target": target_id, "entry": fname,
                                     "guards": cond, "call_kind": target_kind, "op_id": op["id"],
                                     "line": op.get("line")})

        # Contexts show candidates for an indirect call inside an inlined callee.
        for ctx in fr.get("call_contexts") or []:
            entries = list(ctx.get("entries") or [fname])
            via = list(ctx.get("via") or [])
            callee = ctx.get("callee") or (via[0] if via else None)
            target_name = _strip_underscore(ctx.get("target")) if ctx.get("target") else None
            cond = list(ctx.get("condition") or [])
            transfer_op = (self._op_at(bid, callee, ctx.get("address"), ctx.get("address_hex"),
                                       line=ctx.get("line"), prefer_kinds=("transfer", "call"))
                           if callee else None)
            for entry in entries:
                # Locate the caller's call-site operation (inside the root entry function).
                call_op = self._op_at(bid, entry, ctx.get("call_address"), ctx.get("call_address_hex"),
                                      line=ctx.get("call_address_line"), prefer_kinds=("call",))
                if call_op is None and ctx.get("call_address") is not None:
                    for fn_name in self.build_functions.get(bid, {}):
                        cand = self._op_at(bid, fn_name, ctx.get("call_address"), ctx.get("call_address_hex"),
                                           prefer_kinds=("call",))
                        if cand is not None and cand["kind"] == "call":
                            call_op = cand
                            break
                if call_op is None and not ctx.get("call_address") and not ctx.get("call_address_hex"):
                    # Addressless text: only bind to a caller call op when the
                    # callee target, guards and single/relevant call site identify
                    # it unambiguously. Never invent a caller site.
                    call_ops = [o for o in (self.build_functions.get(bid, {}).get(entry, {}).get("ops") or [])
                                if o.get("kind") == "call"]
                    callee_name = _strip_underscore(callee) if callee else None
                    candidates = [o for o in call_ops
                                  if o.get("callee_name") in (callee_name, callee_name and "_" + callee_name)
                                  or (o.get("targets") and any(t.get("name") == callee_name for t in o.get("targets") or []))]
                    if not candidates and len(call_ops) == 1:
                        candidates = call_ops
                    ccond = set(ctx.get("condition") or [])
                    exact = [o for o in candidates if set(o.get("condition") or []) == ccond]
                    if len(exact) == 1:
                        call_op = exact[0]
                    elif len(candidates) == 1 and not ccond:
                        call_op = candidates[0]
                    elif len(candidates) == 1 and set(candidates[0].get("condition") or []) == ccond:
                        call_op = candidates[0]
                if target_name and (bid, target_name) in b.asm_fn_by_build_name:
                    target_id = b.asm_fn_by_build_name[(bid, target_name)]
                    if call_op is not None:
                        b.add_relation(
                            "CALLS", call_op["id"], target_id,
                            label=f"经 {callee or '被调函数'} 间接调用 {target_name}",
                            certainty="conditional" if cond else "proved",
                            span=call_op["span"], condition=cond,
                            scope={"entry": entry, "build_id": bid, "via": via},
                            qualifiers={"via": callee, "call_kind": "callback", "indirect_via": True,
                                        "call_address": ctx.get("call_address"),
                                        "call_address_hex": ctx.get("call_address_hex"),
                                        "transfer_address": ctx.get("address"),
                                        "transfer_address_hex": ctx.get("address_hex")},
                            evidence_ids=[],
                        )
                    if transfer_op is not None:
                        b.add_relation(
                            "TRANSFERS_TO", transfer_op["id"], target_id,
                            label=f"{'回调' if ctx.get('target_kind') == 'callback' else '转移'}至 {target_name}",
                            certainty="conditional" if cond else "proved",
                            span=transfer_op["span"], condition=cond,
                            scope={"entry": entry, "build_id": bid, "via": via},
                            qualifiers={"target_kind": ctx.get("target_kind") or "callback",
                                        "via": via, "caller": entry,
                                        "call_address": ctx.get("call_address"),
                                        "call_address_hex": ctx.get("call_address_hex"),
                                        "caller_function": callee},
                            evidence_ids=[],
                        )
                elif transfer_op is not None:
                    name = ctx.get("callee_name") or target_name or "外部回调"
                    uid = _ensure_unknown(b, op=transfer_op, name=name,
                                          summary="经内联被调函数的间接转移目标由外部回调传入，目标未闭合",
                                          suffix=f"ctx:{entry}")
                    b.add_relation(
                        "TRANSFERS_TO", transfer_op["id"], uid,
                        label=f"外部回调未定（{name}）",
                        certainty="unknown", span=transfer_op["span"], condition=cond,
                        scope={"entry": entry, "build_id": bid, "via": via},
                        qualifiers={"target_kind": ctx.get("target_kind") or "callback",
                                    "via": via, "caller": entry, "open": True,
                                    "call_address": ctx.get("call_address"),
                                    "call_address_hex": ctx.get("call_address_hex"),
                                    "callee_name": ctx.get("callee_name")},
                        evidence_ids=[],
                    )
                    if call_op is not None:
                        b.add_relation(
                            "MAY_CALL", call_op["id"], uid,
                            label=f"可能经 {callee or '被调函数'} 调用外部回调 {name}",
                            certainty="unknown", span=call_op["span"], condition=cond,
                            scope={"entry": entry, "build_id": bid, "via": via},
                            qualifiers={"via": callee, "indirect_via": True, "open": True},
                            evidence_ids=[],
                        )

    def _make_function_claims(self, bid: str, fname: str) -> None:
        b = self.b
        data = self.build_functions[bid][fname]
        fr, ent = data["fr"], data["entity"]
        fn_id = ent["id"]
        arch = ent.get("architecture") or ""
        opt = ent.get("optimization") or ""
        arch_label = ARCH_LABELS.get(arch, arch.upper())
        status = fr.get("status") or "unknown"
        result = fr.get("result")
        effects = fr.get("effects") or []
        unknowns = list(fr.get("unknowns") or [])
        exceptions = list(fr.get("exceptions") or [])
        assumptions = list(fr.get("assumptions") or [])
        active_unknowns = []
        if status == "unknown":
            active_unknowns.append("汇编函数存在未建模语义或未完成路径")
        for u in unknowns:
            msg = u if isinstance(u, str) else (u.get("message") or u.get("reason") or "未解")
            if msg not in active_unknowns:
                active_unknowns.append(msg)
        for eff in effects:
            active_unknowns.append(f"外部/间接调用 {eff.get('call')} 的目标、效果与终止性未知")
        evidence = [_source_evidence(ent["path"], ent["span"], f"{arch_label} {opt} 入口 {fname}", fn_id)]
        rules = ["B06"]
        evidence.append({"kind": "derivation", "ref": f"assembly:{arch}/{opt}/{fname}", "label": f"指令级符号求值（{arch_label} {opt}）", "span": None, "entity_id": fn_id})
        if status == "unknown":
            nr_strength, nr_quant, nr_cov = "unknown", "unknown", "unknown"
            nr_value = "未确定"
            nr_summary = f"汇编入口 {fname} 未能确定正常返回值：{active_unknowns[0] if active_unknowns else '存在未建模语义'}"
        elif effects or status == "partial":
            nr_strength, nr_quant, nr_cov = "conditional", "all", "partial"
            nr_value = result if result is not None else "void"
            nr_summary = f"{arch_label} {opt}：正常返回 {nr_value}（以外部/间接调用正常返回为前提）；实际路径与未被采用的候选保留。"
        else:
            nr_strength, nr_quant, nr_cov = "proved", "all", "closed"
            nr_value = result if result is not None else "void"
            nr_summary = f"{arch_label} {opt}：正常返回 {nr_value}（u32 域，按 2^32 取模）"
        b.add_claim(
            fn_id, "normal_return", nr_value, nr_summary, strength=nr_strength,
            quantifier=nr_quant, coverage=nr_cov,
            scope={"entry": fname, "domain": "u32", "build_id": bid, "architecture": arch,
                   "optimization": opt, "preconditions": assumptions},
            observables=["normal_return"], basis="rule", evidence=evidence,
            assumptions=assumptions, unknowns=active_unknowns, discriminator="normal_return",
        )
        for idx, eff in enumerate(effects):
            when = list(eff.get("when") or [])
            span = _fallback_span(fr, {"line": eff.get("line") or ent["span"].get("start_line", 1),
                                       "col": 2, "label": f"0x{eff.get('address', 0):x}" if isinstance(eff.get("address"), int) else "effect",
                                       "address": eff.get("address"), "address_hex": eff.get("address_hex")})
            ev = [{"kind": "source", "ref": f"{ent['path']}@{eff.get('address_hex') or ''}", "label": f"调用/转移指令 {eff.get('call')}", "span": span, "entity_id": fn_id}]
            if eff.get("via"):
                ev.append({"kind": "derivation", "ref": "via:" + "→".join(eff.get("via") or []), "label": "经内联被调函数保留调用点", "span": None, "entity_id": fn_id})
            cond_text = " 且 ".join(when)
            summary = (f"当 {cond_text} 时" if when else f"{arch_label} {opt} 正常返回路径上") + \
                      f"执行 {eff.get('call')}；目标与外部副作用未闭合。"
            b.add_claim(
                fn_id, "external_effect", eff.get("call") or "unknown", summary,
                strength="conditional", quantifier="all", coverage="partial",
                scope={"entry": fname, "domain": "u32", "build_id": bid, "condition": when,
                       "caller": eff.get("caller") or fname, "address": eff.get("address"),
                       "address_hex": eff.get("address_hex"), "via": eff.get("via") or []},
                observables=["external_calls", "normal_return"], basis="rule", evidence=ev,
                assumptions=assumptions, unknowns=[f"外部/间接目标未闭合：{eff.get('call')}"],
                discriminator=f"effect-{idx}-{eff.get('address')}",
            )
        # Conditional actual transfers become first-class claims scoped to entry/build.
        seen_claim = set()
        for t in fr.get("transfers") or []:
            target_name = _strip_underscore(t.get("target")) if t.get("target") else None
            cond = list(t.get("condition") or [])
            entries = list(t.get("entries") or [fname])
            via = list(t.get("via") or [])
            addr = t.get("address")
            ahex = t.get("address_hex") or _hex(addr)
            op = self._op_at(bid, fname, addr, ahex, line=t.get("line"), prefer_kinds=("transfer", "call"))
            subject = op["id"] if op else fn_id
            span = op["span"] if op else ent["span"]
            target_kind = t.get("target_kind") or "transfer"
            for entry in entries:
                key = (subject, entry, target_name, tuple(cond))
                if key in seen_claim:
                    continue
                seen_claim.add(key)
                if target_name:
                    label = f"{'尾转移' if target_kind == 'tail_call' else '转移'}至 {target_name}"
                    summary = (f"当 {' 且 '.join(cond)} 时" if cond else "正常返回路径上") + \
                              f"，在 {ahex or '该地址'} 通过{'尾转移' if target_kind == 'tail_call' else '转移'}到达 {target_name}；" + \
                              (f"经 {'→'.join(via)}。" if via else "")
                    strength = "conditional" if cond else "proved"
                    value = target_name
                else:
                    label = "转移至未定目标"
                    summary = f"在 {ahex or '该地址'} 的间接转移目标未闭合（{t.get('callee_name') or '外部回调'}），仅保留条件与候选缺口。"
                    strength = "unknown"
                    value = t.get("callee_name") or "未知目标"
                ev = [{"kind": "source", "ref": f"{ent['path']}@{ahex or ''}", "label": label, "span": span, "entity_id": fn_id}]
                if via:
                    ev.append({"kind": "derivation", "ref": "via:" + "→".join(via), "label": "内联展开路径", "span": None, "entity_id": fn_id})
                b.add_claim(
                    subject, "assembly_transfer", value, summary,
                    strength=strength, quantifier="all" if strength != "unknown" else "unknown",
                    coverage="closed" if target_name else "partial",
                    scope={"entry": entry, "domain": "u32", "build_id": bid, "condition": cond,
                           "target": target_name, "via": via, "address": addr,
                           "address_hex": ahex, "target_kind": target_kind},
                    observables=["normal_return", "machine_state"], basis="rule", evidence=ev,
                    assumptions=assumptions,
                    unknowns=[] if target_name else [summary],
                    discriminator=f"{entry}-{target_name or 'unknown'}",
                )
        for idx, u in enumerate(unknowns):
            msg = u if isinstance(u, str) else (u.get("message") or u.get("reason") or "未解")
            b.add_claim(
                fn_id, "analysis_unknown", "未确定", f"汇编函数 {fname} 存在未解语义：{msg}",
                strength="unknown", quantifier="unknown", coverage="unknown",
                scope={"entry": fname, "domain": "u32", "build_id": bid, "architecture": arch,
                       "optimization": opt},
                observables=["normal_return", "external_calls"], basis="rule",
                evidence=[_source_evidence(ent["path"], ent["span"], f"入口 {fname}", fn_id)],
                assumptions=assumptions, unknowns=[msg], discriminator=f"unknown-{idx}",
            )


def integrate_assembly(builder: Any) -> None:
    integrator = _AsmIntegrator(builder)
    for item in getattr(builder.inputs, "asm_builds", []) or []:
        try:
            integrator.integrate_build(item)
        except Exception as error:
            meta = item.get("meta") or {}
            rel = meta.get("file_path") or meta.get("assembly") or "assembly"
            builder.diagnostics.append({
                "severity": "error", "code": "asm-adapter-error", "path": rel, "line": 1,
                "message": f"汇编结果接入失败：{type(error).__name__}: {error}",
            })
    recorded = bool(integrator.value_graph_builds)
    builder.value_graph_info = {
        "schema": "vg-1",
        "status": "recorded" if recorded else "not_recorded",
        "counts": dict(integrator.value_graph_counts),
        "builds": list(integrator.value_graph_builds),
        "note": ("仅记录各入口函数自身符号执行路径上的寄存器与私有定长栈槽版本；"
                 "条件/未建模路径按 guards 区分或不发布，不把空列表当作无访问。"
                 "不含任意指针、对象布局、并发/原子/设备访问。"),
    }
    return None
