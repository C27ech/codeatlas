"""Compute F11/F12 structure families, similarity neighbours and hubs for a snapshot.

Similarity never grants equality, naming rights or permission to merge entities.
Value equivalence is strictly limited to the normal-return observable checked in
the declared numeric domain.
"""
from __future__ import annotations

from bisect import bisect_right, insort
import json
import re
from collections import defaultdict
from typing import Any, Dict, List, Optional, Set, Tuple

from .builder import _sha, TAG_LABELS

_TOKEN_LABEL_CACHE: Dict[str, str] = {}


def _jaccard(a: Set[str], b: Set[str]) -> float:
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _format_poly(sig: Dict[str, int]) -> str:
    if sig == {"1": 0} or sig == {}:
        return "0"
    if set(sig) == {"1"}:
        return str(sig["1"])
    # Sort terms by degree then name.
    def degree(key: str) -> int:
        if key == "1":
            return 0
        return sum(int(p.split("^")[1]) if "^" in p else 1 for p in key.split("*"))
    parts = []
    for key in sorted(sig, key=lambda k: (-degree(k), k)):
        coef = sig[key]
        if key == "1":
            parts.append(("+ " if coef >= 0 else "- ") + str(abs(coef)))
        else:
            term = key.replace("*", " * ").replace("^", " ** ")
            if coef == 1:
                parts.append("+ " + term)
            elif coef == -1:
                parts.append("- " + term)
            else:
                parts.append(("+ " if coef >= 0 else "- ") + f"{abs(coef)} * {term}")
    text = " ".join(parts)
    return text[2:] if text.startswith("+ ") else text


def _source_label(ent: Dict[str, Any]) -> str:
    if ent.get("build_id"):
        return f"汇编 {ent.get('architecture', '').upper()} {ent.get('optimization', '')}".strip()
    return "源码"


