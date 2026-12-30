"""Build a versioned semantic snapshot from parsed source programs and assembly analyses.

The builder is deterministic and side-effect free: it never calls a model, never
runs the analysed program, and never rewrites inputs. All facts carry stable IDs,
source/byte offsets or assembly addresses, evidence and explicit limits.
"""
from __future__ import annotations

import ast
import hashlib
import json
import re
from collections import Counter, defaultdict, deque
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import ANALYSIS_VERSION, RULES_VERSION, SCHEMA_VERSION
from .engine import analyze_entry, AnalysisInputError

TAG_LABELS = {
    "returns_zero": "正常返回为零",
    "returns_constant": "返回常量",
    "returns_input": "返回输入本身",
    "returns_double": "结果等于输入两倍",
    "conditional_result": "结果保留输入条件",
    "has_external_call": "存在外部/未展开调用",
    "has_conditional_external_call": "条件外部调用",
    "has_unconditional_external_call": "无条件外部调用",
    "has_calls": "包含调用",
    "has_reads": "读取字段",
    "has_writes": "写回字段",
    "clamp_decrement": "下界为零的扣减",
    "strict_decrease": "存在条件严格下降",
    "conditional_strict_decrease": "条件严格下降（非每次）",
    "pure_candidate": "纯计算候选",
    "recursive": "递归调用",
    "unknown": "未解/未建模",
    "proof_gap": "存在待证模恒等",
    "has_exception_path": "存在异常出口",
    "conditional_target": "条件选择目标",
    "tail_transfer": "尾转移",
    "assembly": "汇编语义",
    "expr:add": "含加法运算", "expr:sub": "含减法运算", "expr:mul": "含乘法运算",
    "expr:max": "使用 max 钳位", "expr:min": "使用 min 钳位", "expr:conditional": "表达式保留条件",
    "expr:opaque": "含未展开求值结果", "expr:constant": "返回常量表达式", "expr:input": "返回输入本身",
    "expr:unknown": "返回值未解", "unknown_target": "未闭合调用目标",
    "branch": "含条件分支", "no_branch": "无分支", "calls": "含调用", "leaf": "叶节点",
    "memory": "读写字段", "effectful": "含外部效果", "domain:int": "数值域 int",
    "domain:u32": "数值域 u32", "assembly": "汇编语义",
    "decrease_relative_to_captured_read": "仅相对早先读取值的下降（写回前可能已被未知调用修改）",
    "structural_only": "仅语法结构索引（语义未建模）", "syntax_only": "语法级",
}

RULE_LABELS = {
    "B01": "常量折叠",
    "B02": "单位元消去",
    "B03": "同值相减/乘零只消去值依赖，保留求值动作",
    "B06": "整数多项式规范形比较",
    "B08": "常量条件折叠",
    "B09": "等值分支只投影数值，保留各分支效果",
    "F02": "同位置、无回绕、非负前提下的钳位扣减下降判据",
}

STRENGTH_LABELS = {
    "proved": "已证", "conditional": "条件成立", "observed": "已观察",
    "candidate": "候选", "unknown": "未知", "conflict": "冲突",
}


def _sha(text: str, n: int = 16) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:n]


def _short(text: Any, limit: int = 90) -> str:
    s = str(text)
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _span_dict(span: Any) -> Dict[str, Any]:
    if span is None:
        return {"start_line": 1, "start_col": 1, "end_line": 1, "end_col": 1,
                "start_offset": 0, "end_offset": 0}
    if isinstance(span, dict):
        return dict(span)
    return span.to_dict()


def _line_of(span: Any) -> int:
    return int(_span_dict(span).get("start_line", 1) or 1)


def _source_evidence(path: str, span: Any, label: str, entity_id: Optional[str] = None,
                     kind: str = "source") -> Dict[str, Any]:
    sp = _span_dict(span)
    if sp.get("address_hex"):
        ref = f"{path}@{sp['address_hex']}"
    else:
        start = sp.get("start_line", 1)
        end = sp.get("end_line", start)
        ref = f"{path}:{start}-{end}" if end != start else f"{path}:{start}"
    return {"kind": kind, "ref": ref, "label": label, "span": sp, "entity_id": entity_id}


def _rule_evidence(rule: str) -> Dict[str, Any]:
    return {"kind": "rule", "ref": rule, "label": RULE_LABELS.get(rule, rule),
            "span": None, "entity_id": None}


def _guard_list(guards: Any) -> List[str]:
    if guards is None:
        return []
    if isinstance(guards, list):
        return [str(g) for g in guards]
    return [str(guards)]


def _clamp_projection(text: str, limit: int = 90) -> str:
    return _short(text, limit)


def _function_call_targets(result: Dict[str, Any]) -> Tuple[Dict[str, List[str]], List[str]]:
    """Own-body call target names and paths for a summary/difference description."""
    own = [c for c in result.get("calls", []) if c.get("caller") == result.get("name")]
    targets: Dict[str, List[str]] = defaultdict(list)
    for c in own:
        targets[c["callee_name"]].append("->" + " / ".join(c["callee_name"] for _ in [0]))
    return targets, sorted({c["callee_name"] for c in own})


