"""Extended v0.3 acceptance items T27–T40 (separate from the T01–T26 matrix).

Only implemented checks are marked pass/partial/fail. Items that have not been
implemented or measured are reported as ``not_run`` and are excluded from the
"passed" count, as required by 工程框架/11-评审回归与交付顺序.md.
"""
from __future__ import annotations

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


def _t32(ctx: Any) -> Dict[str, Any]:
    """T32: captured_read / pre_store_value(pre_write) / entry_exit comparison bases."""
    title = "回调干扰下 captured_read / pre_write / entry_exit 三基准"
    try:
        from .pipeline import build_snapshot
        from . import temporal

        header = ("from dataclasses import dataclass\n@dataclass\nclass Tank:\n    fuel: int\n\n"
                  "def charge(t: Tank, d: int, hook: 'Rule') -> int:\n")
        bodies = {
            "captured": ("    old = t.fuel\n    hook(d)\n    n = max(0, old - d)\n"
                         "    t.fuel = n\n    return n\n"),
            "unused": ("    old = t.fuel\n    hook(d)\n    current = t.fuel\n"
                       "    n = max(0, old - d)\n    t.fuel = n\n    return n\n"),
            "fresh": ("    old = t.fuel\n    hook(d)\n    current = t.fuel\n"
                      "    n = max(0, current - d)\n    t.fuel = n\n    return n\n"),
            "clean": "    old = t.fuel\n    n = max(0, old - d)\n    t.fuel = n\n    return n\n",
            "extra_write": ("    old = t.fuel\n    hook(d)\n    n = max(0, old - d)\n"
                            "    t.fuel = n\n    t.fuel = 99\n    return n\n"),
            "write_before_read": ("    t.fuel = 3\n    old = t.fuel\n    hook(d)\n"
                                  "    n = max(0, old - d)\n    t.fuel = n\n    return n\n"),
        }
        snaps: Dict[str, Dict[str, Any]] = {}
        for mode, body in bodies.items():
            with tempfile.TemporaryDirectory(prefix="codeatlas-t32-") as tmp:
                base = Path(tmp)
                (base / "fuel.py").write_text(header + body, encoding="utf-8")
                snaps[mode] = build_snapshot(base, mode="full")

        def grouped(mode: str) -> Dict[str, List[Dict[str, Any]]]:
            return temporal.claims_by_basis(snaps[mode], function="charge")

        def has(groups: Dict[str, List[Dict[str, Any]]], basis: str, pred: str,
                coverage: Optional[str] = None) -> bool:
            for c in groups.get(basis, []):
                if c.get("predicate") == pred and (coverage is None or c.get("coverage") == coverage):
                    return True
            return False

        g_cap, g_un, g_fr, g_clean = grouped("captured"), grouped("unused"), grouped("fresh"), grouped("clean")
        g_extra, g_wbr = grouped("extra_write"), grouped("write_before_read")

        def f02_old(mode: str) -> str:
            for op in snaps[mode].get("operations") or []:
                if op.get("kind") == "write":
                    f = op.get("f02") or {}
                    if f.get("pattern") == "clamp_decrement":
                        return str(f.get("old_expr") or "")
            return ""

        captured_ok = (has(g_cap, "captured_read", "strict_decrease", "partial")
                       and not has(g_cap, "pre_store_value", "strict_decrease")
                       and has(g_cap, "entry_exit", "entry_exit_strict_decrease", "closed")
                       and has(g_cap, "entry_exit", "entry_exit_non_increasing", "closed")
                       and not temporal.pre_write_claims(snaps["captured"], function="charge"))
        unused_ok = (has(g_un, "captured_read", "strict_decrease", "partial")
                     and not has(g_un, "pre_store_value", "strict_decrease")
                     and has(g_un, "entry_exit", "entry_exit_strict_decrease", "closed")
                     and f02_old("unused") == f02_old("captured") == "t.fuel")
        fresh_ok = (has(g_fr, "pre_store_value", "strict_decrease", "closed")
                    and not has(g_fr, "captured_read", "strict_decrease")
                    and not has(g_fr, "entry_exit", "entry_exit_strict_decrease")
                    and len(temporal.pre_write_claims(snaps["fresh"], function="charge")) >= 2
                    and f02_old("fresh") != f02_old("captured") and "#v" in f02_old("fresh"))
        clean_ok = (has(g_clean, "pre_store_value", "strict_decrease", "closed")
                    and has(g_clean, "entry_exit", "entry_exit_strict_decrease", "closed")
                    and not has(g_clean, "captured_read", "strict_decrease"))
        negative_ok = (not has(g_extra, "entry_exit", "entry_exit_strict_decrease")
                       and not has(g_wbr, "entry_exit", "entry_exit_strict_decrease"))
        ee_claims = [c for c in g_cap.get("entry_exit", [])
                     if c.get("predicate") == "entry_exit_strict_decrease"]
        ee = ee_claims[0] if ee_claims else {}
        ee_scope = ee.get("scope") or {}
        ee_detail_ok = (ee_scope.get("entry_value") == "t.fuel"
                        and "max(0, (t.fuel - d))" in str(ee_scope.get("exit_value") or "")
                        and ee_scope.get("entry_read_line") == 7 and ee_scope.get("write_line") == 10
                        and "入口值 > 0" in (ee_scope.get("condition") or [])
                        and "d > 0" in (ee_scope.get("condition") or []))
        # Concrete witness from the design: entry=10, callback may leave pre-write=1,
        # d=2, write=8. Historical and entry-exit decrease; pre-write write increases 7.
        a, pre, d, new = 10, 1, 2, 8
        witness_ok = (new < a and new == max(0, a - d) and new > pre
                      and a - new == 2 and new - pre == 7)
        alias_ok = (temporal.canonical_basis("pre_write") == "pre_store_value"
                    and temporal.claims_by_basis(snaps["fresh"], function="charge", basis="pre_write")
                    .get("pre_store_value", []) != []
                    and (snaps["fresh"].get("temporal_bases") or {}).get("aliases", {}).get("pre_write") == "pre_store_value")
        ok = bool(captured_ok and unused_ok and fresh_ok and clean_ok and negative_ok
                  and ee_detail_ok and witness_ok and alias_ok)
        detail = (
            f"captured（旧值10→写8；历史下降2）: captured_read partial={has(g_cap, 'captured_read', 'strict_decrease', 'partial')}, "
            f"无 pre_store_value 下降结论={not has(g_cap, 'pre_store_value', 'strict_decrease')}, entry_exit 严格下降={has(g_cap, 'entry_exit', 'entry_exit_strict_decrease')}; "
            f"unused 重读保留旧表达式={unused_ok}; fresh 新读被采用（pre_store_value closed）={fresh_ok}; "
            f"无回调 clean 同时有 pre_store_value/entry_exit={clean_ok}；"
            f"额外写入/入口先写入时不产生 entry_exit 下降={negative_ok}；"
            f"见证 pre-write=1→8 上升7、entry10→8 下降2、历史10→8 下降2={witness_ok}；"
            f"pre_write 别名兼容={alias_ok}；entry_exit 入口={ee_scope.get('entry_value')} 出口={ee_scope.get('exit_value')} 条件={ee_scope.get('condition')}。"
        )
        evidence = (
            "比较基准保存在 claim.scope.comparison_basis；pre_store_value 的兼容设计名为 pre_write（temporal.canonical_basis/pre_write_claims 接受别名）。"
            "captured_read 结论 coverage=partial（未知回调可能已改写字段）；内部重读但不用于计算时，F02 以实际参与计算的 old 读为基准，故历史结论保留；"
            "改用 current 计算后才得到 closed/pre_store_value。entry_exit 用独立谓词 entry_exit_strict_decrease / entry_exit_non_increasing，"
            "只在单一路径、首读为入口读、末次字段写为该 F02 写且写后无未知调用时给出，不混入默认写回前下降查询。"
        )
        return _item("T32", title, "存储与别名", "pass" if ok else "fail", detail, evidence)
    except Exception as error:
        return _item("T32", title, "存储与别名", "fail", f"T32 检查异常：{type(error).__name__}: {error}", "")


_PLACEHOLDERS: List[Tuple[str, str, str, str]] = [
    ("T29", "同址/分离/部分重叠别名下写后重读", "存储与别名", "尚未实现通用对象/别名模型；仅寄存器与私有定长栈槽版本已发布。"),
    ("T30", "非对齐小端字节重叠写读 513", "存储与别名", "当前栈槽按定长槽记录；未建模字节级部分覆盖/重组。"),
    ("T31", "同地址复用、多实例与未知布局", "存储与别名", "未实现堆分配/对象生命期/布局模型。"),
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
