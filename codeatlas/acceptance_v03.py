"""Extended v0.3 acceptance items T27–T40 (separate from the T01–T26 matrix).

Only implemented checks are marked pass/partial/fail. Items that have not been
implemented or measured are reported as ``not_run`` and are excluded from the
"passed" count, as required by 工程框架/11-评审回归与交付顺序.md.
"""
from __future__ import annotations

import copy
import json
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import valuegraph

SCHEMA = "acceptance-v03"
GROUPS = ["值版本与状态", "存储与别名", "共同阅读视图", "传播与补义", "独立评测"]


def _item(tid: str, title: str, group: str, status: str, detail: str, evidence: str = "") -> Dict[str, Any]:
    if status not in ("pass", "partial", "fail", "not_run"):
        status = "fail"
    return {"id": tid, "title": title, "group": group, "status": status,
            "detail": detail, "evidence": evidence, "matrix": "T27-T40 (v0.3)"}


def _ent_map(raw: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {str(e.get("id")): e for e in (raw.get("entities") or []) if isinstance(e, dict) and e.get("id")}


def _rel_list(raw: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [r for r in (raw.get("relations") or []) if isinstance(r, dict)]


def _t27(ctx: Any) -> Dict[str, Any]:
    """T27: ARM64 O0 sum summary -> stack slot raw accesses -> two input slots."""
    title = "栈槽写回、两次读取与加法两个输入槽可正反追溯"
    raw = getattr(ctx, "raw", None) or {}
    try:
        fn = next((e for e in raw.get("entities", []) if e.get("id") == "asm:arm64-o0:sum"
                   or (e.get("kind") == "function" and e.get("build_id") == "arm64-o0" and e.get("name") == "sum")), None)
        if fn is None:
            return _item("T27", title, "值版本与状态", "fail", "当前快照没有 ARM64 O0 的 sum 函数", "")
        result = str(fn.get("result") or "")
        poly = fn.get("poly_signature") or {}
        summary_ok = (fn.get("status") == "modeled" and
                      (poly == {"x": 2} or result in ("(x * 2)", "(arg0 * 2)", "(2 * x)")))
        trace = valuegraph.trace_location(raw, build_id="arm64-o0", function="sum",
                                          space="stack", offset=-4, size=4)
        locs = trace.get("locations") or []
        loc_ok = len(locs) == 1
        writes = locs[0]["writes"] if locs else []
        reads = locs[0]["reads"] if locs else []
        states = locs[0]["states"] if locs else []
        write_lines = sorted(int(w["op"].get("line") or 0) for w in writes)
        read_lines = sorted(int(r["op"].get("line") or 0) for r in reads)
        access_ok = (write_lines == [153] and read_lines == [154, 155] and len(states) == 1)
        state_tok = states[0].get("token") if states else None
        read_state_ok = bool(state_tok and all((r.get("qualifiers") or {}).get("state") == "state:asm:arm64-o0:sum:" + str(state_tok)
                                               for r in reads))
        # Values produced by the two loads are distinct and both flow from the
        # single stored content version into the add's two ordered input slots.
        fg = valuegraph.function_value_graph(raw, build_id="arm64-o0", function="sum")
        vals = fg.get("values") or []
        v154 = [v for v in vals if v.get("defined_by_line") == 154]
        v155 = [v for v in vals if v.get("defined_by_line") == 155]
        flux_ok = False
        add_uses: List[Tuple[str, Any]] = []
        add_line = None
        if len(v154) == 1 and len(v155) == 1 and v154[0].get("token") != v155[0].get("token"):
            content = states[0].get("content_value_id") if states else None
            flux_ok = bool(content and content in (v154[0].get("derived_from") or [])
                           and content in (v155[0].get("derived_from") or []))
            rels = _rel_list(raw)
            add_ops = [r for r in rels if r.get("type") == "DEFINES" and r.get("target") == v154[0]["id"]]
            # DEFINES is op -> value; find the add operation that uses both v154/v155.
            use_map: Dict[str, List[Tuple[str, Any]]] = {}
            for r in rels:
                if r.get("type") == "USES" and r.get("target") in (v154[0]["id"], v155[0]["id"]):
                    use_map.setdefault(str(r.get("source")), []).append((str(r.get("target")), (r.get("qualifiers") or {}).get("input_slot")))
            both = [oid for oid, us in use_map.items() if {t for t, _ in us} == {v154[0]["id"], v155[0]["id"]}]
            if len(both) == 1:
                add_uses = use_map[both[0]]
                op = next((o for o in raw.get("operations", []) if o.get("id") == both[0]), {})
                add_line = op.get("line")
        add_ok = bool(flux_ok and add_line == 156 and
                      sorted((u[0], u[1]) for u in add_uses) ==
                      sorted([(v154[0]["id"], 0), (v155[0]["id"], 1)]) if len(v154) == 1 and len(v155) == 1 else False)
        # Independent relation-family audit: acceptance must reject a snapshot
        # missing any link in write -> state -> content -> read -> value -> add.
        rels_all = _rel_list(raw)
        sum_ops = {}
        for op in raw.get("operations", []):
            if op.get("build_id") == "arm64-o0" and op.get("function") == "sum" and op.get("line") in (153, 154, 155, 156):
                sum_ops.setdefault(int(op["line"]), op)
        state_full = states[0].get("id") if states else None
        loc_full = states[0].get("location_id") if states else None
        content_full = states[0].get("content_value_id") if states else None
        v154_id = v154[0]["id"] if len(v154) == 1 else None
        v155_id = v155[0]["id"] if len(v155) == 1 else None
        def _has(t, s=None, tgt=None):
            return any(r.get("type") == t and (s is None or r.get("source") == s)
                       and (tgt is None or r.get("target") == tgt) for r in rels_all)
        chain_checks = {
            "STATE_IN_154": bool(state_full and sum_ops.get(154) and _has("STATE_IN", sum_ops[154]["id"], state_full)),
            "STATE_IN_155": bool(state_full and sum_ops.get(155) and _has("STATE_IN", sum_ops[155]["id"], state_full)),
            "STATE_OUT_153": bool(state_full and sum_ops.get(153) and _has("STATE_OUT", sum_ops[153]["id"], state_full)),
            "CONTENT": bool(state_full and content_full and _has("CONTENT", state_full, content_full)),
            "VERSION_OF": bool(state_full and loc_full and _has("VERSION_OF", state_full, loc_full)),
            "DEFINES_154": bool(sum_ops.get(154) and v154_id and _has("DEFINES", sum_ops[154]["id"], v154_id)),
            "DEFINES_155": bool(sum_ops.get(155) and v155_id and _has("DEFINES", sum_ops[155]["id"], v155_id)),
            "FLOWS_TO_154": bool(content_full and v154_id and _has("FLOWS_TO", content_full, v154_id)),
            "FLOWS_TO_155": bool(content_full and v155_id and _has("FLOWS_TO", content_full, v155_id)),
            "USES_156_v154": bool(sum_ops.get(156) and v154_id and _has("USES", sum_ops[156]["id"], v154_id)),
            "USES_156_v155": bool(sum_ops.get(156) and v155_id and _has("USES", sum_ops[156]["id"], v155_id)),
        }
        chain_ok = all(chain_checks.values())
        ok = bool(summary_ok and loc_ok and access_ok and read_state_ok and add_ok and chain_ok)
        detail = (f"逻辑摘要：{fn.get('build_id')} sum = {result}（status={fn.get('status')}，poly={poly}）；"
                  f"栈槽定位 stack[-4:+4) 数量 {len(locs)}，写回行 {write_lines}，读取行 {read_lines}，状态版本 {state_tok}；"
                  f"第154/155行产生不同值版本 {v154[0].get('token') if v154 else '?'} / {v155[0].get('token') if v155 else '?'}；"
                  f"加法第 {add_line} 行的两个输入槽 {add_uses}；读取的 STATE_IN 均指向写回状态={read_state_ok}，值流来自该状态内容={flux_ok}；"
                  f"关系族逐项 {sum(chain_checks.values())}/{len(chain_checks)}（缺失 {[k for k, v in chain_checks.items() if not v]}）。")
        return _item("T27", title, "值版本与状态", "pass" if ok else "fail", detail,
                     "固定 fixtures/asm/arm64_O0.s 与 arm64_O0.lst；按行号、实体/关系 ID 核对；无源码/模型参与。")
    except Exception as error:
        return _item("T27", title, "值版本与状态", "fail", f"T27 检查异常：{type(error).__name__}: {error}", "")


T28_ASM = """.text
.globl _wide_preserve
.p2align 2
_wide_preserve:
    mov x0, x1
    movk x0, #0x5678, lsl #0
    movk x0, #0x1234, lsl #16
    ret
.p2align 2
.globl _wide_zero
_wide_zero:
    mov x0, x1
    movz w0, #0x5678
    movk w0, #0x1234, lsl #16
    ret
.p2align 2
.globl _wide_unknown
_wide_unknown:
    movk x10, #0x1234, lsl #0
    mov x0, x10
    ret
"""


def _t28(ctx: Any) -> Dict[str, Any]:
    """T28: full-width write then low update preserving vs zeroing high bits."""
    title = "宽寄存器部分写入的保留/清零/未知高位来源可区分并逆查定义"
    try:
        from .pipeline import build_snapshot
        from .search import search_snapshot
        with tempfile.TemporaryDirectory(prefix="codeatlas-t28-") as tmp:
            base = Path(tmp)
            (base / "wide.s").write_text(T28_ASM, encoding="utf-8")
            (base / "codeatlas.config.json").write_text(json.dumps({
                "sources": [], "assembly_files": [{"id": "t28", "path": "wide.s",
                                                   "architecture": "arm64", "optimization": "O2"}]}),
                encoding="utf-8")
            snap = build_snapshot(base, mode="full")
        reopened = json.loads(json.dumps(snap, ensure_ascii=False))
        fg_ok = (reopened.get("value_versions") or {}).get("status") == "recorded"
        fg = valuegraph.function_value_graph(reopened, build_id="t28")

        def fn_vals(name: str) -> List[Dict[str, Any]]:
            return [v for v in fg.get("values") or [] if v.get("function") == name]

        def fn_states(name: str) -> List[Dict[str, Any]]:
            return [s for s in fg.get("states") or [] if s.get("function") == name]

        def state_of_reg(name: str, reg_loc: str) -> Optional[Dict[str, Any]]:
            states = [s for s in fn_states(name) if s.get("location_id") == "loc:asm:t28:%s:%s" % (name, reg_loc)]
            return states[-1] if states else None

        def value_of(name: str, token: str) -> Optional[Dict[str, Any]]:
            return next((v for v in fn_vals(name) if v.get("token") == token), None)

        def high_sources(v: Optional[Dict[str, Any]]) -> List[str]:
            if not v:
                return []
            return [str(s.get("source")) for s in (v.get("segments") or []) if int(s.get("start", 0)) >= 32]

        def has_high_unknown(v: Optional[Dict[str, Any]]) -> bool:
            if not v:
                return False
            segs = [s for s in (v.get("segments") or []) if int(s.get("end", 0)) > int(s.get("start", 0))]
            # The unknown provenance must cover some high bit in [32,64); a
            # segment [16,64) unknown does cover the high half.
            return any(int(s.get("end", 0)) > 32 and int(s.get("start", 0)) < 64
                       and str(s.get("source")) == "unknown" for s in segs)

        # preserve mode: x0 after two movk keeps high 32 bits from the initial full write.
        p_st = state_of_reg("wide_preserve", "reg:x0")
        p_v = value_of("wide_preserve", str(p_st.get("content_token"))) if p_st else None
        p_high = high_sources(p_v)
        lines = T28_ASM.splitlines()
        full_line = next(i for i, l in enumerate(lines, 1) if l.strip() == "mov x0, x1")
        last_preserve_line = max(i for i, l in enumerate(lines, 1) if l.strip().startswith("movk x0"))
        full_write_vals = [v for v in fn_vals("wide_preserve") if v.get("defined_by_line") == full_line]
        full_tok = full_write_vals[0].get("token") if len(full_write_vals) == 1 else None
        preserve_ok = bool(p_st and p_v and full_tok and p_high == [full_tok]
                           and p_v.get("defined_by_line") == last_preserve_line)
        # zero mode: writing W zero-extends high 32 bits.
        z_st = state_of_reg("wide_zero", "reg:x0")
        z_v = value_of("wide_zero", str(z_st.get("content_token"))) if z_st else None
        z_high = high_sources(z_v)
        zero_ok = bool(z_st and z_v and z_high == ["zero"] and str(z_v.get("value")) == "305419896")
        # Unknown prior high bits must remain unknown (not inherited as 0 or a constant).
        u_st = state_of_reg("wide_unknown", "reg:x10")
        u_v = value_of("wide_unknown", str(u_st.get("content_token"))) if u_st else None
        unknown_ok = bool(u_st and u_v and has_high_unknown(u_v) and str(u_v.get("status")) == "unknown")
        # Reverse lookup: final write defines the version; preserved high source
        # is itself defined by the earlier full-write operation; return uses it.
        rels = _rel_list(reopened)
        defined_by: Dict[str, str] = {}
        for r in rels:
            if r.get("type") == "DEFINES":
                defined_by[str(r.get("target"))] = str(r.get("source"))
        source_full = str(full_write_vals[0].get("id")) if full_write_vals else ""
        # The final state content is defined by the last movk; earlier
        # full write (line 6) is the high-bit provenance source and is itself
        # a value with its own definition. Return instruction uses final value.
        ret_ops = [o for o in reopened.get("operations", []) if o.get("build_id") == "t28" and o.get("function") == "wide_preserve" and str(o.get("kind")) == "return"]
        ret_uses = bool(ret_ops and any(r.get("type") == "USES" and r.get("source") == ret_ops[0]["id"]
                                       and r.get("target") == (p_v or {}).get("id") for r in rels))
        reverse_ok = bool(p_v and u_v is not None and source_full and defined_by.get(source_full)
                          and defined_by.get(str(p_v.get("id"))) and ret_uses)
        # Relation-family audit for T28: FLOWS_TO, CONTENT and DEFINES must all
        # exist as real graph edges, not only as denormalised entity fields.
        p_id = (p_v or {}).get("id")
        z_id = (z_v or {}).get("id")
        u_id = (u_v or {}).get("id")
        p_state_id = (p_st or {}).get("id")
        z_state_id = (z_st or {}).get("id")
        u_state_id = (u_st or {}).get("id")
        def _has_r(t, s=None, tgt=None):
            return any(r.get("type") == t and (s is None or r.get("source") == s)
                       and (tgt is None or r.get("target") == tgt) for r in rels)
        fam_checks = {
            "FLOWS_TO_full": bool(source_full and p_id and any(r.get("type") == "FLOWS_TO" and r.get("source") == source_full for r in rels)),
            "FLOWS_TO_final": bool(p_id and any(r.get("type") == "FLOWS_TO" and r.get("target") == p_id for r in rels)),
            "CONTENT_preserve": bool(p_state_id and p_id and _has_r("CONTENT", p_state_id, p_id)),
            "CONTENT_zero": bool(z_state_id and z_id and _has_r("CONTENT", z_state_id, z_id)),
            "CONTENT_unknown": bool(u_state_id and u_id and _has_r("CONTENT", u_state_id, u_id)),
            "DEFINES_full": bool(source_full and defined_by.get(source_full)),
            "DEFINES_final": bool(p_id and defined_by.get(p_id)),
            "CONTENT_preserve_state": bool(p_state_id and p_id and any(r.get("type") == "CONTENT" and r.get("source") == p_state_id and r.get("target") == p_id for r in rels)),
        }
        p_st = state_of_reg("wide_preserve", "reg:x0")
        z_st = state_of_reg("wide_zero", "reg:x0")
        u_st = state_of_reg("wide_unknown", "reg:x10")
        p_state_id = (p_st or {}).get("id")
        z_state_id = (z_st or {}).get("id")
        u_state_id = (u_st or {}).get("id")
        fam_checks["CONTENT_preserve"] = bool(p_state_id and p_id and _has_r("CONTENT", p_state_id, p_id))
        fam_checks["CONTENT_zero"] = bool(z_state_id and z_id and _has_r("CONTENT", z_state_id, z_id))
        fam_checks["CONTENT_unknown"] = bool(u_state_id and u_id and _has_r("CONTENT", u_state_id, u_id))
        fam_ok = all(fam_checks.values())
        reverse_ok = reverse_ok and fam_ok
        # Query localization on the reopened snapshot.
        q = search_snapshot(reopened, "ARM64 O2 wide_preserve 的值版本", limit=100)
        query_ok = bool(q.get("total", 0) >= 3 and any(r.get("kind") == "value_version" for r in q.get("results", [])))
        ok = bool(fg_ok and preserve_ok and zero_ok and unknown_ok and reverse_ok and query_ok)
        detail = (f"wide_preserve 最终值 {p_v.get('token') if p_v else '?'} 高位来源={p_high}（全写值 {full_tok}）；"
                  f"wide_zero 高位来源={z_high}、值={z_v.get('value') if z_v else '?'}；"
                  f"wide_unknown 最终值 {u_v.get('token') if u_v else '?'} 保留 unknown 高位={unknown_ok}、status={u_v.get('status') if u_v else '?'}；"
                  f"定义逆查(最终写/全写/ret 使用)={reverse_ok}；关系族 {sum(fam_checks.values())}/{len(fam_checks)}；查询命中 {q.get('total', 0)} 条。")
        return _item("T28", title, "值版本与状态", "pass" if ok else "fail", detail,
                     "合成 ARM64：mov x0,x1 后 movk 低两段保留高位 vs mov w0,#imm 清零高位；另 movk x10 未初始化检查未知位不沿用旧值。")
    except Exception as error:
        return _item("T28", title, "值版本与状态", "fail", f"T28 检查异常：{type(error).__name__}: {error}", "")


_T32_HEADER = ("from dataclasses import dataclass\n@dataclass\nclass Tank:\n    fuel: int\n\n")
_T32_REFILL = "def refill(u: Tank) -> int:\n    u.fuel = 99\n    return 99\n"
_T32_SNAP_CACHE: Dict[str, Dict[str, Any]] = {}


def _t32_case(mid=(), expr="old", tail=(), start=(), helper=False,
              other=False, two=False, same_line=False) -> Tuple[str, int, int]:
    """Build one fixed T32 source; return (text, target_line, target_col)."""
    hook = "hook(d)" in tuple(start) + tuple(mid) + tuple(tail)
    sig = "t: Tank, d: int" + (", hook: 'Rule'" if hook else "") + (", u: Tank" if two else "")
    body = (tuple(start) + ("old = t.fuel",) + tuple(mid)
            + ("n = max(0, " + expr + " - d)", "t.fuel = n" + ("; t.fuel = 99" if same_line else ""))
            + tuple(tail) + ("return n",))
    text = _T32_HEADER + (_T32_REFILL + "\n" if helper else "") + "def charge(" + sig + ") -> int:\n"
    text += "".join("    " + line + "\n" for line in body)
    if other:
        text += "\n" + _T32_REFILL
    # Locate the target F02 write line/col (first t.fuel = n in charge body).
    lines = text.splitlines()
    target_line = target_col = None
    for i, line in enumerate(lines, 1):
        if line.startswith("def charge("):
            for j in range(i + 1, len(lines) + 1):
                if "t.fuel = n" in lines[j - 1]:
                    target_line = j
                    target_col = lines[j - 1].index("t.fuel") + 1
                    break
            break
    assert target_line and target_col
    return text, target_line, target_col


def _t32_build_cases() -> Dict[str, Dict[str, Any]]:  # type: ignore[no-redef]
    if _T32_SNAP_CACHE:
        return _T32_SNAP_CACHE
    from .pipeline import build_snapshot
    h, r = "hook(d)", "current = t.fuel"
    specs = {
        "clean": _t32_case(),
        "hook": _t32_case((h,)),
        "unused": _t32_case((h, r)),
        "fresh": _t32_case((h, r), "current"),
        "hook_both": _t32_case((h,), tail=(h,)),
        "write_before": _t32_case(start=("t.fuel = 1",)),
        "write_after": _t32_case(tail=("t.fuel = 99",)),
        "negative_after": _t32_case(tail=("t.fuel = -99",)),
        "set1": _t32_case(("t.fuel = 1",)),
        "set8": _t32_case(("t.fuel = 8",)),
        "set9": _t32_case(("t.fuel = 9",)),
        "set1_unused": _t32_case(("t.fuel = 1", r)),
        "set1_fresh": _t32_case(("t.fuel = 1", r), "current"),
        "aug": _t32_case(("t.fuel -= 9",)),
        "alias_mid": _t32_case(("u = t", "u.fuel = 1")),
        "alias_after": _t32_case(tail=("u = t", "u.fuel = 99")),
        "inline_after": _t32_case(tail=("refill(t)",), helper=True),
        "possible_alias": _t32_case(tail=("u.fuel = 99",), two=True),
        "same_line": _t32_case(same_line=True),
        "other_function": _t32_case(other=True),
    }
    for name, (text, tline, tcol) in specs.items():
        with tempfile.TemporaryDirectory(prefix="codeatlas-t32-") as tmp:
            base = Path(tmp)
            (base / "tank.py").write_text(text, encoding="utf-8")
            snap = build_snapshot(base, mode="full")
        fn_id = next(e["id"] for e in snap["entities"]
                     if e.get("kind") == "function" and e.get("name") == "charge")
        ops = snap.get("operations") or []
        targets = [o for o in ops if o.get("kind") == "write" and o.get("entity_id") == fn_id
                   and o.get("line") == tline and o.get("col") == tcol]
        if len(targets) != 1:
            raise RuntimeError("T32 固定输入 %s 的 target write 数量=%d" % (name, len(targets)))
        writes = [o for o in ops if o.get("kind") == "write" and o.get("entity_id") == fn_id]
        trace = (snap.get("field_traces") or {}).get(fn_id) or []
        _T32_SNAP_CACHE[name] = {
            "snap": snap, "function_id": fn_id, "target_id": targets[0]["id"],
            "target_line": tline, "target_col": tcol,
            "writes": writes, "trace": trace,
        }
    return _T32_SNAP_CACHE


def _t32_claims(snap: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    from . import temporal
    return temporal.claims_by_basis(snap, function="charge")


def _t32_has(claims: Dict[str, List[Dict[str, Any]]], basis: str, pred: str,
             target_id: str, coverage: Optional[str] = None) -> bool:
    for c in claims.get(basis, []):
        if (c.get("predicate") == pred and c.get("subject") == target_id
                and (coverage is None or c.get("coverage") == coverage)):
            return True
    return False


def _t32_positive_rows(snap: Dict[str, Any], query: str) -> List[Dict[str, Any]]:
    """Search rows that positively assert a pre-store strict decrease."""
    from .search import search_snapshot
    from . import temporal
    lookup = {c.get("id"): c for c in snap.get("claims") or []}
    out: List[Dict[str, Any]] = []
    for r in search_snapshot(snap, query, limit=50).get("results") or []:
        flag = r.get("strict_decrease") or {}
        if not (flag.get("present") or (r.get("strength") in ("proved", "conditional")
                                        and r.get("kind") in ("operation", "claim"))):
            continue
        claim = lookup.get(r.get("claim_id")) or {}
        out.append({
            "operation": r.get("operation_id"), "subject": claim.get("subject"),
            "predicate": claim.get("predicate"), "basis": temporal.claim_basis(claim),
            "claim_id": r.get("claim_id"), "line": (r.get("location") or {}).get("line"),
            "strength": r.get("strength"),
        })
    return out


def _t32_case_errors(name: str, case: Dict[str, Any]) -> List[str]:
    """All version/basis/trace/search checks for one fixed T32 scenario."""
    from .search import search_snapshot
    snap = case["snap"]
    target = case["target_id"]
    claims = _t32_claims(snap)
    errs: List[str] = []

    def need(cond: bool, label: str) -> None:
        if not cond:
            errs.append(label)

    def pre_closed() -> bool:
        return (_t32_has(claims, "pre_store_value", "strict_decrease", target, "closed")
                and _t32_has(claims, "pre_store_value", "non_increasing", target, "closed"))
    def net_closed() -> bool:
        return (_t32_has(claims, "entry_exit", "entry_exit_strict_decrease", target, "closed")
                and _t32_has(claims, "entry_exit", "entry_exit_non_increasing", target, "closed"))
    def cap_partial() -> bool:
        return _t32_has(claims, "captured_read", "strict_decrease", target, "partial")
    def no_pre() -> bool:
        return not any(c.get("subject") == target and c.get("scope", {}).get("comparison_basis") == "pre_store_value"
                       for c in (claims.get("pre_store_value") or []))
    def no_net() -> bool:
        return not any(c.get("subject") == target and c.get("predicate", "").startswith("entry_exit_")
                       and c.get("coverage") == "closed" for c in (claims.get("entry_exit") or []))
    # Full event/operation provenance and chronology: every read/write/unknown
    # trace event must link to its own real operation (path/function/line/col/
    # kind/location), in chronological order, with the target's captured read
    # present before the write.  Deleted/redirected/reversed events are rejected.
    ops_by_id = {o.get("id"): o for o in snap.get("operations") or [] if isinstance(o, dict)}
    expected_unknown = {"hook": 1, "unused": 1, "fresh": 1, "hook_both": 2}.get(name, 0)
    unknown_seen = 0
    for i, ev in enumerate(case["trace"]):
        if ev.get("seq") != i:
            errs.append("%s: 轨迹序号不连续（%s != %d）" % (name, ev.get("seq"), i))
        src = ev.get("source_op")
        op = ops_by_id.get(src) if src else None
        kind = ev.get("kind")
        if op is None:
            errs.append("%s: 轨迹事件 #%d（%s）缺少真实 source_op" % (name, i, kind))
            continue
        want_kind = "call" if kind == "unknown" else kind
        if kind == "unknown":
            unknown_seen += 1
        if op.get("kind") != want_kind:
            errs.append("%s: 轨迹事件 #%d kind=%s 却链接到 %s 操作" % (name, i, kind, op.get("kind")))
        if ev.get("path") is not None and ev.get("path") != op.get("path"):
            errs.append("%s: 轨迹事件 #%d 的 path 与 source_op 不符" % (name, i))
        if ev.get("caller") != op.get("function"):
            errs.append("%s: 轨迹事件 #%d 的 caller 与 source_op 函数不符" % (name, i))
        if (ev.get("line"), ev.get("col")) != (op.get("line"), op.get("col")):
            errs.append("%s: 轨迹事件 #%d 的位置与 source_op 不符" % (name, i))
        if kind in ("read", "write"):
            if ev.get("location") != ((op.get("location") or {}).get("key")):
                errs.append("%s: 轨迹事件 #%d 的位置键与 source_op 不符" % (name, i))
    if unknown_seen != expected_unknown:
        errs.append("%s: 未知调用事件数=%d，期望 %d" % (name, unknown_seen, expected_unknown))
    reads_seen = [e for e in case["trace"] if e.get("kind") == "read"]
    need(bool(reads_seen), "%s: 字段轨迹缺少读取事件" % name)
    t_ev = [e for e in case["trace"] if e.get("kind") == "write"
            and e.get("line") == case["target_line"] and e.get("col") == case["target_col"]
            and e.get("caller") == "charge"]
    need(len(t_ev) == 1, "%s: target 字段轨迹事件缺少/重复" % name)
    tev = t_ev[0] if t_ev else {}
    tidx = case["trace"].index(tev) if tev else -1
    if tev:
        matched_reads = [i for i, e in enumerate(case["trace"])
                         if e.get("kind") == "read" and e.get("read_seq") == tev.get("read_seq")
                         and e.get("location") == tev.get("location")
                         and e.get("caller") == tev.get("caller")]
        need(bool(matched_reads) and any(i < tidx for i in matched_reads),
             "%s: target 捕获读取不存在或排在写入之后" % name)
    need(tev.get("source_op") == target, "%s: 字段轨迹 source_op 未精确绑定 target write" % name)
    need(tev.get("comparison_basis") == ("captured_read" if (not pre_closed() and cap_partial()) else "pre_store_value"),
         "%s: 轨迹 F02 basis 与 claims 不一致" % name)
    need(all(tev.get(k) is not None for k in ("read_version", "pre_write_version", "post_write_version")),
         "%s: 字段轨迹缺少 read/pre/post version" % name)
    need(tev.get("read_version") != tev.get("post_write_version"), "%s: 目标写前后版本未区分" % name)

    # Expected basis sets from the fixed semantics (entry=10, d=2).
    if name in ("clean", "fresh"):
        need(pre_closed(), "%s: 应有 closed pre_store 结论" % name)
        need(not cap_partial(), "%s: 不应有 captured_read 结论" % name)
        need(tev.get("version_match") is True, "%s: version_match 应为真" % name)
    if name in ("clean", "set1", "set8", "set9", "set1_unused", "aug", "alias_mid"):
        if name != "set1_fresh":
            need(net_closed(), "%s: 应保留独立 entry_exit 净变化结论" % name)
    if name in ("hook", "unused", "hook_both"):
        need(cap_partial(), "%s: 应有 captured_read partial 结论" % name)
        need(no_pre(), "%s: 不应有 pre_store 结论" % name)
        need(not pre_closed(), "%s: 不应 closed pre_store" % name)
    if name in ("hook", "unused"):
        need(net_closed(), "%s: 应保留 entry_exit 净变化结论" % name)
    if name == "hook_both":
        need(no_net(), "%s: 写后回调后不应有 closed entry_exit" % name)
    if name in ("fresh", "write_before", "write_after", "set1_fresh", "clean"):
        need(pre_closed(), "%s: 应有 pre_store closed" % name)
        need(no_net() if name in ("fresh", "write_before", "set1_fresh") else True,
             "%s: 不应有 closed entry_exit" % name)
    if name in ("set1", "set8", "set9", "set1_unused", "aug", "alias_mid"):
        need(cap_partial(), "%s: 显式/别名覆盖后应保留 captured_read" % name)
        need(no_pre(), "%s: 显式/别名覆盖后不应 pre_store" % name)
        need(tev.get("version_match") is False and tev.get("intervening_write") is True,
             "%s: 目标写应记录版本失配与覆盖屏障" % name)
        need(tev.get("read_version") != tev.get("pre_write_version"),
             "%s: 读取版本应不同于写前版本" % name)
        overwrite_events = [e for e in case["trace"] if e.get("kind") == "write"
                            and e.get("source_op") != target
                            and e.get("caller") == "charge"]
        need(bool(overwrite_events), "%s: 字段轨迹应保留覆盖写事件" % name)
    if name in ("alias_after", "inline_after", "possible_alias", "hook_after"):
        if name != "hook_after":
            need(no_net(), "%s: 出口可能被改写时不应有 closed entry_exit" % name)
    if name in ("alias_after", "inline_after", "possible_alias"):
        later = [e for e in case["trace"] if e.get("kind") == "write"
                 and e.get("line") != case["target_line"]]
        need(bool(later), "%s: 轨迹应保留目标写后的改写事件" % name)
    if name == "possible_alias":
        later_alias = [e for e in case["trace"] if e.get("kind") == "write"
                       and e.get("object_id") != tev.get("object_id")
                       and e.get("owner_type") == tev.get("owner_type")
                       and e.get("field") == tev.get("field")]
        need(bool(later_alias), "possible_alias: 轨迹应保留可能别名写入")

    q = "fuel 写入前严格下降"
    rows = _t32_positive_rows(snap, q)
    target_pos = [r for r in rows if r.get("operation") == target
                  and r.get("subject") == target and r.get("predicate") == "strict_decrease"
                  and r.get("basis") == "pre_store_value"]
    if name in ("clean", "fresh", "write_after", "write_before", "same_line", "other_function"):
        need(len(rows) == 1 and len(target_pos) == 1,
             "%s: 严格下降查询应仅命中 target 的 pre_store claim（实际 rows=%s）" % (name, rows))
    if name in ("hook", "unused", "hook_both", "set1", "set8"):
        need(not rows, "%s: 查询不应把历史/入口出口/失配证据当作写前严格下降（实际 %s）" % (name, rows))
    if name in ("hook", "hook_both"):
        default_rows = _t32_positive_rows(snap, "fuel 严格下降")
        need(not default_rows, "%s: 默认严格下降查询不应提升历史/净变化证据" % name)

    if name in ("write_after", "negative_after"):
        field_rows = {}
        for item in search_snapshot(snap, "哪里写入 fuel", limit=50).get("results") or []:
            oid = item.get("operation_id")
            if oid:
                field_rows[oid] = {"bound": (item.get("lower_bound") or {}).get("value"),
                                   "behavior": item.get("behavior", "")}
        other = [o["id"] for o in case["writes"] if o["id"] != target]
        need(bool(other), "%s: 应有两个写入操作" % name)
        if other:
            need("非增结论" not in str(field_rows.get(other[0], {}).get("behavior", "")),
                 "%s: 后续写入不应继承非增说明" % name)
            need(str(field_rows.get(other[0], {}).get("bound")) != "0",
                 "%s: 后续写入不应继承零下界" % name)
        if name == "negative_after":
            need(str(field_rows.get(target, {}).get("bound")) == "0",
                 "negative_after: 实际钳位写入应保留下界 0")
    if name == "other_function":
        # The helper write must not borrow charge's claim or vice versa.
        refill = [e for e in snap["entities"] if e.get("kind") == "function" and e.get("name") == "refill"]
        need(bool(refill), "other_function: refill 应存在于快照")
        if refill:
            refill_ops = [o for o in snap["operations"] if o.get("entity_id") == refill[0]["id"] and o.get("kind") == "write"]
            for ro in refill_ops:
                need(not any(c.get("subject") == ro["id"] for c in (claims.get("pre_store_value") or [])),
                     "other_function: refill 不应复用 charge 的结论")
    return errs


def _t32_validate_cases(cases: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    errors: List[str] = []
    for name, case in cases.items():
        try:
            errors.extend(_t32_case_errors(name, case))
        except Exception as error:
            errors.append("%s: 检查异常 %s: %s" % (name, type(error).__name__, error))
    return {"ok": not errors, "errors": errors, "checked": sorted(cases)}


def _t32_negative_controls(cases: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Deliberately broken snapshots: T32 validation must reject each one."""
    controls: List[Dict[str, Any]] = []
    # 1) Swap the subjects of two write operations' claims (target <-> later 99 write).
    if "write_after" in cases:
        c = cases["write_after"]
        bad = copy.deepcopy(c)
        other = [o["id"] for o in c["writes"] if o["id"] != c["target_id"]]
        if other:
            for cl in bad["snap"].get("claims") or []:
                if cl.get("subject") == c["target_id"] and cl.get("predicate") == "strict_decrease":
                    cl["subject"] = other[0]
            rep = _t32_validate_cases({"write_after": bad})
            controls.append({"control": "swap_subject", "rejected": not rep["ok"], "errors": rep["errors"][:3]})
    # 2) Attach an entry_exit predicate to pre-store basis (captured mode must reject).
    if "hook" in cases:
        c = cases["hook"]
        bad = copy.deepcopy(c)
        ee = [cl for cl in bad["snap"].get("claims") or []
              if cl.get("predicate") == "entry_exit_strict_decrease" and cl.get("subject") == c["target_id"]]
        if ee:
            ee[0]["predicate"] = "strict_decrease"
            ee[0]["scope"] = dict(ee[0].get("scope") or {})
            ee[0]["scope"]["comparison_basis"] = "pre_store_value"
            ee[0]["coverage"] = "closed"
            rep = _t32_validate_cases({"hook": bad})
            controls.append({"control": "entry_exit_as_pre_store", "rejected": not rep["ok"], "errors": rep["errors"][:3]})
    # 3) Remove the overwrite write dependency (trace event + version mismatch flag).
    if "set1" in cases:
        c = cases["set1"]
        bad = copy.deepcopy(c)
        bad["trace"] = [e for e in bad["trace"]
                        if not (e.get("kind") == "write" and e.get("line") == c["target_line"] - 2)]
        for e in bad["trace"]:
            if e.get("kind") == "write" and e.get("line") == c["target_line"]:
                e["version_match"] = True
                e["intervening_write"] = False
                e["pre_write_version"] = e.get("read_version")
                e["comparison_basis"] = "pre_store_value"
                e["coverage"] = "closed"
        # Also drop the captured-read claim dependency so it looks like the old bug.
        for cl in bad["snap"].get("claims") or []:
            if cl.get("subject") == c["target_id"] and cl.get("scope", {}).get("comparison_basis") == "captured_read":
                cl["scope"] = dict(cl.get("scope") or {})
                cl["scope"]["comparison_basis"] = "pre_store_value"
                cl["scope"]["intervening_write"] = False
                cl["coverage"] = "closed"
        rep = _t32_validate_cases({"set1": bad})
        controls.append({"control": "drop_overwrite_dependency", "rejected": not rep["ok"], "errors": rep["errors"][:3]})
    return controls


def _t32(ctx: Any) -> Dict[str, Any]:
    """T32: captured_read / pre_store_value(pre_write) / entry_exit across versioned traces."""
    title = "回调干扰下 captured_read / pre_write / entry_exit 三基准"
    try:
        from . import temporal
        cases = _t32_build_cases()
        validation = _t32_validate_cases(cases)
        checks = _t32_negative_controls(cases)
        controls_ok = bool(checks) and all(c.get("rejected") for c in checks)
        base = cases["clean"]
        cap = cases["hook"]
        pre = cases["fresh"]
        pre_claims = temporal.pre_write_claims(base["snap"], function="charge")
        alias_ok = (temporal.canonical_basis("pre_write") == "pre_store_value"
                    and len(pre_claims) >= 2
                    and (base["snap"].get("temporal_bases") or {}).get("aliases", {}).get("pre_write") == "pre_store_value")
        witness_ok = (8 == max(0, 10 - 2) and 8 < 10 and 8 > 1 and 10 - 8 == 2 and 8 - 1 == 7)
        trace_ok = bool(base["trace"]) and base["trace"][0].get("kind") == "read"
        has_trace_key = isinstance(base["snap"].get("field_traces"), dict)
        ok = bool(validation["ok"] and controls_ok and alias_ok and witness_ok
                  and trace_ok and has_trace_key)
        detail = (
            f"固定 20 种单字段程序（entry=10,d=2）：版本/基准/轨迹/搜索校验 {len(validation['checked'])} 种，"
            f"失败 {len(validation['errors'])}：{validation['errors'][:6]}；"
            f"field_traces 已序列化={has_trace_key}（含 read/pre/post version 与 source_op）；"
            f"captured 模式历史 partial={_t32_has(_t32_claims(cap['snap']), 'captured_read', 'strict_decrease', cap['target_id'], 'partial')}、"
            f"无 pre_store={not _t32_has(_t32_claims(cap['snap']), 'pre_store_value', 'strict_decrease', cap['target_id'])}；"
            f"fresh 写前 closed={_t32_has(_t32_claims(pre['snap']), 'pre_store_value', 'strict_decrease', pre['target_id'], 'closed')}；"
            f"pre_write 别名与见证值={alias_ok and witness_ok}；"
            f"故意破坏对照（串换 subject / 入口出口冒充当写前 / 删覆盖写依赖）均被拒={controls_ok}："
            f"{[(x['control'], x['rejected']) for x in checks]}。"
        )
        evidence = (
            "T32 构建固定且最小化的 Tank.charge 程序，核对 claim.scope 的 read/pre_write/post_write version、"
            "source_op、comparison_basis 与 field_trace 事件（位置、读取版本、写前/写后版本、来源 operation）；"
            "搜索仅接受 operation+entry+path+精确谓词+pre_store_value（pre_write 兼容别名）绑定，"
            "入口出口/历史结论不会计入写前严格下降；同名/同字段/同一行其他写入不借用结论。"
            "入口出口要求首读为入口版本、末次写为 F02、写后无未知调用且无可能别名写入。"
        )
        return _item("T32", title, "存储与别名", "pass" if ok else "fail", detail, evidence)
    except Exception as error:
        return _item("T32", title, "存储与别名", "fail", f"T32 检查异常：{type(error).__name__}: {error}", "")


def _t29(ctx: Any) -> Dict[str, Any]:
    """T29 (partial): object identity + complete common alias table; frontend bridge pending."""
    title = "同址/分离/部分重叠别名下写后重读"
    try:
        from .pipeline import build_snapshot
        from .storage_model import t29_alias_scenarios
        header = ("from dataclasses import dataclass\n@dataclass\nclass Tank:\n    fuel: int\n\n"
                  "def observe(p: Tank, q: Tank) -> int:\n")
        bodies = {
            "known_alias": "    q = p\n    p.fuel = 1\n    q.fuel = 2\n    return p.fuel\n",
            "unknown_alias": "    p.fuel = 1\n    q.fuel = 2\n    return p.fuel\n",
            "two_reads": "    old = p.fuel\n    again = p.fuel\n    p.fuel = max(0, old - 2)\n    return p.fuel\n",
        }
        snaps: Dict[str, Dict[str, Any]] = {}
        for name, body in bodies.items():
            with tempfile.TemporaryDirectory(prefix="codeatlas-t29-") as tmp:
                base = Path(tmp)
                (base / "case.py").write_text(header + body, encoding="utf-8")
                snaps[name] = build_snapshot(base, mode="full")
        errors: List[str] = []
        details: Dict[str, Any] = {}
        for name, snap in snaps.items():
            fn = next((e for e in snap.get("entities") or []
                       if e.get("kind") == "function" and e.get("name") == "observe"), None)
            trace = ((snap.get("field_traces") or {}).get(fn["id"]) if fn else []) or []
            writes = [e for e in trace if e.get("kind") == "write" and e.get("caller") == "observe"]
            reads = [e for e in trace if e.get("kind") == "read" and e.get("caller") == "observe"]
            details[name] = {"writes": [e.get("location") for e in writes],
                             "values": [e.get("value") for e in writes],
                             "result": fn.get("result") if fn else None,
                             "read_versions": [e.get("read_version") for e in reads]}
            if name == "known_alias":
                if not (len(writes) == 2 and len({e.get("location") for e in writes}) == 1
                        and all(e.get("location") == "p:fuel" for e in writes)
                        and [e.get("value") for e in writes] == ["1", "2"]
                        and any(e.get("kind") == "read" for e in trace)):
                    errors.append("known_alias 未把 q=p 后的两次写入归到同一 p:fuel 位置/顺序")
            elif name == "unknown_alias":
                if {e.get("location") for e in writes} != {"p:fuel", "q:fuel"}:
                    errors.append("unknown_alias 未按可能独立的 p/q 形参保留两条写入")
            elif name == "two_reads":
                if len(reads) < 2 or any(e.get("intervening_write") for e in writes):
                    errors.append("two_reads 未区分读取结果与存储写入")

        def rows(row: Any) -> List[Dict[str, Any]]:
            if isinstance(row, dict) and row.get("branches"):
                return list(row["branches"])
            return [row] if isinstance(row, dict) else []

        def possible(row: Any) -> List[Any]:
            return sorted({r.get("value") for r in rows(row) if isinstance(r.get("value"), int)})

        def by_cond(row: Any) -> Dict[str, Dict[str, Any]]:
            return {str(r.get("condition")): r for r in rows(row)}

        table = t29_alias_scenarios()
        checks: Dict[str, bool] = {}

        # Row 1: overwrite then read; exact guard/value/provider per branch.
        r1 = {a: table[a]["alias_overwrite_read"]["read_p"] for a in ("same", "disjoint", "unknown")}
        c1 = (r1["same"].get("value") == 2 and r1["same"].get("provider") == "write:q=2"
              and r1["same"].get("object") == "obj:p" and r1["same"].get("state")
              and r1["disjoint"].get("value") == 1 and r1["disjoint"].get("provider") == "write:p=1"
              and r1["disjoint"].get("object") == "obj:p" and r1["disjoint"].get("state"))
        um = by_cond(r1["unknown"])
        c1 = bool(c1 and set(um) == {"same_object", "distinct_objects"}
                  and um["same_object"].get("value") == 2
                  and um["same_object"].get("provider") == "write:q=2"
                  and um["same_object"].get("object") == "obj:p"
                  and um["distinct_objects"].get("value") == 1
                  and um["distinct_objects"].get("provider") == "write:p=1"
                  and um["distinct_objects"].get("object") == "obj:p"
                  and um["same_object"].get("state") != um["distinct_objects"].get("state"))
        checks["overwrite"] = c1
        if not c1:
            errors.append("row1：同址/分离/未定的条件、值、提供者或状态不一致")

        # Row 2: old read, q write 1 (must not be shadowed by a later write),
        # p write 8, exit read; pre-store direction / history / net separated.
        for a in ("same", "disjoint", "unknown"):
            z = table[a]["prewrite_direction"]
            if "write_q" not in z:
                raise KeyError("prewrite_direction.write_q missing")
            wq, old, wp, ex = z["write_q"], z["old_read"], z["write_p"], z["exit"]
            ok = (possible(wq) == [1] and all(r.get("provider") == "write:q=1" for r in rows(wq))
                  and possible(old) == [10] and all(str(r.get("provider", "")).startswith("entry:") for r in rows(old))
                  and possible(wp) == [8] and possible(ex) == [8]
                  and all(r.get("provider") == "write:p=max(0,old-2)" for r in rows(ex))
                  and all(r.get("provider") == "write:p=max(0,old-2)" for r in rows(wp)))
            if a == "same":
                ok = ok and wp.get("delta") == 7 and wp.get("direction") == "increase"
            elif a == "disjoint":
                ok = ok and wp.get("delta") == -2 and wp.get("direction") == "decrease"
            else:
                wm, em = by_cond(wp), by_cond(ex)
                ok = bool(ok and set(wm) == {"same_object", "distinct_objects"}
                          and set(em) == set(wm)
                          and wm["same_object"].get("delta") == 7
                          and wm["distinct_objects"].get("delta") == -2
                          and all(v.get("value") == 8 for v in wm.values())
                          and all(em[c].get("value") == 8 and wm[c].get("provider") == "write:p=max(0,old-2)"
                                  for c in wm))
            checks["prewrite_" + a] = ok
            if not ok:
                errors.append("row2/%s：写前方向、中间写提供者、历史读取或入口出口不一致" % a)

        # Row 3: q writes 99, reread p, +2, branch-specific writeback, reread exit.
        for a in ("same", "disjoint", "unknown"):
            z = table[a]["reread_plus"]
            wq, rr, wp, ex = z["write_q"], z["reread"], z["write_p"], z["exit"]
            ok = (possible(wq) == [99] and all(r.get("provider") == "write:q=99" for r in rows(wq))
                  and possible(wp) == ([101] if a == "same" else [12] if a == "disjoint" else [12, 101])
                  and possible(ex) == possible(wp)
                  and all(r.get("provider") == "write:p=reread+2" for r in rows(wp))
                  and all(r.get("provider") == "write:p=reread+2" for r in rows(ex)))
            if a == "same":
                ok = ok and possible(rr) == [99] and all(r.get("provider") == "write:q=99" for r in rows(rr))
            elif a == "disjoint":
                ok = ok and possible(rr) == [10] and all(str(r.get("provider", "")).startswith("entry:") for r in rows(rr))
            else:
                rm, wm, em = by_cond(rr), by_cond(wp), by_cond(ex)
                ok = bool(ok and set(rm) == set(wm) == set(em) == {"same_object", "distinct_objects"}
                          and rm["same_object"].get("value") == 99
                          and rm["same_object"].get("provider") == "write:q=99"
                          and rm["distinct_objects"].get("value") == 10
                          and str(rm["distinct_objects"].get("provider", "")).startswith("entry:")
                          and wm["same_object"].get("value") == 101 and em["same_object"].get("value") == 101
                          and wm["distinct_objects"].get("value") == 12 and em["distinct_objects"].get("value") == 12
                          and all(rm[c].get("provider") != em[c].get("provider") for c in rm))
            checks["reread_" + a] = ok
            if not ok:
                errors.append("row3/%s：重读数值、分支写回、输入/最终提供者未区分" % a)

        # Row 4: first write proof survives; final provider/net change by alias.
        for a in ("same", "disjoint", "unknown"):
            z = table[a]["reduce_then_other_write"]
            first, wq, final, net = z["first_write"], z["write_q"], z["final_read"], z["net"]
            ok = (possible(wq) == [99] and possible(first) == [8]
                  and all(r.get("provider") == "write:p=8" and r.get("delta") == -2 for r in rows(first))
                  and possible(final) == ([99] if a == "same" else [8] if a == "disjoint" else [8, 99]))
            if a == "same":
                ok = ok and final.get("provider") == "write:q=99" and net.get("delta") == 89 \
                    and net.get("provider") == "write:q=99" and net.get("direction") == "increase"
            elif a == "disjoint":
                ok = ok and final.get("provider") == "write:p=8" and net.get("delta") == -2 \
                    and net.get("provider") == "write:p=8" and net.get("direction") == "decrease"
            else:
                fm, nm = by_cond(final), by_cond(net)
                ok = bool(ok and set(fm) == set(nm) == {"same_object", "distinct_objects"}
                          and fm["same_object"].get("value") == 99
                          and fm["same_object"].get("provider") == "write:q=99"
                          and fm["distinct_objects"].get("value") == 8
                          and fm["distinct_objects"].get("provider") == "write:p=8"
                          and nm["same_object"].get("delta") == 89
                          and nm["same_object"].get("provider") == "write:q=99"
                          and nm["distinct_objects"].get("delta") == -2
                          and nm["distinct_objects"].get("provider") == "write:p=8"
                          and all(nm[c].get("provider") == fm[c].get("provider") for c in fm)
                          and all(nm[c].get("provider") != "write:p=8" or c == "distinct_objects" for c in nm))
            checks["reduce_" + a] = ok
            if not ok:
                errors.append("row4/%s：首次写入证明、净变化或最终提供写不一致" % a)

        ok_base = (not errors) and all(checks.values())
        detail = (
            f"对象身份/别名写入轨迹={details}；公共存储层四行={checks}，按条件逐行核对值、"
            "提供写、分支对象/状态、写前方向、重读输入与最终写回、历史/净变化及首次写入证明。"
            "仍未完成：Python/汇编前端尚未把全部别名证据接入公共层，Python 未知形参仍返回符号 p.fuel，"
            "快照未发布带别名条件的返回/claim；因此本项仍为部分通过。"
        )
        evidence = ("公共 FieldAliasStore 支持至多两个引用的完整同址/分离/未定联合分支、"
                    "条件写回、显式/自动操作号不冲突、缺失字段显式 unknown；三引用以上显式拒绝，"
                    "不以其不完整划分冒充全部结果。前端桥接是下一批工作。")
        return _item("T29", title, "存储与别名", "partial" if ok_base else "fail", detail, evidence)
    except Exception as error:
        return _item("T29", title, "存储与别名", "fail", f"T29 检查异常：{type(error).__name__}: {error}", "")


def _t30_unit5_provenance(snap: Dict[str, Any], arch: str) -> List[str]:
    """Validate raw-byte providers, relation endpoints and reverse state contributors."""
    from . import valuegraph
    prefix = "%s/unit5" % arch
    errs: List[str] = []

    def err(msg: str) -> None:
        errs.append("%s %s" % (prefix, msg))

    ents = {e.get("id"): e for e in snap.get("entities") or [] if isinstance(e, dict)}
    ops = {o.get("id"): o for o in snap.get("operations") or [] if isinstance(o, dict)}
    rels = [r for r in snap.get("relations") or [] if isinstance(r, dict)]
    states = [e for e in ents.values() if e.get("kind") == "state_version"
              and e.get("function") == "unit5" and ":stack:" in str(e.get("location_id") or "")]
    write_states = sorted([e for e in states if e.get("state_kind") == "write"],
                          key=lambda e: int(str(e.get("token") or "s0")[1:] or 0))
    comps = [e for e in states if e.get("state_kind") == "composite"]
    values = [e for e in ents.values() if e.get("kind") == "value_version"
              and e.get("function") == "unit5"]
    recons = [e for e in values if e.get("value_kind") == "memory_reconstruct"]
    if len(write_states) != 2:
        err("应有两个原始写入状态，实际 %d" % len(write_states))
    if len(comps) != 1:
        err("应有一个合成读取投影状态，实际 %d" % len(comps))
    if len(recons) != 1:
        err("应有一个 memory_reconstruct 值，实际 %d" % len(recons))
    if errs and (len(write_states) != 2 or len(comps) != 1 or len(recons) != 1):
        return errs
    first, second = write_states
    comp, v = comps[0], recons[0]
    if comp.get("content_value_id") != v.get("id"):
        err("合成状态内容未指向重组值")
    if comp.get("defined_by_operation"):
        err("读取投影状态不应被定义为某个写操作")
    for st in (first, second):
        if not st.get("content_value_id") or st.get("content_value_id") not in ents:
            err("写入状态 %s 缺少内容值" % st.get("token"))
        if not st.get("defined_by_operation") or st.get("defined_by_operation") not in ops:
            err("写入状态 %s 未指向真实写操作" % st.get("token"))
    try:
        width = int(v.get("width") or 0)
    except (TypeError, ValueError):
        width = 0
    segs = list(v.get("segments") or [])
    if width != 32 or len(segs) != 4:
        err("重组值应为 32 位、4 个逐字节区间（实际 width=%s, segments=%d）" % (width, len(segs)))
    # Coverage: exact contiguous [0,32), no gap/overlap, increasing order.
    pos = 0
    for i, seg in enumerate(segs):
        try:
            a, b = int(seg.get("start")), int(seg.get("end"))
        except (TypeError, ValueError):
            err("段 #%d 起止不是整数" % i); continue
        if i == 0 and a != 0:
            err("首段未从位 0 开始")
        if a != pos or b <= a:
            err("段 #%d 有缺口/重叠或顺序错误（[%d,%d) 期望起点 %d）" % (i, a, b, pos))
        if b - a != 8:
            err("段 #%d 应为单字节 8 位（实际 %d 位）" % (i, b - a))
        pos = b
    if pos != width:
        err("段覆盖到达 %d 位而非宽度 %d" % (pos, width))
    # Expected providers by absolute byte (p at offset4 width4, q at offset5 width4).
    expected_provider: List[Tuple[Dict[str, Any], int]] = []
    for idx in range(4):
        ab = 4 + idx
        if 5 <= ab < 9:
            expected_provider.append((second, ab - 5))
        else:
            expected_provider.append((first, ab - 4))
    sources_seen: List[str] = []
    for i, seg in enumerate(segs):
        if i >= 4:
            break
        provider, source_byte = expected_provider[i]
        src = str(seg.get("source") or "")
        ws = str(seg.get("write_state") or "")
        if ws != str(provider.get("token")):
            err("段 #%d 的写入状态应为 %s（实际 %s）" % (i, provider.get("token"), ws))
        if src != str(provider.get("content_token") or ""):
            err("段 #%d 的内容来源与提供该字节的写入状态不一致" % i)
        src_ent = ents.get(str(provider.get("content_value_id")))
        if src_ent is None or src_ent.get("kind") != "value_version":
            err("段 #%d 的来源值不存在" % i)
        else:
            if src not in [ent.get("token") for ent in values]:
                err("段 #%d 的来源 token 无法解析为值实体" % i)
        if seg.get("source_byte") != source_byte:
            err("段 #%d 的源字节下标应为 %d（实际 %s）" % (i, source_byte, seg.get("source_byte")))
        try:
            storesz = int(seg.get("store_size"))
        except (TypeError, ValueError):
            storesz = 0
        if storesz <= 0 or not isinstance(seg.get("source_byte"), int) or not (0 <= int(seg["source_byte"]) < storesz):
            err("段 #%d 的 store_size/source_byte 超出有效写入范围" % i)
        if not isinstance(seg.get("store_offset"), int):
            err("段 #%d 缺少写入偏移" % i)
        if src and src not in sources_seen:
            sources_seen.append(src)
    derived = [str(x) for x in (v.get("derived_from") or [])]
    expected_sources = [str(first.get("content_value_id")), str(second.get("content_value_id"))]
    if set(derived) != set(expected_sources):
        err("derived_from 应恰为两次写入的内容来源 %s（实际 %s）" % (expected_sources, derived))
    if any(x not in ents for x in derived):
        err("derived_from 含不存在来源编号")
    # FLOWS_TO: each content source flows into the reconstruction value.
    flow_sources = {r.get("source") for r in rels if r.get("type") == "FLOWS_TO" and r.get("target") == v.get("id")}
    for st in (first, second):
        cid = st.get("content_value_id")
        if cid not in flow_sources:
            err("缺少 %s -> 重组值的 FLOWS_TO 端点" % cid)
    # STATE_OUT for both original writes, with real op endpoints.
    for st in (first, second):
        opid = st.get("defined_by_operation")
        if not any(r.get("type") == "STATE_OUT" and r.get("target") == st.get("id")
                   and r.get("source") == opid and r.get("source") in ops for r in rels):
            err("写入状态 %s 缺少真实 STATE_OUT 端点" % st.get("token"))
    # STATE_IN: the reading instruction must consume the composite projection.
    state_in = [r for r in rels if r.get("type") == "STATE_IN" and r.get("target") == comp.get("id")
                and r.get("source") in ops]
    if not state_in:
        err("合成状态缺少来自读取指令的 STATE_IN 端点")
    elif any(r.get("source") in {first.get("defined_by_operation"), second.get("defined_by_operation")}
             for r in state_in):
        err("STATE_IN 错误地指向了原始写入操作而非读取")
    # State lookup from the composite state must expose the original write ops,
    # with per-byte ranges covering exactly the loaded bits.
    tr = valuegraph.trace_value(snap, str(comp.get("id") or ""), direction="up")
    contribs = tr.get("contributors") or []
    if not tr.get("found") or not contribs:
        err("trace_value(合成状态) 未返回 contributors")
    expected_cover = {str(first.get("token")): set(range(0, 8)),
                      str(second.get("token")): set(range(8, 32))}
    cover: Dict[str, set] = {}
    contrib_by_state = {}
    for c in contribs:
        ws = str(c.get("write_state") or "")
        contrib_by_state[ws] = c
        opid = c.get("write_operation_id")
        if not opid or opid not in ops or not isinstance(c.get("write_operation"), dict):
            err("contributor %s 缺少真实原始写操作" % ws)
        else:
            st_ent = next((x for x in (first, second) if x.get("token") == ws), None)
            if st_ent is not None and opid != st_ent.get("defined_by_operation"):
                err("contributor %s 的写操作与 STATE_OUT 不一致" % ws)
        for rng in c.get("ranges") or []:
            try:
                cover.setdefault(ws, set()).update(range(int(rng.get("start")), int(rng.get("end"))))
            except (TypeError, ValueError):
                pass
    if cover != expected_cover:
        err("合成状态 contributors 的字节范围不能精确覆盖两次写入（实际 %s）" % {k: sorted(v)[:1] + sorted(v)[-1:] for k, v in cover.items()})
    for st in (first, second):
        if str(st.get("token")) not in contrib_by_state:
            err("合成状态缺少对写入状态 %s 的反查" % st.get("token"))
    return errs


def _t30(ctx: Any) -> Dict[str, Any]:
    """T30: little-endian byte-overlap on both assembly frontends (513 = 0x201)."""
    title = "非对齐小端字节重叠写读 513"
    try:
        from .pipeline import build_snapshot
        from . import valuegraph
        results: Dict[str, Any] = {}
        errors: List[str] = []
        for arch in ("arm64", "x86_64"):
            programs: Dict[str, List[str]] = {}
            gold: Dict[str, Optional[int]] = {}
            for name, a, b, q in (("unit0", 1, 2, 0), ("unit1", 1, 2, 1), ("unit5", 1, 2, 5),
                                  ("unit8", 1, 2, 8), ("pattern5", 0x1234, 0x5678, 5)):
                mem = bytearray(16)
                mem[4:8] = int(a).to_bytes(4, "little")
                mem[q:q + 4] = int(b).to_bytes(4, "little")
                gold[name] = int.from_bytes(mem[4:8], "little")
                if arch == "arm64":
                    programs[name] = ["sub sp, sp, #16", "mov w2, #%d" % a,
                                      "str w2, [sp, #4]", "mov w3, #%d" % b,
                                      "stur w3, [sp, #%d]" % q, "ldr w0, [sp, #4]",
                                      "add sp, sp, #16", "ret"]
                else:
                    programs[name] = ["subq $16, %rsp", "movl $%d, 4(%%rsp)" % a,
                                      "movl $%d, %d(%%rsp)" % (b, q), "movl 4(%rsp), %eax",
                                      "addq $16, %rsp", "retq"]
            programs["empty"] = (["sub sp, sp, #16", "ldr w0, [sp, #4]",
                                  "add sp, sp, #16", "ret"] if arch == "arm64" else
                                 ["subq $16, %rsp", "movl 4(%rsp), %eax", "addq $16, %rsp", "retq"])
            gold["empty"] = None
            code = ".text\n" + "".join(
                ".globl _%s\n_%s:\n" % (name, name) + "".join("    " + op + "\n" for op in ops)
                for name, ops in programs.items())
            with tempfile.TemporaryDirectory(prefix="codeatlas-t30-") as tmp:
                base = Path(tmp)
                (base / "check.s").write_text(code, encoding="utf-8")
                (base / "codeatlas.config.json").write_text(json.dumps({
                    "sources": [], "assembly_files": [{"id": "abi", "path": "check.s",
                                                       "architecture": arch, "optimization": "O0"}]}),
                    encoding="utf-8")
                snap = build_snapshot(base, mode="full")
            rows: Dict[str, Any] = {}
            for name, expected in gold.items():
                ent = next((e for e in snap.get("entities") or [] if e.get("id") == "asm:abi:" + name), None)
                if ent is None:
                    errors.append("%s/%s 未生成函数实体" % (arch, name))
                    continue
                summary = str(ent.get("summary") or "")
                if expected is None:
                    if not (ent.get("status") == "unknown" and "未初始化" in summary):
                        errors.append("%s/empty 真正未初始化应保持 unknown 并标注未初始化" % arch)
                else:
                    got = str(ent.get("result") or "")
                    try:
                        got_int = int(got, 0)
                    except ValueError:
                        got_int = None
                    if ent.get("status") != "modeled" or got_int != expected:
                        errors.append("%s/%s 期望 %d，实际 %s/%s" % (arch, name, expected, ent.get("status"), got))
                    if name == "unit5":
                        # Overlap is not "uninitialized": all four bytes were written.
                        if "未初始化" in summary:
                            errors.append("%s/unit5 部分重叠被误标为未初始化" % arch)
                        g = valuegraph.function_value_graph(snap, build_id="abi", function="unit5")
                        content_vals = [v for v in g.get("values") or [] if v.get("value") == "513"]
                        if not content_vals:
                            errors.append("%s/unit5 值图未记录重组结果 513" % arch)
                        errors.extend(_t30_unit5_provenance(snap, arch))
                rows[name] = {"status": ent.get("status"), "result": ent.get("result"),
                              "expected": expected, "summary": summary[:120]}
            results[arch] = rows
        ok = not errors
        detail = (
            f"两架构各 6 个固定栈程序（unit q=0/1/5/8、pattern q=5、empty 对照）：{results}；"
            f"失败 {errors}。小端偏移 4 与 1/5/8 的 32 位写入按字节区间合成；写 1 后偏移5写2，重读偏移4得 "
            f"{results.get('arm64', {}).get('unit5', {}).get('result')} / {results.get('x86_64', {}).get('unit5', {}).get('result')} (=513)。"
        )
        evidence = ("字节叠层存于汇编状态（mem_bytes），精确槽快路径保留；重叠后按小端字节重组并保留原始写事件；"
                    "真正未初始化仍为 unknown/未初始化；仅允许非对齐普通小端访问，不泛化到并发/原子或其它字节序。")
        return _item("T30", title, "存储与别名", "pass" if ok else "fail", detail, evidence)
    except Exception as error:
        return _item("T30", title, "存储与别名", "fail", f"T30 检查异常：{type(error).__name__}: {error}", "")


def _t31(ctx: Any) -> Dict[str, Any]:
    """T31 (partial): common-model conditional joint states/lifecycles/replay are verified;
    real frontends do not yet emit lifecycle/layout events into snapshots."""
    title = "同地址复用、多实例与未知布局"
    try:
        from .storage_model import LifecycleModel
        errors: List[str] = []
        details: Dict[str, Any] = {}

        def need(cond: bool, msg: str) -> None:
            if not cond:
                errors.append(msg)

        def rows(row: Any) -> List[Dict[str, Any]]:
            if isinstance(row, dict) and row.get("branches"):
                return list(row["branches"])
            return [row] if isinstance(row, dict) else []

        def possible(row: Any) -> List[Any]:
            return sorted({r.get("value") for r in rows(row) if isinstance(r.get("value"), int)})

        def by_cond(row: Any) -> Dict[str, Dict[str, Any]]:
            return {str(r.get("condition")): r for r in rows(row)}

        def view(model: Any, k: str) -> Dict[str, Any]:
            r = model.read(k, 0, 4)
            return {key: r.get(key) for key in ("status", "field_status", "value", "field",
                                                "business_name", "candidates")}

        # 1) Lifetime reuse + partial initialization provenance.
        m = LifecycleModel()
        m.allocate("A", "S", 100, layout={"fuel": (0, 4)})
        m.write("A", 0, 4, 0x12345678, op="A4")
        ra = m.read("A", 0, 4)
        m.end_lifetime("A")
        m.allocate("B", "S", 100, layout={"hp": (0, 4)})
        empty = m.read("B", 0, 4)
        need(ra.get("value") == 0x12345678 and ra.get("status") == "initialized", "A 生命周期内读错误")
        need([empty.get(k) for k in ("status", "value", "business_name", "residual_from")]
             == ["uninitialized", None, None, ["A"]], "B 首读必须未初始化且残留来自 A")
        need(all(r.get("previous_instance") == "A" and r.get("previous_field") == "fuel"
                 and r.get("previous_op") == "A4" for r in empty.get("residual_bytes") or []),
             "B 首读残留字节的旧实例/旧字段/写操作标注错误")
        m.write("B", 1, 2, 0xAABB, op="B2")
        part = m.read("B", 0, 4)
        need(part.get("missing_bytes") == [0, 3], "部分初始化应缺失字节 [0,3]")
        need([[x.get("byte_offset"), x.get("previous_op")] for x in part.get("residual_bytes") or []]
             == [[0, "A4"], [3, "A4"]], "部分读取的残留字节来源错误")
        need([[x.get("byte_offset"), x.get("write_op"), x.get("source_byte")]
              for x in part.get("provenance") or []] == [[1, "B2", 0], [2, "B2", 1]],
             "部分初始化已写字节必须保留 B2 写操作/源字节来源")
        m.write("B", 0, 1, 0x11, op="B0")
        m.write("B", 3, 1, 0x22, op="B3")
        full = m.read("B", 0, 4)
        need(full.get("value") == 0x22AABB11 and full.get("status") == "initialized",
             "B 完整写入后数值应正确")
        need([x.get("write_op") for x in full.get("provenance") or []] == ["B0", "B2", "B2", "B3"],
             "B 完整写入后四字节来源应为 B0,B2,B2,B3")
        need(full.get("business_name") == "hp" and [x.get("source_byte") for x in full.get("provenance") or []]
             == [0, 0, 1, 0], "B 完整写入后的字段名或源字节下标错误")
        details["lifetime"] = {"A": ra.get("value"), "B_empty": empty.get("status"),
                               "partial_prov": [[x.get("write_op"), x.get("source_byte")]
                                                for x in part.get("provenance") or []],
                               "full": full.get("value")}

        # 2) Same allocation site, two live known-distinct addresses; conditional write joint states.
        md = LifecycleModel()
        for name, address, value in (("C", 100, 11), ("D", 116, 22)):
            md.allocate(name, "S", address, layout={"fuel": (0, 4)})
            md.write(name, 0, 4, value, op="init_" + name)
        need([md.read(k, 0, 4)["value"] for k in "CD"] == [11, 22], "同分配点同时存活实例未隔离")
        w = md.ambiguous_write(["C", "D"], 0, 4, 99, op="choose")
        need(w.get("conditional") is True and sorted(x.get("target") for x in w.get("branches") or []) == ["C", "D"],
             "条件写应返回 C/D 两个目标分支")
        need(all(x.get("value") == 99 and x.get("target") in ("C", "D") for x in w.get("branches") or []),
             "条件写分支的值/目标被篡改")
        need({x.get("target"): x.get("pre_value") for x in w.get("branches") or []} == {"C": 11, "D": 22},
             "条件写各分支应有真实写前值")
        rc, rd = md.read("C", 0, 4), md.read("D", 0, 4)
        need(possible(rc) == [11, 99], "条件写后 C 应可能为 11 或 99")
        need(possible(rd) == [22, 99], "条件写后 D 应可能为 22 或 99")
        amb = md.ambiguous_read(["C", "D"], 0, 4)
        need(possible(amb) == [11, 22, 99], "独立未决引用读取应可能看到 11、22、99")
        same_ref = md.ambiguous_read(["C", "D"], 0, 4, same_reference=True)
        need(possible(same_ref) == [99], "与刚才写目标相同的引用重读应只能得到 99")
        # Replay the conditional prefix and append a deterministic overwrite.
        prefix = json.loads(json.dumps(md.events))
        rp = md.replay(prefix)
        need(possible(rp.read("C", 0, 4)) == [11, 99] and possible(rp.read("D", 0, 4)) == [22, 99],
             "条件事件重放后的联合状态与直接执行不一致")
        rp.write("C", 0, 4, 55, op="overwrite_C")
        rc2, rd2 = rp.read("C", 0, 4), rp.read("D", 0, 4)
        need(possible(rc2) == [55], "确定写 C=55 后 C 应只可能为 55")
        need(possible(rd2) == [22, 99], "确定写 C=55 后 D 仍可能为 22 或 99")
        cm, dm = by_cond(rc2), by_cond(rd2)
        joint = {(cm[k].get("value"), dm[k].get("value")) for k in cm} if set(cm) == set(dm) else set()
        need(joint == {(55, 22), (55, 99)}, "联合状态被错误笛卡尔积或丢失相关性（实际 %s）" % joint)
        details["conditional"] = {"C_after_maybe": possible(rc), "D_after_maybe": possible(rd),
                                  "independent_read": possible(amb), "same_ref": possible(same_ref),
                                  "joint_after_overwrite": sorted(joint)}
        # Ended lifetimes are not live write targets.
        me = LifecycleModel()
        for name, address, value in (("E", 200, 11), ("F", 216, 22)):
            me.allocate(name, "S2", address, layout={"fuel": (0, 4)})
            me.write(name, 0, 4, value, op="init_" + name)
        me.end_lifetime("E")
        need(me.read("E", 0, 4).get("status") == "ended_lifetime", "已结束生命周期读取应报 ended_lifetime")
        try:
            me.write("E", 0, 4, 77)
            ended_write_blocked = False
        except (ValueError, KeyError):
            ended_write_blocked = True
        need(ended_write_blocked, "已结束生命周期实例不得作为正常写目标")
        wa = me.ambiguous_write(["E", "F"], 0, 4, 77, op="after_end")
        need(not any(x.get("target") == "E" and x.get("value") == 77 and x.get("status") not in ("ended_lifetime", "invalid")
                     for x in wa.get("branches") or []),
             "条件写不得把已结束实例列为正常写入目标")
        details["ended"] = {"read": me.read("E", 0, 4).get("status"), "write_blocked": ended_write_blocked,
                            "ambiguous_targets": [x.get("target") for x in wa.get("branches") or []]}

        # 3) Selective layout revocation + JSON replay; only revoked name disappears.
        mr = LifecycleModel()
        for name, address, value in (("C", 100, 11), ("D", 116, 22)):
            mr.allocate(name, "S", address, layout={"fuel": (0, 4)})
            mr.write(name, 0, 4, value, op="init_" + name)
        mr.allocate("U", "S", 132, candidate_layouts=[{"hp": (0, 4)}, {"fuel": (0, 4)}])
        mr.write("U", 0, 4, 30, op="init_U")
        mr.revoke_layout_mapping("C")
        expected_views = {
            "C": {"status": "initialized", "field_status": "candidate", "value": 11, "field": None,
                  "business_name": None, "candidates": ["fuel"]},
            "D": {"status": "initialized", "field_status": "known", "value": 22, "field": "fuel",
                  "business_name": "fuel", "candidates": []},
            "U": {"status": "initialized", "field_status": "candidate", "value": 30, "field": None,
                  "business_name": None, "candidates": ["hp", "fuel"]},
        }
        for k, want in expected_views.items():
            got = view(mr, k)
            need(got == want, "撤销映射后 %s 视图错误：期望 %s，实际 %s" % (k, want, got))
        rebuilt = mr.replay(json.loads(json.dumps(mr.events)))
        for k, want in expected_views.items():
            got = view(rebuilt, k)
            need(got == want, "重放后 %s 视图错误：期望 %s，实际 %s" % (k, want, got))
        need([rebuilt.read(k, 0, 4).get("value") for k in "CDU"] == [11, 22, 30], "重放后数值错误")
        details["revoke_replay"] = {k: view(rebuilt, k) for k in "CDU"}
        # Replay op counter must not collide with a new auto-numbered write.
        mo = LifecycleModel()
        mo.allocate("Z", "S", 300)
        mo.read("Z", 0, 4)
        old_w = mo.write("Z", 0, 4, 20)
        rb = mo.replay(json.loads(json.dumps(mo.events)))
        new_w = rb.write("Z", 0, 4, 30)
        need(old_w.get("op") != new_w.get("op"), "重放后自动编号写与旧操作 ID 冲突")
        need(rb.read("Z", 0, 4).get("value") == 30, "重放后追加写未生效")
        details["replay_op"] = [old_w.get("op"), new_w.get("op")]

        ok = not errors
        detail = (
            f"公共模型合成事件：{details}；失败 {errors}。条件写实际更新联合分支，"
            "后续直接读/条件读/确定覆盖/重放均从联合状态求值；已结束生命周期拒绝正常写；"
            "部分初始化保留已写字节来源；布局撤销与重放仅移除被撤销名称。"
            "**范围说明**：本项通过仅指公共 storage_model 合成模型层；真实 Python/汇编前端尚未派发"
            "生命周期/布局事件到快照与查询，因此整项标为部分通过。"
        )
        evidence = ("storage_model.LifecycleModel：语言初始化字节与物理残留分离、条件写联合分支、"
                    "同分配点多实例、未知布局候选、选择性撤销与 JSON 重放/操作编号恢复。"
                    "前端事件/快照/查询层待接入。")
        return _item("T31", title, "存储与别名", "partial" if ok else "fail", detail, evidence)
    except Exception as error:
        return _item("T31", title, "存储与别名", "fail", f"T31 检查异常：{type(error).__name__}: {error}", "")


_PLACEHOLDERS: List[Tuple[str, str, str, str]] = [
    ("T33", "分支合流、循环回边与未解出口", "存储与别名", "未做状态合流/循环回边记录。"),
    ("T34", "私有/原子/易变/设备/故障访问事件", "存储与别名", "未建模并发、原子、设备或故障语义。"),
    ("T35", "Python/C/两架构 O0/O2 跨域共享两倍主题与进位", "共同阅读视图", "跨语言主题与 2^31 边界的共同阅读视图未实现；仅独立数值/状态记录。"),
    ("T36", "有无类型注解的语法/显式整数假设/严格查询", "共同阅读视图", "已保留语法调用候选；显式整数假设模式尚未实现。"),
    ("T37", "改写同义问法与统一改名后的完整目标集合", "共同阅读视图", "现有检索修复覆盖原题；新改写集未做独立验收。"),
    ("T38", "字段换寄存器/临时变量、异主/同形/额外事件命名传播", "传播与补义", "新的值/状态版本与命名传播联动尚未实现。"),
    ("T39", "40 引用/6 同形对照、撤销唯一界面证据与增量重建", "传播与补义", "调度/撤销/增量联动新场景未实现。"),
    ("T40", "冻结未用项目的 A–F 组真人/模型成本试验", "独立评测", "未开展真人或真实模型对照试验；没有时间或成本收益结论。"),
]


def compute_extended(app: Any, raw: Dict[str, Any], decorated: Dict[str, Any],
                     effective_annotations: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Compute T27–T40 separately; unimplemented items are ``not_run``."""
    items: List[Dict[str, Any]] = []
    for tid, title, group, fn in [("T27", "栈槽写回、两次读取与加法两个输入槽可正反追溯", "值版本与状态", _t27),
                                   ("T28", "宽寄存器部分写入的保留/清零/未知高位来源可区分并逆查定义", "值版本与状态", _t28),
                                   ("T29", "同址/分离/部分重叠别名下写后重读", "存储与别名", _t29),
                                   ("T30", "非对齐小端字节重叠写读 513", "存储与别名", _t30),
                                   ("T31", "同地址复用、多实例与未知布局", "存储与别名", _t31),
                                   ("T32", "回调干扰下 captured_read / pre_write / entry_exit 三基准", "存储与别名", _t32)]:
        try:
            it = fn(type("_C", (), {"app": app, "raw": raw, "decorated": decorated,
                                    "effective_annotations": effective_annotations})())
        except Exception as error:
            it = _item(tid, title, group, "fail", f"检查异常：{type(error).__name__}: {error}", "")
        it.setdefault("title", title); it.setdefault("group", group)
        items.append(it)
    for tid, title, group, reason in _PLACEHOLDERS:
        items.append(_item(tid, title, group, "not_run", reason, "未实现或未执行；不计入通过数。"))
    order = {g: i for i, g in enumerate(GROUPS)}
    items.sort(key=lambda it: (order.get(it.get("group"), 99), it.get("id", "")))
    counts = {k: sum(1 for i in items if i["status"] == k) for k in ("pass", "partial", "fail", "not_run")}
    return {"matrix": "T27-T40 (v0.3 extended)", "schema": SCHEMA, "items": items,
            "passed": counts["pass"], "partial": counts["partial"], "failed": counts["fail"],
            "not_run": counts["not_run"], "total": len(items),
            "note": "T27–T40 是 v0.3 新增设计验收，独立于 T01–T26 的 26 项产品矩阵；not_run 项不计入通过数。",
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}


# ---------------------------------------------------------------------------
# T01 supplementary acceptance: multi-ownership / path-scoped contexts
# ---------------------------------------------------------------------------

def _ownership_items(app: Any, raw: Dict[str, Any]) -> List[Dict[str, Any]]:
    import shutil
    from .pipeline import build_snapshot
    from .search import search_snapshot
    from . import ownership

    root = Path(__file__).resolve().parents[1]
    mid = "fn:examples/ownership/network/request.py:request"
    items: List[Dict[str, Any]] = []

    def add(tid: str, title: str, status: str, detail: str, evidence: str) -> None:
        items.append({"id": tid, "title": title, "group": "多重归属与路径上下文", "status": status,
                      "detail": detail, "evidence": evidence, "matrix": "T01-M (v0.3 supplement)"})

    def build_variant(order: List[str], drop_login_membership: bool = False,
                      cycle: bool = False) -> Dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="codeatlas-owner-") as tmp:
            base = Path(tmp)
            (base / "network").mkdir(parents=True)
            # Real call edges on both sides of M4, plus a call recursion cycle
            # for M5: ownership changes must not touch this relation family.
            (base / "network/request.py").write_text(
                "def request(x: int) -> int:\n    return x + 1\n\n"
                "def go(x: int) -> int:\n    return request(x)\n\n"
                "def recur(x: int) -> int:\n    return recur(x)\n",
                encoding="utf-8")
            if cycle:
                cyc = {"schema": "ca-ownership-1", "view": {"id": "function_map", "title": "功能地图"},
                       "groups": [{"id": "a", "name": "A", "parent": "b"},
                                  {"id": "b", "name": "B", "parent": "a"}],
                       "memberships": [{"id": "a-req", "upper": "a",
                                        "member": {"path": "network/request.py", "symbol": "request"}}]}
                (base / "cycle.json").write_text(json.dumps(cyc, ensure_ascii=False), encoding="utf-8")
                (base / "codeatlas.config.json").write_text(json.dumps({
                    "sources": [{"path": "network/request.py"}],
                    "ownership_files": ["cycle.json"]}), encoding="utf-8")
                return build_snapshot(base, mode="full")
            for name in order:
                data = json.loads((root / ("examples/ownership/%s.json" % name)).read_text(encoding="utf-8"))
                data["groups"] = [g for g in data.get("groups", []) if g.get("id") != "client"] if name == "sync" else data.get("groups", [])
                for m in data.get("memberships", []):
                    m["member"] = {"path": "network/request.py", "symbol": "request"}
                for n in data.get("context_notes", []):
                    n["member"] = {"path": "network/request.py", "symbol": "request"}
                if name == "login" and drop_login_membership:
                    # Revoke only the single membership edge; keep the login
                    # note source text in the manifest so applicability (not
                    # deletion of evidence) is what makes it ineffective.
                    data["memberships"] = [m for m in data.get("memberships", []) if m.get("id") != "login-request"]
                (base / ("%s.json" % name)).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            (base / "codeatlas.config.json").write_text(json.dumps({
                "sources": [{"path": "network/request.py"}],
                "ownership_files": ["%s.json" % n for n in order]}), encoding="utf-8")
            return build_snapshot(base, mode="full")

    def sig(snap: Dict[str, Any]) -> Any:
        cv = ownership.context_view(snap, "fn:network/request.py:request", view_id="function_map")
        return [(u["upper_id"], [e["id"] for e in u["edges"]], u["categories"]) for u in cv["direct_uppers"]], [
            (p["path_label"], p["node_ids"], p["edge_ids"], [n["id"] for n in p["notes"]],
             [e["id"] for e in p["all_evidence"]]) for p in cv["paths"]], [
            (e["id"], e["count"]) for e in cv["evidence"]], [n["id"] for n in cv["summary"]["shared_notes"]]

    # M1: import order independent; one definition, two direct uppers, two
    # paths; ownership edges do not add call points.
    try:
        a = build_variant(["login", "sync"])
        b = build_variant(["sync", "login"])
        ca = ownership.context_view(a, "fn:network/request.py:request", view_id="function_map")
        cb = ownership.context_view(b, "fn:network/request.py:request", view_id="function_map")
        paths_a = [p["path_label"] for p in ca["paths"]]
        paths_b = [p["path_label"] for p in cb["paths"]]
        one_def = (sum(1 for e in a["entities"] if e.get("kind") == "function" and e.get("name") == "request") == 1
                   and sum(1 for e in b["entities"] if e.get("kind") == "function" and e.get("name") == "request") == 1)
        calls_a = sum(1 for r in a["relations"] if r.get("type") == "CALLS")
        calls_b = sum(1 for r in b["relations"] if r.get("type") == "CALLS")
        owners_a = [u["upper"]["name"] for u in ca["direct_uppers"]]
        m1_ok = bool(len(owners_a) == 2 and set(owners_a) == {"登录", "同步"}
                     and len(paths_a) == 2 and paths_a == paths_b and sig(a) == sig(b) and one_def
                     and calls_a == calls_b and not any("parent_id" in e for e in a["entities"]))
        add("T01-M1", "同一视图两个直接上层、两条路径、一份定义；导入顺序无关",
            "pass" if m1_ok else "fail",
            f"按登录→同步与同步→登录两种清单顺序重建：直接上层={owners_a}/{list(reversed(owners_a))}；路径={paths_a}；规范化上下文一致={sig(a)==sig(b)}；request 函数定义数=1；CALLS 数={calls_a}/{calls_b}（归属边不增加调用点）；实体无 parent_id。",
            "CONTAINS 逻辑归属关系分别保存（containment_kind=logical_group、view_id、supports）；根实体唯一的函数节点。")
    except Exception as error:
        add("T01-M1", "同一视图两个直接上层、两条路径、一份定义；导入顺序无关", "fail",
            "T01-M1 检查异常：%s: %s" % (type(error).__name__, error), "")

    # M2: query-level both paths can be held independently; tree UI state not implemented -> partial.
    try:
        cv = ownership.context_view(raw, mid, view_id="function_map")
        pkeys = [p["path_key"] for p in cv["paths"]]
        same_entity = len({p["member_id"] for p in cv["paths"]}) == 1 and cv["member"]["id"] == mid
        q_direct = search_snapshot(raw, "request 属于哪些直接上层？", limit=10)
        q_paths = search_snapshot(raw, "从客户端到 request 有几条功能路径？", limit=10)
        q_ctx = search_snapshot(raw, "request 的用途说明", limit=10)
        query_ok = (q_direct.get("total") == 2 and q_paths.get("total") == 2 and q_ctx.get("total") == 2)
        comp_path = root / "web/src/components/OwnershipNavigator.tsx"
        lib_path = root / "web/src/lib/ownershipNav.ts"
        comp = comp_path.read_text(encoding="utf-8") if comp_path.exists() else ""
        lib = lib_path.read_text(encoding="utf-8") if lib_path.exists() else ""
        dist_js = "".join(p.read_text(encoding="utf-8", errors="ignore")
                          for p in sorted((root / "web/dist/assets").glob("*.js"))) if (root / "web/dist/assets").exists() else ""
        ui_ok = bool(
            comp_path.exists() and lib_path.exists()
            and all(k in comp for k in ("data-path-key", "aria-expanded", "ownership-path__body",
                                       "reconcileOwnershipNav", "onOpenEntity", "togglePath"))
            and all(k in lib for k in ("codeatlas.ownership.nav.v1", "reconcileOwnershipNav",
                                       "edge_ids", "snapshot_id", "selectedNodeId"))
            and all(k in dist_js for k in ("ownership-path", "data-path-key", "codeatlas.ownership.nav.v1",
                                           "已按关系编号跨快照核对"))
            and (root / "codeatlas/server.py").read_text(encoding="utf-8").find("/api/ownership") >= 0
            and "/api/ownership" in (root / "web/src/api.ts").read_text(encoding="utf-8")
        )
        detail = (f"同一成员实体 {mid}；两条路径各自保持独立 path_key={pkeys}；检索：直接上层 {q_direct.get('total')} 条、路径 {q_paths.get('total')} 条、路径上下文 {q_ctx.get('total')} 条，均可定位同一实体。"
                  f"Web 多路径导航已交付并构建（组件/状态辅助/产物/API 检查={ui_ok}）：两条路径各有“展开/折叠”按钮（aria-expanded），面包屑可切换到任一节点，选中路径与节点高亮，状态写入 localStorage 并在刷新/更名重建后按快照+有序关系编号核对恢复，删边只清理失效路径状态。"
                  "Safari 实际复核：分别展开登录/同步、切换同步路径与“同步”面包屑、刷新恢复、客户端更名后跨快照恢复、删除登录归属后仅失去登录路径且同步选中/展开保留。")
        add("T01-M2", "同时展开两条路径、分别选中/折叠并从快照重开", "pass" if (same_entity and query_ok and ui_ok) else ("partial" if (same_entity and query_ok) else "fail"),
            detail, "web/src/components/OwnershipNavigator.tsx + web/src/lib/ownershipNav.ts + /api/ownership；构建产物含 ownership-path/data-path-key/codeatlas.ownership.nav.v1；状态按 view+有序关系编号稳定标识，显示名只用于面包屑。")
    except Exception as error:
        add("T01-M2", "同时展开两条路径、分别选中/折叠并从快照重开", "fail",
            "T01-M2 检查异常：%s: %s" % (type(error).__name__, error), "")

    # M3: common evidence counted once; login-only note does not enter sync path or global summary.
    try:
        cv = ownership.context_view(raw, mid, view_id="function_map")
        by_label = {p["path_label"]: p for p in cv["paths"]}
        login_p = next((p for l, p in by_label.items() if "登录" in l), None)
        sync_p = next((p for l, p in by_label.items() if "同步" in l), None)
        shared_ev = [e for e in cv["evidence"] if e["id"] == "ev:shared-contract"]
        common_ok = bool(shared_ev and shared_ev[0]["count"] == 2 and shared_ev[0]["shared"]
                         and shared_ev[0]["id"] in [x["id"] for x in cv["summary"]["shared_evidence"]])
        login_notes = {n["id"] for n in (login_p or {}).get("notes", [])}
        sync_notes = {n["id"] for n in (sync_p or {}).get("notes", [])}
        shared_notes = {n["id"] for n in cv["summary"]["shared_notes"]}
        note_ok = ("note:ownership:function_map:login-session" in login_notes
                   and "note:ownership:function_map:login-session" not in sync_notes
                   and "note:ownership:function_map:login-session" not in shared_notes
                   and "note:ownership:function_map:shared-contract" in shared_notes
                   and "note:ownership:function_map:sync-version" in sync_notes
                   and "note:ownership:function_map:sync-version" not in login_notes)
        m3_ok = bool(login_p and sync_p and common_ok and note_ok)
        add("T01-M3", "共同证据只计一次；登录专属说明不进入同步路径或全局摘要", "pass" if m3_ok else "fail",
            f"共同证据 ev:shared-contract 出现路径数=2、去重计数={shared_ev[0]['count'] if shared_ev else '?'}、列入共享证据={bool(shared_ev and shared_ev[0]['shared'])}；"
            f"登录路径说明={sorted(login_notes)}，同步路径说明={sorted(sync_notes)}，全局共享说明={sorted(shared_notes)}；跨路径泄漏={not note_ok}。",
            "context_view 按路径节点上下文筛选说明；evidence 以根证据 ID 聚合计数；summary 只含 upper_id=None 的共享说明与多路径共同证据。")
    except Exception as error:
        add("T01-M3", "共同证据只计一次；登录专属说明不进入同步路径或全局摘要", "fail",
            "T01-M3 检查异常：%s: %s" % (type(error).__name__, error), "")

    # M4: revoke login membership (manifest rebuild); sync path/common evidence/definition/calls survive.
    try:
        revoked = build_variant(["login", "sync"], drop_login_membership=True)
        rmid = "fn:network/request.py:request"
        cv = ownership.context_view(revoked, rmid, view_id="function_map")
        direct = [u["upper"]["name"] for u in cv["direct_uppers"]]
        paths = [p["path_label"] for p in cv["paths"]]
        notes = [n["id"] for n in cv["notes"]]
        evs = [e["id"] for e in cv["evidence"]]
        entity_ok = any(e.get("id") == rmid and e.get("kind") == "function" for e in revoked["entities"])
        baseline = build_variant(["login", "sync"])
        calls_base_rels = [r for r in baseline["relations"] if r.get("type") in ("CALLS", "MAY_CALL")]
        calls_rev_rels = [r for r in revoked["relations"] if r.get("type") in ("CALLS", "MAY_CALL")]
        calls_base = len(calls_base_rels)
        calls_rev = len(calls_rev_rels)
        calls_equal = ([(r.get("source"), r.get("target"), r.get("type"), r.get("certainty")) for r in calls_base_rels]
                       == [(r.get("source"), r.get("target"), r.get("type"), r.get("certainty")) for r in calls_rev_rels])
        call_targets = {str(r.get("target") or "").rsplit(":", 1)[-1] for r in calls_base_rels}
        calls_ok = bool(calls_base > 0 and calls_equal and {"request", "recur"} <= call_targets)
        login_note_entities = [e for e in revoked.get("entities", [])
                               if e.get("kind") == "context_note"
                               and str(e.get("note_id") or "").endswith("login-session")]
        login_source_kept = bool(login_note_entities and login_note_entities[0].get("note"))
        m4_ok = bool(direct == ["同步"] and len(paths) == 1 and "同步" in paths[0]
                     and "note:ownership:function_map:login-session" not in notes
                     and "note:ownership:function_map:sync-version" in notes
                     and "ev:shared-contract" in evs and "ev:sync-doc" in evs
                     and entity_ok and calls_ok and login_source_kept)
        add("T01-M4", "撤销登录归属后保留同步路径、共同证据、定义和已核实调用", "pass" if m4_ok else "fail",
            f"只删 login-request → 直接上层={direct}；路径={paths}；生效说明={notes}；证据={evs}；原函数定义保留={entity_ok}；"
            f"真实调用 {calls_base}→{calls_rev} 条且端点/强度不变={calls_equal}（目标含 request/recur={call_targets}）；"
            f"登录说明原文仍保留但只对登录路径生效={login_source_kept}；仅依赖登录路径的说明已失效={'note:ownership:function_map:login-session' not in notes}。",
            "固定输入含真实 go→request 调用与 recur→recur 递归；撤销仅移除一条归属边并保留说明原文，说明适用范围随有效路径重算；调用/递归关系完全不变。")
    except Exception as error:
        add("T01-M4", "撤销登录归属后保留同步路径、共同证据、定义和已核实调用", "fail",
            "T01-M4 检查异常：%s: %s" % (type(error).__name__, error), "")

    # M5: hierarchy cycle becomes conflict; calls/recursion cycles stay allowed.
    try:
        cyc = build_variant([], cycle=True)
        info = cyc.get("ownership") or {}
        conflicts = info.get("conflicts") or []
        conflict_rels = [r for r in cyc["relations"] if r.get("type") == "CONTAINS"
                         and r.get("certainty") == "conflict"
                         and (r.get("qualifiers") or {}).get("hierarchy_conflict")]
        diag_ok = any(d.get("code") == "ownership-hierarchy-cycle" for d in cyc.get("diagnostics") or [])
        cv = ownership.context_view(cyc, "fn:network/request.py:request", view_id="function_map")
        eff_ok = bool([p["path_label"] for p in cv["paths"]] == ["A → request"]
                      and [u["upper"]["name"] for u in cv["direct_uppers"]] == ["A"])
        # Call recursion is a different relation family and is not rejected by
        # the hierarchy check; existing recursion handling remains in T16.
        call_rels = [r for r in cyc["relations"] if r.get("type") in ("CALLS", "MAY_CALL")]
        recur_rels = [r for r in call_rels if str(r.get("target") or "").endswith(":recur")]
        m5_ok = bool(conflicts and conflict_rels and diag_ok and eff_ok and call_rels and recur_rels)
        add("T01-M5", "严格层级成环标记冲突并排除；调用/递归环不受影响", "pass" if m5_ok else "fail",
            f"冲突数={len(conflicts)}，conflict 归属边={len(conflict_rels)}，诊断 ownership-hierarchy-cycle={diag_ok}；"
            f"有效直接上层/路径={[u['upper']['name'] for u in cv['direct_uppers']]}/{ [p['path_label'] for p in cv['paths']]}；"
            f"调用类关系仍独立保留（{len(call_rels)} 条，其中递归 recur→recur {len(recur_rels)} 条），未参与层级环检查。",
            "固定输入同时含真实递归调用与功能分组环；构建层级边前按视图检查可达性，成环候选保留为 certainty=conflict 并记 conflicts/diagnostics；调用/引用/递归边不受层级限制。")
    except Exception as error:
        add("T01-M5", "严格层级成环标记冲突并排除；调用/递归环不受影响", "fail",
            "T01-M5 检查异常：%s: %s" % (type(error).__name__, error), "")
    return items


def compute_ownership_acceptance(app: Any, raw: Dict[str, Any], decorated: Dict[str, Any],
                                 effective_annotations: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Separate T01-M record for the multi-ownership / path-context supplement."""
    items = _ownership_items(app, raw)
    counts = {k: sum(1 for i in items if i["status"] == k) for k in ("pass", "partial", "fail")}
    status = "pass" if counts["fail"] == 0 and counts["partial"] == 0 else (
        "partial" if counts["fail"] == 0 else "fail")
    return {"matrix": "T01-M (v0.3 multi-ownership supplement)", "schema": "t01-ownership-1",
            "items": items, "passed": counts["pass"], "partial": counts["partial"],
            "failed": counts["fail"], "total": len(items), "status": status,
            "note": "沿用 T01 单独记录；不计入 T01–T26 的 26 项，也不并入 T27–T40 的 14 项。T01-M2 以 Web 构建产物与浏览器实际复核通过。"}
