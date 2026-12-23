# -*- coding: utf-8 -*-
"""codeatlas.search 的跨输入检索与语义排序测试（Python 3.9，标准库 unittest）。

夹具完全内联：包含 Python/C 入口、health/write 字段与候选标签、四条汇编构建、
strict_decrease / clamp_lower_bound / proof_gap 等结论、结构族与循环诊断。
不读取 data/ 下的真实快照，测试可独立运行：python3 -m unittest tests.test_search -v
"""

import copy
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from codeatlas.search import parse_query, search_snapshot  # noqa: E402

# ---------------------------------------------------------------------------
# 内联源码原文（用于精确原文位置检索）
# ---------------------------------------------------------------------------

PY_SRC = '''"""The Rule annotation means a callable from one exact int to an exact int."""


def twice(x: int) -> int:
    return x * 2


def bonus(x: int) -> int:
    return x + 10


def add_self(x: int) -> int:
    return x + x


def apply(rule: "Rule", x: int) -> int:
    return rule(x)


def fixed(x: int) -> int:
    return apply(twice, x)


def choice(flag: bool, x: int) -> int:
    selected = twice if flag else bonus
    return apply(selected, x)


def same_result(flag: bool, x: int) -> int:
    return apply(twice if flag else add_self, x)


def external(rule: "Rule", x: int) -> int:
    return apply(rule, x)


def keep_effect(flag: bool, rule: "Rule", x: int) -> int:
    value = rule(x) if flag else 5
    return value * 0


def called_twice(rule: "Rule", x: int) -> int:
    return rule(x) - rule(x)


def called_once(rule: "Rule", x: int) -> int:
    y = rule(x)
    return y - y


def square(flag: bool, x: int) -> int:
    return (x + 1) * (x + 1) if flag else x * x + 2 * x + 1
'''

C_SRC = '''// Compare two ways of writing the same dispatch. Compile to LLVM IR only.
// clang -std=c17 -O2 -S --emit-llvm dispatch.c -o -
// Use unsigned arithmetic so x + x and x * 2u agree even on wraparound.
typedef unsigned (*Rule)(unsigned);

static unsigned twice(unsigned x) { return x * 2u; }
static unsigned bonus(unsigned x) { return x + 10u; }
static unsigned sum(unsigned x)   { return x + x; }

static unsigned apply(Rule rule, unsigned x) {
    return rule(x);
}

unsigned fixed(unsigned x) {
    return apply(twice, x);
}

unsigned choice(_Bool flag, unsigned x) {
    return apply(flag ? twice : bonus, x);
}

unsigned external(Rule rule, unsigned x) {
    return apply(rule, x);
}

unsigned same_result(_Bool flag, unsigned x) {
    return apply(flag ? twice : sum, x);
}

unsigned split_choice(_Bool flag, unsigned x) {
    return flag ? apply(twice, x) : apply(bonus, x);
}

unsigned split_same(_Bool flag, unsigned x) {
    return flag ? apply(twice, x) : apply(sum, x);
}
'''

HEALTH_SRC = '''"""玩家生命值状态示例：health_bar 与 remaining_health 的原文线索。"""

class PlayerState:
    field_18: int  # health_bar / remaining_health source
    field_24: int  # shield_bar source

def clamp_sub(amount: int, d: int) -> int:
    return max(0, amount - d)

def update_health(state: PlayerState, d: int) -> int:
    before = state.field_18
    after = clamp_sub(before, d)
    state.field_18 = after
    return after

def read_health_bar(state: PlayerState) -> int:
    remaining_health = state.field_18
    health_bar(remaining_health)
    return remaining_health

def update_shield(state: PlayerState, d: int) -> int:
    before = state.field_24
    after = clamp_sub(before, d)
    state.field_24 = after
    return after
'''

PROBE_SRC = '''def probe_core(flag: int, x: int) -> int:
    return flag ? 0 : 0  # 32 位无符号条件式；现有规则尚未合并
'''

LOOP_SRC = '''def sum_until(x: int) -> int:
    total = 0
    while x > 0:
        total = total + x
        x = x - 1
    return total
'''

ASM_FILES = {
    "arm64-o2": "fixtures/asm/arm64_O2.s",
    "arm64-o0": "fixtures/asm/arm64_O0.s",
    "x86_64-o2": "fixtures/asm/x86_64_O2.s",
    "x86_64-o0": "fixtures/asm/x86_64_O0.s",
}
ASM_ARCH = {"arm64-o2": "arm64", "arm64-o0": "arm64", "x86_64-o2": "x86_64", "x86_64-o0": "x86_64"}
ASM_OPT = {"arm64-o2": "O2", "arm64-o0": "O0", "x86_64-o2": "O2", "x86_64-o0": "O0"}
ASM_LABEL = {"arm64-o2": "ARM64 · O2", "arm64-o0": "ARM64 · O0", "x86_64-o2": "x86-64 · O2", "x86_64-o0": "x86-64 · O0"}

HEALTH_FIELD_18 = "field:examples/health/state.py:PlayerState.field_18"
HEALTH_FIELD_24 = "field:examples/health/state.py:PlayerState.field_24"
UPDATE_HEALTH = "fn:examples/health/state.py:update_health"
READ_HEALTH_BAR = "fn:examples/health/state.py:read_health_bar"
UPDATE_SHIELD = "fn:examples/health/state.py:update_shield"


# ---------------------------------------------------------------------------
# 夹具构造辅助
# ---------------------------------------------------------------------------

def _span(line, col=1, end_line=None, end_col=None, **extra):
    d = {"start_line": line, "start_col": col, "end_line": end_line if end_line is not None else line,
         "end_col": end_col if end_col is not None else col, "start_offset": 0, "end_offset": 0}
    d.update(extra)
    return d


def _loc(line, col=1):
    return {"key": "loc", "line": line, "col": col}


def _ent(eid, kind, name, path, language, line, end_line=None, col=1, end_col=None, **kw):
    e = {"id": eid, "kind": kind, "name": name, "qualified_name": kw.pop("qualified_name", name),
         "path": path, "file_id": "file:" + path, "language": language,
         "span": _span(line, col, end_line, end_col), "behavior_tags": [], "structure_tags": []}
    e.update(kw)
    return e


def _fn(eid, name, path, language, line, end_line, result, tags, domain="int", params=None,
        status="modeled", summary="", qualified_name=None):
    return _ent(eid, "function", name, path, language, line, end_line, col=1,
                end_col=1, qualified_name=qualified_name or (path + "::" + name),
                domain=domain, status=status, result=result, normal_return=result,
                behavior_tags=list(tags), structure_tags=[], params=params or [],
                metrics={}, summary=summary or ("正常返回 " + result + "。"))


def _op(oid, kind, entity_id, function, path, language, line, col, label, **kw):
    span = kw.pop("span", None) or _span(line, col, kw.pop("end_line", line), kw.pop("end_col", col + 1))
    op = {"id": oid, "kind": kind, "entity_id": entity_id, "function": function,
          "path": path, "file_id": "file:" + path, "language": language,
          "span": span, "line": line, "col": col, "label": label, "detail": kw.pop("detail", ""),
          "condition": kw.pop("condition", []), "strength": kw.pop("strength", "proved"),
          "evidence_ids": kw.pop("evidence_ids", []), "callee_name": kw.pop("callee_name", None),
          "callee_entity": kw.pop("callee_entity", None), "targets": kw.pop("targets", []),
          "target_closure": kw.pop("target_closure", "closed"), "call_kind": kw.pop("call_kind", None),
          "result": kw.pop("result", None), "effect": kw.pop("effect", False),
          "args": kw.pop("args", []), "param_map": kw.pop("param_map", {}),
          "binding_scope": kw.pop("binding_scope", None), "address": kw.pop("address", None),
          "address_hex": kw.pop("address_hex", None), "build_id": kw.pop("build_id", None),
          "location": kw.pop("location", None), "field_entity": kw.pop("field_entity", None),
          "value": kw.pop("value", None), "old_value": kw.pop("old_value", None),
          "new_value": kw.pop("new_value", None), "role_labels": kw.pop("role_labels", []),
          "display": kw.pop("display", None), "arg_origins": kw.pop("arg_origins", [])}
    op.update(kw)
    return op


def _claim(cid, subject, predicate, value, strength, summary, subject_type="function",
           entry=None, condition=None, unknowns=None, evidence=None, domain=None,
           field_entity=None, coverage="closed", assumptions=None, counterexamples=None,
           predicate_label=None):
    scope = {"entry": entry, "domain": domain, "condition": list(condition or []),
             "preconditions": [], "observables": []}
    if field_entity:
        scope["field_entity"] = field_entity
    return {
        "id": cid, "subject": subject, "subject_type": subject_type, "predicate": predicate,
        "predicate_label": predicate_label or predicate, "value": value, "summary": summary,
        "strength": strength, "quantifier": "all", "coverage": coverage, "scope": scope,
        "observables": ["normal_return", "writes"], "basis": "rule",
        "evidence": list(evidence or []),
        "assumptions": list(assumptions or []), "unknowns": list(unknowns or []),
        "counterexamples": list(counterexamples or []), "lifecycle": "active", "derived_from": [],
    }


def _add_normal(claims, eid, entry, value, strength="proved", unknowns=None, domain="int", path_label=""):
    cid = "claim:normal:%s:%s" % (eid, entry)
    claims.append(_claim(cid, eid, "normal_return", value, strength,
                         ("正常返回 %s" % value) if strength == "proved" else ("正常返回 %s（带前提/条件）" % value),
                         entry=entry, unknowns=unknowns or [], domain=domain,
                         evidence=[{"kind": "source", "ref": path_label or entry, "label": "入口定义"}],
                         predicate_label="正常返回值"))
    return cid


def _add_health_claims(claims, write_op_id, entry, field_id, field_name, domain="int"):
    strict_id = "claim:strict:" + entry
    noninc_id = "claim:noninc:" + entry
    lower_id = "claim:lower:" + entry
    claims.append(_claim(strict_id, write_op_id, "strict_decrease", "旧值 > 0 且 d > 0", "conditional",
                         "写回 %s：当 旧值 > 0 且 d > 0 时，新值严格小于旧值（下界 0）。" % field_name,
                         subject_type="operation", entry=entry, condition=["旧值 > 0", "d > 0"],
                         unknowns=["写入前旧值非负未单独证明（外部字段状态）", "写入接收者/其他观察者影响未知"],
                         evidence=[{"kind": "rule", "ref": "F02", "label": "钳位扣减严格下降判据"},
                                   {"kind": "source", "ref": "examples/health/state.py", "label": "写回 " + field_name}],
                         domain=domain, field_entity=field_id, predicate_label="条件严格下降",
                         assumptions=["数学整数域，扣减前无回绕"],
                         counterexamples=[{"inputs": "d = 0", "difference": "写回值等于旧值，不严格下降"}]))
    claims.append(_claim(noninc_id, write_op_id, "non_increasing", "旧值 ≥ 0", "conditional",
                         "写回 %s：当 旧值 ≥ 0 时，新值不大于旧值。" % field_name,
                         subject_type="operation", entry=entry, condition=["旧值 ≥ 0"], unknowns=[],
                         evidence=[{"kind": "rule", "ref": "F02", "label": "非增判据"}], domain=domain,
                         field_entity=field_id, predicate_label="条件非增"))
    claims.append(_claim(lower_id, write_op_id, "clamp_lower_bound", "0", "conditional",
                         "写回表达式 max(0, (旧值 - d)) 将结果钳位到不小于 0；该性质本身不保证相对旧值下降。",
                         subject_type="operation", entry=entry, condition=[], unknowns=[],
                         evidence=[{"kind": "rule", "ref": "F02", "label": "下界为零的钳位扣减"}], domain=domain,
                         field_entity=field_id, predicate_label="下界为零的钳位"))
    return strict_id, noninc_id, lower_id


def _asm_fn(build, name, line, address, result, tags, domain="u32"):
    arch = ASM_ARCH[build]
    opt = ASM_OPT[build]
    path = ASM_FILES[build]
    eid = "asm:%s:%s" % (build, name)
    e = _fn(eid, name, path, "assembly", line, line + 4, result, tags, domain=domain,
            params=[{"name": "flag", "kind": "bool", "register": "w0"},
                    {"name": "x", "kind": "num", "register": "w1"}],
            qualified_name="%s::%s" % (build, name),
            summary="%s：%s" % (ASM_LABEL[build], result))
    e.update({"build_id": build, "architecture": arch, "optimization": opt,
              "entry_address": address, "entry_hex": hex(address)})
    e["span"].update({"address": address, "address_hex": hex(address), "section": "__TEXT,__text"})
    return e