class SnapshotBuilder:
    def __init__(self, inputs: Any, *, snapshot_id: str, seq: int, label: str,
                 parent_id: Optional[str], created_at: str, published_at: str,
                 mode: str = "full", started_at: Optional[str] = None,
                 duration_ms: int = 0, assertions_enabled: bool = True):
        self.inputs = inputs
        self.assertions_enabled = bool(assertions_enabled)
        self.snapshot_id = snapshot_id
        self.seq = seq
        self.label = label
        self.parent_id = parent_id
        self.created_at = created_at
        self.published_at = published_at
        self.mode = mode
        self.started_at = started_at or created_at
        self.duration_ms = duration_ms
        self.cache = inputs.analysis_cache
        self.use_cache = getattr(inputs, "use_cache", False)
        self.reused_functions = int(getattr(inputs, "asm_reused", 0))
        self.analyzed_functions = int(getattr(inputs, "asm_analyzed", 0))
        self.cache_hits = int(getattr(inputs, "asm_cache_hits", 0))

        self.entities: List[Dict[str, Any]] = []
        self.entity_by_id: Dict[str, Dict[str, Any]] = {}
        self.relations: List[Dict[str, Any]] = []
        self.relation_keys: set = set()
        self.relation_ids: set = set()
        self.operations: List[Dict[str, Any]] = []
        self.op_by_id: Dict[str, Dict[str, Any]] = {}
        self.claims: List[Dict[str, Any]] = []
        self.claim_by_id: Dict[str, Dict[str, Any]] = {}
        self.claim_ids_by_subject: Dict[str, List[str]] = defaultdict(list)
        self.unknown_entities: Dict[str, str] = {}

        self.fn_id_by_path_name: Dict[Tuple[str, str], str] = {}
        self.path_file_id: Dict[str, str] = {}
        self.files_by_path: Dict[str, Dict[str, Any]] = {}
        self.op_counts: Dict[Tuple[str, int, int, str], int] = defaultdict(int)

        self.source_results: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self.source_programs: Dict[str, Any] = {}
        self.call_edges: List[Dict[str, Any]] = []
        self.field_reads: Dict[str, set] = defaultdict(set)
        self.field_writes: Dict[str, set] = defaultdict(set)
        self.field_clues: Dict[str, List[str]] = defaultdict(list)
        self.f02_writes: List[Dict[str, Any]] = []
        self.condition_assumptions: List[Dict[str, Any]] = []
        self._condition_assumption_ids: set = set()
        self.call_events: List[Dict[str, Any]] = []
        self._call_event_ids: set = set()
        self.raw_field_traces: Dict[str, List[Dict[str, Any]]] = {}
        self.field_traces: Dict[str, List[Dict[str, Any]]] = {}
        self.builds: List[Dict[str, Any]] = []
        self.build_info: Dict[str, Dict[str, Any]] = {}
        self.asm_fn_by_build_name: Dict[Tuple[str, str], str] = {}
        self.diagnostics: List[Dict[str, Any]] = list(getattr(inputs, "diagnostics", []))
        self.assembly_entities: Dict[str, List[Dict[str, Any]]] = {}
        self.function_summaries: Dict[str, Dict[str, Any]] = {}
        self.python_structures: Dict[str, Dict[str, Any]] = {}
        self.value_graph_info: Optional[Dict[str, Any]] = None
        self.ownership_info: Optional[Dict[str, Any]] = None

    # ---------------- primitive registration ----------------
    def add_entity(self, entity: Dict[str, Any]) -> str:
        eid = entity["id"]
        if eid not in self.entity_by_id:
            self.entity_by_id[eid] = entity
            self.entities.append(entity)
        return eid

    def add_relation(self, type_: str, source: str, target: str, *, label: str = "",
                     certainty: str = "proved", span: Any = None,
                     condition: Optional[Sequence[str]] = None,
                     scope: Optional[Dict[str, Any]] = None,
                     qualifiers: Optional[Dict[str, Any]] = None,
                     evidence_ids: Optional[Sequence[str]] = None) -> Optional[str]:
        scope = scope or {}
        cond = list(condition or [])
        q = qualifiers or {}
        # Two labels for the same relation instance (same type, endpoints, scope
        # and guard) are one graph edge; keep the first and avoid duplicate edges
        # such as "回调至 twice" vs "转移至 twice" for the same instruction.
        key = (type_, source, target, json.dumps(scope, sort_keys=True, ensure_ascii=False),
               tuple(cond))
        if key in self.relation_keys:
            return None
        self.relation_keys.add(key)
        rid = f"rel:{type_.lower()}:{_sha('|'.join([type_, source, target, json.dumps(scope, sort_keys=True, ensure_ascii=False), '&'.join(cond)]))}"
        # ID must be unique even if two relation kinds collide on hash; deterministic variants.
        suffix = 1
        base = rid
        while rid in self.relation_ids:
            suffix += 1
            rid = f"{base}-{suffix}"
        self.relation_ids.add(rid)
        rel = {
            "id": rid, "type": type_, "source": source, "target": target, "label": label,
            "certainty": certainty, "span": _span_dict(span) if span is not None else None,
            "condition": cond, "scope": scope, "qualifiers": q,
            "evidence_ids": list(evidence_ids or []),
        }
        self.relations.append(rel)
        return rid

    def next_op_id(self, path: str, line: int, col: int, kind: str, prefix: str = "") -> str:
        key = (path, line, col, kind)
        self.op_counts[key] += 1
        n = self.op_counts[key]
        pid = f"op:{prefix}{path}:L{line}:C{col}:{kind}:{n}"
        if pid in self.op_by_id:
            n += 1
            self.op_counts[key] = n
            pid = f"op:{prefix}{path}:L{line}:C{col}:{kind}:{n}"
        return pid

    def add_claim(self, subject: str, predicate: str, value: str, summary: str, *,
                  strength: str = "proved", quantifier: str = "all", coverage: str = "closed",
                  scope: Optional[Dict[str, Any]] = None, observables: Optional[List[str]] = None,
                  basis: str = "rule", evidence: Optional[List[Dict[str, Any]]] = None,
                  assumptions: Optional[List[str]] = None,
                  unknowns: Optional[List[str]] = None,
                  counterexamples: Optional[List[Dict[str, Any]]] = None,
                  discriminator: str = "", subject_type: str = "function",
                  lifecycle: str = "active", derived_from: Optional[List[str]] = None,
                  structured_condition: Optional[Dict[str, Any]] = None) -> str:
        scope = scope or {}
        evidence = evidence or []
        cid = "claim:" + _sha("|".join([
            subject, predicate, str(scope.get("entry", "")), discriminator,
            value or "", "&".join(scope.get("condition", []) if isinstance(scope.get("condition"), list) else []),
        ]))
        suffix = 1
        while cid in self.claim_by_id:
            suffix += 1
            cid = "claim:" + _sha("|".join([subject, predicate, str(scope.get("entry", "")),
                                            discriminator, value or "", str(suffix)]))
        claim = {
            "id": cid, "subject": subject, "subject_type": subject_type,
            "predicate": predicate,
            "predicate_label": {
                "normal_return": "正常返回值", "external_effect": "外部/未展开调用",
                "strict_decrease": "条件严格下降", "non_increasing": "条件非增",
                "clamp_lower_bound": "下界为零的钳位", "proof_gap": "证明缺口",
                "analysis_unknown": "分析未完成", "assembly_transfer": "实际转移",
                "value_equivalence": "数值等价", "assembly_call": "汇编调用",
            }.get(predicate, predicate),
            "value": value, "summary": summary, "strength": strength,
            "strength_label": STRENGTH_LABELS.get(strength, strength),
            "quantifier": quantifier, "coverage": coverage, "scope": scope,
            "observables": observables or ["normal_return"], "basis": basis,
            "evidence": evidence, "assumptions": assumptions or [],
            "unknowns": unknowns or [], "counterexamples": counterexamples or [],
            "lifecycle": lifecycle, "derived_from": derived_from or [],
        }
        if structured_condition is not None:
            claim["structured_condition"] = structured_condition
        self.claim_by_id[cid] = claim
        self.claims.append(claim)
        self.claim_ids_by_subject[subject].append(cid)
        return cid

    # ---------------- files / directories ----------------
    def _build_directories_and_files(self) -> None:
        file_records = sorted(self.inputs.file_records.values(), key=lambda f: f["path"])
        dirs: set = {"."}
        for rec in file_records:
            parts = rec["path"].split("/")
            for i in range(1, len(parts)):
                dirs.add("/".join(parts[:i]))
            self.files_by_path[rec["path"]] = rec
            self.path_file_id[rec["path"]] = rec["id"]
            self.entity_by_id[rec["id"]] = {
                "id": rec["id"], "kind": "file", "name": rec["path"],
                "qualified_name": rec["path"], "path": rec["path"], "file_id": rec["id"],
                "language": rec["language"], "span": {
                    "start_line": 1, "start_col": 1, "end_line": max(1, rec["lines"]),
                    "end_col": 1, "start_offset": 0, "end_offset": 0,
                },
                "summary": f"{rec['language']} 文件 · {rec['lines']} 行 · {rec['role']}",
                "behavior_tags": [], "structure_tags": [],
            }
            self.entities.append(self.entity_by_id[rec["id"]])
        for d in sorted(dirs, key=lambda x: (x.count("/"), x)):
            did = f"dir:{d}"
            name = "工作区根目录" if d == "." else d.rsplit("/", 1)[-1]
            ent = {
                "id": did, "kind": "directory", "name": name, "qualified_name": d,
                "path": d, "file_id": None, "language": None,
                "span": {"start_line": 1, "start_col": 1, "end_line": 1, "end_col": 1,
                         "start_offset": 0, "end_offset": 0},
                "summary": "目录", "behavior_tags": [], "structure_tags": [],
            }
            if did not in self.entity_by_id:
                self.entity_by_id[did] = ent
                self.entities.append(ent)
        for rec in file_records:
            path = rec["path"]
            parent = path.rsplit("/", 1)[0] if "/" in path else "."
            self.add_relation("CONTAINS", f"dir:{parent}", rec["id"], label="包含文件",
                              certainty="proved", scope={}, qualifiers={"kind": "directory-file"})
        for d in sorted(dirs):
            if d == ".":
                continue
            parent = d.rsplit("/", 1)[0] if "/" in d else "."
            self.add_relation("CONTAINS", f"dir:{parent}", f"dir:{d}", label="包含目录",
                              certainty="proved", scope={}, qualifiers={"kind": "directory-directory"})

    # ---------------- source analysis ----------------
    def _referenced_functions(self, program: Any, fn: Any) -> set:
        raw = json.dumps(fn.to_dict(), ensure_ascii=False)
        found = {name for name in program.functions if re.search(r'"name": "' + re.escape(name) + r'"', raw)}
        # Also catch function identifiers used as raw names.
        for name in program.functions:
            if name != fn.name and re.search(r'(?<![A-Za-z0-9_])' + re.escape(name) + r'(?![A-Za-z0-9_])', raw):
                found.add(name)
        return found

    def _analysis_key(self, program: Any, entry: str) -> str:
        if program.domain == "syntax":
            # Linked target IDs are inputs too: deleting an export must invalidate
            # the caller even when its own source did not change.
            data = [ANALYSIS_VERSION, RULES_VERSION, self.assertions_enabled,
                    program.path, program.language, program.source_hash, entry,
                    program.extra["syntax"][entry]]
            return "fn:" + hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
        closure = {entry}
        stack = [entry]
        while stack:
            name = stack.pop()
            for ref in self._referenced_functions(program, program.functions[name]) - closure:
                closure.add(ref)
                stack.append(ref)
        payload = {
            "analysis_version": ANALYSIS_VERSION, "rules_version": RULES_VERSION,
            "assertions_enabled": self.assertions_enabled,
            "path": program.path, "domain": program.domain, "entry": entry,
            "assumptions": program.assumptions,
            "functions": {n: program.functions[n].to_dict() for n in sorted(closure)},
            "all_function_names": sorted(program.functions),
            "imports": list(getattr(program, "imports", []) or []),
            "imported_functions": {n: fn.to_dict() for n, fn in
                                   sorted((getattr(program, "imported_functions", {}) or {}).items())},
            "types": {n: {"name": t.name, "span": t.span.to_dict(),
                          "fields": [[f.name, f.type_name, f.kind, f.span.to_dict()] for f in t.fields]}
                      for n, t in sorted(program.types.items())},
        }
        return "fn:" + hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()

    def _analyze_sources(self) -> None:
        for src in self.inputs.source_programs:
            program = src["program"]
            path = program.path
            self.source_programs[path] = program
            results: Dict[str, Dict[str, Any]] = {}
            for name in program.functions:
                key = self._analysis_key(program, name) if self.cache is not None else None
                cached = self.cache.get(key) if self.use_cache else None
                if cached is not None:
                    result = json.loads(json.dumps(cached, ensure_ascii=False))
                    self.reused_functions += 1
                    self.cache_hits += 1
                else:
                    result = analyze_entry(program, name, assertions_enabled=self.assertions_enabled)
                    if self.cache is not None:
                        self.cache[key] = json.loads(json.dumps(result, ensure_ascii=False))
                    self.analyzed_functions += 1
                for rec in result.get("structured_assumptions") or []:
                    rid = rec.get("id") if isinstance(rec, dict) else None
                    if rid and rid not in self._condition_assumption_ids:
                        self._condition_assumption_ids.add(rid)
                        self.condition_assumptions.append(json.loads(json.dumps(rec, ensure_ascii=False)))
                for ev in result.get("call_events") or []:
                    eid = ev.get("id") if isinstance(ev, dict) else None
                    if eid and eid not in self._call_event_ids:
                        self._call_event_ids.add(eid)
                        self.call_events.append(json.loads(json.dumps(ev, ensure_ascii=False)))
                results[name] = result
            self.source_results[path] = results

    def _signature(self, fn: Any) -> str:
        return fn.signature()

    def _create_source_entities(self) -> None:
        for src in self.inputs.source_programs:
            program = src["program"]
            path = program.path
            file_id = self.path_file_id[path]
            results = self.source_results.get(path, {})
            # types and fields
            for tname, typ in sorted(program.types.items()):
                tid = f"type:{path}:{tname}"
                field_ids = [f"field:{path}:{tname}.{f.name}" for f in typ.fields]
                tent = {
                    "id": tid, "kind": "type", "name": tname,
                    "qualified_name": f"{path}::{tname}", "path": path, "file_id": file_id,
                    "language": program.language, "span": typ.span.to_dict(),
                    "summary": f"对象类型 {tname}，声明字段 {len(typ.fields)} 个",
                    "fields": field_ids, "behavior_tags": [], "structure_tags": [],
                }
                if program.domain == "syntax":
                    tent["summary"] = f"类型 {tname}，已索引 {len(typ.fields)} 个成员"
                self.add_entity(tent)
                self.add_relation("DECLARES", file_id, tid, label=f"声明类型 {tname}",
                                  certainty="proved", span=typ.span, scope={})
                for f, fid in zip(typ.fields, field_ids):
                    fent = {
                        "id": fid, "kind": "field", "name": f.name,
                        "qualified_name": f"{tname}.{f.name}", "owner_type": tname,
                        "owner_id": tid, "path": path, "file_id": file_id,
                        "language": program.language, "domain": program.domain,
                        "type": f.type_name or f.kind, "field_kind": f.kind,
                        "span": f.span.to_dict(),
                        "summary": f"{tname} 的字段 {f.name}（{f.type_name or f.kind}）；字段身份按属主与布局限定",
                        "behavior_tags": [], "structure_tags": [],
                    }
                    inferred = f"{tname}.{f.name}" in program.extra.get("inferred_fields", ())
                    if program.domain == "syntax":
                        fent["summary"] = (f"从 this 的写入推测成员 {tname}.{f.name}" if inferred
                                           else f"成员声明 {tname}.{f.name}")
                        fent["syntactic"] = True
                        fent["inferred"] = inferred
                    self.add_entity(fent)
                    self.add_relation("DECLARES", tid, fid, label=("推测成员 " if inferred else "声明字段 ") + f.name,
                                      certainty="candidate" if inferred else "proved", span=f.span, scope={},
                                      qualifiers={"owner_type": tname})
            # functions
            for name, fn in program.functions.items():
                if name not in results:
                    continue
                res = results[name]
                fid = f"fn:{path}:{name}"
                self.fn_id_by_path_name[(path, name)] = fid
                entity = {
                    "id": fid, "kind": "function", "name": name,
                    "qualified_name": f"{path}::{name}", "path": path, "file_id": file_id,
                    "language": program.language, "domain": program.domain,
                    "span": res["span"], "signature": res["signature"],
                    "params": [{"name": p["name"], "kind": p["kind"], "type": p.get("type") or p["kind"]}
                               for p in res["params"]],
                    "return_kind": res["return_kind"], "status": res["status"],
                    "result": res["result"], "normal_return": res["result"] if res["status"] != "unknown" else None,
                    "summary": res["summary"],
                    "behavior_tags": list(res["behavior_tags"]),
                    "structure_tags": self._structure_tags(res),
                    "metrics": res["metrics"], "poly_signature": res.get("poly_signature"),
                    "call_count": 0, "caller_count": 0, "is_entry_candidate": True,
                    "build_id": None, "architecture": None, "optimization": None,
                    "entry_address": None, "entry_hex": None,
                    "claim_ids": [],
                }
                if res.get("syntactic"):
                    entity.update(name=res["short_name"], syntactic=True, is_entry_candidate=False)
                    entity["structure_tags"].append("syntax_only")
                self.add_entity(entity)
                self.function_summaries[fid] = res
                self.add_relation("DECLARES", file_id, fid, label=f"声明函数 {name}",
                                  certainty="proved", span=res["span"], scope={},
                                  qualifiers={"language": program.language})
            for name, fn in program.functions.items():
                if name in results and not results[name].get("syntactic") and results[name]["status"] == "unknown" and results[name].get("reason"):
                    self.diagnostics.append({
                        "severity": "warning", "code": "analysis-unknown",
                        "path": path, "line": _line_of(fn.span),
                        "message": f"{name}: {results[name]['reason']}",
                    })

    def _structure_tags(self, res: Dict[str, Any]) -> List[str]:
        tags: List[str] = []
        if res.get("branches"):
            tags.append("branch")
        else:
            tags.append("no_branch")
        if res.get("calls"):
            tags.append("calls")
        else:
            tags.append("leaf")
        if res.get("reads") or res.get("writes"):
            tags.append("memory")
        if res.get("effects"):
            tags.append("effectful")
        return tags

    # ---------------- logical ownership DAG and path-scoped contexts ----------------
    def _build_ownership(self) -> None:
        """Compile optional ownership manifests into graph relations/entities.

        Ownership is never stored as a single parent field: each declaration
        becomes an individual ``CONTAINS`` relation with supports, view and
        category. A member may have any number of direct uppers; paths are
        derived from those relations. Strict hierarchy edges that would form a
        cycle are kept as ``certainty=conflict`` and excluded from effective
        upper/path queries; call/reference cycles are not touched.
        """
        try:
            from . import ownership
        except Exception:
            return
        files = sorted([r for r in self.inputs.file_records.values()
                        if r.get("role") == "ownership"], key=lambda r: r["path"])
        empty = {"schema": ownership.SCHEMA, "status": "not_recorded", "views": [], "conflicts": [],
                 "note": "本快照未导入逻辑归属清单；未记录不等于节点没有上层或成员。"}
        if not files:
            self.ownership_info = empty
            return
        manifests: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
        for rec in files:
            try:
                data = json.loads(rec.get("content") or "")
                norm = ownership.normalise_manifest(data, rec["path"])
            except Exception as exc:
                self.diagnostics.append({"severity": "error", "code": "ownership-manifest-invalid",
                                     "path": rec["path"], "line": 1,
                                     "message": "归属清单不是有效 JSON：%s" % exc})
                continue
            if not norm.get("ok"):
                for err in norm.get("errors") or []:
                    self.diagnostics.append({"severity": "error", "code": "ownership-manifest-invalid",
                                         "path": rec["path"], "line": 1,
                                         "message": "归属清单未导入：%s" % err})
                continue
            manifests.append((rec, norm))
        if not manifests:
            info = dict(empty)
            info["note"] = "归属清单均无效，未生成逻辑归属；未记录不等于节点没有上层。"
            self.ownership_info = info
            return
        manifests.sort(key=lambda pair: pair[0]["path"])

        def manifest_span(rec: Dict[str, Any], needle: str = "") -> Dict[str, Any]:
            line = 1
            if needle:
                for i, text in enumerate((rec.get("content") or "").splitlines(), 1):
                    if needle in text:
                        line = i
                        break
            return {"start_line": line, "start_col": 1, "end_line": line, "end_col": 1,
                    "start_offset": 0, "end_offset": 0}

        views: Dict[str, Dict[str, Any]] = {}
        group_records: Dict[Tuple[str, str], Dict[str, Any]] = {}
        parent_records: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        membership_decls: List[Dict[str, Any]] = []
        note_decls: List[Dict[str, Any]] = []
        for rec, norm in manifests:
            view = norm["view"]
            vid = str(view["id"])
            v = views.setdefault(vid, {"id": vid, "title": view.get("title") or vid,
                                      "description": view.get("description") or "",
                                      "manifests": []})
            if rec["path"] not in v["manifests"]:
                v["manifests"].append(rec["path"])
            for g in norm.get("groups") or []:
                gid = str(g["id"])
                key = (vid, gid)
                item = group_records.setdefault(key, {
                    "view_id": vid, "gid": gid, "names": [], "summary": "",
                    "supports": [], "manifest": rec["path"], "span": manifest_span(rec, '"id": "%s"' % gid),
                })
                if g.get("name") and g["name"] not in item["names"]:
                    item["names"].append(g["name"])
                if g.get("summary") and not item["summary"]:
                    item["summary"] = g["summary"]
                for sup in g.get("supports") or []:
                    if sup not in item["supports"]:
                        item["supports"].append(dict(sup))
                if g.get("parent"):
                    pkey = (vid, str(g["parent"]), gid)
                    pr = parent_records.setdefault(pkey, {"view_id": vid, "parent": str(g["parent"]),
                                                          "child": gid, "supports": [], "manifest": rec["path"],
                                                          "span": item["span"]})
                    for sup in g.get("supports") or []:
                        if sup not in pr["supports"]:
                            pr["supports"].append(dict(sup))
            for m in norm.get("memberships") or []:
                membership_decls.append({
                    "view_id": vid, "upper_gid": str(m["upper"]), "member_ref": m.get("member"),
                    "category": str(m.get("category") or ownership.CATEGORY_MEMBER),
                    "supports": [dict(x) for x in (m.get("supports") or [])],
                    "evidence": [dict(x) for x in (m.get("evidence") or [])],
                    "manifest": rec["path"], "mid": m.get("id"),
                })
            for n in norm.get("notes") or []:
                nid = str(n["id"])
                note_decls.append({
                    "view_id": vid, "nid": nid, "note": n.get("note") or "",
                    "upper_gid": n.get("upper"), "member_ref": n.get("member"),
                    "context_scope": n.get("context_scope") or ("shared" if not n.get("upper") else "upper"),
                    "evidence": [dict(x) for x in (n.get("evidence") or [])],
                    "supports": [dict(x) for x in (n.get("supports") or [])],
                    "manifest": rec["path"], "span": manifest_span(rec, '"id": "%s"' % nid),
                })

        def group_entity_id(vid: str, gid: str) -> str:
            return "group:%s:%s" % (vid, gid)

        for key in sorted(group_records):
            item = group_records[key]
            vid, gid = key
            eid = group_entity_id(vid, gid)
            names = sorted(item["names"]) if item["names"] else [gid]
            name = names[0]
            if len(names) > 1:
                self.diagnostics.append({"severity": "warning", "code": "ownership-group-name-conflict",
                                     "path": item["manifest"], "line": item["span"]["start_line"],
                                     "message": "同一逻辑组 %s 在不同清单中名称不同（%s）；保留确定性首选名，全部名称在 aliases" % (
                                         eid, "、".join(names))})
            rec = self.inputs.file_records.get(item["manifest"]) or {}
            self.add_entity({
                "id": eid, "kind": "group", "name": name, "aliases": names[1:],
                "qualified_name": "%s::%s" % (vid, gid), "path": item["manifest"],
                "file_id": rec.get("id"), "language": "ownership", "view_id": vid, "group_id": gid,
                "span": item["span"], "summary": item["summary"] or "逻辑组 %s（视图 %s）" % (name, vid),
                "supports": sorted(item["supports"], key=lambda x: json.dumps(x, ensure_ascii=False, sort_keys=True)),
                "behavior_tags": ["logical_group", "ownership", "view:%s" % vid],
                "structure_tags": ["ownership", "logical_group"],
                "metrics": {"supports": len(item["supports"]), "members": 0},
                "call_count": 0, "caller_count": 0, "is_entry_candidate": False,
                "claim_ids": [], "synthetic": True, "extension": ownership.SCHEMA,
            })

        def resolve_member(ref: Any, vid: Optional[str] = None) -> Optional[str]:
            if isinstance(ref, str):
                val = ref.strip()
                return val if val in self.entity_by_id else None
            if isinstance(ref, dict):
                for k in ("entity_id", "id"):
                    val = ref.get(k)
                    if isinstance(val, str) and val in self.entity_by_id:
                        return val
                if ref.get("group") is not None:
                    gid = str(ref.get("group"))
                    vid2 = str(ref.get("view_id") or vid or "")
                    eid = group_entity_id(vid2, gid)
                    if eid in self.entity_by_id:
                        return eid
                path = ref.get("path")
                symbol = ref.get("symbol") or ref.get("function")
                if isinstance(path, str) and path:
                    path_n = path.replace("\\", "/").lstrip("./")
                    if symbol:
                        eid = "fn:%s:%s" % (path_n, symbol)
                        if eid in self.entity_by_id:
                            return eid
                    else:
                        fid = "file:%s" % path_n
                        if fid in self.entity_by_id:
                            return fid
            return None

        declared_group_eids = {group_entity_id(vid, gid) for (vid, gid) in group_records}

        def merge_support_list(target: List[Dict[str, Any]], extra: Sequence[Any]) -> None:
            for sup in extra:
                if isinstance(sup, dict) and sup not in target:
                    target.append(dict(sup))

        # Resolve every membership first, then aggregate declarations that name
        # the same (view, upper, resolved member, category) — including the
        # equivalent entity-ID and path+symbol reference forms.
        membership_map: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
        for decl in membership_decls:
            vid = decl["view_id"]
            up_eid = group_entity_id(vid, decl["upper_gid"])
            member_id = resolve_member(decl["member_ref"], vid)
            if up_eid not in self.entity_by_id:
                self.diagnostics.append({"severity": "error", "code": "ownership-upper-missing",
                                         "path": decl["manifest"], "line": 1,
                                         "message": "归属边引用了未声明的上层组 %s；未生成该归属" % decl["upper_gid"]})
                continue
            if not member_id:
                self.diagnostics.append({"severity": "error", "code": "ownership-member-missing",
                                         "path": decl["manifest"], "line": 1,
                                         "message": "归属边成员 %s 未解析到当前快照实体；未按名称猜测" % json.dumps(decl["member_ref"], ensure_ascii=False)})
                continue
            k = (vid, decl["upper_gid"], member_id, decl["category"])
            item = membership_map.setdefault(k, {
                "view_id": vid, "upper_gid": decl["upper_gid"], "member_id": member_id,
                "category": decl["category"], "supports": [], "evidence": [],
                "member_refs": [], "manifests": [], "declarations": [],
                "manifest": decl["manifest"],
            })
            merge_support_list(item["supports"], decl.get("supports") or [])
            for ev in decl.get("evidence") or []:
                if ev not in item["evidence"]:
                    item["evidence"].append(dict(ev))
            if decl["member_ref"] not in item["member_refs"]:
                item["member_refs"].append(decl["member_ref"])
            if decl["manifest"] not in item["manifests"]:
                item["manifests"].append(decl["manifest"])
            item["declarations"].append({"id": decl.get("mid"), "manifest": decl["manifest"]})

        # Every logical containment between two groups — whether written as a
        # group's ``parent`` or as a membership whose member is a group — goes
        # through one cycle check.
        group_edges: Dict[Tuple[str, str, str], Dict[str, Any]] = {}

        def add_group_edge(vid: str, src_gid: str, tgt_gid: str, *, supports: Sequence[Any],
                           source_kind: str, category: str, manifest: str, span: Dict[str, Any]) -> None:
            key = (vid, src_gid, tgt_gid)
            item = group_edges.setdefault(key, {
                "view_id": vid, "src_gid": src_gid, "tgt_gid": tgt_gid, "supports": [],
                "sources": set(), "categories": set(), "manifest": manifest, "span": span,
            })
            merge_support_list(item["supports"], supports)
            item["sources"].add(source_kind)
            item["categories"].add(category)
            if item["manifest"] > manifest:
                item["manifest"] = manifest
                item["span"] = span

        for pkey, pr in parent_records.items():
            v, pg, cg = pkey
            add_group_edge(v, pg, cg, supports=pr["supports"], source_kind="parent",
                           category=ownership.CATEGORY_GROUP, manifest=pr["manifest"], span=pr["span"])
        for (vid, upper_gid, member_id, category), item in membership_map.items():
            if member_id not in declared_group_eids:
                continue
            cent = self.entity_by_id.get(member_id) or {}
            tgt_gid = str(cent.get("group_id") or str(member_id).split(":")[-1])
            add_group_edge(vid, upper_gid, tgt_gid, supports=item["supports"],
                           source_kind="membership", category=category,
                           manifest=item["manifest"],
                           span=manifest_span(self.inputs.file_records.get(item["manifest"]) or {},
                                              '"id": "%s"' % upper_gid))

        accepted: Dict[str, Dict[str, set]] = {}
        conflicts: List[Dict[str, Any]] = []
        hierarchy_edges_added = 0
        for key in sorted(group_edges):
            vid, pgid, cgid = key
            ge = group_edges[key]
            peid, ceid = group_entity_id(vid, pgid), group_entity_id(vid, cgid)
            if peid not in self.entity_by_id or ceid not in self.entity_by_id:
                self.diagnostics.append({"severity": "error", "code": "ownership-upper-missing",
                                         "path": ge["manifest"], "line": ge["span"]["start_line"],
                                         "message": "功能分组引用了未声明的上层或成员组：%s → %s" % (pgid, cgid)})
                continue
            adj = accepted.setdefault(vid, defaultdict(set))
            stack, seen, cyclic = [cgid], set(), False
            while stack:
                cur = stack.pop()
                if cur == pgid:
                    cyclic = True
                    break
                if cur in seen:
                    continue
                seen.add(cur)
                stack.extend(adj.get(cur, set()))
            supports = sorted(ge["supports"], key=lambda x: json.dumps(x, ensure_ascii=False, sort_keys=True))
            sources = sorted(ge["sources"])
            categories = sorted(ge["categories"])
            category = ownership.CATEGORY_GROUP if "parent" in sources else (categories[0] if categories else ownership.CATEGORY_GROUP)
            qualifiers = {"containment_kind": ownership.LOGICAL_KIND, "view_id": vid,
                          "category": category, "supports": supports,
                          "hierarchy_sources": sources, "categories": categories}
            if cyclic:
                qualifiers["hierarchy_conflict"] = True
                qualifiers["conflict_reason"] = "加入 %s → %s 会与既有严格层级形成环；保留来源，不纳入有效层级" % (pgid, cgid)
                conflicts.append({"view_id": vid, "parent": pgid, "child": cgid,
                                  "reason": qualifiers["conflict_reason"], "supports": supports,
                                  "sources": sources})
                self.diagnostics.append({"severity": "warning", "code": "ownership-hierarchy-cycle",
                                         "path": ge["manifest"], "line": ge["span"]["start_line"],
                                         "message": qualifiers["conflict_reason"]})
            else:
                adj[pgid].add(cgid)
            self.add_relation(
                "CONTAINS", peid, ceid, label=category,
                certainty="conflict" if cyclic else "proved", span=ge["span"], condition=[],
                scope={"view_id": vid, "category": category},
                qualifiers=qualifiers,
            )
            hierarchy_edges_added += 1

        memberships_added = 0
        for key in sorted(membership_map):
            vid, upper_gid, member_id, category = key
            if member_id in declared_group_eids:
                continue
            mr = membership_map[key]
            up_eid = group_entity_id(vid, upper_gid)
            supports = sorted(mr["supports"], key=lambda x: (str(x.get("manifest") or ""),
                                                              str(x.get("declaration") or ""),
                                                              json.dumps(x, ensure_ascii=False, sort_keys=True)))
            self.add_relation(
                "CONTAINS", up_eid, member_id, label=category, certainty="proved",
                span=manifest_span(self.inputs.file_records.get(mr["manifest"]) or {}, '"id": "%s"' % upper_gid),
                condition=[],
                scope={"view_id": vid, "category": category},
                qualifiers={"containment_kind": ownership.LOGICAL_KIND, "view_id": vid,
                            "category": category, "supports": supports,
                            "member_refs": mr["member_refs"], "evidence": mr["evidence"]},
            )
            memberships_added += 1

        # Notes: resolve target/upper first, then merge declarations with the
        # same explicit (view, id) only when target, scope and text all agree.
        # A conflicting explicit id is diagnosed and isolated — its evidence is
        # never attached to another upper's note.
        note_groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        for decl in note_decls:
            vid = decl["view_id"]
            member_id = resolve_member(decl["member_ref"], vid)
            upper_gid = decl.get("upper_gid")
            up_eid = group_entity_id(vid, str(upper_gid)) if upper_gid else None
            if not member_id:
                self.diagnostics.append({"severity": "error", "code": "ownership-note-member-missing",
                                         "path": decl["manifest"], "line": decl["span"]["start_line"],
                                         "message": "上下文说明 %s 的 member 未解析；未生成说明" % decl["nid"]})
                continue
            if upper_gid and (not up_eid or up_eid not in self.entity_by_id):
                self.diagnostics.append({"severity": "error", "code": "ownership-upper-missing",
                                         "path": decl["manifest"], "line": decl["span"]["start_line"],
                                         "message": "上下文说明 %s 引用了未声明的上层组 %s；未生成说明" % (decl["nid"], upper_gid)})
                continue
            scope_kind = "shared" if not up_eid else "upper"
            norm = dict(decl)
            norm.update({"member_id": member_id, "upper_id": up_eid, "scope_kind": scope_kind})
            note_groups.setdefault((vid, decl["nid"]), []).append(norm)

        notes_added = 0
        note_conflicts: List[Dict[str, Any]] = []
        for (vid, nid) in sorted(note_groups):
            decls = note_groups[(vid, nid)]
            sigs = {(d["upper_id"] or "", d["member_id"], d["note"], d["scope_kind"]) for d in decls}
            batches: List[Tuple[str, List[Dict[str, Any]]]] = []
            if len(sigs) > 1:
                note_conflicts.append({"view_id": vid, "note_id": nid,
                                       "manifests": sorted({d["manifest"] for d in decls})})
                self.diagnostics.append({
                    "severity": "warning", "code": "ownership-note-id-conflict",
                    "path": decls[0]["manifest"], "line": decls[0]["span"]["start_line"],
                    "message": ("上下文说明编号 %s 在同一视图被用于不同上层/成员/文本/作用域；"
                                "已隔离为独立说明并保留各自证据，不跨路径合并。" % nid),
                })
                # one isolated note per distinct signature; deterministic suffix
                by_sig: Dict[Any, List[Dict[str, Any]]] = {}
                for d in decls:
                    sig = (d["upper_id"] or "", d["member_id"], d["note"], d["scope_kind"])
                    by_sig.setdefault(sig, []).append(d)
                for idx, sig in enumerate(sorted(by_sig, key=lambda x: repr(x))):
                    batches.append(("~conflict~%d" % (idx + 1), by_sig[sig]))
            else:
                batches.append(("", decls))

            for suffix, items in batches:
                first = items[0]
                scopes: List[Dict[str, Any]] = []
                evidence: Dict[str, Dict[str, str]] = {}
                for d in items:
                    merge_support_list(scopes, d.get("supports") or [])
                    for ev in d.get("evidence") or []:
                        if isinstance(ev, dict) and ev.get("id"):
                            evidence.setdefault(str(ev["id"]), dict(ev))
                scopes.sort(key=lambda x: json.dumps(x, ensure_ascii=False, sort_keys=True))
                ev_list = [evidence[k] for k in sorted(evidence)]
                internal_nid = nid if not suffix else "%s%s" % (nid, suffix)
                neid = "note:ownership:%s:%s" % (vid, internal_nid)
                member_ent = self.entity_by_id.get(first["member_id"]) or {}
                upper_ent = self.entity_by_id.get(first["upper_id"]) if first["upper_id"] else None
                scope_kind = first["scope_kind"]
                rec = self.inputs.file_records.get(first["manifest"]) or {}
                display = ("共享用途：%s" % member_ent.get("name", first["member_id"]) if scope_kind == "shared"
                           else "%s 路径用途：%s" % ((upper_ent or {}).get("name", first["upper_id"]),
                                                     member_ent.get("name", first["member_id"])))
                self.add_entity({
                    "id": neid, "kind": "context_note", "name": display,
                    "qualified_name": "%s::%s" % (vid, internal_nid), "path": first["manifest"],
                    "file_id": rec.get("id"), "language": "ownership", "view_id": vid,
                    "note_id": internal_nid, "source_note_id": nid, "note": first["note"],
                    "upper_id": first["upper_id"], "upper_name": (upper_ent or {}).get("name"),
                    "member_id": first["member_id"], "context_scope": scope_kind,
                    "evidence": ev_list, "supports": scopes, "span": first["span"],
                    "summary": first["note"],
                    "behavior_tags": ["context_note", "ownership", "scope:%s" % scope_kind],
                    "structure_tags": ["ownership", "context_note"],
                    "metrics": {"evidence": len(ev_list)}, "call_count": 0, "caller_count": 0,
                    "is_entry_candidate": False, "claim_ids": [], "synthetic": True,
                    "extension": ownership.SCHEMA,
                })
                self.add_relation(
                    "REFERS_TO", neid, first["member_id"], label="上下文说明（%s）" % scope_kind,
                    certainty="proved", span=first["span"], condition=[],
                    scope={"view_id": vid, "context_scope": scope_kind, "context_upper": first["upper_id"]},
                    qualifiers={"note_id": nid, "isolated_note_id": internal_nid,
                                "evidence": ev_list, "supports": scopes},
                )
                notes_added += 1

        views_list = sorted(views.values(), key=lambda v: v["id"])
        manifest_paths = [rec["path"] for rec, _ in manifests]
        self.ownership_info = {
            "schema": ownership.SCHEMA, "status": "recorded", "views": views_list,
            "conflicts": conflicts, "note_conflicts": note_conflicts,
            "manifest_paths": sorted(set(manifest_paths)),
            "counts": {"groups": len(group_records), "hierarchy_edges": hierarchy_edges_added,
                       "memberships": memberships_added, "context_notes": notes_added,
                       "hierarchy_conflicts": len(conflicts), "note_id_conflicts": len(note_conflicts)},
            "note": ("归属按关系记录，成员可有零/一/多个直接上层；严格层级环保留为 conflict 且不进入有效上层/路径；"
                     "调用、引用和递归关系不受此层级检查限制。"),
        }

    # ---------------- syntax-level Python structure (independent of semantic coverage) ----------------
    def _load_python_structures(self) -> None:
        try:
            from . import python_structure
        except Exception:
            return
        for src in self.inputs.source_programs:
            program = src["program"]
            if getattr(program, "language", None) != "python":
                continue
            rec = self.inputs.file_records.get(program.path)
            if not rec:
                continue
            try:
                info = python_structure.analyze_file(program.path, rec.get("content") or "",
                                                     include_operations=True)
            except Exception:
                info = {"ok": False, "functions": [], "calls": [], "imports": []}
            self.python_structures[program.path] = info

    def _create_python_structural_entities(self) -> None:
        """Register methods/nested/async/untyped definitions that the semantic frontend
        does not model. They remain honest structural nodes (status unknown), but all
        syntax call sites and candidate bindings are queryable."""
        for path, info in self.python_structures.items():
            program = self.source_programs.get(path)
            file_id = self.path_file_id.get(path)
            if program is None or not file_id or not info.get("ok"):
                continue
            semantic_names = set(program.functions)
            function_entities = {}
            for f in info.get("functions") or []:
                key = str(f.get("key") or f.get("name") or "")
                if not key:
                    continue
                fid = f"fn:{path}:{key}"
                function_entities[key] = fid
                if key in semantic_names or fid in self.entity_by_id:
                    continue
                span = f.get("span") or {"start_line": 1, "start_col": 1, "end_line": 1, "end_col": 1}
                params_raw = f.get("params") or []
                params = [{"name": str(p.get("name") or "arg"),
                           "kind": "unknown", "type": str(p.get("annotation") or "unknown")}
                          for p in params_raw if isinstance(p, dict)]
                signature = "(" + ", ".join(
                    (str(p.get("name") or "arg") + (": " + str(p["annotation"]) if p.get("annotation") else ""))
                    for p in params_raw if isinstance(p, dict)
                ) + ") -> " + str(f.get("returns") or "?")
                own_calls = sum(1 for c in (info.get("calls") or [])
                                if c.get("caller_key") == key)
                metrics = {
                    "cyclomatic": 1, "branches": 0, "calls": own_calls,
                    "external_calls": 0, "reads": 0, "writes": 0, "unknowns": 1,
                    "lines": max(1, int(span.get("end_line", 1)) - int(span.get("start_line", 1)) + 1),
                }
                ent = {
                    "id": fid, "kind": "function", "name": str(f.get("name") or key),
                    "qualified_name": f"{path}::{f.get('qualname') or key}", "path": path,
                    "file_id": file_id, "language": "python", "domain": program.domain,
                    "span": {k: span.get(k) for k in ("start_line", "start_col", "end_line", "end_col",
                                                      "start_offset", "end_offset")},
                    "signature": signature, "params": params, "return_kind": "unknown",
                    "status": "unknown", "result": None, "normal_return": None,
                    "summary": "仅完成语法结构索引（方法 / 嵌套 / 异步或未建模函数）；语义未分析，不推断返回值或副作用。",
                    "behavior_tags": ["structural_only", "unknown"],
                    "structure_tags": ["syntax_only", "calls" if own_calls else "leaf"],
                    "metrics": metrics, "poly_signature": None,
                    "call_count": 0, "caller_count": 0,
                    "is_entry_candidate": bool(not f.get("is_method") and not f.get("is_nested")),
                    "build_id": None, "architecture": None, "optimization": None,
                    "entry_address": None, "entry_hex": None, "claim_ids": [],
                    "syntactic": True,
                }
                self.add_entity(ent)
                self.fn_id_by_path_name[(path, key)] = fid
                self.function_summaries[fid] = {"status": "unknown", "result": None}
            # Deferred: reference self.python_structures_with_entities for call resolution
            info["_function_entities"] = function_entities

    def _project_python_symbols(self) -> Dict[str, List[Dict[str, Any]]]:
        """Top-level function symbols across the analysed workspace for conservative syntax lookup."""
        out: Dict[str, List[Dict[str, Any]]] = {}
        for path, info in self.python_structures.items():
            if not info.get("ok"):
                continue
            fmap = info.get("_function_entities") or {}
            for f in info.get("functions") or []:
                if f.get("is_method") or f.get("is_nested") or f.get("parent_key"):
                    continue
                key = str(f.get("key") or "")
                eid = fmap.get(key)
                if not eid or eid not in self.entity_by_id:
                    continue
                out.setdefault(str(f.get("name") or key), []).append(
                    {"id": eid, "name": str(f.get("name") or key), "path": path, "key": key}
                )
        return out

    def _build_python_structural_calls(self) -> None:
        try:
            from . import python_structure
        except Exception:
            return
        if not self.python_structures:
            return
        known_paths = sorted(self.python_structures.keys())
        project_symbols = self._project_python_symbols()
        existing_positions = {(o.get("path"), o.get("line"), o.get("col"))
                              for o in self.operations
                              if o.get("kind") == "call" and o.get("language") == "python"}
        for path, info in self.python_structures.items():
            if not info.get("ok"):
                continue
            program = self.source_programs.get(path)
            file_id = self.path_file_id.get(path)
            if program is None or not file_id:
                continue
            fmap = info.get("_function_entities") or {}
            local_names = {str(f.get("name")) for f in (info.get("functions") or []) if f.get("name")}
            imported_names = set()
            module_names = set()
            for imp in info.get("imports") or []:
                if imp.get("kind") == "from":
                    for local in (imp.get("names") or []):
                        imported_names.add(str(local.get("alias") or local.get("name") or ""))
                    if not imp.get("module"):
                        for local in (imp.get("names") or []):
                            module_names.add(str(local.get("alias") or local.get("name") or ""))
                else:
                    for loc in (imp.get("names") or []):
                        alias = str(loc.get("alias") or loc.get("name") or "")
                        module_names.add(alias)
                        module_names.add(alias.split(".")[0])
                    if imp.get("module"):
                        module_names.add(str(imp.get("module")))
                        module_names.add(str(imp.get("module")).split(".")[0])
            for call in info.get("calls") or []:
                line = int(call.get("line") or 1)
                col = int(call.get("col") or 1)
                pos = (path, line, col)
                if pos in existing_positions:
                    continue
                # Preserve multiple calls at exactly the same node (rare chained f()()).
                existing_positions.add(pos)
                callee_name = str(call.get("callee_name") or "")
                callee_spelling = str(call.get("callee_spelling") or callee_name or "?")
                caller_key = str(call.get("caller_key") or "")
                caller_name = str(call.get("caller_qualname") or caller_key or "")
                caller_id = fmap.get(caller_key) if caller_key else None
                if not caller_id and caller_key:
                    caller_id = self.fn_id_by_path_name.get((path, caller_key))
                if not caller_id:
                    caller_id = file_id
                    caller_name = "<module>"
                # Resolve syntax candidates conservatively. Cheap prefilter: avoid
                # asking the resolver about obvious builtins/arbitrary attributes.
                resolved: Dict[str, Any] = {}
                is_attr = bool(call.get("is_attribute"))
                if is_attr:
                    base = str(call.get("callee_base") or callee_spelling.rsplit(".", 1)[0] if "." in callee_spelling else "")
                    maybe = (base in ("self", "cls") or base in module_names or base in imported_names
                             or any(base.startswith(m + ".") for m in module_names if m)
                             or (callee_name in project_symbols and callee_name not in ("get", "set", "append", "items", "keys", "values", "format", "join", "split")))
                else:
                    maybe = (callee_name in local_names or callee_name in imported_names
                             or callee_name in project_symbols or callee_name in ("self", "super"))
                if maybe:
                    try:
                        resolved = python_structure.resolve_call_candidates(call, info, project_symbols, known_paths)
                    except Exception:
                        resolved = {}
                basis = resolved.get("basis")
                cands = list(resolved.get("candidates") or [])
                if not basis and is_attr and callee_name:
                    glob = project_symbols.get(callee_name) or []
                    if len(glob) == 1:
                        cands = glob
                        basis = "unique_global_name_attribute"
                target_ids: List[str] = []
                target_names: Dict[str, str] = {}
                for cand in cands:
                    if not isinstance(cand, dict):
                        continue
                    cid = cand.get("id")
                    if not cid and cand.get("key"):
                        cid = self.fn_id_by_path_name.get((cand.get("path") or path, cand.get("key")))
                    if not cid and cand.get("path") and cand.get("symbol"):
                        cid = self.fn_id_by_path_name.get((cand.get("path"), cand.get("symbol")))
                    if cid and cid in self.entity_by_id and cid not in target_ids:
                        target_ids.append(cid)
                        target_names[cid] = str(cand.get("name") or (self.entity_by_id[cid].get("name") if cid in self.entity_by_id else ""))
                span = call.get("span") or {"start_line": line, "start_col": col, "end_line": line, "end_col": col}
                op_id = self.next_op_id(path, line, col, "call")
                label = f"调用 {callee_spelling}(…)" if callee_spelling else "调用点"
                detail = ("语法结构索引：真实调用点；" +
                          (f"按{basis}得到候选目标，但绑定未核实，不声称运行时必然调用。" if target_ids else
                           "未解析到候选目标（可能是内建、外部、动态或属性方法）；保留调用位置。"))
                targets = [{"entity_id": tid, "name": target_names.get(tid) or callee_name,
                            "condition": [], "certainty": "candidate", "entries": [],
                            "basis": basis or "unresolved", "verified": False} for tid in target_ids]
                op = {
                    "id": op_id, "kind": "call", "entity_id": caller_id,
                    "function": caller_name or "<module>", "path": path, "file_id": file_id,
                    "language": "python", "span": span, "line": line, "col": col,
                    "label": label, "detail": detail, "condition": [],
                    "strength": "candidate", "evidence_ids": [],
                    "callee_name": callee_name or callee_spelling,
                    "callee_expr": callee_spelling, "callee_entity": None,
                    "targets": targets, "target_closure": "open",
                    "call_kind": "unknown", "result": None, "effect": False,
                    "args": [], "arg_origins": [], "param_map": {},
                    "binding_scope": {"entry": caller_name if caller_key else None, "context": "syntactic"},
                    "address": None, "address_hex": None, "build_id": None,
                    "location": None, "field_entity": None, "value": None,
                    "old_value": None, "new_value": None, "role_labels": [],
                    "syntactic": True, "binding_basis": basis or "unresolved",
                    "binding_verified": False, "args_count": call.get("args_count"),
                    "syntactic_call": True,
                }
                self.op_by_id[op_id] = op
                self.operations.append(op)
                if target_ids:
                    rel_type = "CALLS" if basis in ("local_definition", "explicit_import") else "MAY_CALL"
                    for tid in target_ids:
                        bname = target_names.get(tid) or callee_name
                        label_rel = (f"语法候选调用 {bname}（{basis}，绑定未核实）")
                        rid = self.add_relation(
                            rel_type, op_id, tid, label=label_rel, certainty="candidate",
                            span=span, condition=[],
                            scope={"entry": caller_name if caller_key else None, "build_id": None,
                                   "context": "syntactic", "caller_path": path},
                            qualifiers={"binding": basis, "verified": False, "syntactic": True,
                                        "callee_spelling": callee_spelling},
                        )
                        if rid:
                            self.call_edges.append({
                                "caller": caller_id, "target": tid,
                                "entry": caller_name if caller_key else None,
                                "guards": [], "call_kind": "syntactic",
                                "op_id": op_id, "line": line,
                            })

    def _python_structural_entity(self, path, key, fmap):
        fid = fmap.get(key) if fmap else None
        if not fid:
            fid = self.fn_id_by_path_name.get((path, key)) if key else None
        if not fid:
            fid = self.path_file_id.get(path)
        return fid

    def _build_python_structural_operations(self) -> None:
        """Add structural reads/writes/branches and enrich semantic/structural
        Python operations with arguments, guards and evidence details.

        Semantic Python operations (the proof-capable subset) are never
        duplicated or replaced: sites are matched by position/category and only
        missing fields are filled.  Unmodeled class methods and untyped
        functions receive honest candidate operations.
        """
        if not self.python_structures:
            return
        for path, info in self.python_structures.items():
            if not info.get("ok"):
                continue
            program = self.source_programs.get(path)
            file_id = self.path_file_id.get(path)
            if program is None or not file_id:
                continue
            fmap = info.get("_function_entities") or {}
            ops_map = info.get("operations")
            if not isinstance(ops_map, dict):
                continue
            path_ops = [o for o in self.operations if o.get("path") == path]
            by_pos = {}
            by_line = {}
            for op in path_ops:
                by_pos[(op.get("kind"), op.get("line"), op.get("col"))] = op
                by_line.setdefault((op.get("kind"), op.get("caller"), op.get("line")), []).append(op)
            for caller_key, sites in ops_map.items():
                for site in sites or []:
                    if not isinstance(site, dict) or site.get("dead_code"):
                        continue
                    category = site.get("category")
                    line = int(site.get("line") or 1)
                    col = int(site.get("col") or 1)
                    caller_id = self._python_structural_entity(path, caller_key, fmap)
                    caller_name = str(site.get("caller") or caller_key or "<module>")
                    guards = list(site.get("guards") or [])
                    gdetails = list(site.get("guard_details") or [])
                    span = site.get("span") or {"start_line": line, "start_col": col,
                                                "end_line": line, "end_col": col}
                    existing = by_pos.get((category, line, col))
                    if existing is None and category == "branch":
                        same_line = by_line.get(("branch", caller_id, line)) or []
                        if same_line:
                            existing = same_line[0]
                    if existing is None and category in ("read", "write"):
                        for cand in by_line.get((category, caller_id, line)) or []:
                            if cand.get("display") == site.get("display"):
                                existing = cand
                                break
                    if existing is not None:
                        if gdetails and not existing.get("guard_details"):
                            existing["guard_details"] = gdetails
                        if category == "call":
                            if not existing.get("args") and site.get("args"):
                                existing["args"] = list(site.get("args") or [])
                                existing["args_count"] = len(existing["args"])
                            if not existing.get("callee_expr") and site.get("callee_expr"):
                                existing["callee_expr"] = site.get("callee_expr")
                            if not existing.get("callee_name") and site.get("callee_name"):
                                existing["callee_name"] = site.get("callee_name")
                            if not existing.get("callee_spelling") and site.get("callee_spelling"):
                                existing["callee_spelling"] = site.get("callee_spelling")
                            if not existing.get("receiver") and site.get("receiver"):
                                existing["receiver"] = site.get("receiver")
                        continue
                    if category == "call":
                        # The legacy structural-call pass creates all call sites;
                        # avoid a duplicate if an uncommon site was skipped there.
                        continue
                    if category not in ("read", "write", "branch"):
                        continue
                    scope = dict(entry=caller_key or None, build_id=None,
                                 context="syntactic", caller_path=path)
                    op_id = self.next_op_id(path, line, col, category)
                    if category == "branch":
                        test = str(site.get("test") or "")
                        op = dict(
                            id=op_id, kind="branch", entity_id=caller_id,
                            function=caller_name, path=path, file_id=file_id,
                            language="python", span=span, line=line, col=col,
                            op_key=site.get("op_key") or op_id, condition=guards,
                            guard_details=gdetails, strength="candidate", evidence_ids=[],
                            label="条件分支 · " + test, test=test, value=test,
                            branch_kind=site.get("kind") or "if",
                            detail="语法分支点；未判断路径是否可达。",
                            targets=[], target_closure="open", fields=None,
                        )
                        op.pop("fields", None)
                    else:
                        display = str(site.get("display") or "")
                        field_name = str(site.get("field") or "")
                        fid = None
                        owner = site.get("class_qualname") or site.get("class_name")
                        if owner and field_name and (site.get("receiver_is_self") or site.get("receiver_is_cls")):
                            cand = f"field:{path}:{owner}.{field_name}"
                            if cand not in self.entity_by_id:
                                type_id = f"type:{path}:{owner}"
                                cls_meta = next((c for c in (info.get("classes") or [])
                                                 if c.get("key") == owner or c.get("qualname") == owner), {})
                                sp = cls_meta.get("span") or {"start_line": line, "start_col": 1,
                                                               "end_line": line, "end_col": 1}
                                if type_id not in self.entity_by_id:
                                    self.add_entity({
                                        "id": type_id, "kind": "type", "name": owner.split(".")[-1],
                                        "qualified_name": f"{path}::{owner}", "path": path,
                                        "file_id": file_id, "language": "python",
                                        "span": {k: sp.get(k) for k in ("start_line", "start_col", "end_line",
                                                                        "end_col", "start_offset", "end_offset")},
                                        "summary": f"结构推断类型 {owner}", "fields": [cand],
                                        "behavior_tags": [], "structure_tags": ["syntax_only"],
                                    })
                                    self.add_relation("DECLARES", file_id, type_id, label="声明类型 " + owner,
                                                      certainty="candidate", scope={})
                                else:
                                    tent = self.entity_by_id[type_id]
                                    if cand not in (tent.get("fields") or []):
                                        tent.setdefault("fields", []).append(cand)
                                self.add_entity({
                                    "id": cand, "kind": "field", "name": field_name,
                                    "qualified_name": f"{path}::{owner}.{field_name}",
                                    "owner_type": owner, "owner_id": type_id, "path": path,
                                    "file_id": file_id, "language": "python", "domain": "syntax",
                                    "type": "", "field_kind": "unknown",
                                    "span": {k: site.get("span", {}).get(k) for k in
                                             ("start_line", "start_col", "end_line", "end_col",
                                              "start_offset", "end_offset")},
                                    "summary": f"结构推断成员 {owner}.{field_name}（仅语法，未验证）",
                                    "behavior_tags": [], "structure_tags": ["syntax_only"],
                                    "syntactic": True, "inferred": True,
                                })
                                self.add_relation("DECLARES", type_id, cand,
                                                  label="推测成员 " + field_name,
                                                  certainty="candidate", scope={})
                            fid = cand
                        source = site.get("source")
                        operator = str(site.get("operator") or "")
                        label = ("读取 " if category == "read" else "写入 ") + display
                        loc_key = fid or f"{path}:{caller_key}:{display}"
                        op = dict(
                            id=op_id, kind=category, entity_id=caller_id,
                            function=caller_name, path=path, file_id=file_id,
                            language="python", span=span, line=line, col=col,
                            op_key=site.get("op_key") or op_id, condition=guards,
                            guard_details=gdetails, strength="candidate", evidence_ids=[],
                            label=label, display=display, field_entity=fid,
                            member_name=field_name, operator=operator,
                            location=dict(key=loc_key, entity_id=fid),
                            source=source,
                            detail=f"语法位置 · {source or label}。对象身份及数值未验证。",
                            syntactic=True, binding_verified=False,
                            binding_basis="member_name" if fid else "unresolved",
                            targets=[], target_closure="open",
                        )
                        if fid:
                            relation = "READS" if category == "read" else "WRITES"
                            self.add_relation(
                                relation, op_id, fid, label=label, certainty="candidate",
                                span=span, condition=guards, scope=scope,
                                qualifiers=dict(binding="member_name", verified=False,
                                                syntactic=True, caller=caller_key))
                            index = self.field_reads if category == "read" else self.field_writes
                            index[fid].add(op_id)
                    self.op_by_id[op_id] = op
                    self.operations.append(op)
                    by_pos[(category, line, col)] = op
                    by_line.setdefault((category, caller_id, line), []).append(op)

    def _build_c_structural_operations(self) -> None:
        """Fill/enrich C candidate operations from the tolerant syntax sites."""
        for src in self.inputs.source_programs:
            program = src["program"]
            if getattr(program, "language", None) != "c":
                continue
            path, file_id = program.path, self.path_file_id.get(program.path)
            sites_map = (program.extra or {}).get("syntax_sites") or {}
            if not file_id or not isinstance(sites_map, dict) or not sites_map:
                continue
            fmeta = {str(f.get("key")): f for f in ((program.extra or {}).get("syntax_functions") or [])
                     if isinstance(f, dict)}
            path_ops = [o for o in self.operations if o.get("path") == path]
            by_pos = {(o.get("kind"), o.get("line"), o.get("col")): o for o in path_ops}
            by_line = {}
            for o in path_ops:
                by_line.setdefault((o.get("kind"), o.get("caller"), o.get("line")), []).append(o)
            for key, sites in sites_map.items():
                meta = fmeta.get(str(key)) or {}
                params = {p.get("name"): (p.get("type") or "") for p in (meta.get("params") or [])
                          if isinstance(p, dict)}
                caller_id = self.fn_id_by_path_name.get((path, str(key)))
                if not caller_id:
                    continue
                for site in sites or []:
                    if not isinstance(site, dict):
                        continue
                    category = site.get("category")
                    if category not in ("call", "read", "write", "branch"):
                        continue
                    line = int(site.get("line") or 1)
                    col = int(site.get("col") or 1)
                    guards = list(site.get("guards") or [])
                    gdetails = list(site.get("guard_details") or [])
                    span = site.get("span") or {"start_line": line, "start_col": col,
                                                "end_line": line, "end_col": col}
                    existing = by_pos.get((category, line, col))
                    if existing is None and category == "branch":
                        same = by_line.get(("branch", caller_id, line)) or []
                        if same:
                            existing = same[0]
                    if existing is not None:
                        if gdetails and not existing.get("guard_details"):
                            existing["guard_details"] = gdetails
                        if category == "call":
                            if not existing.get("args") and site.get("args"):
                                existing["args"] = list(site.get("args") or [])
                                existing["args_count"] = len(existing["args"])
                            if not existing.get("callee_expr") and site.get("callee_expr"):
                                existing["callee_expr"] = site.get("callee_expr")
                            if not existing.get("callee_name") and site.get("callee_name"):
                                existing["callee_name"] = site.get("callee_name")
                            if not existing.get("receiver") and site.get("receiver"):
                                existing["receiver"] = site.get("receiver")
                        elif category in ("read", "write"):
                            # Preserve the exact source spelling (e.g. C `p->value`
                            # instead of the evaluator-normalised `p.value`).
                            if site.get("display") and existing.get("display") != site.get("display"):
                                existing["display"] = site.get("display")
                            if site.get("field"):
                                existing["member_name"] = site.get("field")
                            if category == "write":
                                if site.get("source"):
                                    existing["source"] = site.get("source")
                                if site.get("operator"):
                                    existing["operator"] = site.get("operator")
                        continue
                    scope = dict(entry=str(key), build_id=None, context="syntactic", caller_path=path)
                    op_id = self.next_op_id(path, line, col, category)
                    if category == "branch":
                        test = str(site.get("test") or "")
                        op = dict(
                            id=op_id, kind="branch", entity_id=caller_id,
                            function=str(key), path=path, file_id=file_id,
                            language="c", span=span, line=line, col=col,
                            op_key=site.get("op_key") or op_id, condition=guards,
                            guard_details=gdetails, strength="candidate", evidence_ids=[],
                            label="条件分支 · " + test, test=test, value=test,
                            branch_kind=site.get("kind") or "if",
                            detail="语法分支点；未判断路径是否可达。",
                            targets=[], target_closure="open",
                        )
                    elif category == "call":
                        callee = str(site.get("callee_expr") or site.get("callee_name") or "")
                        callee_name = str(site.get("callee_name") or "")
                        targets = []
                        tid = self.fn_id_by_path_name.get((path, callee_name)) if callee_name else None
                        if tid:
                            targets.append(dict(entity_id=tid, name=callee_name,
                                                condition=guards, certainty="candidate",
                                                entries=[], basis="member_name", verified=False))
                        op = dict(
                            id=op_id, kind="call", entity_id=caller_id,
                            function=str(key), path=path, file_id=file_id,
                            language="c", span=span, line=line, col=col,
                            op_key=site.get("op_key") or op_id, condition=guards,
                            guard_details=gdetails, strength="candidate", evidence_ids=[],
                            label=f"调用 {callee}(…)" if callee else "调用点",
                            callee_expr=callee, callee_name=callee_name or callee,
                            args=list(site.get("args") or []),
                            args_count=len(site.get("args") or []),
                            targets=targets, target_closure="open",
                            call_kind="unknown", result=None, effect=False,
                            binding_scope=scope, syntactic=True, binding_verified=False,
                            binding_basis="member_name" if targets else "unresolved",
                            detail="C 语法调用点（候选绑定，未验证）。",
                        )
                        for t in targets:
                            self.add_relation("MAY_CALL", op_id, t["entity_id"],
                                              label=op["label"], certainty="candidate",
                                              span=span, condition=guards, scope=scope,
                                              qualifiers=dict(binding=t["basis"], verified=False,
                                                              syntactic=True, caller=str(key)))
                            self.call_edges.append(dict(caller=caller_id, target=t["entity_id"],
                                                        entry=str(key), guards=guards,
                                                        call_kind="syntactic", op_id=op_id, line=line))
                    else:
                        display = str(site.get("display") or "")
                        field_name = str(site.get("field") or "")
                        receiver = str(site.get("receiver") or "")
                        fid = None
                        rtype = params.get(receiver) or ""
                        rtype = rtype.replace("struct ", "").strip()
                        if rtype and field_name:
                            for cand in (f"field:{path}:{rtype}.{field_name}",
                                         f"field:{path}:struct {rtype}.{field_name}"):
                                if cand in self.entity_by_id:
                                    fid = cand
                                    break
                        label = ("读取 " if category == "read" else "写入 ") + display
                        loc_key = fid or f"{path}:{key}:{display}"
                        source = site.get("source")
                        op = dict(
                            id=op_id, kind=category, entity_id=caller_id,
                            function=str(key), path=path, file_id=file_id,
                            language="c", span=span, line=line, col=col,
                            op_key=site.get("op_key") or op_id, condition=guards,
                            guard_details=gdetails, strength="candidate", evidence_ids=[],
                            label=label, display=display, field_entity=fid,
                            member_name=field_name, operator=str(site.get("operator") or ""),
                            location=dict(key=loc_key, entity_id=fid), source=source,
                            detail=f"语法位置 · {source or label}。对象身份及数值未验证。",
                            syntactic=True, binding_verified=False,
                            binding_basis="member_name" if fid else "unresolved",
                            targets=[], target_closure="open",
                        )
                        if fid:
                            relation = "READS" if category == "read" else "WRITES"
                            self.add_relation(relation, op_id, fid, label=label,
                                              certainty="candidate", span=span,
                                              condition=guards, scope=scope,
                                              qualifiers=dict(binding="member_name", verified=False,
                                                              syntactic=True, caller=str(key)))
                            index = self.field_reads if category == "read" else self.field_writes
                            index[fid].add(op_id)
                    self.op_by_id[op_id] = op
                    self.operations.append(op)
                    by_pos[(category, line, col)] = op
                    by_line.setdefault((category, caller_id, line), []).append(op)

    # ---------------- source operations ----------------
    def _build_source_operations(self) -> None:
        for src in self.inputs.source_programs:
            program = src["program"]
            path = program.path
            file_id = self.path_file_id[path]
            results = self.source_results.get(path, {})
            if not results:
                continue
            if program.domain == "syntax":
                from .syntax_index import publish_syntax
                publish_syntax(self, program, results, file_id)
                continue
            # accumulate all call records across entries
            call_groups: Dict[str, List[Tuple[str, Dict[str, Any]]]] = defaultdict(list)
            for entry, res in results.items():
                for rec in res.get("calls", []):
                    call_groups[rec["op_key"]].append((entry, rec))
            for op_key in sorted(call_groups, key=lambda k: (
                    call_groups[k][0][1]["caller"], call_groups[k][0][1]["line"],
                    call_groups[k][0][1]["col"], call_groups[k][0][1]["callee_expr"])):
                self._make_call_op(program, call_groups[op_key], file_id)
            # reads and writes
            read_groups: Dict[Tuple[Any, ...], List[Tuple[str, Dict[str, Any]]]] = defaultdict(list)
            write_groups: Dict[Tuple[Any, ...], List[Tuple[str, Dict[str, Any]]]] = defaultdict(list)
            for entry, res in results.items():
                for rec in res.get("reads", []):
                    key = (rec["caller"], rec["line"], rec["col"], rec["loc_key"])
                    read_groups[key].append((entry, rec))
                for rec in res.get("writes", []):
                    key = (rec["caller"], rec["line"], rec["col"], rec["loc_key"])
                    write_groups[key].append((entry, rec))
            for key in sorted(write_groups, key=lambda k: (k[1], k[2], k[0])):
                self._make_field_op(program, "write", write_groups[key], file_id)
            for key in sorted(read_groups, key=lambda k: (k[1], k[2], k[0])):
                self._make_field_op(program, "read", read_groups[key], file_id)
            # branches
            branch_groups: Dict[str, List[Tuple[str, Dict[str, Any]]]] = defaultdict(list)
            for entry, res in results.items():
                for rec in res.get("branches", []):
                    branch_groups[rec["op_key"]].append((entry, rec))
            for op_key in sorted(branch_groups, key=lambda k: (
                    branch_groups[k][0][1]["caller"], branch_groups[k][0][1]["line"],
                    branch_groups[k][0][1]["col"])):
                self._make_branch_op(program, branch_groups[op_key], file_id)
            # Independent interface clues for fields (e.g. health_bar reads field_18).
            for entry, res in results.items():
                for rec in res.get("calls", []):
                    if rec.get("call_kind") in ("external", "unknown") or rec.get("callee_name") not in program.functions:
                        for origin in rec.get("arg_origins", []) or []:
                            if not origin:
                                continue
                            clue = f"{rec.get('callee_name') or rec.get('callee_expr')}（{rec.get('caller')}）"
                            if clue not in self.field_clues[origin]:
                                self.field_clues[origin].append(clue)
            # Serialize per-function field event traces for version validation and T32 acceptance.
            for entry, res in results.items():
                trace = res.get("field_trace")
                fn_id = self.fn_id_by_path_name.get((path, entry))
                if fn_id and isinstance(trace, list) and trace:
                    self.raw_field_traces[fn_id] = json.loads(json.dumps(trace, ensure_ascii=False))
            # unknowns and claims from the general summary of each function
            for name, res in results.items():
                self._make_source_unknowns_and_claims(program, name, res, file_id)

    def _call_target_id(self, path: str, target_name: str,
                        target_path: Optional[str] = None) -> Optional[str]:
        return self.fn_id_by_path_name.get((target_path or path, target_name))

    def _make_call_op(self, program: Any, records: List[Tuple[str, Dict[str, Any]]],
                      file_id: str) -> None:
        path = program.path
        entries = [e for e, _ in records]
        recs = [r for _, r in records]
        first = recs[0]
        caller = first["caller"]
        if caller not in program.functions:
            return
        caller_id = self.fn_id_by_path_name[(path, caller)]
        span = first["span"]
        line, col = first["line"], first["col"]
        op_id = self.next_op_id(path, line, col, "call")
        callee_expr = first["callee_expr"]
        args = first.get("args", [])
        label = f"调用 {callee_expr}({', '.join(args)})"

        resolved = [(e, r) for e, r in records if r.get("resolved")]
        unresolved = [(e, r) for e, r in records if not r.get("resolved")]
        recursive = [(e, r) for e, r in unresolved
                     if r.get("call_kind") == "recursive" and r.get("callee_name") in program.functions]
        ordinary_unresolved = [(e, r) for e, r in unresolved
                               if not (r.get("call_kind") == "recursive" and r.get("callee_name") in program.functions)]
        all_resolved = resolved + recursive

        # target candidates, grouped by (target name, condition, entries)
        target_map: Dict[Tuple[str, Tuple[str, ...]], Dict[str, Any]] = {}
        for e, r in all_resolved:
            tname = r["callee_name"]
            tid = self._call_target_id(path, tname, r.get("target_path"))
            if tid is None:
                continue
            g = tuple(r.get("guards", []))
            key = (tname, g)
            item = target_map.get(key)
            if item is None:
                is_rec = r.get("call_kind") == "recursive"
                item = {
                    "entity_id": tid, "name": tname, "condition": list(g),
                    "certainty": "conditional" if (g or is_rec) else "proved",
                    "entries": [], "call_kinds": [], "recursive": is_rec,
                }
                target_map[key] = item
            if e not in item["entries"]:
                item["entries"].append(e)
            if r.get("call_kind") not in item["call_kinds"]:
                item["call_kinds"].append(r.get("call_kind"))
        targets = list(target_map.values())
        for t in targets:
            t["entries"] = sorted(t["entries"])
        # deterministic target order
        targets.sort(key=lambda t: (t["name"], tuple(t["condition"])))

        has_open = bool(ordinary_unresolved)
        if has_open:
            closure = "open"
        elif targets and any(t["condition"] for t in targets):
            closure = "conditional"
        elif not targets:
            closure = "open"
        else:
            closure = "closed"

        primary = next(((e, r) for e, r in records if e == caller and r.get("resolved")), None)
        if primary is None:
            primary = next(((e, r) for e, r in records if e == caller), records[0])
        kind_map = {"external": "unknown", "recursive": "unknown", "direct": "direct",
                    "callback": "callback", "indirect": "indirect", "tail_call": "tail_call"}
        primary_kind = kind_map.get(primary[1].get("call_kind"), "unknown")
        if targets and not has_open and len({t["entity_id"] for t in targets}) == 1 and not any(t["condition"] for t in targets):
            callee_entity = targets[0]["entity_id"]
        elif targets and not has_open and len(targets) == 1 and targets[0]["recursive"]:
            callee_entity = targets[0]["entity_id"]
        else:
            callee_entity = None

        reasons = []
        for _, r in ordinary_unresolved:
            rs = r.get("reason") or "调用目标未闭合"
            if rs not in reasons:
                reasons.append(rs)
        if ordinary_unresolved:
            detail = "；".join(reasons) + "。保留实际调用点，未把候选当作唯一目标。"
        elif recursive:
            detail = "递归调用；保留一次外部求值，不假设其终止或返回值。"
        else:
            parts = []
            for t in targets:
                if t["condition"]:
                    parts.append(f"{' 且 '.join(t['condition'])} → {t['name']}")
                else:
                    parts.append(f"→ {t['name']}")
            detail = "解析到的本地目标：" + "；".join(parts) if parts else "本地调用"
            if any(t["recursive"] for t in targets):
                detail += "（含递归调用）"

        result_text = primary[1].get("result") or ""
        effect = bool(has_open or recursive or any(r.get("effect") for r in recs))
        param_map: Dict[str, str] = {}
        if len(targets) == 1 and targets[0]["condition"] == []:
            tfn = program.functions.get(targets[0]["name"])
            if tfn and len(tfn.params) == len(args):
                param_map = {p.name: a for p, a in zip(tfn.params, args)}
        elif not targets and first.get("callee_name") in program.functions:
            pass
        op = {
            "id": op_id, "kind": "call", "entity_id": caller_id, "function": caller,
            "path": path, "file_id": file_id, "language": program.language,
            "span": span, "line": line, "col": col, "label": label, "detail": detail,
            "condition": list(first.get("guards", [])), "strength": "conditional" if (first.get("guards") or has_open) else "proved",
            "evidence_ids": [],
            "callee_name": first.get("callee_name") or callee_expr, "callee_entity": callee_entity,
            "callee_expr": callee_expr,
            "targets": targets, "target_closure": closure, "call_kind": primary_kind,
            "result": result_text, "effect": effect, "args": list(args),
            "arg_origins": list(primary[1].get("arg_origins", []) or []),
            "param_map": param_map,
            "binding_scope": {"entries": sorted({e for e, _ in records if _.get("resolved")}),
                              "context": "per-entry" if len({e for e, _ in records}) > 1 else "entry"},
            "address": None, "address_hex": None, "build_id": None,
            "location": None, "field_entity": None, "value": None,
            "old_value": None, "new_value": None, "role_labels": [],
            "op_key": first["op_key"],
        }
        self.op_by_id[op_id] = op
        self.operations.append(op)

        # Relational edges for each entry/condition; scope prevents cross-entry path stitching.
        seen_edges: set = set()
        for e, r in all_resolved:
            tname = r["callee_name"]
            tid = self._call_target_id(path, tname, r.get("target_path"))
            if tid is None:
                continue
            g = tuple(r.get("guards", []))
            ck = r.get("call_kind")
            edge_key = (tname, e, g, ck)
            if edge_key in seen_edges:
                continue
            seen_edges.add(edge_key)
            is_rec = ck == "recursive"
            certainty = "conditional" if (g or is_rec) else "proved"
            self.add_relation(
                "CALLS", op_id, tid, label=f"{'回调转至' if ck == 'callback' else '递归调用' if is_rec else '调用'} {tname}",
                certainty=certainty, span=span, condition=list(g),
                scope={"entry": e, "build_id": None},
                qualifiers={"call_kind": ck, "caller": caller, "chain": r.get("chain", []),
                            "recursive": is_rec, "op_key": first["op_key"]},
                evidence_ids=[],
            )
            self.call_edges.append({
                "caller": caller_id, "target": tid, "entry": e, "guards": list(g),
                "call_kind": ck, "op_id": op_id, "line": line,
            })
        if ordinary_unresolved:
            uid = f"unknown:{op_id}"
            names = []
            for _, r in ordinary_unresolved:
                if r.get("callee_name") not in names:
                    names.append(r.get("callee_name"))
            name = names[0] if names else callee_expr
            unk = {
                "id": uid, "kind": "unknown_target", "name": name,
                "qualified_name": f"{callee_expr} · 未闭合调用目标",
                "path": path, "file_id": file_id, "language": program.language,
                "span": span, "summary": f"未展开调用：{first.get('reason') or '目标与效果未提供'}",
                "behavior_tags": ["unknown_target"], "structure_tags": [],
                "for_operation": op_id, "caller": caller,
            }
            self.add_entity(unk)
            self.unknown_entities[op_id] = uid
            seen_unknown: set = set()
            for e, r in ordinary_unresolved:
                g = tuple(r.get("guards", []))
                k = (e, g)
                if k in seen_unknown:
                    continue
                seen_unknown.add(k)
                self.add_relation(
                    "MAY_CALL", op_id, uid, label=f"可能调用 {r.get('callee_name') or callee_expr}",
                    certainty="unknown", span=span, condition=list(g),
                    scope={"entry": e, "build_id": None},
                    qualifiers={"call_kind": r.get("call_kind"), "reason": r.get("reason"),
                                "callee": r.get("callee_name"), "caller": caller, "open": True},
                    evidence_ids=[],
                )

    def _make_field_op(self, program: Any, kind: str,
                       records: List[Tuple[str, Dict[str, Any]]], file_id: str) -> None:
        path = program.path
        recs = [r for _, r in records]
        primary = next((r for e, r in records if e == r["caller"]), recs[0])
        caller = primary["caller"]
        if caller not in program.functions:
            return
        caller_id = self.fn_id_by_path_name[(path, caller)]
        display = primary["display"]
        loc_key = primary["loc_key"]
        field_entity = primary.get("field_entity")
        if field_entity and field_entity not in self.entity_by_id:
            field_entity = None
        line, col = primary["line"], primary["col"]
        op_id = self.next_op_id(path, line, col, kind)
        guards = list(primary.get("guards", []))
        f02 = None
        for e, r in records:
            if r.get("f02"):
                f02 = r["f02"]
                # Prefer the record from the caller's own entry when it carries F02.
                if e == caller:
                    break
        f02_withheld_reason = None
        if f02 and kind == "write":
            # A write operation may merge several source paths with the same
            # line/column.  A universal pre-store/entry-exit rule is emitted
            # only if every merged path has an F02 model and all paths share
            # the same complete required conditions; otherwise branches with
            # different expressions/conditions must stay undecided rather than
            # silently using the first path's condition.
            def _deep(value: Any) -> Any:
                return json.loads(json.dumps(value, ensure_ascii=False))
            f02_records = [r.get("f02") for _e, r in records]
            all_present = all(isinstance(rf, dict) and isinstance(rf.get("condition_model"), dict)
                              for rf in f02_records)
            def _model_sig(rf: Dict[str, Any]) -> str:
                # Equal formulas can refer to different times. A callback on just
                # one arm invalidates a shared pre-store proof, in either order.
                lookup = {"schema": "ca62-model-sig-2", "basis": rf.get("comparison_basis"),
                          "coverage": rf.get("coverage"),
                          "intervening_unknown": rf.get("intervening_unknown"),
                          "intervening_write": rf.get("intervening_write")}
                for pred in ("non_increasing", "strict_decrease"):
                    bundle = (rf.get("condition_model") or {}).get(pred) or {}
                    full = bundle.get("full") or {}
                    shown = bundle.get("displayed") or {}
                    def norm(node: Any) -> Any:
                        if isinstance(node, dict):
                            if node.get("node") == "ref" and isinstance(node.get("binding"), dict):
                                b = node["binding"]
                                sem = {k: b.get(k) for k in ("kind", "name", "type", "location",
                                                              "field", "owner_type", "function", "entry",
                                                              "slot") if b.get(k) is not None}
                                # read_seq/read_version/call_instance distinguish execution
                                # traces within respective path models, not the rule shape.
                                return {"node": "ref", "binding": sem}
                            return {k: norm(v) for k, v in sorted(node.items())
                                    if k not in ("id", "display", "label")}
                        if isinstance(node, list):
                            return [norm(x) for x in node]
                        return node
                    lookup[pred] = {"full": norm(full), "shown": norm(shown)}
                return json.dumps(lookup, ensure_ascii=False, sort_keys=True)
            same_condition = all_present and len({_model_sig(rf) for rf in f02_records}) == 1
            if not same_condition:
                f02_withheld_reason = ("branch_paths_differ_or_missing_f02"
                                       if all_present else "some_branch_path_lacks_f02")
                f02 = None
            else:
                path_models = []
                seen_paths = set()
                for e, r in records:
                    rf = r.get("f02")
                    item = {
                        "caller": r.get("caller"), "entry": e,
                        "guards": list(r.get("guards") or []),
                        "write_line": r.get("line"), "write_col": r.get("col"),
                        "path_assumptions": _deep(rf.get("path_assumptions") or []),
                        "condition_model": _deep(rf["condition_model"]),
                        "prewrite_provider": _deep(rf.get("prewrite_provider")),
                    }
                    for path_override in rf.get('callee_paths') or [{}]:
                        model = {**item, **_deep(path_override)}
                        pkey = json.dumps(model, ensure_ascii=False, sort_keys=True)
                        if pkey not in seen_paths:
                            seen_paths.add(pkey)
                            path_models.append(model)
                f02 = _deep(f02)
                f02["path_models"] = path_models
        if kind == "read":
            label = f"读取 {display}"
            detail = f"读取字段当前值 {primary.get('value', display)}；每次读取生成独立值版本，不默认复用环境状态。"
            value = primary.get("value", str(display))
            old_value = None
            new_value = None
            if guards:
                detail += f" 到达条件：{' 且 '.join(guards)}。"
        else:
            new_value = primary.get("new_value", "")
            old_value = primary.get("old_value", "")
            label = f"写回 {display} = {_short(new_value, 64)}"
            detail = f"旧值 {old_value}；新值 {new_value}。写入目标为 {display}（同一对象字段与版本）。"
            if guards:
                detail += f" 到达条件：{' 且 '.join(guards)}。"
            if f02:
                detail += (f" F02 模式：下界为零的钳位扣减；严格下降当 {' 且 '.join(f02.get('strict_decrease_when', []))}；"
                           f"非增当 {' 且 '.join(f02.get('non_increasing_when', []))}。")
            value = new_value
        op = {
            "id": op_id, "kind": kind, "entity_id": caller_id, "function": caller,
            "path": path, "file_id": file_id, "language": program.language,
            "span": primary["span"], "line": line, "col": col, "label": label, "detail": detail,
            "condition": guards, "strength": "conditional" if guards else "proved", "evidence_ids": [],
            "callee_name": None, "callee_entity": None, "targets": [], "target_closure": "closed",
            "call_kind": None, "result": None, "effect": True, "args": [], "param_map": {},
            "binding_scope": None, "address": None, "address_hex": None, "build_id": None,
            "location": {"key": loc_key, "entity_id": field_entity},
            "field_entity": field_entity, "display": display, "value": value,
            "old_value": old_value, "new_value": new_value, "role_labels": [],
            "arg_origins": [],
        }
        if f02:
            op["f02"] = f02
        if f02_withheld_reason:
            op["f02_withheld"] = f02_withheld_reason
        self.op_by_id[op_id] = op
        self.operations.append(op)
        if kind == "read":
            self.field_reads[field_entity or loc_key].add(op_id)
        else:
            self.field_writes[field_entity or loc_key].add(op_id)
        if f02 and kind == "write":
            self.f02_writes.append({"op_id": op_id, "caller": caller, "caller_id": caller_id,
                                    "record": primary, "f02": f02,
                                    "field_entity": field_entity})
        elif kind == "write" and f02_withheld_reason:
            reason = ("分支路径的写回条件/表达式不一致或部分路径不满足 F02；"
                      "未发布统一的写前非增/严格下降结论（原因：%s）" % f02_withheld_reason)
            self.add_claim(
                op_id, "proof_gap", "未证明", reason,
                strength="unknown", quantifier="unknown", coverage="partial",
                scope={"entry": caller, "domain": program.domain, "condition": [],
                       "field_entity": field_entity, "reason": f02_withheld_reason},
                observables=["writes"], basis="rule",
                evidence=[_source_evidence(path, primary["span"], f"写回 {display}", caller_id)],
                unknowns=[reason],
                discriminator=f"f02-withheld-{line}-{col}", subject_type="operation",
            )
        if field_entity:
            seen: set = set()
            for e, r in records:
                g = tuple(r.get("guards", []))
                key = (e, g)
                if key in seen:
                    continue
                seen.add(key)
                self.add_relation(
                    "READS" if kind == "read" else "WRITES", op_id, field_entity,
                    label=("读取 " if kind == "read" else "写回 ") + display,
                    certainty="conditional" if g else "proved", span=primary["span"],
                    condition=list(g), scope={"entry": e, "build_id": None},
                    qualifiers={"caller": caller, "loc_key": loc_key, "op_kind": kind},
                    evidence_ids=[],
                )

    def _make_branch_op(self, program: Any, records: List[Tuple[str, Dict[str, Any]]],
                        file_id: str) -> None:
        path = program.path
        first = records[0][1]
        caller = first["caller"]
        if caller not in program.functions:
            return
        caller_id = self.fn_id_by_path_name[(path, caller)]
        line, col = first["line"], first["col"]
        op_id = self.next_op_id(path, line, col, "branch")
        guards = list(first.get("guards", []))
        test = first.get("test", "")
        kindword = {"if": "条件分支", "ternary": "三元选择", "target": "调用目标选择"}.get(
            first.get("kind"), "条件分支")
        op = {
            "id": op_id, "kind": "branch", "entity_id": caller_id, "function": caller,
            "path": path, "file_id": file_id, "language": program.language,
            "span": first["span"], "line": line, "col": col,
            "label": f"{kindword} · 条件 {test}",
            "detail": "拆分真/假两条路径并保留各自条件；未把未选中的分支当作不存在。",
            "condition": guards, "strength": "conditional" if guards else "proved",
            "evidence_ids": [], "callee_name": None, "callee_entity": None, "targets": [],
            "target_closure": "closed", "call_kind": None, "result": None, "effect": False,
            "args": [], "param_map": {}, "binding_scope": None, "address": None,
            "address_hex": None, "build_id": None, "location": None, "field_entity": None,
            "value": test, "old_value": None, "new_value": None, "role_labels": [],
            "arg_origins": [], "branch_kind": first.get("kind"), "test": test,
        }
        self.op_by_id[op_id] = op
        self.operations.append(op)

    def _make_source_unknowns_and_claims(self, program: Any, name: str,
                                         res: Dict[str, Any], file_id: str) -> None:
        path = program.path
        fn_id = self.fn_id_by_path_name[(path, name)]
        fn = program.functions[name]
        line = _line_of(res["span"])
        # Unknown analysis result itself becomes an explicit op so search can find gaps.
        for idx, unk in enumerate(res.get("unknowns", []), 1):
            sp = _span_dict(unk.get("span") or res["span"])
            msg = unk.get("message") or "未建模的语义"
            op_id = self.next_op_id(path, sp["start_line"], sp.get("start_col", 1), "unknown")
            op = {
                "id": op_id, "kind": "unknown", "entity_id": fn_id, "function": name,
                "path": path, "file_id": file_id, "language": program.language,
                "span": sp, "line": sp["start_line"], "col": sp.get("start_col", 1),
                "label": f"未解：{_short(msg, 66)}", "detail": msg,
                "condition": [], "strength": "unknown", "evidence_ids": [],
                "callee_name": None, "callee_entity": None, "targets": [], "target_closure": "open",
                "call_kind": None, "result": None, "effect": True, "args": [], "param_map": {},
                "binding_scope": None, "address": None, "address_hex": None, "build_id": None,
                "location": None, "field_entity": None, "value": None, "old_value": None,
                "new_value": None, "role_labels": [], "arg_origins": [],
                "unknown_kind": unk.get("kind", "unsupported"), "reason": msg,
            }
            self.op_by_id[op_id] = op
            self.operations.append(op)

        # ---- claims ----
        domains = program.domain
        assumptions = list(res.get("assumptions", []))
        evidence: List[Dict[str, Any]] = [
            _source_evidence(path, res["span"], f"入口 {name} 定义", fn_id),
        ]
        seen_rules = set()
        for rule in res.get("rules_used", []):
            if rule in seen_rules:
                continue
            seen_rules.add(rule)
            evidence.append(_rule_evidence(rule))
        effects = res.get("effects", [])
        exceptions = res.get("exceptions", [])
        proof_gaps = res.get("proof_gaps", [])
        status = res["status"]
        result = res["result"]
        unknowns: List[str] = []
        if status == "unknown":
            unknowns.append(res.get("reason") or "分析未完成")
        for eff in effects:
            unknowns.append(f"调用 {eff['call']} 的目标实现、外部写入、异常与终止性未知")
        if exceptions:
            unknowns.append("存在显式异常出口；正常返回值只覆盖未抛出异常的路径")
        if res.get("proof_gaps"):
            unknowns.append("32 位模恒等式尚未由现有系数规则证明，条件表达式保留")
        # normal_return
        claim_unknowns = []
        for u in unknowns:
            if u not in claim_unknowns:
                claim_unknowns.append(u)
        if status == "unknown":
            nr_strength, nr_quant, nr_cov = "unknown", "unknown", "unknown"
            nr_value = "未确定"
            nr_summary = f"正常返回值未能确定：{res.get('reason') or '存在未建模语义'}"
        elif effects or exceptions:
            nr_strength, nr_quant, nr_cov = "conditional", "all", "partial" if effects else "closed"
            nr_value = result if result is not None else "void"
            extras = []
            if effects:
                extras.append("以未展开调用正常返回为前提")
            if exceptions:
                extras.append("仅在未触发显式异常的路径上")
            nr_summary = f"正常返回 {nr_value}（{'；'.join(extras)}）"
            if proof_gaps:
                nr_summary += "；条件保留，现有规则尚未证明模恒等"
        else:
            nr_strength, nr_quant, nr_cov = "proved", "all", "closed"
            nr_value = result if result is not None else "void"
            nr_summary = f"正常返回 {nr_value}"
            if res.get("proof_gaps"):
                nr_summary += "；条件保留，现有规则尚未证明模恒等"
        nr_id = self.add_claim(
            fn_id, "normal_return", nr_value, nr_summary, strength=nr_strength,
            quantifier=nr_quant, coverage=nr_cov,
            scope={"entry": name, "domain": domains, "preconditions": assumptions},
            observables=["normal_return"], basis="rule", evidence=evidence,
            assumptions=assumptions, unknowns=claim_unknowns,
            discriminator="normal_return",
        )
        # external effects
        for idx, eff in enumerate(effects):
            when = list(eff.get("when", []))
            span = eff.get("span") or res["span"]
            cond_text = " 且 ".join(when)
            summary = (f"当 {cond_text} 时" if when else "正常返回路径上") + \
                      f"求值 {eff['call']} 一次；其实现、外部写入与终止性未知。"
            ev = [
                _source_evidence(path, span, f"调用点 {eff['call']}", fn_id),
                _source_evidence(path, res["span"], f"入口 {name} 上下文", fn_id),
            ]
            self.add_claim(
                fn_id, "external_effect", eff["call"], summary, strength="conditional",
                quantifier="all", coverage="partial",
                scope={"entry": name, "domain": domains, "condition": when,
                       "caller": eff.get("caller"), "result_token": eff.get("result"),
                       "preconditions": assumptions},
                observables=["external_calls", "normal_return"], basis="rule", evidence=ev,
                assumptions=assumptions,
                unknowns=[f"目标实现与外部效果未提供：{eff['call']}"],
                discriminator=f"effect-{idx}-{eff.get('result')}-{eff.get('line')}",
            )
        # F02 claims for writes discovered in this function's general summary
        for w in self.f02_writes:
            if w["caller"] != name or w["caller_id"] != fn_id:
                continue
            op = self.op_by_id[w["op_id"]]
            f02 = w["f02"]
            write_span = op["span"]
            read_ev = None
            for rd in res.get("reads", []):
                if rd.get("loc_key") == w["record"].get("loc_key") and rd["line"] <= op["line"]:
                    read_ev = rd
            ev = [_source_evidence(path, write_span, f"写回 {op['location']['key'] if op.get('location') else ''}", fn_id)]
            if read_ev:
                ev.append(_source_evidence(path, read_ev["span"], f"读取旧值 {read_ev['display']}", fn_id))
            ev.append(_rule_evidence("F02"))
            base_scope = {"entry": name, "domain": domains,
                          "field_entity": w.get("field_entity"), "lower_bound": 0,
                          "decrement": f02.get("decrement"), "preconditions": assumptions,
                          "observables": ["writes"]}
            strict = list(f02.get("strict_decrease_when", []))
            noninc = list(f02.get("non_increasing_when", []))
            cm = f02.get("condition_model") if isinstance(f02.get("condition_model"), dict) else {}
            strict_bundle = cm.get("strict_decrease") if isinstance(cm.get("strict_decrease"), dict) else {}
            noninc_bundle = cm.get("non_increasing") if isinstance(cm.get("non_increasing"), dict) else {}
            path_models = f02.get("path_models") if isinstance(f02.get("path_models"), list) else []
            path_assumptions = f02.get("path_assumptions") if isinstance(f02.get("path_assumptions"), list) else []

            def _f02_structured(bundle: Dict[str, Any], predicate: str) -> Optional[Dict[str, Any]]:
                if not bundle or not bundle.get("full"):
                    return None
                models = []
                for pm in path_models:
                    pmcm = pm.get("condition_model") if isinstance(pm.get("condition_model"), dict) else {}
                    sub = pmcm.get(predicate) if isinstance(pmcm.get(predicate), dict) else {}
                    models.append({"guards": pm.get("guards") or [],
                                   "path_assumptions": pm.get("path_assumptions") or [],
                                   "full": sub.get("full"), "displayed": sub.get("displayed"),
                                   "premises_used": sub.get("premises_used") or [],
                                   "prewrite_provider": pm.get("prewrite_provider")})
                return {
                    "schema": "ca62-structured-condition-1", "predicate": predicate,
                    "basis": f02.get("comparison_basis", "pre_store_value"),
                    "full": bundle.get("full"), "displayed": bundle.get("displayed"),
                    "requirements": bundle.get("requirements") or [],
                    "premises_used": bundle.get("premises_used") or [],
                    "prewrite_provider": f02.get("prewrite_provider"),
                    "path_assumptions": path_assumptions,
                    "path_models": models,
                    "display_note": "full is the complete predicate; displayed omits only requirements covered by recorded unconditional premises; legacy value/preconditions remain for display compatibility.",
                }
            strict_struct = _f02_structured(strict_bundle, "strict_decrease")
            noninc_struct = _f02_structured(noninc_bundle, "non_increasing")
            intervening_unknown = bool(f02.get("intervening_unknown"))
            intervening_write = bool(f02.get("intervening_write"))
            intervening = bool(intervening_unknown or intervening_write)
            f02_unknowns = list(f02.get("unknowns") or []) if intervening else []
            f02_coverage = "partial" if intervening else "closed"
            display_name = op["display"] if "display" in op else op["location"]["key"]
            basis_scope = {"comparison_basis": f02.get("comparison_basis", "pre_store_value"),
                           "location": f02.get("location"),
                           "object_id": f02.get("object_id"),
                           "read_seq": f02.get("read_seq"),
                           "read_version": f02.get("read_version"),
                           "pre_write_version": f02.get("pre_write_version"),
                           "post_write_version": f02.get("post_write_version"),
                           "version_match": f02.get("version_match"),
                           "possible_alias_before": f02.get("possible_alias_before", False),
                           "source_op": {"line": f02.get("source_line"),
                                         "col": f02.get("source_col")}}
            if basis_scope["comparison_basis"] == "pre_store_value":
                # Design name (工程框架/10 §4.2) vs. actual wire contract: readers
                # accepting either name map pre_write -> pre_store_value.
                basis_scope["comparison_basis_design"] = "pre_write"
            blocked_why = []
            if intervening_unknown:
                blocked_why.append("未展开调用")
            if intervening_write:
                blocked_why.append("同字段显式/可能别名写入覆盖")
            # strict decrease
            if intervening:
                strict_summary = (f"写回 {display_name}：读取旧值与写回之间存在{'与'.join(blocked_why)}；"
                                  f"只能相对读取时捕获的值成立——当 {' 且 '.join(strict)} 时，写入值严格小于该读取值；"
                                  "不能断言相对写回前当前值下降（读取版本未必等于写回前当前版本；下界 0）。")
            else:
                strict_summary = f"写回 {display_name}：当 {' 且 '.join(strict)} 时，新值严格小于旧值（下界 0）；读取版本经核对仍等于写回前版本。"
            self.add_claim(
                op["id"], "strict_decrease", " 且 ".join(strict), strict_summary,
                strength="conditional", quantifier="all", coverage=f02_coverage,
                scope={**base_scope, **basis_scope, "condition": strict,
                       "preconditions": noninc + ["数学整数域，扣减前无回绕"],
                       **({"condition_ir": strict_bundle.get("full"),
                           "condition_ir_displayed": strict_bundle.get("displayed"),
                           "condition_premises": strict_bundle.get("premises_used") or [],
                           "condition_requirements": strict_bundle.get("requirements") or [],
                           "path_assumptions": path_assumptions} if strict_struct else {})},
                observables=["writes"], basis="rule",
                evidence=ev, assumptions=assumptions, unknowns=f02_unknowns,
                structured_condition=strict_struct,
                counterexamples=[{"inputs": "d = 0", "difference": "max(0, 旧值 − 0) = 旧值，不下降"},
                                 {"inputs": "旧值 = 0, d > 0", "difference": "max(0, −d) = 0，等于旧值"}],
                discriminator=f"strict-{f02.get('decrement')}",
            )
            # non-increase
            if intervening:
                noninc_summary = (f"写回 {display_name}：读取旧值与写回之间存在{'与'.join(blocked_why)}；"
                                  f"只能相对读取时捕获的值成立——当 {' 且 '.join(noninc)} 时，写入值不大于该读取值；"
                                  "不能断言相对写回前当前值不增（读取版本未必等于写回前当前版本）。")
            else:
                noninc_summary = f"写回 {display_name}：当 {' 且 '.join(noninc)} 时，新值不大于旧值。"
            self.add_claim(
                op["id"], "non_increasing", " 且 ".join(noninc), noninc_summary,
                strength="conditional", quantifier="all", coverage=f02_coverage,
                scope={**base_scope, **basis_scope, "condition": noninc,
                       "preconditions": ["数学整数域，扣减前无回绕"],
                       **({"condition_ir": noninc_bundle.get("full"),
                           "condition_ir_displayed": noninc_bundle.get("displayed"),
                           "condition_premises": noninc_bundle.get("premises_used") or [],
                           "condition_requirements": noninc_bundle.get("requirements") or [],
                           "path_assumptions": path_assumptions} if noninc_struct else {})},
                observables=["writes"], basis="rule",
                evidence=ev, assumptions=assumptions, unknowns=f02_unknowns,
                structured_condition=noninc_struct,
                counterexamples=[{"inputs": "旧值 = −1, d = 0", "difference": "max(0, −1) = 0 > −1，更新上升"}],
                discriminator=f"noninc-{f02.get('decrement')}",
            )
            # lower bound
            self.add_claim(
                op["id"], "clamp_lower_bound", "0",
                f"写回表达式 {f02.get('new_expr')} 在数学整数域将结果钳位到不小于 0；该性质本身不保证相对旧值下降。",
                strength="conditional", quantifier="all", coverage="closed",
                scope={**base_scope, "condition": [], "preconditions": ["数学整数域，无回绕截断"]},
                observables=["writes"], basis="rule", evidence=ev, assumptions=assumptions,
                unknowns=[],
                counterexamples=[{"inputs": "旧值 = 0, d = 0", "difference": "下界成立，但数值未下降"}],
                discriminator="clamp-lb",
            )
        # T32 entry_exit claims: net change from entry state to selected normal
        # exit state (distinct predicate/basis from captured_read/pre_store_value).
        ee_by_key = {}
        for ee in res.get("temporal_bases") or []:
            if not isinstance(ee, dict):
                continue
            ek = (int(ee.get("write_line") or 0), int(ee.get("write_col") or 1))
            slot = ee_by_key.setdefault(ek, {})
            slot.update(ee)
            if ee.get("predicate") == "entry_exit_strict_decrease":
                slot["entry_exit_strict_conditions"] = list(ee.get("conditions") or [])
            elif ee.get("predicate") == "entry_exit_non_increasing":
                slot["entry_exit_noninc_conditions"] = list(ee.get("conditions") or [])
        if ee_by_key:
            for w in self.f02_writes:
                if w["caller"] != name or w["caller_id"] != fn_id:
                    continue
                key = (int(w["record"].get("line") or 0), int(w["record"].get("col") or 1))
                ee = ee_by_key.get(key)
                if not ee:
                    continue
                op = self.op_by_id[w["op_id"]]
                write_span = op["span"]
                read_ev = None
                for rd in res.get("reads", []):
                    if (rd.get("loc_key") == w["record"].get("loc_key")
                            and rd.get("line") == ee.get("entry_read_line")):
                        read_ev = rd
                        break
                ee_ev = [_source_evidence(path, write_span,
                                          f"写回 {op['location']['key'] if op.get('location') else ''}", fn_id)]
                if read_ev:
                    ee_ev.append(_source_evidence(path, read_ev["span"],
                                                  f"入口读取 {read_ev['display']}", fn_id))
                ee_ev.append(_rule_evidence("F02"))
                ee_base = {
                    "entry": name, "domain": domains,
                    "field_entity": w.get("field_entity"), "lower_bound": 0,
                    "decrement": ee.get("decrement"), "preconditions": assumptions,
                    "observables": ["writes", "entry_exit"],
                    "comparison_basis": "entry_exit",
                    "comparison_basis_design": "entry_exit",
                    "entry_value": ee.get("entry_value"),
                    "exit_value": ee.get("exit_value"),
                    "entry_read_line": ee.get("entry_read_line"),
                    "write_line": ee.get("write_line"),
                    "entry_exit_assumptions": ee.get("assumptions") or [],
                    "entry_exit_kind": "normal_return",
                    "location": ee.get("location"),
                    "object_id": ee.get("object_id"),
                    "entry_read_version": ee.get("entry_read_version"),
                    "entry_read_seq": ee.get("entry_read_seq"),
                    "final_read_version": ee.get("final_read_version"),
                    "pre_write_version": ee.get("pre_write_version"),
                    "post_write_version": ee.get("post_write_version"),
                    "source_op": {"line": ee.get("source_line"), "col": ee.get("source_col")},
                }
                ee_strict = list(ee.get("entry_exit_strict_conditions") or [])
                ee_noninc = list(ee.get("entry_exit_noninc_conditions") or [])
                ee_cm = ee.get("condition_model") if isinstance(ee.get("condition_model"), dict) else {}
                ee_path_assumptions = ee.get("path_assumptions") if isinstance(ee.get("path_assumptions"), list) else []

                def _ee_structured(bundle: Dict[str, Any], predicate: str) -> Optional[Dict[str, Any]]:
                    if not bundle or not bundle.get("full"):
                        return None
                    return {
                        "schema": "ca62-structured-condition-1", "predicate": predicate,
                        "basis": "entry_exit", "full": bundle.get("full"),
                        "displayed": bundle.get("displayed"),
                        "requirements": bundle.get("requirements") or [],
                        "premises_used": bundle.get("premises_used") or [],
                        "path_assumptions": ee_path_assumptions,
                        "path_models": [{"guards": list(pm.get("guards") or []),
                                         "path_assumptions": ee_path_assumptions,
                                         "full": bundle.get("full"),
                                         "displayed": bundle.get("displayed"),
                                         "premises_used": bundle.get("premises_used") or []}
                                        for pm in path_models],
                        "display_note": "entry_exit rebinds the old field term to the typed entry-read value version; no string replacement.",
                    }
                ee_strict_struct = _ee_structured(
                    ee_cm.get("strict_decrease") if isinstance(ee_cm.get("strict_decrease"), dict) else {},
                    "entry_exit_strict_decrease")
                ee_noninc_struct = _ee_structured(
                    ee_cm.get("non_increasing") if isinstance(ee_cm.get("non_increasing"), dict) else {},
                    "entry_exit_non_increasing")
                if ee_strict:
                    self.add_claim(
                        op["id"], "entry_exit_strict_decrease", " 且 ".join(ee_strict),
                        (f"入口到出口净变化：当 {' 且 '.join(ee_strict)} 时，正常返回出口值严格小于入口值"
                         f"（入口 {ee.get('entry_value')} → 出口 {ee.get('exit_value')}）；"
                         "即使中途未知调用可能改写字段，末次写回覆盖该字段且写回后无未知调用。"),
                        strength="conditional", quantifier="all", coverage="closed",
                        scope={**ee_base, "condition": ee_strict,
                               "preconditions": assumptions + list(ee.get("assumptions") or []),
                               **({"condition_ir": ee_strict_struct["full"],
                                   "condition_ir_displayed": ee_strict_struct["displayed"],
                                   "condition_premises": ee_strict_struct["premises_used"],
                                   "condition_requirements": ee_strict_struct["requirements"],
                                   "path_assumptions": ee_path_assumptions} if ee_strict_struct else {})},
                        observables=["writes", "entry_exit"], basis="rule",
                        evidence=ee_ev, assumptions=assumptions, unknowns=[],
                        counterexamples=[{"inputs": "入口值 = 0, d > 0", "difference": "出口仍为 0，净变化未下降"},
                                         {"inputs": "入口值 < 0, d = 0", "difference": "入口值就落入钳位区间，出口为 0 > 入口值"}],
                        discriminator=f"entry-exit-strict-{ee.get('write_line')}-{ee.get('write_col')}",
                        structured_condition=ee_strict_struct,
                    )
                if ee_noninc:
                    self.add_claim(
                        op["id"], "entry_exit_non_increasing", " 且 ".join(ee_noninc),
                        (f"入口到出口净变化：当 {' 且 '.join(ee_noninc)} 时，正常返回出口值不大于入口值"
                         f"（入口 {ee.get('entry_value')} → 出口 {ee.get('exit_value')}）；"
                         "该结论只比较入口与出口状态，不等于本次写入相对写回前状态的方向。"),
                        strength="conditional", quantifier="all", coverage="closed",
                        scope={**ee_base, "condition": ee_noninc,
                               "preconditions": assumptions + list(ee.get("assumptions") or []),
                               **({"condition_ir": ee_noninc_struct["full"],
                                   "condition_ir_displayed": ee_noninc_struct["displayed"],
                                   "condition_premises": ee_noninc_struct["premises_used"],
                                   "condition_requirements": ee_noninc_struct["requirements"],
                                   "path_assumptions": ee_path_assumptions} if ee_noninc_struct else {})},
                        observables=["writes", "entry_exit"], basis="rule",
                        evidence=ee_ev, assumptions=assumptions, unknowns=[],
                        counterexamples=[{"inputs": "入口值 < 0, d = 0", "difference": "出口为 0，严格大于入口值"}],
                        discriminator=f"entry-exit-noninc-{ee.get('write_line')}-{ee.get('write_col')}",
                        structured_condition=ee_noninc_struct,
                    )
        # proof gaps
        for idx, gap in enumerate(proof_gaps):
            ev = [_source_evidence(path, res["span"], f"入口 {name}", fn_id), _rule_evidence("B06")]
            self.add_claim(
                fn_id, "proof_gap", res.get("result") or "", gap["message"],
                strength="unknown", quantifier="unknown", coverage="partial",
                scope={"entry": name, "domain": domains, "preconditions": assumptions},
                observables=["normal_return"], basis="rule", evidence=ev,
                assumptions=assumptions, unknowns=[gap["message"]],
                discriminator=f"proof-gap-{idx}",
            )
        if status == "unknown":
            msg = res.get("reason") or "未建模语义"
            self.add_claim(
                fn_id, "analysis_unknown", "未确定", f"该入口存在未解缺口：{msg}",
                strength="unknown", quantifier="unknown", coverage="unknown",
                scope={"entry": name, "domain": domains, "condition": []},
                observables=["normal_return", "external_calls"], basis="rule",
                evidence=[_source_evidence(path, res["span"], f"入口 {name}", fn_id)],
                assumptions=assumptions, unknowns=[msg], discriminator="analysis-unknown",
            )

    # ---------------- assembly (integrated below) ----------------
    def _build_assembly(self) -> None:
        from .assembly_adapter import integrate_assembly
        integrate_assembly(self)

    # ---------------- structure ----------------
    def _build_structure(self) -> None:
        from .structure_builder import build_structure
        self.structure = build_structure(self)

    # ---------------- finalisation ----------------
    def _finalize(self) -> Dict[str, Any]:
        # Link field-trace events to their stable source operation ids.  Keys
        # include source path, static operation location and (for field events)
        # the actual object-field location so same-named functions/fields in
        # different files or inlined call contexts never overwrite each other.
        op_index: Dict[Tuple[Any, ...], str] = {}
        call_index: Dict[Tuple[Any, ...], str] = {}
        for op in self.operations:
            kind = op.get("kind")
            path = op.get("path")
            fn = op.get("function")
            line, col = op.get("line"), op.get("col")
            loc = (op.get("location") or {}).get("key") if isinstance(op.get("location"), dict) else None
            if kind in ("read", "write"):
                op_index[(path, fn, line, col, kind, loc)] = op["id"]
                # Fallback without location for legacy snapshots/traces.
                op_index.setdefault((path, fn, line, col, kind, None), op["id"])
            elif kind == "call":
                call_index[(path, fn, line, col)] = op["id"]
        for fn_id, trace in self.raw_field_traces.items():
            linked: List[Dict[str, Any]] = []
            for ev in trace:
                item = dict(ev)
                kind = item.get("kind")
                path = item.get("path")
                line, col = item.get("line"), item.get("col")
                caller = item.get("caller")
                if kind in ("read", "write"):
                    loc = item.get("location")
                    src = op_index.get((path, caller, line, col, kind, loc))
                    if src is None:
                        src = op_index.get((path, caller, line, col, kind, None))
                    if src is None and path is None:
                        # Legacy traces pre-date path fields; only accept a unique match.
                        cands = [oid for (pp, cc, ll, ccol, kk, _l), oid in op_index.items()
                                 if cc == caller and ll == line and ccol == col and kk == kind and _l in (loc, None)]
                        src = cands[0] if len(set(cands)) == 1 else None
                    item["source_op"] = src
                elif kind == "unknown":
                    item["source_op"] = call_index.get((path, caller, line, col))
                linked.append(item)
            self.field_traces[fn_id] = linked
        # Fill evidence links from claims to their subjects/operations.
        for op in self.operations:
            ids = list(self.claim_ids_by_subject.get(op["id"], []))
            if ids:
                op["evidence_ids"] = ids
        for rel in self.relations:
            ids = list(self.claim_ids_by_subject.get(rel["source"], [])) + list(self.claim_ids_by_subject.get(rel["target"], []))
            if ids:
                rel["evidence_ids"] = ids
        for ent in self.entities:
            if ent["kind"] == "function":
                ent["claim_ids"] = list(self.claim_ids_by_subject.get(ent["id"], []))

        # counts and metrics (aggregated once in _precompute_entity_counts)
        for ent in self.entities:
            if ent["kind"] == "function":
                ent["call_count"] = self._call_count_map.get(ent["id"], 0)
                ent["caller_count"] = self._caller_count_map.get(ent["id"], 0)
            elif ent["kind"] == "field":
                ent["read_count"] = len(self.field_reads.get(ent["id"], set()))
                ent["write_count"] = len(self.field_writes.get(ent["id"], set()))

        # add field counts to hubs later (computed in structure builder before counts? structure builder executed before finalize;
        # we set counts before structure build via pre-finalize helper)
        self.entities.sort(key=lambda e: ({"directory": 0, "file": 1, "type": 2, "field": 3,
                                          "unknown_target": 4, "function": 5}.get(e["kind"], 9),
                                         e.get("path") or "", e["id"]))
        self.operations.sort(key=lambda o: (o["path"], o.get("line") or 0, o.get("col") or 0,
                                            o.get("address") if o.get("address") is not None else -1,
                                            o["kind"], o["id"]))
        self.claims.sort(key=lambda c: (c.get("subject", ""), c["predicate"], c["id"]))
        self.relations.sort(key=lambda r: (r["type"], r["source"], r["target"], r["id"]))
        self.builds.sort(key=lambda b: ({"x86_64": 0, "arm64": 1}.get(b.get("architecture"), 9),
                                        {"O0": 0, "O2": 1}.get(b.get("optimization"), 9), b["id"]))

        files_out = sorted(self.inputs.file_records.values(), key=lambda f: f["path"])
        for f in files_out:
            f["build_ids"] = sorted({b["id"] for b in self.builds
                                     if f["id"] in (b.get("file_id"), b.get("listing_file_id"))})
        functions = [e for e in self.entities if e["kind"] == "function"]
        fields = [e for e in self.entities if e["kind"] == "field"]
        unknown_ops = [o for o in self.operations if o["kind"] == "unknown"]
        stats = {
            "files": len(files_out), "entities": len(self.entities), "functions": len(functions),
            "fields": len(fields), "relations": len(self.relations), "claims": len(self.claims),
            "operations": len(self.operations), "unknowns": len(unknown_ops),
            "assembly_builds": len(self.builds),
            "languages": [lang for lang in ("python", "c", "csharp", "javascript", "ir", "assembly")
                          if any(f["language"] == lang for f in files_out)],
            "model_requests": 0, "candidate_names": 0,
        }
        vg_info = getattr(self, "value_graph_info", None)
        vg_counts = (vg_info or {}).get("counts") or {}
        stats["value_versions"] = int(vg_counts.get("values", 0) or 0)
        stats["state_versions"] = int(vg_counts.get("states", 0) or 0)
        stats["storage_locations"] = int(vg_counts.get("locations", 0) or 0)
        owner_info = getattr(self, "ownership_info", None)
        owner_counts = (owner_info or {}).get("counts") or {}
        stats["logical_groups"] = int(owner_counts.get("groups", 0) or 0)
        stats["ownership_edges"] = int(owner_counts.get("hierarchy_edges", 0) or 0) + int(owner_counts.get("memberships", 0) or 0)
        stats["context_notes"] = int(owner_counts.get("context_notes", 0) or 0)
        capabilities = [
            {"id": "python", "title": "Python 源码前端", "level": "受限子集 · 可建流/可推导/可核验",
             "supported": ["顶层函数与 dataclass 字段", "局部赋值、if/else、提前返回",
                           "算术 + − *、比较、简单布尔、max/min/abs", "条件表达式与函数值选择",
                           "一元回调参数及显式绑定", "已知纯函数的跨函数内联", "对象字段读取与写回"],
             "limitations": ["循环、异常处理、类方法与动态分派保留位置并标未解", "不执行、不导入被分析文件",
                             "注解与固定定义视为前提；跨函数条件写入合流未完全建模"]},
            {"id": "c", "title": "C 源码前端", "level": "受限子集 · 30 位无符号语义".replace("30 位", "32 位"),
             "supported": ["无预处理 C17 函数", "unsigned 32 位按 2^32 取模", "_Bool、回调 typedef",
                           "赋值、if/else、return、三元选择", "简单 struct 字段声明"],
             "limitations": ["预处理指令、指针运算、数组、位运算、循环与副作用建模受限",
                             "pycparser 负责语法；不调用编译器或执行程序"]},
            {"id": "csharp", "title": "C# 源码前端", "level": "语法索引",
             "supported": ["类型、方法与构造函数", "字段和属性读写", "分支与调用候选"],
             "limitations": ["未验证重载、虚方法分派或数值结果"]},
            {"id": "javascript", "title": "JavaScript 源码前端", "level": "语法索引",
             "supported": ["函数、箭头函数与类方法", "成员读写", "分支与调用候选"],
             "limitations": ["未验证动态属性、运行时绑定或数值结果"]},
            {"id": "ir", "title": "JSON IR v1", "level": "表达式子集 · 可重放",
             "supported": ["int / u32 数值域", "+ − *、if、let、call、unknown"],
             "limitations": ["一个模块同一数值域；不含可变状态，未识别字段显式拒绝"]},
            {"id": "assembly", "title": "汇编前端", "level": "x86-64 / ARM64 受限指令集",
             "supported": ["AT&T x86-64 与 ARM64 汇编文本（Apple Clang 21）",
                           "符号重定位、栈槽、寄存器位段、条件选择与间接转移",
                           "真实字节地址与直接/尾调用转移、O0/O2 独立构建"],
             "limitations": ["未知指令与未闭合目标只影响相应函数并保留诊断", "不执行制品、不链接；无源码时名称与类型可能缺失"]},
            {"id": "llm", "title": "模型补义", "level": "可选 · 默认零请求",
             "supported": ["M01–M06 任务单、证据白名单、结构化响应核验",
                           "确定性脚本模型用于离线演示", "OpenAI 兼容接口可选（环境变量配置）"],
             "limitations": ["模型只给候选，不改写事实；弃答/拒绝/冲突状态保留", "默认禁用模型；无网络调用"]},
            {"id": "value_versions", "title": "汇编值/状态版本（vg-1）", "level": "可选扩展 · ARM64/x86-64 寄存器与私有定长栈槽",
             "supported": ["值版本（入口/定义/读取结果/调用结果）与独立状态版本",
                           "DEFINES/USES/FLOWS_TO/READS/WRITES/VERSION_OF/CONTENT/STATE_IN/STATE_OUT",
                           "位段来源（保留高位 / 清零高位 / 未知位），整数次读取分别保留"],
             "limitations": ["仅入口函数自身符号路径；内联被调函数由各自入口记录；按 guards 区分路径",
                             "仅寄存器与固定私有栈槽；不含任意指针别名、堆对象、并发/原子/设备访问",
                             "旧快照缺少 value_versions 时显示未记录，不等同于零访问"]},
            {"id": "ownership", "title": "逻辑归属 DAG 与路径上下文（ca-ownership-1）", "level": "可选扩展 · 清单声明",
             "supported": ["同一成员可有多个直接上层；每条归属为独立 CONTAINS 关系，无单值 parent_id 归属",
                           "视图、包含类别、来源/证据与支持清单分别保存；归属边不新增调用点或执行路径",
                           "上下文说明可限定某个上层路径或共享；多路径共同证据去重统计",
                           "严格层级新增边前检查环路，冲突保留为 conflict 并排除出有效层级；调用/引用环允许"],
             "limitations": ["仅清单声明的功能分组/成员/说明；不自动推断模块职责",
                             "撤销以清单重建或在查询中排除归属关系 ID 模拟；尚无独立的归属编辑 UI/持久化审计流",
                             "树形导航的前端持久化展开状态与图形多路径高亮尚未接入 Web 工作台"]},
        ]
        workspace = {
            "name": getattr(self.inputs, "name", "CodeAtlas 工作区"),
            "root_name": getattr(self.inputs, "root_name", "."),
            "description": getattr(self.inputs, "description", "跨语言静态分析、证据关系图与语义传播工作区"),
        }
        snapshot = {
            "schema_version": SCHEMA_VERSION, "id": self.snapshot_id, "seq": self.seq,
            "label": self.label, "status": "published", "is_current": True,
            "created_at": self.created_at, "published_at": self.published_at,
            "parent_id": self.parent_id, "source_hash": getattr(self.inputs, "source_hash", ""),
            "analysis_version": ANALYSIS_VERSION, "rules_version": RULES_VERSION,
            "workspace": workspace, "stats": stats, "files": files_out,
            "builds": self.builds, "entities": self.entities, "relations": self.relations,
            "operations": self.operations, "claims": self.claims,
            "structure": getattr(self, "structure", {"families": [], "similar_pairs": [], "hubs": {"functions": [], "fields": []}}),
            "value_versions": (vg_info if vg_info is not None else {
                "schema": "vg-1", "status": "not_recorded",
                "reason": "本快照没有汇编构建，未生成值/状态版本图（未记录不等于零访问）",
            }),
            "field_traces": getattr(self, "field_traces", {}),
            "condition_assumptions": self.condition_assumptions,
            "call_events": self.call_events,
            "call_event_schema": "ca62-call-event-1",
            "assertions_enabled": self.assertions_enabled,
            "condition_schema": "ca62-conditions-1",
            "temporal_bases": {
                "schema": "temporal-bases-1", "status": "recorded",
                "canonical": ["captured_read", "pre_store_value", "entry_exit"],
                "aliases": {"pre_write": "pre_store_value"},
                "note": ("比较基准：captured_read=读取时捕获的历史值；pre_store_value=写回前紧邻状态"
                         "（设计文档名 pre_write，读取接口兼容别名）；entry_exit=入口状态与正常返回出口状态。"
                         "每条结论在 claim.scope.comparison_basis 标明基准；入口出口结论单独使用 "
                         "entry_exit_strict_decrease / entry_exit_non_increasing，不混入默认写回前下降查询。"),
            },
            "ownership": (owner_info if owner_info is not None else {
                "schema": "ca-ownership-1", "status": "not_recorded", "views": [], "conflicts": [],
                "note": "本快照未导入逻辑归属清单；未记录不等于节点没有上层或成员。",
            }),
            "capabilities": capabilities, "diagnostics": self._dedupe_diagnostics(),
            "rebuild": {
                "mode": self.mode, "started_at": self.started_at, "duration_ms": self.duration_ms,
                "reused_functions": self.reused_functions, "analyzed_functions": self.analyzed_functions,
                "cache_hits": self.cache_hits,
                "inputs": sorted(self.inputs.file_records.keys()),
            },
        }
        local_meta = getattr(self, "local_flow_meta", None)
        if local_meta:
            snapshot["_local_flow"] = local_meta
        return snapshot

    def _dedupe_diagnostics(self) -> List[Dict[str, Any]]:
        seen = set()
        out = []
        for d in self.diagnostics:
            key = (d.get("path"), d.get("line"), d.get("severity"), d.get("message"))
            if key in seen:
                continue
            seen.add(key)
            item = {"severity": d.get("severity", "info"), "code": d.get("code", "info"),
                    "path": d.get("path", ""), "line": d.get("line", 1),
                    "message": d.get("message", "")}
            out.append(item)
        out.sort(key=lambda d: ({"error": 0, "warning": 1, "info": 2}.get(d["severity"], 9),
                                d.get("path") or "", d.get("line") or 0))
        return out

    def _precompute_entity_counts(self) -> None:
        from collections import defaultdict
        call_counts: Dict[str, int] = defaultdict(int)
        for op in self.operations:
            if op.get("kind") == "call" and op.get("entity_id"):
                call_counts[op["entity_id"]] += 1
        caller_sets: Dict[str, set] = defaultdict(set)
        for edge in self.call_edges:
            caller_sets[edge.get("target")].add(edge.get("caller"))
        self._call_count_map = dict(call_counts)
        self._caller_count_map = {k: len(v) for k, v in caller_sets.items()}
        for ent in self.entities:
            if ent["kind"] == "function":
                ent["call_count"] = self._call_count_map.get(ent["id"], 0)
                ent["caller_count"] = self._caller_count_map.get(ent["id"], 0)
            elif ent["kind"] == "field":
                ent["read_count"] = len(self.field_reads.get(ent["id"], set()))
                ent["write_count"] = len(self.field_writes.get(ent["id"], set()))

    def build(self) -> Dict[str, Any]:
        self._build_directories_and_files()
        self._analyze_sources()
        self._load_python_structures()
        self._create_source_entities()
        self._create_python_structural_entities()
        self._build_source_operations()
        self._build_local_flow_metadata()
        self._build_python_structural_calls()
        self._build_python_structural_operations()
        self._build_c_structural_operations()
        self._build_assembly()
        self._build_ownership()
        self._precompute_entity_counts()
        self._build_structure()
        return self._finalize()

    def _build_local_flow_metadata(self) -> None:
        """Collect lazy function-local evidence metadata (large JS/C# files)."""
        from .local_flow import analyze_program
        out: Dict[str, Any] = {}
        op_paths = {op.get("path") for op in self.operations}
        for src in self.inputs.source_programs:
            program = src["program"]
            if getattr(program, "language", "") not in ("javascript", "csharp"):
                continue
            if program.path not in op_paths:
                continue
            rec = self.inputs.file_records.get(program.path)
            content = rec.get("content") if isinstance(rec, dict) else ""
            meta = analyze_program(program, content or "")
            if meta:
                out[program.path] = meta
        self.local_flow_meta = out