class _Structure:
    def __init__(self, builder: Any):
        self.b = builder
        self.functions = [e for e in builder.entities if e["kind"] == "function"]
        # One pass over operations; avoid O(functions × operations) scans for the
        # large syntax-only graphs produced for an entire real repository.
        self._calls_by_entity: Dict[str, List[Dict[str, Any]]] = {}
        self._call_names_by_entity: Dict[str, List[str]] = {}
        self._call_counts_by_entity: Dict[str, Dict[str, int]] = {}
        self._fields_by_entity: Dict[str, Set[str]] = {}
        self._branch_counts: Dict[str, int] = {}
        for op in builder.operations:
            eid = op.get("entity_id")
            if not eid:
                continue
            kind = op.get("kind")
            if kind == "call":
                self._calls_by_entity.setdefault(eid, []).append(op)
            elif kind in ("read", "write"):
                loc = op.get("location") or {}
                fld = loc.get("key") or (op.get("field_entity") or "")
                if fld:
                    self._fields_by_entity.setdefault(eid, set()).add(fld)
            elif kind == "branch":
                self._branch_counts[eid] = self._branch_counts.get(eid, 0) + 1
        for eid, own in self._calls_by_entity.items():
            names: List[str] = []
            counts: Dict[str, int] = defaultdict(int)
            for op in own:
                target_names = [t.get("name") for t in (op.get("targets") or []) if t.get("name")]
                if not target_names:
                    target_names = [op.get("callee_name") or op.get("callee_expr") or "?"]
                for t in target_names:
                    counts[t] += 1
                    if t not in names:
                        names.append(t)
            names.sort()
            self._call_names_by_entity[eid] = names
            self._call_counts_by_entity[eid] = dict(counts)

    def own_call_info(self, ent: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], int, List[str]]:
        own = self._calls_by_entity.get(ent["id"], [])
        return own, len(own), list(self._call_names_by_entity.get(ent["id"], []))

    # ---------------- value equivalence families ----------------
    def value_families(self) -> List[Dict[str, Any]]:
        buckets: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
        for ent in self.functions:
            if ent.get("legacy_rule_unverified") or ent.get("proof_eligible") is False:
                continue
            sig = ent.get("poly_signature")
            if not isinstance(sig, dict) or not sig:
                continue
            tags = set(ent.get("behavior_tags") or [])
            if ent.get("status") != "modeled":
                continue
            if tags & {"has_external_call", "has_exception_path", "unknown", "has_reads", "has_writes"}:
                continue
            key = (ent.get("domain", ""), json.dumps(sig, sort_keys=True, ensure_ascii=False))
            buckets[key].append(ent)
        families: List[Dict[str, Any]] = []
        for (domain, sig_json), members in sorted(buckets.items(), key=lambda kv: (kv[0][0], kv[0][1])):
            if len(members) < 2:
                continue
            sig = json.loads(sig_json)
            expr = _format_poly(sig)
            if sig == {"x": 2}:
                title = f"数值等价 · x 的两倍（{domain} 域）"
            elif sig == {"1": 0}:
                title = f"数值等价 · 恒为零（{domain} 域）"
            elif set(sig) == {"1"}:
                title = f"数值等价 · 常量 {sig['1']}（{domain} 域）"
            else:
                title = f"数值等价 · {expr}（{domain} 域）"
            members_sorted = sorted(members, key=lambda e: (e.get("build_id") is not None,
                                                             e.get("path", ""), e.get("name", "")))
            rep = members_sorted[0]
            call_keys: Dict[str, str] = {}
            branch_keys: Dict[str, str] = {}
            source_labels: Dict[str, str] = {}
            for ent in members_sorted:
                own, n, names = self.own_call_info(ent)
                if not own:
                    call_keys[ent["id"]] = "无中间调用"
                else:
                    call_keys[ent["id"]] = f"经 {' / '.join(names) if names else '未知目标'}（{n} 个调用点）"
                own_branches = [o for o in self.b.operations if o["kind"] == "branch" and o.get("entity_id") == ent["id"]]
                branch_keys[ent["id"]] = f"{len(own_branches)} 个分支点" if own_branches else "无分支"
                source_labels[ent["id"]] = _source_label(ent)
            vary_calls = len(set(call_keys.values())) > 1
            vary_branches = len(set(branch_keys.values())) > 1
            vary_sources = len(set(source_labels.values())) > 1
            fam_members = []
            for ent in members_sorted:
                differences = []
                if vary_calls:
                    differences.append("调用路径：" + call_keys[ent["id"]])
                if vary_branches:
                    differences.append("控制路径：" + branch_keys[ent["id"]])
                if vary_sources:
                    differences.append("来源：" + source_labels[ent["id"]])
                fam_members.append({
                    "entity_id": ent["id"], "name": ent["name"], "path": ent.get("path"),
                    "line": (ent.get("span") or {}).get("start_line"),
                    "build_id": ent.get("build_id"), "entry_hex": ent.get("entry_hex"),
                    "shared": [f"正常返回值在 {domain} 域中满足 `{expr}`", "观察项仅 normal_return"],
                    "differences": differences,
                })
            fid = "family:value:" + domain + ":" + _sha(sig_json, 8)
            families.append({
                "id": fid, "title": title, "kind": "value_equivalence",
                "confidence": "proved", "rule": "B06/F12", "observables": ["normal_return"],
                "domain": domain, "expression": expr,
                "representative": rep["id"],
                "shared_summary": f"在 {domain} 域内且正常返回时，数值结果对任意输入均为 `{expr}`。仅共享 normal_return 数值结论；调用路径、次数、异常与外部效果不因此相同。",
                "members": fam_members,
                "notes": "由多项式规范形核对；EQUIV_FOR 只在声明的数值域与 normal_return 观察项下成立。名称、实体身份与业务角色不合并。",
            })
            self._equivalence_groups = getattr(self, "_equivalence_groups", [])
            self._equivalence_groups.append((fid, rep["id"], domain, expr, members_sorted))
        return families

    # ---------------- clamped decrement behaviour family ----------------
    def clamp_family(self) -> Optional[Dict[str, Any]]:
        by_fn: Dict[str, Dict[str, Any]] = {}
        for w in self.b.f02_writes:
            fn_id = w["caller_id"]
            ent = self.b.entity_by_id.get(fn_id)
            if ent is None:
                continue
            entry = by_fn.setdefault(fn_id, {"entity": ent, "fields": []})
            field_ent = self.b.entity_by_id.get(w.get("field_entity")) if w.get("field_entity") else None
            if field_ent:
                fdesc = f"{field_ent.get('owner_type')}.{field_ent['name']}"
            else:
                fdesc = (w["record"].get("display") or "字段")
            if fdesc not in entry["fields"]:
                entry["fields"].append(fdesc)
        if not by_fn:
            return None
        members = []
        for fn_id, info in sorted(by_fn.items(), key=lambda kv: (kv[1]["entity"].get("path", ""), kv[1]["entity"]["name"])):
            ent = info["entity"]
            clues: List[str] = []
            for w in self.b.f02_writes:
                if w["caller_id"] != fn_id:
                    continue
                for cl in self.b.field_clues.get(w.get("field_entity"), []):
                    if cl not in clues:
                        clues.append(cl)
            for fdesc in info["fields"]:
                # also gather clues by field entity label
                pass
            differences = [f"写入字段：{'、'.join(info['fields'])}"]
            if clues:
                differences.append("独立界面/接口线索：" + "、".join(sorted(clues)))
            else:
                differences.append("缺少可区分业务用途的独立界面/业务线索")
            differences.append(f"位置：{ent.get('path')}:{(ent.get('span') or {}).get('start_line', 1)}")
            members.append({
                "entity_id": fn_id, "name": ent["name"], "path": ent.get("path"),
                "line": (ent.get("span") or {}).get("start_line"),
                "shared": ["读取同一字段旧值并在同字段写回",
                           "max(0, 旧值 − 扣减量) 的钳位计算",
                           "严格下降须旧值 > 0 且扣减量 > 0；非增须旧值 ≥ 0 且扣减量 ≥ 0",
                           "数学整数域，扣减前无回绕"],
                "differences": differences,
            })
        return {
            "id": "family:clamp-decrement", "title": "行为模式 · 下界为零的钳位扣减",
            "kind": "behavior_pattern", "confidence": "candidate", "rule": "F02/F11",
            "observables": ["writes", "normal_return"], "domain": "int",
            "shared_summary": "读取字段旧值，对扣减量执行下界为零的钳位减法，并写回同一字段。共同点只说明计算模式与下降条件，不证明业务用途相同。",
            "representative": members[0]["entity_id"] if members else None,
            "members": members,
            "notes": "同形与相同算法不能把某个字段的命名候选整组赋给其他成员，也不能把同名异主字段合并。",
        }

    # ---------------- similarity ----------------
    def _feature_groups(self, ent: Dict[str, Any]) -> Dict[str, Set[str]]:
        tags = set(ent.get("behavior_tags") or [])
        # Cached per-entity aggregates (same content as the former scans).
        names = self._call_names_by_entity.get(ent["id"], [])
        call_counts = self._call_counts_by_entity.get(ent["id"], {})
        fields = set(self._fields_by_entity.get(ent["id"], set()))
        branches = self._branch_counts.get(ent["id"], 0)
        ops = set(tags)
        if ent.get("domain"):
            ops.add("domain:" + str(ent.get("domain")))
        result_text = str(ent.get("result") or "")
        if result_text:
            if "?" in result_text:
                ops.add("expr:conditional")
            if "max(" in result_text:
                ops.add("expr:max")
            if "min(" in result_text:
                ops.add("expr:min")
            if " * " in result_text:
                ops.add("expr:mul")
            if " + " in result_text:
                ops.add("expr:add")
            if " - " in result_text or "(-" in result_text:
                ops.add("expr:sub")
            if "$r" in result_text or "opaque" in result_text.lower():
                ops.add("expr:opaque")
            if result_text.isdigit() or result_text == "0":
                ops.add("expr:constant")
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", result_text):
                ops.add("expr:input")
        elif ent.get("status") == "unknown":
            ops.add("expr:unknown")
        adjacency = {"call:" + n for n in names} | {"field:" + f for f in fields}
        adjacency |= {f"callcount:{n}={c}" for n, c in call_counts.items()} | {f"field:{f}" for f in fields}
        control = {"branch" if branches else "no_branch"}
        if "conditional_result" in tags:
            control.add("conditional_result")
        if "conditional_target" in tags:
            control.add("conditional_target")
        effects = set(tags) & {"has_external_call", "has_conditional_external_call",
                               "has_unconditional_external_call", "has_writes", "has_reads",
                               "has_exception_path", "pure_candidate", "clamp_decrement",
                               "has_unresolved_effect", "has_external_callback"}
        return {"operations": ops, "adjacency": adjacency, "control": control, "effects": effects}

    def similar_pairs(self) -> List[Dict[str, Any]]:
        # Syntax-only nodes have no semantic features; comparing hundreds of them
        # would manufacture similarity from shared placeholder tags. Similarity
        # claims remain restricted to semantically analysed functions.
        eligible = [e for e in self.functions
                    if "structural_only" not in (e.get("behavior_tags") or [])]
        feats = {e["id"]: self._feature_groups(e) for e in eligible}
        # All members of a class have identical score inputs. Preserve the
        # original source/target orientation (input order), including ties.
        classes = defaultdict(list)
        for pos, ent in enumerate(eligible):
            features = feats[ent['id']]
            key = (tuple(frozenset(v) for v in features.values()), ent.get('domain'),
                   json.dumps(ent.get('poly_signature'), sort_keys=True), ent.get('build_id') is not None)
            classes[key].append(pos)
        blocks = list(classes.values())
        by_id = [sorted(block, key=lambda pos: eligible[pos]['id']) for block in blocks]
        caps = {'source': 12, 'mixed': 6, 'asm': 6}
        winners = {group: [] for group in caps}
        weights = {'operations': 0.38, 'adjacency': 0.27, 'control': 0.17, 'effects': 0.18}
        for ix, left in enumerate(blocks):
            a = eligible[left[0]]
            fa = feats[a['id']]
            for jx in range(ix, len(blocks)):
                right = blocks[jx]
                if ix == jx and len(left) == 1:
                    continue
                b = eligible[right[0]]
                fb = feats[b['id']]
                dims = {k: round(_jaccard(fa[k], fb[k]), 3) for k in ("operations", "adjacency", "control", "effects")}
                same_poly = (a.get("domain") == b.get("domain") and bool(a.get("poly_signature"))
                             and a.get("poly_signature") == b.get("poly_signature"))
                # Require real comparable evidence, not two empty feature sets. Shared
                # generic tags (e.g. "pure_candidate") alone are not a structural match.
                comparable = [k for k in weights if (fa[k] or fb[k])]
                if len(comparable) < 2:
                    continue
                if dims["operations"] < 0.5:
                    continue
                shared_ops = fa["operations"] & fb["operations"]
                if not (dims["adjacency"] > 0 or len(shared_ops) >= 2 or same_poly):
                    continue
                score = round(sum(weights[k] * dims[k] for k in comparable) / sum(weights[k] for k in comparable), 3)
                # Numeric equivalence adds a small similarity hint but cannot create equality.
                if same_poly:
                    score = round(min(1.0, score + 0.04), 3)
                if score < 0.58:
                    continue
                if a.get("build_id") is not None and b.get("build_id") is not None:
                    group = "asm"
                elif a.get("build_id") is not None or b.get("build_id") is not None:
                    group = "mixed"
                else:
                    group = "source"
                best, cap = winners[group], caps[group]
                if len(best) == cap and score < -best[-1][0]:
                    continue
                # In each direction visit sources in tie-break order. Targets
                # stay in input order so bisect can enforce source < target.
                directions = [(by_id[ix], right)]
                if ix != jx:
                    directions.append((by_id[jx], left))
                for sources, targets in directions:
                    for src in sources:
                        sid = eligible[src]['id']
                        if len(best) == cap and (-score, sid) > best[-1][:2]:
                            break
                        for pos in range(bisect_right(targets, src), len(targets)):
                            dst = targets[pos]
                            rank = (-score, sid, eligible[dst]['id'])
                            if len(best) < cap or rank < best[-1][:3]:
                                insort(best, (*rank, src, dst, dims))
                                if len(best) > cap:
                                    best.pop()

        selected = []
        for group, best in winners.items():
            for negative, sid, tid, src, dst, dims in best:
                a, b = eligible[src], eligible[dst]
                fa, fb = feats[sid], feats[tid]
                shared_tokens = set().union(*[fa[k] & fb[k] for k in fa])
                diff_tokens = set().union(*[fa[k] ^ fb[k] for k in fa])

                def token_label(t: str) -> str:
                    cached = _TOKEN_LABEL_CACHE.get(t)
                    if cached is not None:
                        return cached
                    if t in TAG_LABELS:
                        _TOKEN_LABEL_CACHE[t] = TAG_LABELS[t]
                        return TAG_LABELS[t]
                    if t.startswith("callcount:"):
                        val = "调用次数 " + t.split(":", 1)[1].replace("=", " × ")
                    elif t.startswith("call:"):
                        val = "调用 " + t.split(":", 1)[1]
                    elif t.startswith("field:"):
                        val = "字段 " + t.split(":", 1)[1]
                    elif t.startswith("expr:"):
                        val = t.split(":", 1)[1]
                    else:
                        val = t
                    _TOKEN_LABEL_CACHE[t] = val
                    return val

                shared = sorted({token_label(t) for t in shared_tokens})
                differences = sorted({token_label(t) for t in diff_tokens})
                if _source_label(a) != _source_label(b):
                    differences.append("来源不同：" + _source_label(a) + " / " + _source_label(b))
                selected.append(dict(source=sid, target=tid, group=group, score=-negative,
                                     dimensions=dims.copy(), shared=shared[:8], differences=differences[:8]))
        selected.sort(key=lambda p: (-p['score'], p['source'], p['target']))
        return selected

    # ---------------- hubs ----------------
    def hubs(self, similar: List[Dict[str, Any]]) -> Dict[str, Any]:
        ins: Dict[str, Set[str]] = defaultdict(set)
        outs: Dict[str, Set[str]] = defaultdict(set)
        for edge in self.b.call_edges:
            outs[edge["caller"]].add(edge["target"])
            ins[edge["target"]].add(edge["caller"])
        fns = []
        for ent in self.functions:
            eid = ent["id"]
            if not ins.get(eid) and not outs.get(eid):
                continue
            fns.append({"entity_id": eid, "name": ent["name"], "path": ent.get("path"),
                        "in_degree": len(ins.get(eid, set())), "out_degree": len(outs.get(eid, set()))})
        fns.sort(key=lambda x: (-x["in_degree"], -x["out_degree"], x["path"] or "", x["name"]))
        flds = []
        for ent in self.b.entities:
            if ent["kind"] != "field":
                continue
            readers = len(self.b.field_reads.get(ent["id"], set()))
            writers = len(self.b.field_writes.get(ent["id"], set()))
            if readers or writers:
                flds.append({"entity_id": ent["id"], "name": ent["name"],
                             "owner_type": ent.get("owner_type"), "readers": readers, "writers": writers})
        flds.sort(key=lambda x: (-(x["readers"] + x["writers"]), -x["readers"], x["entity_id"]))
        return {"functions": fns[:12], "fields": flds[:12]}

    def add_relations(self, families: List[Dict[str, Any]], similar: List[Dict[str, Any]]) -> None:
        b = self.b
        for fam in families:
            if fam["kind"] != "value_equivalence":
                continue
            rep = fam.get("representative")
            for m in fam["members"]:
                if m["entity_id"] == rep:
                    continue
                b.add_relation(
                    "EQUIV_FOR", m["entity_id"], rep,
                    label=f"正常返回值等价（{fam['domain']} 域）：{fam['expression']}",
                    certainty="proved", scope={"entry": None, "domain": fam["domain"],
                                               "observables": ["normal_return"],
                                               "build_id": m.get("build_id")},
                    qualifiers={"observables": ["normal_return"], "domain": fam["domain"],
                                "family_id": fam["id"], "expression": fam["expression"]},
                )
        for pair in similar:
            b.add_relation(
                "SIMILAR_TO", pair["source"], pair["target"],
                label=f"结构相似 · {pair['score']:.2f}", certainty="candidate",
                scope={"entry": None, "observables": ["structure"]},
                qualifiers={"score": pair["score"], "dimensions": pair["dimensions"],
                            "shared": pair["shared"], "differences": pair["differences"]},
            )


def build_structure(builder: Any) -> Dict[str, Any]:
    s = _Structure(builder)
    families: List[Dict[str, Any]] = []
    value_fams = s.value_families()
    clamp = s.clamp_family()
    if clamp:
        families.append(clamp)
    families.extend(value_fams)
    similar = s.similar_pairs()
    hubs = s.hubs(similar)
    s.add_relations(families, similar)
    return {"families": families, "similar_pairs": similar, "hubs": hubs}