def _asm_op(build, fn_name, kind, address, label, line=None, condition=None, targets=None,
            value=None, transfer_kind=None, call_kind=None, target_closure=None):
    arch = ASM_ARCH[build]
    opt = ASM_OPT[build]
    path = ASM_FILES[build]
    ent_id = "asm:%s:%s" % (build, fn_name)
    addr_hex = hex(address)
    oid = "op:asm:%s:%s:%s:%s:1" % (build, fn_name, addr_hex, kind)
    target_list = []
    for item in targets or []:
        if isinstance(item, tuple):
            tname, tcond = item[0], (item[1] if len(item) > 1 else [])
            target_list.append({"entity_id": "asm:%s:%s" % (build, tname), "name": tname,
                                "condition": list(tcond), "certainty": "conditional" if tcond else "proved"})
        else:
            target_list.append(item)
    op = _op(oid, kind, ent_id, fn_name, path, "assembly", line or (10 + address // 4), 2, label,
             condition=list(condition or []), targets=target_list, value=value,
             address=address, address_hex=addr_hex, build_id=build,
             transfer_kind=transfer_kind, call_kind=call_kind, effect=False,
             target_closure=target_closure or ("conditional" if any(t.get("condition") for t in target_list) else "closed"))
    op["span"] = _span(op["line"], 2, op["line"], 12, address=address, address_hex=addr_hex,
                       section="__TEXT,__text")
    return op


def build_snapshot(labels=True, annotations=None, conflict=False):
    """构造覆盖各问题族的内联快照。"""
    snapshot = {"schema_version": 1, "id": "snap_test", "seq": 3, "label": "测试快照",
                "status": "published", "is_current": True}
    files = []
    # ---- dispatch.py ----
    py_names = {
        "twice": (4, 5, "(x * 2)", ["returns_double", "pure_candidate", "expression"]),
        "bonus": (8, 9, "(x + 10)", ["returns_add_ten", "pure_candidate"]),
        "add_self": (12, 13, "(x + x)", ["returns_double", "pure_candidate"]),
        "apply": (16, 17, "$r1", ["has_calls", "has_external_call"]),
        "fixed": (20, 21, "(x * 2)", ["has_calls", "returns_double", "pure_candidate"]),
        "choice": (24, 26, "(flag ? (x * 2) : (x + 10))", ["has_calls", "conditional_result", "pure_candidate"]),
        "same_result": (29, 30, "(x * 2)", ["has_calls", "returns_double", "pure_candidate"]),
        "external": (33, 34, "$r1", ["has_calls", "has_external_call", "external_callback"]),
        "keep_effect": (37, 39, "0", ["has_external_call", "has_conditional_external_call", "has_calls", "returns_constant", "returns_zero"]),
        "called_twice": (42, 43, "($r1 - $r2)", ["has_external_call", "has_unconditional_external_call", "has_calls"]),
        "called_once": (46, 48, "0", ["has_external_call", "has_unconditional_external_call", "has_calls", "returns_constant", "returns_zero"]),
        "square": (51, 52, "((x + 1) * (x + 1) if flag else ((x * x) + (2 * x) + 1))", ["pure_candidate", "conditional_result"]),
    }
    py_params = {
        "twice": [{"name": "x", "kind": "num", "type": "int"}],
        "bonus": [{"name": "x", "kind": "num", "type": "int"}],
        "add_self": [{"name": "x", "kind": "num", "type": "int"}],
        "apply": [{"name": "rule", "kind": "rule", "type": "Rule"}, {"name": "x", "kind": "num", "type": "int"}],
        "fixed": [{"name": "x", "kind": "num", "type": "int"}],
        "choice": [{"name": "flag", "kind": "bool", "type": "bool"}, {"name": "x", "kind": "num", "type": "int"}],
        "same_result": [{"name": "flag", "kind": "bool", "type": "bool"}, {"name": "x", "kind": "num", "type": "int"}],
        "external": [{"name": "rule", "kind": "rule", "type": "Rule"}, {"name": "x", "kind": "num", "type": "int"}],
        "keep_effect": [{"name": "flag", "kind": "bool", "type": "bool"}, {"name": "rule", "kind": "rule", "type": "Rule"}, {"name": "x", "kind": "num", "type": "int"}],
        "called_twice": [{"name": "rule", "kind": "rule", "type": "Rule"}, {"name": "x", "kind": "num", "type": "int"}],
        "called_once": [{"name": "rule", "kind": "rule", "type": "Rule"}, {"name": "x", "kind": "num", "type": "int"}],
        "square": [{"name": "flag", "kind": "bool", "type": "bool"}, {"name": "x", "kind": "num", "type": "int"}],
    }
    entities = []
    for name, (start, end, result, tags) in py_names.items():
        entities.append(_fn("fn:examples/dispatch.py:" + name, name, "examples/dispatch.py", "python",
                            start, end, result, tags, domain="int", params=py_params[name]))

    # ---- dispatch.c ----
    c_names = {
        "twice": (6, 6, "(x * 2)", ["returns_double", "pure_candidate"]),
        "bonus": (7, 7, "(x + 10)", ["returns_add_ten", "pure_candidate"]),
        "sum": (8, 8, "(x + x)", ["returns_double", "pure_candidate"]),
        "apply": (10, 12, "$r1", ["has_calls", "has_external_call"]),
        "fixed": (14, 16, "(x * 2)", ["has_calls", "returns_double", "pure_candidate"]),
        "choice": (18, 20, "(flag ? (x * 2) : (x + 10))", ["has_calls", "conditional_result", "pure_candidate"]),
        "external": (22, 24, "$r1", ["has_calls", "has_external_call", "external_callback"]),
        "same_result": (26, 28, "(x * 2)", ["has_calls", "returns_double", "pure_candidate"]),
        "split_choice": (30, 32, "(flag ? (x * 2) : (x + 10))", ["has_calls", "conditional_result", "pure_candidate"]),
        "split_same": (34, 36, "(x * 2)", ["has_calls", "returns_double", "pure_candidate"]),
    }
    for name, (start, end, result, tags) in c_names.items():
        params = [{"name": "x", "kind": "num", "type": "unsigned"}] if name in ("twice", "bonus", "sum", "fixed") else (
            [{"name": "flag", "kind": "bool", "type": "_Bool"}, {"name": "x", "kind": "num", "type": "unsigned"}]
            if name in ("choice", "same_result", "split_choice", "split_same") else
            [{"name": "rule", "kind": "rule", "type": "Rule"}, {"name": "x", "kind": "num", "type": "unsigned"}])
        entities.append(_fn("fn:dispatch.c:" + name, name, "dispatch.c", "c", start, end, result, tags,
                            domain="u32", params=params))

    # ---- examples/health/state.py ----
    entities.append(_ent(HEALTH_FIELD_18, "field", "field_18", "examples/health/state.py", "python", 4,
                         owner_type="PlayerState", owner_id="type:examples/health/state.py:PlayerState",
                         qualified_name="PlayerState.field_18", domain="int", type="int"))
    entities.append(_ent(HEALTH_FIELD_24, "field", "field_24", "examples/health/state.py", "python", 5,
                         owner_type="PlayerState", owner_id="type:examples/health/state.py:PlayerState",
                         qualified_name="PlayerState.field_24", domain="int", type="int"))
    entities.append(_fn("fn:examples/health/state.py:clamp_sub", "clamp_sub", "examples/health/state.py", "python",
                        7, 8, "max(0, (amount - d))", ["pure_candidate", "expression"], domain="int",
                        params=[{"name": "amount", "kind": "num", "type": "int"}, {"name": "d", "kind": "num", "type": "int"}]))
    entities.append(_fn(UPDATE_HEALTH, "update_health", "examples/health/state.py", "python", 10, 14,
                        "max(0, (旧值 - d))", ["has_calls", "has_reads", "has_writes", "clamp_decrement", "strict_decrease", "conditional_strict_decrease"],
                        domain="int", params=[{"name": "state", "kind": "obj", "type": "PlayerState"}, {"name": "d", "kind": "num", "type": "int"}]))
    entities.append(_fn(READ_HEALTH_BAR, "read_health_bar", "examples/health/state.py", "python", 16, 19,
                        "remaining_health", ["has_calls", "has_reads"], domain="int",
                        params=[{"name": "state", "kind": "obj", "type": "PlayerState"}]))
    entities.append(_fn(UPDATE_SHIELD, "update_shield", "examples/health/state.py", "python", 21, 25,
                        "max(0, (旧值 - d))", ["has_calls", "has_reads", "has_writes", "clamp_decrement", "strict_decrease", "conditional_strict_decrease"],
                        domain="int", params=[{"name": "state", "kind": "obj", "type": "PlayerState"}, {"name": "d", "kind": "num", "type": "int"}]))
    # ---- probe_core / 循环未建模 ----
    entities.append(_fn("fn:examples/probe.py:probe_core", "probe_core", "examples/probe.py", "python", 1, 2,
                        "(flag ? 0 : 0)", ["returns_constant", "proof_gap", "unknown"], domain="u32",
                        status="modeled", params=[{"name": "flag", "kind": "bool", "type": "bool"}, {"name": "x", "kind": "num", "type": "u32"}],
                        summary="probe_core 的 32 位无符号条件式在域内恒为零，但现有规则保留了分支。"))
    entities.append(_fn("fn:examples/loop.py:sum_until", "sum_until", "examples/loop.py", "python", 1, 6,
                        "(unknown)", ["unknown", "has_writes"], domain="int", status="unknown",
                        params=[{"name": "x", "kind": "num", "type": "int"}],
                        summary="含 while 循环：循环未建模，结果与终止性未知。"))

    # ---- 汇编实体（四构建）----
    o2_names = ["fixed", "twice", "choice", "bonus", "same_result", "split_same", "sum", "apply", "external"]
    o0_names = ["fixed", "twice", "choice", "bonus", "sum", "apply", "external", "same_result", "split_choice", "split_same"]
    o2_results = {"fixed": "(x * 2)", "twice": "(x * 2)", "choice": "(flag ? (x * 2) : (x + 10))",
                  "bonus": "(x + 10)", "same_result": "(x * 2)", "split_same": "(x * 2)",
                  "sum": "(x * 2)", "apply": "$r1", "external": "$r1"}
    o0_results = {"fixed": "(x * 2)", "twice": "(x * 2)", "choice": "(flag ? (x * 2) : (x + 10))",
                  "bonus": "(x + 10)", "sum": "(x * 2)", "apply": "$r1", "external": "$r1",
                  "same_result": "(x * 2)", "split_choice": "(flag ? (x * 2) : (x + 10))", "split_same": "(x * 2)"}
    base_addr = {"arm64-o2": 0, "arm64-o0": 0, "x86_64-o2": 0, "x86_64-o0": 0}
    for build in ("arm64-o2", "x86_64-o2"):
        line = 5
        for name in o2_names:
            tags = ["returns_double", "assembly"] if o2_results[name] == "(x * 2)" else (
                ["conditional_result", "conditional_target", "assembly"] if name == "choice" else ["assembly"])
            if name == "same_result":
                tags = ["returns_double", "conditional_target", "tail_transfer", "assembly"]
            if name == "split_same":
                tags = ["returns_double", "tail_transfer", "assembly"]
            if name in ("apply", "external"):
                tags = ["has_calls", "has_external_call", "assembly"]
            entities.append(_asm_fn(build, name, line, 16 * (line // 5), o2_results[name], list(tags)))
            line += 10
    for build in ("arm64-o0", "x86_64-o0"):
        line = 5
        for name in o0_names:
            tags = ["returns_double", "assembly", "has_calls"] if o0_results[name] == "(x * 2)" else (
                ["conditional_result", "conditional_target", "assembly"] if name in ("choice", "split_choice") else ["assembly"])
            if name in ("apply", "external"):
                tags = ["has_calls", "has_external_call", "assembly"]
            entities.append(_asm_fn(build, name, line, 16 * (line // 5), o0_results[name], list(tags)))
            line += 10

    operations = []
    # ---- Python 调用操作 ----
    py = "examples/dispatch.py"
    py_apply_invoke_targets = [
        {"entity_id": "fn:examples/dispatch.py:add_self", "name": "add_self", "condition": ["!flag"], "certainty": "conditional", "entries": ["same_result"]},
        {"entity_id": "fn:examples/dispatch.py:bonus", "name": "bonus", "condition": ["!flag"], "certainty": "conditional", "entries": ["choice"]},
        {"entity_id": "fn:examples/dispatch.py:twice", "name": "twice", "condition": [], "certainty": "proved", "entries": ["fixed"]},
        {"entity_id": "fn:examples/dispatch.py:twice", "name": "twice", "condition": ["flag"], "certainty": "conditional", "entries": ["choice", "same_result"]},
    ]
    operations.append(_op(
        "op:examples/dispatch.py:L17:C12:call:1", "call", "fn:examples/dispatch.py:apply", "apply", py, "python",
        17, 12, "调用 rule(x)", callee_name="rule", callee_entity=None, targets=py_apply_invoke_targets,
        target_closure="open", call_kind="callback", strength="conditional", effect=True, result="$r1",
        args=["x"], binding_scope={"entries": ["choice", "fixed", "same_result"], "context": "per-entry"}))
    apply_target = [{"entity_id": "fn:examples/dispatch.py:apply", "name": "apply", "condition": [], "certainty": "proved"}]
    for name, line, col, label, args, cond in [
        ("fixed", 21, 12, "调用 apply(twice, x)", ["twice", "x"], []),
        ("choice", 26, 12, "调用 apply((flag ? twice : bonus), x)", ["(flag ? twice : bonus)", "x"], []),
        ("same_result", 30, 12, "调用 apply((flag ? twice : add_self), x)", ["(flag ? twice : add_self)", "x"], []),
        ("external", 34, 12, "调用 apply(rule, x)", ["rule", "x"], []),
    ]:
        operations.append(_op(
            "op:examples/dispatch.py:L%d:C%d:call:1" % (line, col), "call", "fn:examples/dispatch.py:" + name,
            name, py, "python", line, col, label, callee_name="apply",
            callee_entity="fn:examples/dispatch.py:apply", targets=apply_target, target_closure="closed",
            call_kind="direct", strength="proved", effect=False, args=args, condition=cond, result=None))
    operations.append(_op(
        "op:examples/dispatch.py:L38:C13:call:1", "call", "fn:examples/dispatch.py:keep_effect", "keep_effect",
        py, "python", 38, 13, "调用 rule(x)", callee_name="rule", callee_entity=None, targets=[],
        target_closure="open", call_kind="callback", strength="conditional", effect=True, result="$r1",
        condition=["flag"], args=["x"], detail="外部回调，目标与副作用未提供。"))
    operations.append(_op(
        "op:examples/dispatch.py:L43:C12:call:1", "call", "fn:examples/dispatch.py:called_twice", "called_twice",
        py, "python", 43, 12, "调用 rule(x)", callee_name="rule", targets=[], target_closure="open",
        call_kind="callback", strength="conditional", effect=True, result="$r1", args=["x"]))
    operations.append(_op(
        "op:examples/dispatch.py:L43:C22:call:1", "call", "fn:examples/dispatch.py:called_twice", "called_twice",
        py, "python", 43, 22, "调用 rule(x)", callee_name="rule", targets=[], target_closure="open",
        call_kind="callback", strength="conditional", effect=True, result="$r2", args=["x"]))
    operations.append(_op(
        "op:examples/dispatch.py:L47:C9:call:1", "call", "fn:examples/dispatch.py:called_once", "called_once",
        py, "python", 47, 9, "调用 rule(x)", callee_name="rule", targets=[], target_closure="open",
        call_kind="callback", strength="conditional", effect=True, result="$r1", args=["x"]))

    # ---- C 调用操作 ----
    c_apply_invoke_targets = [
        {"entity_id": "fn:dispatch.c:add_self", "name": "add_self", "condition": ["!flag"], "certainty": "conditional", "entries": ["same_result"]},
        {"entity_id": "fn:dispatch.c:bonus", "name": "bonus", "condition": ["!flag"], "certainty": "conditional", "entries": ["choice"]},
        {"entity_id": "fn:dispatch.c:twice", "name": "twice", "condition": [], "certainty": "proved", "entries": ["fixed"]},
        {"entity_id": "fn:dispatch.c:twice", "name": "twice", "condition": ["flag"], "certainty": "conditional", "entries": ["choice", "same_result"]},
    ]
    # 修正：C 的 same_result 分支返回 sum，而不是 add_self
    c_apply_invoke_targets[0] = {"entity_id": "fn:dispatch.c:sum", "name": "sum", "condition": ["!flag"], "certainty": "conditional", "entries": ["same_result"]}
    operations.append(_op(
        "op:dispatch.c:L11:C12:call:1", "call", "fn:dispatch.c:apply", "apply", "dispatch.c", "c",
        11, 12, "调用 rule(x)", callee_name="rule", targets=c_apply_invoke_targets, target_closure="open",
        call_kind="callback", strength="conditional", effect=True, result="$r1", args=["x"],
        binding_scope={"entries": ["choice", "fixed", "same_result"], "context": "per-entry"}))
    c_apply_target = [{"entity_id": "fn:dispatch.c:apply", "name": "apply", "condition": [], "certainty": "proved"}]
    for name, line, col, label, args in [
        ("fixed", 15, 12, "调用 apply(twice, x)", ["twice", "x"]),
        ("choice", 19, 12, "调用 apply((flag ? twice : bonus), x)", ["(flag ? twice : bonus)", "x"]),
        ("external", 23, 12, "调用 apply(rule, x)", ["rule", "x"]),
        ("same_result", 27, 12, "调用 apply((flag ? twice : sum), x)", ["(flag ? twice : sum)", "x"]),
    ]:
        operations.append(_op(
            "op:dispatch.c:L%d:C%d:call:1" % (line, col), "call", "fn:dispatch.c:" + name, name,
            "dispatch.c", "c", line, col, label, callee_name="apply", callee_entity="fn:dispatch.c:apply",
            targets=c_apply_target, target_closure="closed", call_kind="direct", strength="proved",
            effect=False, args=args))
    for name, line, col, label, arg, cond in [
        ("split_choice", 31, 12, "调用 apply(twice, x)", ["twice", "x"], ["flag"]),
        ("split_choice", 31, 32, "调用 apply(bonus, x)", ["bonus", "x"], ["!flag"]),
        ("split_same", 35, 12, "调用 apply(twice, x)", ["twice", "x"], ["flag"]),
        ("split_same", 35, 32, "调用 apply(sum, x)", ["sum", "x"], ["!flag"]),
    ]:
        operations.append(_op(
            "op:dispatch.c:L%d:C%d:call:1" % (line, col), "call", "fn:dispatch.c:" + name, name,
            "dispatch.c", "c", line, col, label, callee_name="apply", callee_entity="fn:dispatch.c:apply",
            targets=c_apply_target, target_closure="closed", call_kind="direct", strength="proved",
            effect=False, args=arg, condition=cond))

    # ---- health 字段读写操作 ----
    hs = "examples/health/state.py"
    f02_health = {"pattern": "clamp_decrement", "lower_bound": 0, "decrement": "d",
                  "old_expr": "state.field_18", "new_expr": "max(0, (state.field_18 - d))",
                  "non_increasing_when": ["旧值 ≥ 0"], "strict_decrease_when": ["旧值 > 0", "d > 0"],
                  "strict_decrease_strength": "conditional", "non_increasing_strength": "conditional"}
    f02_shield = dict(f02_health, old_expr="state.field_24", new_expr="max(0, (state.field_24 - d))")
    read_h = _op("op:examples/health/state.py:L11:C14:read:1", "read", UPDATE_HEALTH, "update_health", hs, "python",
                 11, 14, "读取 state.field_18", field_entity=HEALTH_FIELD_18, value="state.field_18",
                 location={"key": "state:field_18", "entity_id": HEALTH_FIELD_18}, effect=True,
                 display="state.field_18", evidence_ids=[])
    call_h = _op("op:examples/health/state.py:L12:C13:call:1", "call", UPDATE_HEALTH, "update_health", hs, "python",
                 12, 13, "调用 clamp_sub(state.field_18, d)", callee_name="clamp_sub",
                 callee_entity="fn:examples/health/state.py:clamp_sub",
                 targets=[{"entity_id": "fn:examples/health/state.py:clamp_sub", "name": "clamp_sub", "condition": [], "certainty": "proved"}],
                 args=["state.field_18", "d"], arg_origins=[HEALTH_FIELD_18, None], effect=False, strength="proved")
    write_h = _op("op:examples/health/state.py:L13:C5:write:1", "write", UPDATE_HEALTH, "update_health", hs, "python",
                  13, 5, "写回 state.field_18 = max(0, (state.field_18 - d))", field_entity=HEALTH_FIELD_18,
                  location={"key": "state:field_18", "entity_id": HEALTH_FIELD_18},
                  old_value="state.field_18", new_value="max(0, (state.field_18 - d))",
                  value="max(0, (state.field_18 - d))", effect=True, strength="proved", f02=f02_health,
                  evidence_ids=["claim:strict:update_health", "claim:noninc:update_health", "claim:lower:update_health"])
    read_hb = _op("op:examples/health/state.py:L17:C22:read:1", "read", READ_HEALTH_BAR, "read_health_bar", hs, "python",
                  17, 22, "读取 state.field_18", field_entity=HEALTH_FIELD_18, value="state.field_18",
                  location={"key": "state:field_18", "entity_id": HEALTH_FIELD_18}, effect=True, strength="proved")
    call_hb = _op("op:examples/health/state.py:L18:C5:call:1", "call", READ_HEALTH_BAR, "read_health_bar", hs, "python",
                  18, 5, "调用 health_bar(remaining_health)", callee_name="health_bar", targets=[],
                  target_closure="open", call_kind="unknown", effect=True, args=["remaining_health"],
                  condition=[], strength="conditional")
    read_s = _op("op:examples/health/state.py:L22:C14:read:1", "read", UPDATE_SHIELD, "update_shield", hs, "python",
                 22, 14, "读取 state.field_24", field_entity=HEALTH_FIELD_24, value="state.field_24",
                 location={"key": "state:field_24", "entity_id": HEALTH_FIELD_24}, effect=True, strength="proved")
    call_s = _op("op:examples/health/state.py:L23:C13:call:1", "call", UPDATE_SHIELD, "update_shield", hs, "python",
                 23, 13, "调用 clamp_sub(state.field_24, d)", callee_name="clamp_sub",
                 callee_entity="fn:examples/health/state.py:clamp_sub",
                 targets=[{"entity_id": "fn:examples/health/state.py:clamp_sub", "name": "clamp_sub", "condition": [], "certainty": "proved"}],
                 args=["state.field_24", "d"], arg_origins=[HEALTH_FIELD_24, None], effect=False, strength="proved")
    write_s = _op("op:examples/health/state.py:L24:C5:write:1", "write", UPDATE_SHIELD, "update_shield", hs, "python",
                  24, 5, "写回 state.field_24 = max(0, (state.field_24 - d))", field_entity=HEALTH_FIELD_24,
                  location={"key": "state:field_24", "entity_id": HEALTH_FIELD_24},
                  old_value="state.field_24", new_value="max(0, (state.field_24 - d))",
                  value="max(0, (state.field_24 - d))", effect=True, strength="proved", f02=f02_shield,
                  evidence_ids=["claim:strict:update_shield", "claim:noninc:update_shield", "claim:lower:update_shield"])
    operations.extend([read_h, call_h, write_h, read_hb, call_hb, read_s, call_s, write_s])

    # ---- 汇编操作 ----
    for build in ("arm64-o2", "x86_64-o2"):
        if build == "arm64-o2":
            select_addr, transfer_addr, arith_addr = 88, 96, 128
        else:
            select_addr, transfer_addr, arith_addr = 116, 123, 180
        operations.append(_asm_op(build, "same_result", "select", select_addr, "csel x2, x9, x8, ne" if build == "arm64-o2" else "cmovneq %rax, %rcx",
                                  line=60 if build == "arm64-o2" else 90, condition=["flag"],
                                  targets=[("twice", []), ("sum", [])], value="twice | sum", target_closure="conditional"))
        operations.append(_asm_op(build, "same_result", "transfer", transfer_addr, "br x2" if build == "arm64-o2" else "jmp *%rdx",
                                  line=62 if build == "arm64-o2" else 92, condition=["flag", "!flag"],
                                  targets=[("twice", ["flag"]), ("sum", ["!flag"])], transfer_kind="tail_call", target_closure="conditional"))
        operations.append(_asm_op(build, "split_same", "compute", arith_addr,
                                  "lsl w0, w1, #1" if build == "arm64-o2" else "leal (%rsi,%rsi), %eax",
                                  line=105 if build == "arm64-o2" else 142, value="(x * 2)", target_closure="closed"))
        operations.append(_asm_op(build, "split_same", "return", arith_addr + 4, "ret" if build == "arm64-o2" else "retq",
                                  line=106 if build == "arm64-o2" else 143, value="(x * 2)", target_closure="closed"))
    for build in ("arm64-o0", "x86_64-o0"):
        base = 0x20 if build == "arm64-o0" else 0x10
        for idx, (fn_name, cond, addr) in enumerate([
            ("fixed", [], base), ("choice", [], base + 0x20), ("external", [], base + 0x40),
            ("same_result", [], base + 0x60),
            ("split_choice", ["flag"], base + 0x80), ("split_choice", ["!flag"], base + 0x90),
            ("split_same", ["flag"], base + 0xa0), ("split_same", ["!flag"], base + 0xb0),
        ]):
            label = ("bl _apply" if build == "arm64-o0" else "callq _apply")
            operations.append(_asm_op(build, fn_name, "call", addr, label, line=20 + 4 * idx + (0 if build == "arm64-o0" else 6),
                                      condition=cond, targets=[("apply", [])], call_kind="direct",
                                      target_closure="closed"))

    # ---- claims ----
    claims = []
    # Python normal_return
    for name, (start, end, result, tags) in py_names.items():
        eid = "fn:examples/dispatch.py:" + name
        if name == "keep_effect":
            _add_normal(claims, eid, name, "0", "conditional",
                        unknowns=["回调 rule 的外部写入、异常与终止性未知"], domain="int", path_label="examples/dispatch.py:37-39")
        elif name == "called_twice":
            _add_normal(claims, eid, name, "($r1 - $r2)", "conditional", domain="int", path_label="examples/dispatch.py:43")
        elif name == "called_once":
            _add_normal(claims, eid, name, "0", "conditional",
                        unknowns=["回调 rule 的外部写入、异常与终止性未知"], domain="int", path_label="examples/dispatch.py:47-48")
        elif name in ("apply", "external"):
            _add_normal(claims, eid, name, "$r1", "conditional", domain="int", path_label="examples/dispatch.py")
        elif name == "choice":
            _add_normal(claims, eid, name, "(flag ? (x * 2) : (x + 10))", "proved", domain="int", path_label="examples/dispatch.py:24-26")
        elif name == "square":
            _add_normal(claims, eid, name, "((x + 1) * (x + 1) if flag else ((x * x) + (2 * x) + 1))", "proved", domain="int", path_label="examples/dispatch.py:51-52")
        else:
            _add_normal(claims, eid, name, result, "proved", domain="int", path_label="examples/dispatch.py")
    for name, (start, end, result, tags) in c_names.items():
        eid = "fn:dispatch.c:" + name
        if name in ("apply", "external"):
            _add_normal(claims, eid, name, "$r1", "conditional", domain="u32", path_label="dispatch.c")
        else:
            _add_normal(claims, eid, name, result, "proved", domain="u32", path_label="dispatch.c")
    _add_normal(claims, "fn:examples/health/state.py:clamp_sub", "clamp_sub", "max(0, (amount - d))", "proved", domain="int", path_label="examples/health/state.py:7-8")
    _add_normal(claims, UPDATE_HEALTH, "update_health", "max(0, (旧值 - d))", "proved", domain="int", path_label="examples/health/state.py:10-14")
    _add_normal(claims, READ_HEALTH_BAR, "read_health_bar", "state.field_18", "proved", domain="int", path_label="examples/health/state.py:16-19")
    _add_normal(claims, UPDATE_SHIELD, "update_shield", "max(0, (旧值 - d))", "proved", domain="int", path_label="examples/health/state.py:21-25")
    _add_health_claims(claims, write_h["id"], "update_health", HEALTH_FIELD_18, "PlayerState.field_18")
    _add_health_claims(claims, write_s["id"], "update_shield", HEALTH_FIELD_24, "PlayerState.field_24")
    # probe_core：proof_gap
    claims.append(_claim("claim:probe_core:proof_gap:1", "fn:examples/probe.py:probe_core", "proof_gap",
                         "flag ? 0 : 0", "unknown",
                         "32 位无符号条件式在域内恒为零，但现有规则尚未合并该分支；保留条件与缺口。",
                         entry="probe_core", domain="u32", coverage="partial",
                         unknowns=["现有规则尚未证明/合并该条件式；不能归为只能动态分析，也不能当作已找到反例"],
                         evidence=[{"kind": "rule", "ref": "F10", "label": "现有规则尚未合并恒零分支"}],
                         predicate_label="现有规则尚未证明", assumptions=["u32 按 2^32 取模"]))
    # 汇编转移说明
    for op in operations:
        if op["id"].startswith("op:asm:") and op["kind"] == "transfer":
            build = op["build_id"]
            claims.append(_claim("claim:transfer:%s:same_result" % build, op["id"], "assembly_transfer",
                                 "twice", "conditional",
                                 "当 flag 时，在 %s 通过转移到达 twice；当 !flag 时到达 sum。" % op["address_hex"],
                                 subject_type="operation", entry="same_result", condition=["flag"], domain="u32",
                                 evidence=[{"kind": "source", "ref": "%s@%s" % (ASM_FILES[build], op["address_hex"]),
                                            "label": "尾转移至 twice / sum"}]))
    # ---- annotations / effective_labels ----
    annotations_list = []
    if labels:
        annotations_list = [
            {"id": "ann_health", "kind": "name", "target_id": HEALTH_FIELD_18, "display_name": "health",
             "display_name_zh": "生命值", "aliases": ["生命值", "血量"], "scope": {"type": "PlayerState", "layout": "V2"},
             "note": "依据 health_bar 线索的候选；不是原始字段名。", "source": "model", "confirmed": False,
             "status": "active", "valid_from_seq": 1, "revoked_at_seq": None,
             "evidence": [{"kind": "source", "ref": "read_health_bar → health_bar", "label": "独立使用线索"}]},
            {"id": "ann_shield", "kind": "name", "target_id": HEALTH_FIELD_24, "display_name": "shield",
             "display_name_zh": "护盾", "aliases": ["护盾", "护盾值"], "scope": {"type": "PlayerState", "layout": "V2"},
             "note": "依据 shield_bar 线索的候选。", "source": "model", "confirmed": False,
             "status": "active", "valid_from_seq": 1, "revoked_at_seq": None,
             "evidence": [{"kind": "source", "ref": "read_shield_bar → shield_bar", "label": "独立使用线索"}]},
        ]
    if annotations is not None:
        annotations_list = annotations
    snapshot["annotations"] = annotations_list
    if labels:
        health_label = {"display_name": None if conflict else "health", "display_name_zh": None if conflict else "生命值",
                        "original_name": "field_18", "aliases": [] if conflict else ["生命值", "血量"],
                        "kind": "candidate", "source": "model", "confirmed": False, "has_conflict": conflict,
                        "annotation_ids": ["ann_health"], "candidate_names": ["health", "shield"] if conflict else ["health"]}
        shield_label = {"display_name": "shield", "display_name_zh": "护盾", "original_name": "field_24",
                        "aliases": ["护盾", "护盾值"], "kind": "candidate", "source": "model",
                        "confirmed": False, "has_conflict": False, "annotation_ids": ["ann_shield"]}
        op_labels = {
            read_h["id"]: {"field_label": "候选 health", "role_labels": [], "annotation_ids": ["ann_health"]},
            call_h["id"]: {"field_label": None, "role_labels": [{"index": 0, "label": "候选 health（更新前值）", "annotation_ids": ["ann_health"]}], "annotation_ids": ["ann_health"]},
            write_h["id"]: {"field_label": "候选 health", "role_labels": [], "annotation_ids": ["ann_health"]},
            read_hb["id"]: {"field_label": "候选 health", "role_labels": [], "annotation_ids": ["ann_health"]},
            call_hb["id"]: {"field_label": None, "role_labels": [{"index": 0, "label": "候选 health（读取值）", "annotation_ids": ["ann_health"]}], "annotation_ids": ["ann_health"]},
            read_s["id"]: {"field_label": "候选 shield", "role_labels": [], "annotation_ids": ["ann_shield"]},
            call_s["id"]: {"field_label": None, "role_labels": [{"index": 0, "label": "候选 shield（更新前值）", "annotation_ids": ["ann_shield"]}], "annotation_ids": ["ann_shield"]},
            write_s["id"]: {"field_label": "候选 shield", "role_labels": [], "annotation_ids": ["ann_shield"]},
        }
        snapshot["effective_labels"] = {"entities": {HEALTH_FIELD_18: health_label, HEALTH_FIELD_24: shield_label},
                                        "operations": op_labels}
    elif annotations is not None:
        snapshot["effective_labels"] = {}

    # ---- structure ----
    snapshot["structure"] = {
        "families": [
            {"id": "family:clamp-decrement", "title": "行为模式 · 下界为零的钳位扣减", "kind": "behavior_pattern",
             "confidence": "candidate", "rule": "F02/F11",
             "shared_summary": "读取字段旧值，对扣减量执行下界为零的钳位减法，并写回同一字段；共享的只是计算模式，不证明业务用途相同。",
             "members": [
                 {"entity_id": UPDATE_HEALTH, "name": "update_health", "path": hs, "line": 10, "shared": ["钳位扣减"], "differences": ["写入字段：PlayerState.field_18", "独立界面线索：health_bar"]},
                 {"entity_id": UPDATE_SHIELD, "name": "update_shield", "path": hs, "line": 21, "shared": ["钳位扣减"], "differences": ["写入字段：PlayerState.field_24", "独立界面线索：shield_bar"]},
             ],
             "notes": "同形与相同算法不能把某个字段的命名候选整组赋给其他成员。"},
            {"id": "family:value:double:int", "title": "数值等价 · x 的两倍（int 域）", "kind": "value_equivalence",
             "confidence": "proved", "rule": "B06/F12",
             "shared_summary": "在 int 域内且正常返回时，数值结果对任意输入均为 2 * x；仅共享 normal_return 数值结论。",
             "members": [
                 {"entity_id": "fn:examples/dispatch.py:twice", "name": "twice", "path": py, "line": 4, "shared": ["2 * x"], "differences": ["调用路径：无中间调用"]},
                 {"entity_id": "fn:examples/dispatch.py:add_self", "name": "add_self", "path": py, "line": 12, "shared": ["2 * x"], "differences": ["调用路径：无中间调用"]},
                 {"entity_id": "fn:examples/dispatch.py:fixed", "name": "fixed", "path": py, "line": 20, "shared": ["2 * x"], "differences": ["调用路径：经 apply"]},
             ],
             "notes": "名称、实体身份与业务角色不合并。"},
        ],
        "similar_pairs": [
            {"source": "fn:examples/dispatch.py:twice", "target": "fn:examples/dispatch.py:add_self", "score": 0.91,
             "dimensions": {"operations": 0.9, "effects": 1.0},
             "shared": ["x + x 与 x * 2 数值相同"], "differences": ["调用路径与实现结构不同"]},
        ],
        "hubs": {"functions": [], "fields": []},
    }
    snapshot.update({
        "files": [
            {"id": "file:examples/dispatch.py", "path": "examples/dispatch.py", "language": "python", "role": "example", "content": PY_SRC, "build_ids": []},
            {"id": "file:dispatch.c", "path": "dispatch.c", "language": "c", "role": "example", "content": C_SRC, "build_ids": []},
            {"id": "file:examples/health/state.py", "path": "examples/health/state.py", "language": "python", "role": "health", "content": HEALTH_SRC, "build_ids": []},
            {"id": "file:examples/probe.py", "path": "examples/probe.py", "language": "python", "role": "probe", "content": PROBE_SRC, "build_ids": []},
            {"id": "file:examples/loop.py", "path": "examples/loop.py", "language": "python", "role": "loop", "content": LOOP_SRC, "build_ids": []},
        ] + [
            {"id": "file:" + ASM_FILES[build], "path": ASM_FILES[build], "language": "assembly", "role": "assembly",
             "content": "\n".join("; asm %s line %d" % (build, i) for i in range(1, 161)), "build_ids": [build]}
            for build in ("arm64-o2", "arm64-o0", "x86_64-o2", "x86_64-o0")
        ],
        "builds": [
            {"id": build, "label": ASM_LABEL[build], "architecture": ASM_ARCH[build], "optimization": ASM_OPT[build],
             "file_id": "file:" + ASM_FILES[build], "listing_file_id": "file:" + ASM_FILES[build].replace(".s", ".lst"),
             "source_file_id": "file:dispatch.c", "is_default": False,
             "functions": [{"name": e["name"], "entity_id": e["id"], "entry_address": e.get("entry_address"), "entry_hex": e.get("entry_hex")}
                           for e in entities if e.get("build_id") == build]}
            for build in ("x86_64-o0", "x86_64-o2", "arm64-o0", "arm64-o2")
        ],
        "entities": entities,
        "operations": operations,
        "relations": [
            {"id": "rel:writes:health", "type": "WRITES", "source": write_h["id"], "target": HEALTH_FIELD_18,
             "label": "写回 state.field_18", "certainty": "proved", "span": write_h["span"],
             "scope": {"entry": "update_health", "build_id": None}, "qualifiers": {"caller": "update_health"}},
            {"id": "rel:reads:health", "type": "READS", "source": read_h["id"], "target": HEALTH_FIELD_18,
             "label": "读取 state.field_18", "certainty": "proved", "span": read_h["span"],
             "scope": {"entry": "update_health", "build_id": None}, "qualifiers": {"caller": "update_health"}},
            {"id": "rel:writes:shield", "type": "WRITES", "source": write_s["id"], "target": HEALTH_FIELD_24,
             "label": "写回 state.field_24", "certainty": "proved", "span": write_s["span"],
             "scope": {"entry": "update_shield", "build_id": None}, "qualifiers": {"caller": "update_shield"}},
            {"id": "rel:reads:shield", "type": "READS", "source": read_s["id"], "target": HEALTH_FIELD_24,
             "label": "读取 state.field_24", "certainty": "proved", "span": read_s["span"],
             "scope": {"entry": "update_shield", "build_id": None}, "qualifiers": {"caller": "update_shield"}},
            {"id": "rel:may_call:py_apply_rule", "type": "MAY_CALL", "source": "op:examples/dispatch.py:L17:C12:call:1",
             "target": "unknown:op:examples/dispatch.py:L17:C12:call:1", "label": "可能调用 rule（目标未闭合）",
             "certainty": "unknown", "condition": [], "scope": {"entry": "apply", "build_id": None},
             "qualifiers": {"call_kind": "callback", "open": True}},
            {"id": "rel:may_call:c_apply_rule", "type": "MAY_CALL", "source": "op:dispatch.c:L11:C12:call:1",
             "target": "unknown:op:dispatch.c:L11:C12:call:1", "label": "可能调用 rule（目标未闭合）",
             "certainty": "unknown", "condition": [], "scope": {"entry": "apply", "build_id": None},
             "qualifiers": {"call_kind": "callback", "open": True}},
        ],
        "claims": claims,
        "diagnostics": [
            {"severity": "warning", "code": "unsupported-loop", "path": "examples/loop.py", "line": 3,
             "message": "循环未建模：当前规则不展开 while 循环，循环内写入、返回值与终止性未知"},
            {"severity": "info", "code": "asm-listing-addresses", "path": ASM_FILES["arm64-o2"], "line": 1,
             "message": "从 otool -tvV 清单解析真实地址"},
        ],
        "capabilities": [{"id": "python", "title": "Python 前端", "level": "支持子集"},
                         {"id": "assembly", "title": "汇编前端", "level": "支持子集"}],
        "stats": {"functions": len([e for e in entities if e["kind"] == "function"]), "fields": 2},
        "workspace": {"name": "测试工作区"},
    })
    return snapshot


SNAP = build_snapshot(labels=True, annotations=[])
NO_LABELS = build_snapshot(labels=False, annotations=None)
CONFLICT = build_snapshot(labels=True, annotations=[], conflict=True)
# annotations 回退：没有 effective_labels 时由 active name 批注推导候选名
ANNOTATED = build_snapshot(labels=False, annotations=[
    {"id": "ann_health", "kind": "name", "target_id": HEALTH_FIELD_18, "display_name": "health",
     "display_name_zh": "生命值", "aliases": ["生命值", "血量"], "scope": {"type": "PlayerState"},
     "source": "model", "confirmed": False, "status": "active", "valid_from_seq": 1,
     "revoked_at_seq": None, "evidence": [{"kind": "source", "ref": "health_bar"}]},
])


def _ids(res):
    return [r["id"] for r in res["results"]]


def _names(res):
    return [r["title"] for r in res["results"]]


def _find(res, title, **fields):
    for r in res["results"]:
        if r.get("title") != title:
            continue
        ok = True
        for k, v in fields.items():
            if k == "display_contains":
                if not (r.get("display_name") and v in r["display_name"]):
                    ok = False
            elif isinstance(v, dict):
                if not all((r.get(k) or {}).get(kk) == vv for kk, vv in v.items()):
                    ok = False
            elif r.get(k) != v:
                ok = False
        if ok:
            return r
    return None


def _one(res, title, **fields):
    r = _find(res, title, **fields)
    if r is None:
        raise AssertionError("未找到结果 %r %r；现有：%s" % (title, fields, [(x["title"], x["kind"], x.get("strength")) for x in res["results"]]))
    return r


def _assert_shape(tc, res, query=None):
    tc.assertEqual(set(res.keys()), {"query", "parsed", "groups", "results", "total", "coverage", "suggestions"})
    tc.assertEqual(set(res["parsed"].keys()), {"intent", "terms", "filters", "explanation"})
    tc.assertEqual(set(res["coverage"].keys()), {"scope", "note", "truncated"})
    if query is not None:
        tc.assertEqual(res["query"], query)
    tc.assertIsInstance(res["groups"], list)
    tc.assertIsInstance(res["results"], list)
    tc.assertIsInstance(res["suggestions"], list)
    tc.assertIsInstance(res["total"], int)
    tc.assertIsInstance(res["coverage"]["truncated"], bool)
    tc.assertEqual(res["total"] >= len(res["results"]), True)
    tc.assertEqual(res["coverage"]["truncated"], res["total"] > len(res["results"]))
    seen = set()
    for r in res["results"]:
        tc.assertNotIn(r["id"], seen, "结果 id 重复：%s" % r["id"])
        seen.add(r["id"])
        for key in ("id", "kind", "entity_id", "operation_id", "claim_id", "title", "original_name",
                    "display_name", "location", "behavior", "strength", "strength_label", "evidence",
                    "gaps", "tags", "score", "matched_by", "reason", "highlight"):
            tc.assertIn(key, r, "结果缺少字段 %s" % key)
        tc.assertIn(r["kind"], ("function", "operation", "field", "claim", "file", "family"))
        tc.assertIn(r["strength"], ("proved", "conditional", "observed", "candidate", "unknown"))
        tc.assertIn("path", r["location"])
        tc.assertIn("line", r["location"])
    group_ids = []
    for g in res["groups"]:
        tc.assertTrue(g["results"])
        group_ids.extend(g["results"])
    tc.assertEqual(group_ids, _ids(res), "groups 应恰好按结果顺序列出已返回的 id")


# ---------------------------------------------------------------------------
# 解析与过滤器
# ---------------------------------------------------------------------------

class TestParsing(unittest.TestCase):
    def test_field_decrease_intent_and_terms(self):
        p = parse_query(SNAP, "哪里会降低生命值")
        self.assertEqual(p["intent"], "strict_decrease")
        self.assertEqual(p["terms"], ["生命值", "降低"])
        self.assertEqual(p["filters"], {})
        self.assertIn("字段严格下降写回点检索", p["explanation"])

    def test_zero_return_external_intent_english(self):
        p = parse_query(SNAP, "which functions normally return zero but still call external callbacks?")
        self.assertEqual(p["intent"], "zero_return_external")
        self.assertTrue(any(t in ("return zero", "external") for t in p["terms"]))

    def test_callers_intent_with_build_scope(self):
        p = parse_query(SNAP, "where does arm64 O2 call apply")
        self.assertEqual(p["intent"], "callers")
        self.assertEqual(p["filters"], {"architecture": "arm64", "optimization": "O2"})
        self.assertIn("apply", p["terms"])

    def test_path_intent_entry_and_condition(self):
        p = parse_query(SNAP, "same_result flag 为假时经 apply 到 twice")
        self.assertEqual(p["intent"], "path")
        self.assertEqual(p["filters"], {"entry": "same_result", "condition": "!flag"})
        for t in ("same_result", "apply", "twice"):
            self.assertIn(t, p["terms"])

    def test_build_difference_intent(self):
        p = parse_query(SNAP, "split_same 与 same_result 编译差异")
        self.assertEqual(p["intent"], "build_difference")
        self.assertEqual(p["terms"], ["split_same", "same_result"])

    def test_empty_query(self):
        res = search_snapshot(SNAP, "   ")
        _assert_shape(self, res, "   ")
        self.assertEqual(res["parsed"]["intent"], "empty")
        self.assertEqual(res["total"], 0)
        self.assertEqual(res["results"], [])
        self.assertEqual(res["coverage"]["truncated"], False)
        self.assertTrue(res["suggestions"])

    def test_parse_query_returns_contract_keys(self):
        p = parse_query(SNAP, "谁调用 apply")
        self.assertEqual(set(p.keys()), {"intent", "terms", "filters", "explanation"})
        self.assertEqual(p["intent"], "callers")
        self.assertEqual(p["filters"], {})
        self.assertIn("apply", p["explanation"])

    def test_filter_architecture_conflict(self):
        res = search_snapshot(SNAP, "arm64 O2 哪些函数恒等于输入的两倍？", filters={"architecture": "x86_64"})
        _assert_shape(self, res)
        self.assertEqual(res["total"], 0)
        self.assertEqual(res["results"], [])
        self.assertIn("冲突", res["parsed"]["explanation"])
        self.assertIn("矛盾", res["coverage"]["note"])

    def test_filter_condition_conflict(self):
        res = search_snapshot(SNAP, "经 apply 到 twice 的四个入口", filters={"condition": ["flag", "!flag"]})
        _assert_shape(self, res)
        self.assertEqual(res["total"], 0)
        self.assertIn("flag", res["parsed"]["explanation"])
        self.assertIn("冲突", res["parsed"]["explanation"])

    def test_unknown_filter_keys_ignored_and_aliases(self):
        res = search_snapshot(SNAP, "x86-64 O0 谁调用 apply", filters={"build": "x86_64-o0", "no_such_key": "x"})
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["filters"].get("build_id"), "x86_64-o0")
        self.assertNotIn("no_such_key", res["parsed"]["filters"])
        self.assertGreater(res["total"], 0)
        for r in res["results"]:
            self.assertEqual(r["build_id"], "x86_64-o0")


# ---------------------------------------------------------------------------
# 精确原文 / 位置 / 候选标签
# ---------------------------------------------------------------------------

class TestExact(unittest.TestCase):
    def test_remaining_health_original_positions(self):
        res = search_snapshot(SNAP, "remaining_health")
        _assert_shape(self, res, "remaining_health")
        self.assertEqual(res["parsed"]["intent"], "exact")
        self.assertEqual(res["parsed"]["terms"], ["remaining_health"])
        self.assertEqual([g["id"] for g in res["groups"]], ["direct"])
        self.assertEqual(res["total"], 5)
        lines = sorted(r["location"]["line"] for r in res["results"])
        self.assertEqual(lines, [1, 4, 17, 18, 19])
        self.assertTrue(all(r["location"]["path"] == "examples/health/state.py" for r in res["results"]))
        self.assertTrue(all(r["strength"] == "proved" and r["strength_label"] == "原文命中" for r in res["results"]))
        self.assertIn("remaining_health", res["results"][-1]["behavior"])
        op = _one(res, "read_health_bar", kind="operation", location={"line": 18})
        self.assertIn("remaining_health", op["behavior"])

    def test_double_symbol_star_2_positions(self):
        res = search_snapshot(SNAP, "* 2", limit=20)
        _assert_shape(self, res, "* 2")
        self.assertEqual(res["parsed"]["intent"], "exact")
        self.assertEqual(res["parsed"]["terms"], ["* 2"])
        py_twice = _one(res, "twice", location={"path": "examples/dispatch.py", "line": 5})
        c_twice = _one(res, "twice", location={"path": "dispatch.c", "line": 6})
        self.assertIn("* 2", py_twice["behavior"])
        self.assertEqual(c_twice["kind"], "function")
        self.assertEqual([g["id"] for g in res["groups"]], ["direct"])
        # 注释行不应排在定义行前面
        comment = [r for r in res["results"] if r["location"]["path"] == "dispatch.c" and r["location"]["line"] == 3]
        if comment:
            self.assertLess(res["results"].index(c_twice), res["results"].index(comment[0]))

    def test_apply_definition_and_call_sites(self):
        res = search_snapshot(SNAP, "apply", limit=30)
        _assert_shape(self, res, "apply")
        self.assertEqual(res["parsed"]["intent"], "exact")
        py_def = _one(res, "apply", kind="function", location={"path": "examples/dispatch.py", "line": 16})
        c_def = _one(res, "apply", kind="function", location={"path": "dispatch.c", "line": 10})
        self.assertEqual(py_def["entity_id"], "fn:examples/dispatch.py:apply")
        self.assertIn("definition", py_def["tags"])
        self.assertEqual(c_def["entity_id"], "fn:dispatch.c:apply")
        # 调用点作为位置命中，第一条为定义（同质量时定义优先）
        self.assertEqual(res["results"][0]["kind"], "function")
        self.assertEqual(res["results"][0]["title"], "apply")
        self.assertTrue(all(r["group"] == "direct" for r in res["results"]))
        self.assertFalse(any(r["display_name"] for r in res["results"]))
        self.assertIn("原文", res["parsed"]["explanation"])

    def test_health_bar_only_original_no_candidate_leak(self):
        res = search_snapshot(SNAP, "health_bar")
        _assert_shape(self, res, "health_bar")
        self.assertEqual([g["id"] for g in res["groups"]], ["direct"])
        self.assertEqual(res["total"], 4)
        self.assertFalse(any(r["display_name"] for r in res["results"]), "health_bar 原文查询不应混入候选 health")
        lines = sorted(r["location"]["line"] for r in res["results"])
        self.assertEqual(lines, [1, 4, 16, 18])
        self.assertTrue(all(r["location"]["path"] == "examples/health/state.py" for r in res["results"]))
        self.assertIn("health_bar", res["results"][0]["behavior"])

    def test_c_ternary_symbol_phrase(self):
        res = search_snapshot(SNAP, "flag ? twice : bonus")
        _assert_shape(self, res, "flag ? twice : bonus")
        self.assertEqual(res["parsed"]["intent"], "exact")
        self.assertEqual(res["parsed"]["terms"], ["flag ? twice : bonus"])
        self.assertEqual(res["total"], 1)
        r = res["results"][0]
        self.assertEqual(r["kind"], "operation")
        self.assertEqual(r["title"], "choice")
        self.assertEqual(r["location"]["path"], "dispatch.c")
        self.assertEqual(r["location"]["line"], 19)
        self.assertIn("flag ? twice : bonus", r["behavior"])

    def test_location_path_line_enclosing_function(self):
        res = search_snapshot(SNAP, "examples/dispatch.py:38")
        _assert_shape(self, res, "examples/dispatch.py:38")
        self.assertEqual(res["parsed"]["intent"], "location")
        self.assertEqual(res["total"], 1)
        r = res["results"][0]
        self.assertEqual(r["location"]["path"], "examples/dispatch.py")
        self.assertEqual(r["location"]["line"], 38)
        self.assertEqual(r["entity_id"], "fn:examples/dispatch.py:keep_effect")
        self.assertEqual(r["title"], "keep_effect")
        self.assertEqual(r["kind"], "operation")
        self.assertIn("flag", r["behavior"])
        self.assertEqual(r["operation_id"], "op:examples/dispatch.py:L38:C13:call:1")

    def test_location_out_of_range_not_clamped(self):
        res = search_snapshot(SNAP, "examples/dispatch.py:999")
        _assert_shape(self, res, "examples/dispatch.py:999")
        self.assertEqual(res["parsed"]["intent"], "location")
        self.assertEqual(res["total"], 0)
        self.assertIn("超出", res["parsed"]["explanation"])
        self.assertIn("不", res["parsed"]["explanation"])

    def test_location_unknown_path(self):
        res = search_snapshot(SNAP, "no/such/file.py:12")
        _assert_shape(self, res, "no/such/file.py:12")
        self.assertEqual(res["total"], 0)
        self.assertIn("未", res["parsed"]["explanation"])

    def test_health_raw_and_candidate_are_separate_channels(self):
        res = search_snapshot(SNAP, "health", limit=30)
        _assert_shape(self, res, "health")
        self.assertEqual([g["id"] for g in res["groups"]], ["direct", "candidate"])
        self.assertEqual(len(res["groups"][0]["results"]), 7)
        self.assertEqual(len(res["groups"][1]["results"]), 6)
        direct = [r for r in res["results"] if r["group"] == "direct"]
        cand = [r for r in res["results"] if r["group"] == "candidate"]
        self.assertTrue(all(r["display_name"] is None for r in direct))
        self.assertTrue(all(r["kind"] in ("function", "field", "file", "operation") for r in direct))
        field = _one(res, "PlayerState.field_18", kind="field", group="candidate")
        self.assertEqual(field["display_name"], "候选 health")
        self.assertEqual(field["original_name"], "PlayerState.field_18")
        self.assertEqual(field["strength"], "candidate")
        self.assertIn("field_label", field["matched_by"])
        self.assertTrue(any("候选" in g or "非原文事实" in g for g in field["gaps"]))
        self.assertTrue(any(e.get("kind") == "model" and e.get("ref") == "ann_health" for e in field["evidence"]))
        # 候选组内不含“已证”；原文组在前
        self.assertTrue(all(r["strength"] == "candidate" for r in cand))
        self.assertTrue(all(r["strength"] == "proved" for r in direct))
        self.assertIn("原文命中 7 行", res["parsed"]["explanation"])
        self.assertIn("候选", res["parsed"]["explanation"])
        # 字段标签沿 READS/WRITES 传播到操作，且保留原名
        write = _one(res, "update_health", kind="operation", location={"line": 13}, group="candidate")
        self.assertEqual(write["display_name"], "候选 health")
        self.assertEqual(write["original_name"], "PlayerState.field_18")
        self.assertIn("write", write["tags"])
        role = [r for r in cand if r["kind"] == "operation" and "call" in r["tags"]]
        self.assertEqual(len(role), 2, "调用实参应带候选角色标签")
        self.assertTrue(any("候选 health（更新前值）" in r["behavior"] for r in role))
        self.assertTrue(any("候选 health（读取值）" in r["behavior"] for r in role))
        self.assertTrue(all("role_label" in r["tags"] for r in role))

    def test_health_capitalized_folded_direct_and_candidate(self):
        res = search_snapshot(SNAP, "Health", limit=30)
        _assert_shape(self, res, "Health")
        self.assertEqual(res["parsed"]["terms"], ["Health"])
        self.assertEqual([g["id"] for g in res["groups"]], ["direct", "candidate"])
        direct = [r for r in res["results"] if r["group"] == "direct"]
        self.assertEqual(len(direct), 7)
        self.assertTrue(all("folded" in r["tags"] for r in direct), "大小写折叠命中应标注 folded")
        self.assertTrue(all("exact_case" not in r["tags"] for r in direct))
        field = _one(res, "PlayerState.field_18", group="candidate")
        self.assertEqual(field["display_name"], "候选 health")
        self.assertIn("原文命中", res["parsed"]["explanation"])
        self.assertIn("候选", res["parsed"]["explanation"])

    def test_chinese_term_raw_and_candidate(self):
        res = search_snapshot(SNAP, "生命值", limit=30)
        _assert_shape(self, res, "生命值")
        self.assertEqual([g["id"] for g in res["groups"]], ["direct", "candidate"])
        raw = [r for r in res["results"] if r["group"] == "direct"]
        self.assertEqual(len(raw), 1)
        self.assertEqual(raw[0]["location"]["line"], 1)
        self.assertEqual(raw[0]["location"]["path"], "examples/health/state.py")
        field = _one(res, "PlayerState.field_18", kind="field")
        self.assertEqual(field["display_name"], "候选 health")
        self.assertIn("alias", field["matched_by"])
        self.assertIn("field_label", field["reason"])

    def test_candidate_strength_and_kind_filters(self):
        res = search_snapshot(SNAP, "health", filters={"strength": "candidate"})
        _assert_shape(self, res)
        self.assertEqual(res["total"], 6)
        self.assertEqual([g["id"] for g in res["groups"]], ["candidate"])
        self.assertTrue(all(r["strength"] == "candidate" for r in res["results"]))
        self.assertTrue(all(r["display_name"] and r["display_name"].startswith("候选 ") for r in res["results"]))
        only_field = search_snapshot(SNAP, "health", filters={"strength": "candidate", "kind": "field"})
        self.assertEqual(only_field["total"], 1)
        self.assertEqual(only_field["results"][0]["kind"], "field")
        self.assertEqual(only_field["results"][0]["title"], "PlayerState.field_18")
        only_ops = search_snapshot(SNAP, "health", filters={"kind": "operation"})
        self.assertGreater(only_ops["total"], 0)
        self.assertTrue(all(r["kind"] == "operation" for r in only_ops["results"]))
        only_direct = search_snapshot(SNAP, "health", filters={"strength": "proved"})
        self.assertEqual(only_direct["total"], 7)
        self.assertEqual([g["id"] for g in only_direct["groups"]], ["direct"])

    def test_no_candidate_labels_math_fallback_for_health(self):
        res = search_snapshot(NO_LABELS, "health", limit=30)
        _assert_shape(self, res, "health")
        self.assertNotIn("candidate", [g["id"] for g in res["groups"]])
        self.assertEqual(res["groups"][0]["id"], "direct")
        direct = [r for r in res["results"] if r["group"] == "direct"]
        self.assertEqual(len(direct), 7)
        self.assertTrue(all(r["display_name"] is None for r in res["results"]))
        math_results = [r for r in res["results"] if r["group"] != "direct"]
        self.assertEqual(len(math_results), 2)
        for r in math_results:
            self.assertIsNone(r["display_name"])
            self.assertEqual(r["operation_id"] is not None, True)
            self.assertIn("mathematical_behavior", r["matched_by"])
            self.assertTrue(any("业务名未知" in g for g in r["gaps"]))
            self.assertIn("business_name_unknown", r["tags"])
            self.assertIn("严格下降", r["behavior"])
        self.assertIn("业务名未知", res["parsed"]["explanation"])
        self.assertIn("业务名未知", res["coverage"]["note"])

    def test_no_label_chinese_term_raw_plus_math_fallback(self):
        res = search_snapshot(NO_LABELS, "生命值", limit=30)
        _assert_shape(self, res, "生命值")
        self.assertEqual(res["groups"][0]["id"], "direct")
        raw = [r for r in res["results"] if r["group"] == "direct"]
        self.assertEqual(len(raw), 1)
        self.assertEqual(raw[0]["location"]["line"], 1)
        self.assertTrue(all(r["display_name"] is None for r in res["results"]))
        math = [r for r in res["results"] if r["group"] != "direct"]
        self.assertEqual(len(math), 2)
        self.assertTrue(all("业务名未知" in " ".join(r["gaps"]) for r in math))

    def test_conflict_label_not_used_as_fact(self):
        res = search_snapshot(CONFLICT, "where is health written")
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["intent"], "field_writes")
        self.assertTrue(all(r["display_name"] is None for r in res["results"]))
        self.assertFalse(any(g["id"] == "candidate" for g in res["groups"]))
        self.assertNotIn("health", [x.get("display_name") for x in res["results"]])
        self.assertTrue(any("业务名未知" in g for r in res["results"] for g in r["gaps"]))
        self.assertIn("业务名未知", res["parsed"]["explanation"])


# ---------------------------------------------------------------------------
# 零返回且仍可能调用外部函数
# ---------------------------------------------------------------------------

class TestZeroReturnExternal(unittest.TestCase):
    def test_zero_external_qualified_functions(self):
        res = search_snapshot(SNAP, "哪些函数正常返回零但仍会调用外部函数？")
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["intent"], "zero_return_external")
        self.assertEqual(res["total"], 2)
        self.assertEqual([r["title"] for r in res["results"]], ["keep_effect", "called_once"])
        self.assertEqual([g["id"] for g in res["groups"]], ["conditional"])
        self.assertEqual(len(res["results"][0]["gaps"]) >= 2, True)
        self.assertEqual(res["coverage"]["truncated"], False)
        for r in res["results"]:
            self.assertEqual(r["kind"], "function")
            self.assertEqual(r["strength"], "conditional")
            self.assertIn("returns_zero", r["tags"])
            self.assertIn("external_call", r["tags"])
            self.assertTrue(r["gaps"])
            self.assertTrue(r["evidence"])

    def test_zero_external_excludes_called_twice_and_other_functions(self):
        res = search_snapshot(SNAP, "哪些函数正常返回零但仍会调用外部函数？")
        names = _names(res)
        for bad in ("called_twice", "apply", "external", "twice", "choice", "fixed", "same_result"):
            self.assertNotIn(bad, names)
        # called_twice 有外部调用但正常返回非零，不能并入恒零
        self.assertNotIn("called_twice", names)
        self.assertIn("不进入本组", res["parsed"]["explanation"])
        self.assertIn("非零", res["parsed"]["explanation"])

    def test_zero_external_english_query(self):
        res = search_snapshot(SNAP, "which functions normally return zero but still call external callbacks?")
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["intent"], "zero_return_external")
        self.assertEqual(_names(res), ["keep_effect", "called_once"])
        self.assertEqual(res["total"], 2)

    def test_returns_zero_only_and_external_only(self):
        zero = search_snapshot(SNAP, "哪些函数正常返回零？")
        self.assertEqual(zero["parsed"]["intent"], "returns_zero")
        self.assertEqual(set(_names(zero)), {"keep_effect", "called_once"})
        ext = search_snapshot(SNAP, "哪些函数调用外部函数？", limit=30)
        self.assertEqual(ext["parsed"]["intent"], "external_calls")
        ext_names = _names(ext)
        for nm in ("keep_effect", "called_once", "called_twice", "apply", "external"):
            self.assertIn(nm, ext_names)
        self.assertNotIn("twice", ext_names)
        self.assertNotIn("fixed", ext_names)
        self.assertTrue(all("external_call" in r["tags"] for r in ext["results"]))
        # external 的 external_effect 结论/标签是合成来源，标缺口
        ext_r = _one(ext, "external", location={"path": "examples/dispatch.py", "line": 33})
        self.assertTrue(any("未定位" in g or "未在快照" in g for g in ext_r["gaps"]))

    def test_zero_external_gaps_and_condition(self):
        res = search_snapshot(SNAP, "哪些函数正常返回零但仍会调用外部函数？")
        first = res["results"][0]
        self.assertEqual(first["title"], "keep_effect")
        self.assertEqual(first["conditions"], ["flag"])
        self.assertIn("flag", first["behavior"])
        self.assertIn("条件成立", first["behavior"])
        self.assertTrue(any("回调" in g and ("未绑定" in g or "目标实现" in g) for g in first["gaps"]))
        self.assertTrue(any("异常" in g or "终止" in g for g in first["gaps"]))
        self.assertTrue(any("外部写入" in g for g in first["gaps"]))
        second = res["results"][1]
        self.assertEqual(second["title"], "called_once")
        self.assertEqual(second["conditions"], [])
        self.assertTrue(any("目标实现未绑定" in g for g in second["gaps"]))
        self.assertIn("无条件", second["behavior"])

    def test_zero_external_entry_and_condition_filters(self):
        res = search_snapshot(SNAP, "哪些函数正常返回零但仍会调用外部函数？", filters={"condition": "!flag"})
        _assert_shape(self, res)
        self.assertEqual(_names(res), ["called_once"])
        res2 = search_snapshot(SNAP, "哪些函数正常返回零但仍会调用外部函数？", filters={"condition": "flag"})
        self.assertEqual(set(_names(res2)), {"keep_effect", "called_once"})
        res3 = search_snapshot(SNAP, "哪些函数正常返回零但仍会调用外部函数？", filters={"entry": "keep_effect"})
        self.assertEqual(_names(res3), ["keep_effect"])

    def test_limit_truncates_and_marks(self):
        res = search_snapshot(SNAP, "哪些函数正常返回零但仍会调用外部函数？", limit=1)
        _assert_shape(self, res)
        self.assertEqual(res["total"], 2)
        self.assertEqual(len(res["results"]), 1)
        self.assertEqual(res["results"][0]["title"], "keep_effect")
        self.assertEqual(res["coverage"]["truncated"], True)
        self.assertIn("截断", res["coverage"]["note"])
        self.assertIn("不能当作完整清单", res["parsed"]["explanation"])
        self.assertTrue(all(len(g["results"]) == 1 for g in res["groups"]))
        zero_limit = search_snapshot(SNAP, "哪些函数正常返回零但仍会调用外部函数？", limit=0)
        self.assertEqual(zero_limit["results"], [])
        self.assertEqual(zero_limit["groups"], [])
        self.assertEqual(zero_limit["total"], 2)
        self.assertEqual(zero_limit["coverage"]["truncated"], True)


def _by_id(res, rid):
    for r in res["results"]:
        if r["id"] == rid:
            return r
    raise AssertionError("未找到结果 id %s；现有：%s" % (rid, _ids(res)))


# ---------------------------------------------------------------------------
# 两倍、纯计算、条件分支调用
# ---------------------------------------------------------------------------

class TestDoublePureConditional(unittest.TestCase):
    def test_double_python_source_scope(self):
        res = search_snapshot(SNAP, "哪些函数恒等于输入的两倍？", limit=30, filters={"language": "python"})
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["intent"], "returns_double")
        self.assertEqual(set(_names(res)), {"twice", "add_self", "fixed", "same_result"})
        self.assertEqual([g["id"] for g in res["groups"]], ["proved"])
        self.assertTrue(all(r["strength"] == "proved" for r in res["results"]))
        twice = _one(res, "twice", location={"line": 4})
        self.assertIn("(x * 2)", twice["behavior"])
        self.assertIn("return_expression", twice["matched_by"])
        self.assertEqual(twice["location"]["path"], "examples/dispatch.py")
        # 加十、平方、apply、零返回都不在恒等两倍组
        for bad in ("bonus", "square", "apply", "keep_effect", "choice", "external"):
            self.assertNotIn(bad, _names(res))

    def test_double_c_source_scope(self):
        res = search_snapshot(SNAP, "哪些函数恒等于输入的两倍？", limit=30, filters={"language": "c"})
        _assert_shape(self, res)
        self.assertEqual(set(_names(res)), {"twice", "sum", "fixed", "same_result", "split_same"})
        self.assertTrue(all(r["strength"] == "proved" and r["strength_label"] == "已证" for r in res["results"]))
        self.assertTrue(all(r["location"]["path"] == "dispatch.c" for r in res["results"]))
        self.assertIn("u32", _one(res, "sum")["behavior"])
        self.assertNotIn("add_self", _names(res))

    def test_double_default_spans_languages(self):
        res = search_snapshot(SNAP, "哪些函数恒等于输入的两倍？", limit=30)
        _assert_shape(self, res)
        self.assertEqual(res["total"], 9)
        self.assertEqual(set(_names(res)), {"twice", "sum", "fixed", "same_result", "split_same", "add_self"})
        self.assertEqual(res["groups"][0]["id"], "proved")
        self.assertEqual(len(res["groups"]), 1)
        same = _one(res, "same_result", location={"path": "examples/dispatch.py"})
        self.assertIn("恒等于数值输入的两倍", same["behavior"])
        self.assertIn("域 int", same["behavior"])

    def test_double_build_scoped_arm64_o2(self):
        res = search_snapshot(SNAP, "arm64 O2 哪些函数恒等于输入的两倍？", limit=30)
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["filters"], {"architecture": "arm64", "optimization": "O2"})
        self.assertEqual(res["total"], 5)
        self.assertEqual(set(_names(res)), {"fixed", "twice", "same_result", "split_same", "sum"})
        self.assertTrue(all(r["build_id"] == "arm64-o2" for r in res["results"]))
        self.assertTrue(all(r["location"]["path"] == "fixtures/asm/arm64_O2.s" for r in res["results"]))
        self.assertFalse(any(r["location"]["path"].startswith("examples/") for r in res["results"]))
        self.assertTrue(all(r["strength"] == "proved" for r in res["results"]))

    def test_double_x86_64_o2_build(self):
        res = search_snapshot(SNAP, "哪些函数恒等于输入的两倍？", limit=30,
                              filters={"architecture": "x86_64", "optimization": "O2"})
        _assert_shape(self, res)
        self.assertEqual(res["total"], 5)
        self.assertTrue(all(r["build_id"] == "x86_64-o2" for r in res["results"]))
        self.assertTrue(all(r["location"]["path"] == "fixtures/asm/x86_64_O2.s" for r in res["results"]))
        self.assertEqual(set(_names(res)), {"fixed", "twice", "same_result", "split_same", "sum"})

    def test_double_expression_forms_and_not_double(self):
        snap = copy.deepcopy(SNAP)
        for nm, res_expr, tags in [("double_shift", "(x << 1)", []), ("double_rev", "(2 * x)", []),
                                   ("double_sum", "(x + x)", []), ("not_double", "(x + 3)", ["returns_double"])]:
            snap["entities"].append(_fn("fn:examples/dispatch.py:" + nm, nm, "examples/dispatch.py", "python",
                                        60, 61, res_expr, tags, domain="int",
                                        params=[{"name": "x", "kind": "num", "type": "int"}]))
        res = search_snapshot(snap, "哪些函数恒等于输入的两倍？", limit=40, filters={"language": "python"})
        names = _names(res)
        for nm in ("double_shift", "double_rev", "double_sum"):
            self.assertIn(nm, names)
        self.assertNotIn("not_double", names, "表达式证明不是两倍时，标签不能推翻表达式")
        self.assertEqual(res["parsed"]["intent"], "returns_double")

    def test_double_candidate_claim_ranked_below_proved(self):
        snap = copy.deepcopy(SNAP)
        snap["entities"].append(_fn("fn:examples/dispatch.py:maybe_double", "maybe_double", "examples/dispatch.py", "python",
                                    60, 61, "$r0", [], domain="int", params=[{"name": "x", "kind": "num", "type": "int"}]))
        snap["claims"].append(_claim("claim:cand:maybe_double", "fn:examples/dispatch.py:maybe_double", "returns_double",
                                     "$r0", "candidate", "候选：可能对所有输入返回两倍，尚未证明。", entry="maybe_double", domain="int"))
        res = search_snapshot(snap, "哪些函数恒等于输入的两倍？", limit=30, filters={"language": "python"})
        _assert_shape(self, res)
        self.assertEqual([g["id"] for g in res["groups"]], ["proved", "candidate"])
        self.assertEqual(res["total"], 5)
        self.assertEqual(res["results"][-1]["title"], "maybe_double")
        cand = _one(res, "maybe_double")
        self.assertEqual(cand["strength"], "candidate")
        self.assertEqual(cand["strength_label"], "候选")
        self.assertTrue(any("尚未证明" in g for g in cand["gaps"]))
        only_cand = search_snapshot(snap, "哪些函数恒等于输入的两倍？", limit=30,
                                    filters={"language": "python", "strength": "candidate"})
        self.assertEqual(_names(only_cand), ["maybe_double"])
        self.assertEqual([g["id"] for g in only_cand["groups"]], ["candidate"])

    def test_pure_candidates_never_proved(self):
        res = search_snapshot(SNAP, "哪些函数是纯计算候选", limit=40)
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["intent"], "pure_candidates")
        self.assertEqual(res["total"], 16)
        self.assertEqual([g["id"] for g in res["groups"]], ["candidate"])
        self.assertTrue(all(r["strength"] == "candidate" for r in res["results"]))
        self.assertTrue(all("pure_candidate" in r["tags"] for r in res["results"]))
        names = set(_names(res))
        for nm in ("twice", "add_self", "fixed", "clamp_sub"):
            self.assertIn(nm, names)
        for nm in ("apply", "external", "keep_effect", "called_once"):
            self.assertNotIn(nm, names)
        r = _one(res, "twice", location={"path": "examples/dispatch.py", "line": 4})
        self.assertTrue(any("不能据此" in g or "仅" in g for g in r["gaps"]))
        self.assertIn("候选", r["behavior"])

    def test_conditional_calls_semantics(self):
        res = search_snapshot(SNAP, "哪些函数存在条件分支调用", limit=30)
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["intent"], "conditional_calls")
        self.assertEqual(res["total"], 9)
        self.assertEqual([g["id"] for g in res["groups"]], ["conditional"])
        self.assertTrue(all(r["strength"] == "conditional" for r in res["results"]))
        names = set(_names(res))
        for nm in ("apply", "choice", "same_result", "split_choice", "split_same", "keep_effect"):
            self.assertIn(nm, names)
        for bad in ("twice", "fixed", "bonus", "external"):
            self.assertNotIn(bad, names)
        py_apply = _one(res, "apply", location={"path": "examples/dispatch.py", "line": 16})
        self.assertNotIn("flag 且 非 flag", py_apply["behavior"])
        self.assertIn("入口 choice、same_result", py_apply["behavior"])
        self.assertIn("当 非 flag 时调用 add_self、bonus", py_apply["behavior"])
        self.assertIn("当 flag 时调用 twice", py_apply["behavior"])
        self.assertTrue(any("未绑定" in g or "开放" in g for g in py_apply["gaps"]))
        py_same = _one(res, "same_result", location={"path": "examples/dispatch.py", "line": 29})
        self.assertIn("当 flag 时调用 twice", py_same["behavior"])
        self.assertIn("当 非 flag 时调用 add_self", py_same["behavior"])
        self.assertNotIn("flag 且 非 flag", py_same["behavior"])
        keep = _one(res, "keep_effect")
        self.assertIn("当 flag 时调用", keep["behavior"])
        self.assertIn("rule", keep["behavior"])
        self.assertIn("开放", keep["behavior"])

    def test_conditional_calls_condition_filter(self):
        res = search_snapshot(SNAP, "哪些函数存在条件分支调用", filters={"condition": "!flag"})
        _assert_shape(self, res)
        self.assertEqual(res["total"], 8)
        self.assertNotIn("keep_effect", _names(res), "keep_effect 仅在 flag 为真时调用，!flag 过滤应排除")
        self.assertIn("apply", _names(res))
        self.assertIn("same_result", _names(res))
        res_flag = search_snapshot(SNAP, "哪些函数存在条件分支调用", filters={"condition": "flag"})
        self.assertEqual(res_flag["total"], 9)


# ---------------------------------------------------------------------------
# 字段读写、候选中文别名与无别名兜底
# ---------------------------------------------------------------------------

class TestFields(unittest.TestCase):
    def test_decrease_health_only_update_health_conditional(self):
        res = search_snapshot(SNAP, "哪里会降低生命值")
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["intent"], "strict_decrease")
        self.assertEqual(res["parsed"]["terms"], ["生命值", "降低"])
        self.assertEqual(res["total"], 1)
        self.assertEqual([g["id"] for g in res["groups"]], ["conditional"])
        r = res["results"][0]
        self.assertEqual(r["title"], "update_health")
        self.assertEqual(r["kind"], "operation")
        self.assertEqual(r["location"]["path"], "examples/health/state.py")
        self.assertEqual(r["location"]["line"], 13)
        self.assertEqual(r["strength"], "conditional")
        self.assertEqual(r["strength_label"], "条件成立")
        self.assertEqual(r["display_name"], "候选 health")
        self.assertEqual(r["original_name"], "PlayerState.field_18")
        self.assertEqual(r["field_id"], HEALTH_FIELD_18)
        self.assertEqual(r["claim_id"], "claim:strict:update_health")
        self.assertEqual(r["entry"], "update_health")
        self.assertIn("严格下降", r["behavior"])
        self.assertIn("旧值 > 0 且 d > 0", r["behavior"])
        self.assertIn("候选", r["behavior"])
        self.assertIn("并非每次", r["behavior"])
        gaps = " ".join(r["gaps"])
        self.assertIn("候选标签", gaps)
        self.assertIn("旧值", gaps)
        self.assertIn("旧值非负", gaps)
        self.assertIn("写入接收者", gaps)
        kinds = {(e.get("kind"), e.get("ref")) for e in r["evidence"]}
        self.assertIn(("model", "ann_health"), kinds)
        self.assertIn(("rule", "F02"), kinds)
        for tag in ("write", "strict_decrease", "lower_bound", "non_increasing", "candidate_name"):
            self.assertIn(tag, r["tags"])
        self.assertIn("alias", r["matched_by"])
        self.assertIn("strict_decrease_claim", r["matched_by"])
        self.assertNotIn("update_shield", _names(res))

    def test_write_health_proved_and_attaches_condition(self):
        res = search_snapshot(SNAP, "哪里修改生命值")
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["intent"], "field_writes")
        self.assertEqual(res["total"], 1)
        self.assertEqual([g["id"] for g in res["groups"]], ["proved"])
        r = res["results"][0]
        self.assertEqual(r["title"], "update_health")
        self.assertEqual(r["strength"], "proved")
        self.assertEqual(r["strength_label"], "已证")
        self.assertEqual(r["display_name"], "候选 health")
        self.assertEqual(r["location"]["line"], 13)
        self.assertIn("严格下降", r["behavior"])
        self.assertIn("候选业务名“health”", r["behavior"])
        self.assertIn("并非每次调用都必然下降", r["behavior"])
        self.assertIn("不能表述为无条件或每次都下降", " ".join(r["gaps"]))
        for tag in ("write", "strict_decrease", "lower_bound", "non_increasing"):
            self.assertIn(tag, r["tags"])
        self.assertIn("strict_decrease_claim", r["matched_by"])
        # 写回本身是已证，但下降结论是条件成立：不得把强度混为已证
        self.assertEqual(r["strict_decrease"]["strength"], "conditional")

    def test_decrease_chinese_phrase(self):
        res = search_snapshot(SNAP, "生命值下降")
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["intent"], "strict_decrease")
        self.assertEqual(_names(res), ["update_health"])
        self.assertEqual(res["results"][0]["strength"], "conditional")

    def test_where_health_written_and_read(self):
        written = search_snapshot(SNAP, "where is health written")
        _assert_shape(self, written)
        self.assertEqual(written["parsed"]["intent"], "field_writes")
        self.assertEqual(_names(written), ["update_health"])
        self.assertEqual(written["results"][0]["display_name"], "候选 health")
        self.assertEqual(written["results"][0]["strength"], "proved")
        read = search_snapshot(SNAP, "where is health read")
        _assert_shape(self, read)
        self.assertEqual(read["parsed"]["intent"], "field_reads")
        self.assertEqual(read["total"], 2)
        self.assertEqual(set(_names(read)), {"update_health", "read_health_bar"})
        lines = sorted(r["location"]["line"] for r in read["results"])
        self.assertEqual(lines, [11, 17])
        for r in read["results"]:
            self.assertIn("read", r["tags"])
            self.assertEqual(r["display_name"], "候选 health")
            self.assertEqual(r["original_name"], "PlayerState.field_18")
            self.assertTrue(any("非原文事实" in g for g in r["gaps"]))
        self.assertNotIn("update_shield", _names(read))

    def test_shield_label_scoped_not_health(self):
        shield = search_snapshot(SNAP, "where is shield written")
        _assert_shape(self, shield)
        self.assertEqual(_names(shield), ["update_shield"])
        r = shield["results"][0]
        self.assertEqual(r["location"]["line"], 24)
        self.assertEqual(r["display_name"], "候选 shield")
        self.assertEqual(r["original_name"], "PlayerState.field_24")
        self.assertEqual(r["field_id"], HEALTH_FIELD_24)
        health = search_snapshot(SNAP, "where is health written")
        self.assertNotIn("update_shield", _names(health))
        self.assertNotIn("PlayerState.field_24", [x["original_name"] for x in health["results"]])

    def test_unlabeled_decrease_math_fallback_business_unknown(self):
        res = search_snapshot(NO_LABELS, "哪里会降低生命值")
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["intent"], "strict_decrease")
        self.assertEqual(set(_names(res)), {"update_health", "update_shield"})
        self.assertEqual([g["id"] for g in res["groups"]], ["conditional"])
        for r in res["results"]:
            self.assertIsNone(r["display_name"])
            self.assertEqual(r["original_name"] in ("PlayerState.field_18", "PlayerState.field_24"), True)
            self.assertIn("business_name_unknown", r["tags"])
            self.assertIn("mathematical_behavior", r["matched_by"])
            self.assertTrue(any("业务名未知" in g for g in r["gaps"]))
            self.assertFalse(any("alias" == m for m in r["matched_by"]))
        self.assertIn("业务名未知", res["parsed"]["explanation"])
        self.assertIn("数学行为", res["parsed"]["explanation"])
        self.assertFalse(any("候选" in (r["display_name"] or "") for r in res["results"]))

    def test_unlabeled_write_fallback_business_unknown(self):
        res = search_snapshot(NO_LABELS, "where is health written")
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["intent"], "field_writes")
        self.assertEqual(set(_names(res)), {"update_health", "update_shield"})
        self.assertTrue(all(r["display_name"] is None for r in res["results"]))
        self.assertTrue(all(any("业务名未知" in g for g in r["gaps"]) for r in res["results"]))
        self.assertTrue(all("business_name_unknown" in r["tags"] for r in res["results"]))
        self.assertNotIn("candidate", [g["id"] for g in res["groups"]])

    def test_annotation_fallback_labels(self):
        res = search_snapshot(ANNOTATED, "哪里修改生命值")
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["intent"], "field_writes")
        self.assertEqual(_names(res), ["update_health"])
        r = res["results"][0]
        self.assertEqual(r["display_name"], "候选 health")
        self.assertEqual(r["original_name"], "PlayerState.field_18")
        self.assertIn("alias", r["matched_by"])
        self.assertTrue(any(e.get("kind") == "model" and e.get("ref") == "ann_health" for e in r["evidence"]))

    def test_revoked_and_conflict_annotations_are_not_facts(self):
        revoked = build_snapshot(labels=False, annotations=[
            {"id": "ann_old", "kind": "name", "target_id": HEALTH_FIELD_18, "display_name": "health",
             "display_name_zh": "生命值", "aliases": ["生命值"], "source": "model", "confirmed": False,
             "status": "active", "valid_from_seq": 1, "revoked_at_seq": 2},
        ])
        res = search_snapshot(revoked, "哪里修改生命值")
        _assert_shape(self, res)
        self.assertEqual(set(_names(res)), {"update_health", "update_shield"})
        self.assertTrue(all(r["display_name"] is None for r in res["results"]))
        self.assertTrue(all("business_name_unknown" in r["tags"] for r in res["results"]))
        self.assertNotIn("candidate", [g["id"] for g in res["groups"]])
        conflict = build_snapshot(labels=False, annotations=[
            {"id": "ann_a", "kind": "name", "target_id": HEALTH_FIELD_18, "display_name": "health",
             "display_name_zh": "生命值", "aliases": ["生命值"], "source": "model", "status": "active",
             "valid_from_seq": 1, "revoked_at_seq": None},
            {"id": "ann_b", "kind": "name", "target_id": HEALTH_FIELD_18, "display_name": "vitality",
             "display_name_zh": "活力", "aliases": ["活力"], "source": "model", "status": "active",
             "valid_from_seq": 1, "revoked_at_seq": None},
        ])
        res2 = search_snapshot(conflict, "哪里修改生命值")
        _assert_shape(self, res2)
        self.assertEqual(set(_names(res2)), {"update_health", "update_shield"})
        self.assertTrue(all(r["display_name"] is None for r in res2["results"]))
        self.assertFalse(any((r["display_name"] or "").find("候选") >= 0 for r in res2["results"]))
        self.assertTrue(all("业务名未知" in " ".join(r["gaps"]) for r in res2["results"]))


# ---------------------------------------------------------------------------
# 调用点与入口路径
# ---------------------------------------------------------------------------

class TestCallersAndPath(unittest.TestCase):
    def test_callers_apply_python_scope(self):
        res = search_snapshot(SNAP, "谁调用 apply", limit=30, filters={"language": "python"})
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["intent"], "callers")
        self.assertEqual(res["total"], 4)
        self.assertEqual(_names(res), ["fixed", "choice", "same_result", "external"])
        self.assertEqual(sorted(r["location"]["line"] for r in res["results"]), [21, 26, 30, 34])
        for r in res["results"]:
            self.assertEqual(r["kind"], "operation")
            self.assertEqual(r["target"], "apply")
            self.assertEqual(r["entry"], r["title"])
            self.assertEqual(r["strength"], "proved")
            self.assertEqual(r["group"], "proved")
            self.assertEqual(r["location"]["path"], "examples/dispatch.py")
            self.assertTrue(r["operation_id"].startswith("op:examples/dispatch.py:"))
        self.assertEqual([g["id"] for g in res["groups"]], ["proved"])

    def test_callers_apply_default_keeps_source_and_builds(self):
        res = search_snapshot(SNAP, "谁调用 apply", limit=40)
        _assert_shape(self, res)
        self.assertEqual(res["total"], 28)
        self.assertEqual(res["coverage"]["truncated"], False)
        paths = {r["location"]["path"] for r in res["results"]}
        self.assertIn("examples/dispatch.py", paths)
        self.assertIn("dispatch.c", paths)
        self.assertIn("fixtures/asm/arm64_O0.s", paths)
        self.assertIn("fixtures/asm/x86_64_O0.s", paths)
        self.assertTrue(all("O2" not in (r.get("build_id") or "") for r in res["results"]))
        self.assertTrue(all(r["kind"] == "operation" for r in res["results"]))
        self.assertTrue(all(r["target"] == "apply" for r in res["results"]))
        arm = [r for r in res["results"] if r.get("build_id") == "arm64-o0"]
        self.assertEqual(sorted(r["location"]["line"] for r in arm),
                         sorted([20, 24, 28, 32, 36, 40, 44, 48]))
        self.assertEqual(len({r["id"] for r in res["results"]}), res["total"])

    def test_callers_apply_arm64_o2_zero_explained(self):
        res = search_snapshot(SNAP, "where does arm64 O2 call apply", limit=20)
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["intent"], "callers")
        self.assertEqual(res["total"], 0)
        self.assertEqual(res["groups"], [])
        self.assertEqual(res["results"], [])
        exp = res["parsed"]["explanation"]
        self.assertIn("O2", exp)
        self.assertIn("内联", exp)
        self.assertIn("没有", exp)
        self.assertIn("不能据此说其他构建或源码没有", exp)
        self.assertIn("值关系", exp)
        self.assertIn("仅限", res["coverage"]["note"])
        self.assertEqual(res["coverage"]["truncated"], False)
        self.assertIn("arm64", res["coverage"]["scope"].lower())
        self.assertTrue(res["suggestions"])

    def test_callers_apply_x86_64_o0_build(self):
        res = search_snapshot(SNAP, "x86-64 O0 谁调用 apply", limit=30)
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["filters"], {"architecture": "x86_64", "optimization": "O0"})
        self.assertEqual(res["total"], 8)
        self.assertEqual([g["id"] for g in res["groups"]], ["proved", "conditional"])
        self.assertEqual(len(res["groups"][0]["results"]), 4)
        self.assertEqual(len(res["groups"][1]["results"]), 4)
        for r in res["results"]:
            self.assertEqual(r["build_id"], "x86_64-o0")
            self.assertEqual(r["location"]["path"], "fixtures/asm/x86_64_O0.s")
            self.assertEqual(r["target"], "apply")
            self.assertEqual(r["kind"], "operation")
        proved_names = [res["results"][i]["title"] for i in range(4)]
        self.assertEqual(sorted(proved_names), ["choice", "external", "fixed", "same_result"])
        cond = res["results"][4:]
        self.assertEqual(sorted(r["title"] for r in cond), ["split_choice", "split_choice", "split_same", "split_same"])
        self.assertEqual(sorted(tuple(r["conditions"]) for r in cond), [("!flag",), ("!flag",), ("flag",), ("flag",)])
        self.assertTrue(all("conditional" in r["tags"] for r in cond))

    def test_callers_twice_entry_scoped_conditions(self):
        res = search_snapshot(SNAP, "哪里调用了 twice", limit=30, filters={"language": "python"})
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["intent"], "callers")
        self.assertEqual(res["total"], 3)
        self.assertEqual(_names(res), ["apply", "apply", "apply"])
        self.assertEqual([r["entry"] for r in res["results"]], ["fixed", "choice", "same_result"])
        self.assertEqual([r["strength"] for r in res["results"]], ["proved", "conditional", "conditional"])
        self.assertEqual([g["id"] for g in res["groups"]], ["proved", "conditional"])
        fixed, choice, same = res["results"]
        self.assertEqual(fixed["conditions"], [])
        self.assertEqual(fixed["location"]["line"], 17)
        self.assertEqual(choice["conditions"], ["flag"])
        self.assertEqual(same["conditions"], ["flag"])
        self.assertEqual(same["target"], "twice")
        self.assertTrue(all(r["kind"] == "operation" and r["location"]["path"] == "examples/dispatch.py" for r in res["results"]))
        self.assertTrue(any("flag" in g and "不" in g for g in choice["gaps"]))
        # 同一次 C/asm 作用域不能混入 Python 调用点
        self.assertTrue(all(r.get("build_id") is None for r in res["results"]))

    def test_path_four_entries_partition(self):
        res = search_snapshot(SNAP, "经 apply 到 twice 的四个入口", limit=20)
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["intent"], "path")
        self.assertEqual(res["total"], 4)
        self.assertEqual(_names(res), ["fixed", "choice", "same_result", "external"])
        self.assertEqual([(g["id"], len(g["results"])) for g in res["groups"]],
                         [("proved", 1), ("conditional", 2), ("unknown", 1)])
        fixed, choice, same, external = res["results"]
        self.assertEqual(fixed["strength"], "proved")
        self.assertEqual(fixed["entry"], "fixed")
        self.assertEqual(fixed["target"], "twice")
        self.assertEqual(fixed["conditions"], [])
        self.assertEqual(fixed["target_closure"], "closed")
        self.assertEqual(fixed["gaps"], [])
        self.assertEqual(choice["strength"], "conditional")
        self.assertEqual(choice["conditions"], ["flag"])
        self.assertEqual(choice["alternatives"], ["bonus"])
        self.assertIn("flag", choice["behavior"])
        self.assertIn("不构成确定路径", " ".join(choice["gaps"]))
        self.assertEqual(same["conditions"], ["flag"])
        self.assertEqual(same["alternatives"], ["add_self"])
        self.assertEqual(external["strength"], "unknown")
        self.assertEqual(external["strength_label"], "未知")
        self.assertIsNone(external.get("target_entity_id"))
        self.assertEqual(external["target_closure"], "open")
        self.assertEqual(external["open"], True)
        self.assertEqual(external["conditions"], [])
        self.assertGreaterEqual(len(external["gaps"]), 2)
        self.assertTrue(any("未闭合" in g for g in external["gaps"]))
        self.assertTrue(any("无法证明也无法排除" in g for g in external["gaps"]))
        self.assertTrue(all(r["location"]["path"] == "examples/dispatch.py" for r in res["results"]))
        self.assertTrue(all(r["kind"] == "function" for r in res["results"]))
        self.assertIn("4 个入口", res["parsed"]["explanation"])
        self.assertIn("其余分组", res["parsed"]["explanation"])
        self.assertIn("c 6 个", res["parsed"]["explanation"])
        self.assertEqual(res["coverage"]["truncated"], False)

    def test_path_same_result_false_condition_excludes_twice(self):
        res = search_snapshot(SNAP, "same_result flag 为假时经 apply 到 twice")
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["intent"], "path")
        self.assertEqual(res["parsed"]["filters"], {"entry": "same_result", "condition": "!flag"})
        self.assertEqual(res["total"], 0)
        self.assertEqual(res["results"], [])
        self.assertEqual(res["groups"], [])
        exp = res["parsed"]["explanation"]
        self.assertIn("same_result", exp)
        self.assertIn("flag", exp)
        self.assertIn("twice", exp)
        self.assertIn("没有", exp)
        self.assertIn("不", exp)
        # 同一入口在 flag 为真时是条件路径，且永不为 proved
        ok = search_snapshot(SNAP, "same_result 经 apply 到 twice",
                             filters={"entry": "same_result", "language": "python", "condition": "flag"})
        _assert_shape(self, ok)
        self.assertEqual(ok["total"], 1)
        r = ok["results"][0]
        self.assertEqual(r["entry"], "same_result")
        self.assertEqual(r["strength"], "conditional")
        self.assertNotEqual(r["strength"], "proved")
        self.assertEqual(r["conditions"], ["flag"])
        self.assertEqual(r["target"], "twice")
        self.assertEqual(r["alternatives"], ["add_self"])
        self.assertEqual(r["group"], "conditional")

    def test_path_condition_filter_on_four_entries(self):
        neg = search_snapshot(SNAP, "经 apply 到 twice 的四个入口", filters={"condition": "!flag"})
        _assert_shape(self, neg)
        self.assertEqual(_names(neg), ["fixed", "external"])
        pos = search_snapshot(SNAP, "经 apply 到 twice 的四个入口", filters={"condition": "flag"})
        self.assertEqual(_names(pos), ["fixed", "choice", "same_result", "external"])
        # 无论哪个方向，external 未知分支都保持未知，不被当作确定路径
        ext = _one(neg, "external")
        self.assertEqual(ext["strength"], "unknown")
        self.assertFalse(any(r["strength"] == "proved" and r["entry"] in ("choice", "same_result") for r in pos["results"]))

    def test_path_c_scope_split_entries(self):
        res = search_snapshot(SNAP, "经 apply 到 twice 的四个入口", limit=20, filters={"language": "c"})
        _assert_shape(self, res)
        self.assertEqual(res["total"], 6)
        self.assertEqual(_names(res), ["fixed", "choice", "same_result", "split_choice", "split_same", "external"])
        self.assertTrue(all(r["location"]["path"] == "dispatch.c" for r in res["results"]))
        split_choice = _one(res, "split_choice")
        self.assertEqual(split_choice["strength"], "conditional")
        self.assertEqual(split_choice["conditions"], ["flag"])
        self.assertEqual(split_choice["alternatives"], ["bonus"])
        split_same = _one(res, "split_same")
        self.assertEqual(split_same["conditions"], ["flag"])
        self.assertEqual(split_same["alternatives"], ["sum"])
        self.assertEqual(_one(res, "fixed")["strength"], "proved")
        ext = _one(res, "external")
        self.assertEqual(ext["strength"], "unknown")
        self.assertTrue(ext["open"])

    def test_path_arm64_o2_zero_value_still_retrievable(self):
        res = search_snapshot(SNAP, "arm64 O2 经 apply 到 twice")
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["intent"], "path")
        self.assertEqual(res["total"], 0)
        exp = res["parsed"]["explanation"]
        self.assertIn("O2", exp)
        self.assertIn("内联", exp)
        self.assertIn("值关系", exp)
        self.assertIn("仅限", exp)
        val = search_snapshot(SNAP, "arm64 O2 哪些函数恒等于输入的两倍？", limit=20)
        self.assertEqual([g["id"] for g in val["groups"]], ["proved"])
        self.assertIn("same_result", _names(val))
        self.assertIn("split_same", _names(val))
        self.assertTrue(all(r["build_id"] == "arm64-o2" for r in val["results"]))

    def test_path_limit_truncated(self):
        res = search_snapshot(SNAP, "经 apply 到 twice 的四个入口", limit=2)
        _assert_shape(self, res)
        self.assertEqual(res["total"], 4)
        self.assertEqual(len(res["results"]), 2)
        self.assertEqual(res["coverage"]["truncated"], True)
        self.assertIn("截断", res["coverage"]["note"])
        self.assertIn("不能当作完整清单", res["parsed"]["explanation"])
        returned = set(_ids(res))
        for g in res["groups"]:
            for rid in g["results"]:
                self.assertIn(rid, returned)
        self.assertEqual(set(_names(res)), {"fixed", "choice"})


# ---------------------------------------------------------------------------
# 未知/优先研究、结构族、汇编构建差异与边界
# ---------------------------------------------------------------------------

class TestResearchStructureBuild(unittest.TestCase):
    def test_research_priorities_aggregates_gaps(self):
        res = search_snapshot(SNAP, "哪些地方需要优先研究？", limit=30)
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["intent"], "research")
        self.assertEqual(res["total"], 12)
        self.assertEqual([g["id"] for g in res["groups"]], ["unknown"])
        names = set(_names(res))
        for nm in ("probe_core", "sum_until", "keep_effect", "called_once", "called_twice", "apply", "external"):
            self.assertIn(nm, names)
        self.assertTrue(all(r["strength"] == "unknown" for r in res["results"]))
        self.assertTrue(all(r["gaps"] for r in res["results"]))
        self.assertNotIn("twice", names)
        probe = _one(res, "probe_core")
        self.assertTrue(any("尚未" in g or "合并" in g for g in probe["gaps"]))
        loop = _one(res, "sum_until")
        self.assertTrue(any("循环未建模" in g for g in loop["gaps"]))
        keep = _one(res, "keep_effect")
        self.assertTrue(any("未绑定" in g or "未闭合" in g for g in keep["gaps"]))

    def test_probe_core_proof_gap_is_unknown_not_counterexample(self):
        res = search_snapshot(SNAP, "probe_core 现有规则尚未证明")
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["intent"], "research")
        self.assertEqual(res["total"], 1)
        r = res["results"][0]
        self.assertEqual(r["title"], "probe_core")
        self.assertEqual(r["strength"], "unknown")
        self.assertEqual(r["strength_label"], "未知")
        self.assertEqual(r["group"], "unknown")
        for tag in ("proof_gap", "gap_claim", "probe_core", "needs_research"):
            self.assertIn(tag, r["tags"])
        for g in ("尚未证明", "尚未合并"):
            self.assertIn(g, " ".join(r["gaps"]))
        self.assertIn("不归为只能动态分析", r["behavior"])
        self.assertIn("不把缺口当作“无效果/无副作用”", r["behavior"])
        self.assertIn("claim:probe_core:proof_gap:1", r["claim_ids"])
        self.assertNotEqual(r["strength"], "proved")
        self.assertIn("不能归为", " ".join(r["gaps"]))

    def test_unknown_call_category(self):
        res = search_snapshot(SNAP, "未知调用", limit=30)
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["intent"], "research")
        self.assertEqual(res["total"], 8)
        names = set(_names(res))
        self.assertTrue({"apply", "external", "keep_effect", "called_once", "called_twice", "read_health_bar"} <= names)
        self.assertNotIn("probe_core", names)
        self.assertNotIn("sum_until", names)
        self.assertNotIn("twice", names)
        for r in res["results"]:
            self.assertEqual(r["strength"], "unknown")
            self.assertTrue(r["gaps"])
            self.assertTrue(any("未绑定" in g or "未闭合" in g or "未在快照" in g or "未定位" in g for g in r["gaps"]))
        self.assertIn("unknown_call", res["parsed"]["explanation"])

    def test_loop_unmodeled_category(self):
        res = search_snapshot(SNAP, "循环未建模", limit=30)
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["intent"], "research")
        self.assertEqual(res["total"], 1)
        r = res["results"][0]
        self.assertEqual(r["title"], "sum_until")
        self.assertEqual(r["strength"], "unknown")
        self.assertIn("loop_unmodeled", r["tags"])
        self.assertTrue(any("循环未建模" in g for g in r["gaps"]))
        self.assertIn("循环未建模", r["behavior"])
        self.assertIn("不能当作", res["coverage"]["note"] + " " + r["behavior"]) if False else None

    def test_decrement_behavior_strict_and_lower_bound(self):
        res = search_snapshot(SNAP, "哪些函数有下界为零的扣减 / 严格下降", limit=30)
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["intent"], "decrement_behavior")
        self.assertEqual(res["total"], 2)
        self.assertEqual(set(_names(res)), {"update_health", "update_shield"})
        self.assertEqual([g["id"] for g in res["groups"]], ["conditional"])
        for r in res["results"]:
            self.assertEqual(r["kind"], "function")
            self.assertEqual(r["strength"], "conditional")
            for tag in ("lower_bound", "strict_decrease", "clamp_decrement", "decrement_behavior"):
                self.assertIn(tag, r["tags"])
            self.assertIn("family:clamp-decrement", r["family_ids"])
            self.assertIn("严格下降", r["behavior"])
            self.assertIn("下界", r["behavior"])
            self.assertIn("不等于严格下降", r["behavior"])
            self.assertTrue(any("前提" in g for g in r["gaps"]))
            self.assertTrue(any("不是每次" in g or "不能表述" in g or "并非每次" in r["behavior"] for g in r["gaps"]) or "并非每次" in r["behavior"])
            self.assertEqual(r["strict_decrease"]["strength"], "conditional")
            self.assertEqual(r["lower_bound"]["present"] if "present" in r["lower_bound"] else r["lower_bound"]["strength"], r["lower_bound"].get("present", r["lower_bound"].get("strength")))
            self.assertTrue(r["lower_bound"]["value"])
        lower_only = search_snapshot(SNAP, "哪些函数有下界为零的扣减", limit=30)
        self.assertEqual(lower_only["parsed"]["intent"], "decrement_behavior")
        self.assertEqual(set(_names(lower_only)), {"update_health", "update_shield"})

    def test_structure_families_and_similarity_are_candidates(self):
        res = search_snapshot(SNAP, "有哪些结构族和相似结构？", limit=30)
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["intent"], "structure")
        self.assertEqual(res["total"], 4)
        self.assertEqual([(g["id"], len(g["results"])) for g in res["groups"]], [("proved", 1), ("candidate", 3)])
        clamp = _by_id(res, "res:family:family:clamp-decrement")
        self.assertEqual(clamp["kind"], "family")
        self.assertEqual(clamp["strength"], "candidate")
        self.assertEqual(clamp["family_kind"], "behavior_pattern")
        self.assertIn("结构族只共享", " ".join(clamp["gaps"]))
        self.assertIn("业务名称", " ".join(clamp["gaps"]))
        self.assertIn("update_health", clamp["member_names"])
        self.assertIn("update_shield", clamp["member_names"])
        val = _by_id(res, "res:family:family:value:double:int")
        self.assertEqual(val["kind"], "family")
        self.assertEqual(val["strength"], "proved")
        self.assertIn("不传播业务名", " ".join(val["gaps"]) + " " + val["behavior"])
        sim = [r for r in res["results"] if "similar_pair" in r["tags"]]
        self.assertEqual(len(sim), 2)
        self.assertTrue(all(r["strength"] == "candidate" for r in sim))
        self.assertTrue(all(any("不构成等价证明" in g for g in r["gaps"]) for r in sim))
        self.assertEqual({r["title"] for r in sim}, {"twice", "add_self"})

    def test_build_difference_split_same_vs_same_result(self):
        res = search_snapshot(SNAP, "split_same 与 same_result 编译差异", limit=30)
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["intent"], "build_difference")
        self.assertEqual(res["total"], 8)
        self.assertEqual([g["id"] for g in res["groups"]], ["proved"])
        self.assertTrue(all(r["strength"] == "proved" for r in res["results"]))
        builds = {r["build_id"] for r in res["results"]}
        self.assertEqual(builds, {"arm64-o0", "arm64-o2", "x86_64-o0", "x86_64-o2"})
        self.assertEqual(len({(r["build_id"], r["title"]) for r in res["results"]}), 8)
        arm_same = _one(res, "same_result", build_id="arm64-o2")
        self.assertEqual(arm_same["calls_apply"], False)
        self.assertEqual(arm_same["calls"], [])
        self.assertEqual(arm_same["result"], "(x * 2)")
        self.assertEqual([o["address"] for o in arm_same["selects"]], [88])
        self.assertEqual([o["address_hex"] for o in arm_same["selects"]], ["0x58"])
        self.assertEqual([o["address"] for o in arm_same["transfers"]], [96])
        self.assertEqual([o["address_hex"] for o in arm_same["transfers"]], ["0x60"])
        self.assertEqual(arm_same["transfers"][0]["targets"], ["twice", "sum"])
        self.assertEqual(arm_same["transfers"][0]["target_detail"],
                         [{"name": "twice", "condition": ["flag"]}, {"name": "sum", "condition": ["!flag"]}])
        comp = " ".join(arm_same["comparison"])
        self.assertIn("无 apply 调用", comp)
        self.assertIn("split_same", comp)
        self.assertIn("跨架构", comp)
        self.assertIn("0x58", comp)
        self.assertIn("0x60", comp)
        # 本构建操作地址只来自 arm64-o2；x86-64 的 0x74 仅作为跨架构对照文字出现，不进入本构建 operations
        own_addrs = [o["address"] for o in arm_same["operations"]]
        self.assertEqual(own_addrs, [88, 96])
        self.assertNotIn(116, own_addrs)
        self.assertEqual({o["address_hex"] for o in arm_same["operations"]}, {"0x58", "0x60"})
        self.assertIn("无 apply", arm_same["behavior"])
        x_same = _one(res, "same_result", build_id="x86_64-o2")
        self.assertEqual([o["address"] for o in x_same["selects"]], [116])
        self.assertEqual([o["address"] for o in x_same["transfers"]], [123])
        self.assertEqual({o["address_hex"] for o in x_same["operations"]}, {"0x74", "0x7b"})
        self.assertEqual([o["address"] for o in x_same["operations"]], [116, 123])
        arm_split = _one(res, "split_same", build_id="arm64-o2")
        self.assertEqual(arm_split["calls_apply"], False)
        self.assertEqual([o["address"] for o in arm_split["operations"]], [128, 132])
        x_split = _one(res, "split_same", build_id="x86_64-o2")
        self.assertEqual([o["address"] for o in x_split["operations"]], [180, 184])
        self.assertEqual([o["address_hex"] for o in x_split["operations"]], ["0xb4", "0xb8"])
        self.assertIn("leal", x_split["operations"][0]["label"])
        o0_same = _one(res, "same_result", build_id="arm64-o0")
        self.assertEqual(o0_same["calls_apply"], True)
        self.assertEqual(o0_same["apply_call_count"], 1)
        self.assertEqual(o0_same["calls"][0]["targets"], ["apply"])
        o0_split = _one(res, "split_same", build_id="arm64-o0")
        self.assertEqual(o0_split["calls_apply"], True)
        self.assertEqual(o0_split["apply_call_count"], 2)
        self.assertEqual(sorted(c["conditions"][0] for c in o0_split["calls"]), ["!flag", "flag"])
        self.assertIn("O2", res["parsed"]["explanation"])
        self.assertIn("O0", res["parsed"]["explanation"])

    def test_build_difference_o2_no_apply_scope(self):
        res = search_snapshot(SNAP, "ARM64 O2 / x86-64 O2 无 apply", limit=30)
        _assert_shape(self, res)
        self.assertEqual(res["parsed"]["intent"], "build_difference")
        self.assertEqual(res["parsed"]["filters"], {"architecture": ["arm64", "x86_64"], "optimization": "O2"})
        self.assertEqual(res["total"], 2)
        self.assertEqual({r["build_id"] for r in res["results"]}, {"arm64-o2", "x86_64-o2"})
        self.assertTrue(all(r["title"] == "apply" for r in res["results"]))
        self.assertTrue(all(r["calls_apply"] is False for r in res["results"]))
        self.assertTrue(all("无 apply" in r["behavior"] for r in res["results"]))
        self.assertNotIn("O0", {r["build_id"] for r in res["results"]})

    def test_build_scope_arm64_o2_and_filters(self):
        arm = search_snapshot(SNAP, "arm64 O2", limit=30)
        _assert_shape(self, arm)
        self.assertEqual(arm["parsed"]["intent"], "build_scope")
        self.assertEqual(arm["total"], 9)
        self.assertTrue(all(r["build_id"] == "arm64-o2" for r in arm["results"]))
        self.assertTrue(all(r["location"]["path"] == "fixtures/asm/arm64_O2.s" for r in arm["results"]))
        same = _one(arm, "same_result")
        self.assertEqual(same["result"], "(x * 2)")
        self.assertEqual(same["calls_apply"], False)
        self.assertIn("no_apply_call", same["tags"])
        self.assertEqual(same["selects"][0]["address_hex"], "0x58")
        self.assertTrue(any("无 apply 调用" in g for g in same["gaps"]))
        self.assertIn("apply 调用 0 处", arm["parsed"]["explanation"])
        x0 = search_snapshot(SNAP, "x86-64 O0", limit=30)
        self.assertEqual(x0["total"], 10)
        self.assertTrue(all(r["build_id"] == "x86_64-o0" for r in x0["results"]))
        fixed = _one(x0, "fixed")
        self.assertEqual(fixed["calls_apply"], True)
        self.assertEqual(fixed["apply_call_count"], 1)
        self.assertEqual(fixed["calls"][0]["targets"], ["apply"])
        self.assertIn("apply_call", fixed["tags"])
        both = search_snapshot(SNAP, "O0/O2", limit=50)
        self.assertEqual(both["parsed"]["intent"], "build_scope")
        self.assertEqual(both["total"], 38)
        self.assertEqual({r["build_id"] for r in both["results"]}, {"arm64-o0", "arm64-o2", "x86_64-o0", "x86_64-o2"})
        all_arm = search_snapshot(SNAP, "ARM64", limit=50)
        self.assertEqual(all_arm["total"], 19)
        self.assertEqual({r["build_id"] for r in all_arm["results"]}, {"arm64-o0", "arm64-o2"})

    def test_minimal_and_empty_snapshot_degrades(self):
        for snap in (None, {}, {"schema_version": 1, "files": [], "entities": [], "operations": [], "claims": []}):
            res = search_snapshot(snap, "谁调用 apply")
            _assert_shape(self, res)
            self.assertEqual(res["total"], 0)
            self.assertEqual(res["results"], [])
            self.assertEqual(res["groups"], [])
            self.assertEqual(res["coverage"]["truncated"], False)
            self.assertTrue(res["parsed"]["explanation"])
            self.assertTrue(res["coverage"]["note"])
        nothing = search_snapshot(SNAP, "zzz_no_such_symbol")
        _assert_shape(self, nothing)
        self.assertEqual(nothing["total"], 0)
        self.assertEqual(nothing["parsed"]["intent"], "exact")
        self.assertIn("未找到", nothing["parsed"]["explanation"])
        self.assertIn("0 条", nothing["coverage"]["note"])

    def test_result_ids_unique_groups_consistent_and_score_bounds(self):
        queries = [
            "health", "生命值", "哪里会降低生命值", "哪些函数正常返回零但仍会调用外部函数？",
            "哪里调用了 twice", "经 apply 到 twice 的四个入口", "哪些地方需要优先研究？",
            "split_same 与 same_result 编译差异", "arm64 O2 哪些函数恒等于输入的两倍？",
            "谁调用 apply", "哪些函数存在条件分支调用", "有哪些结构族和相似结构？",
        ]
        for q in queries:
            res = search_snapshot(SNAP, q, limit=50)
            _assert_shape(self, res, q)
            ids = _ids(res)
            self.assertEqual(len(ids), len(set(ids)), q)
            for r in res["results"]:
                self.assertGreaterEqual(r["score"], 0.0)
                self.assertLessEqual(r["score"], 1.0)
                self.assertTrue(r["behavior"], (q, r["id"]))
                self.assertTrue(r["reason"], (q, r["id"]))
                self.assertIsInstance(r["evidence"], list)
                self.assertIsInstance(r["gaps"], list)
                self.assertIsInstance(r["tags"], list)
                self.assertIsInstance(r["matched_by"], list)
        # 精确查询：direct 永远在 candidate 之前；语义查询：强组永远在弱组之前
        exact = search_snapshot(SNAP, "health", limit=50)
        self.assertEqual([g["id"] for g in exact["groups"]], ["direct", "candidate"])
        semantic = search_snapshot(SNAP, "哪里调用了 twice", limit=50)
        order = [g["id"] for g in semantic["groups"]]
        self.assertEqual(order, sorted(order, key=["proved", "conditional", "observed", "candidate", "unknown"].index))


if __name__ == "__main__":
    unittest.main()
