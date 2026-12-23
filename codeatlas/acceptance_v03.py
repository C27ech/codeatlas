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
        ok = bool(summary_ok and loc_ok and access_ok and read_state_ok and add_ok)
        detail = (f"逻辑摘要：{fn.get('build_id')} sum = {result}（status={fn.get('status')}，poly={poly}）；"
                  f"栈槽定位 stack[-4:+4) 数量 {len(locs)}，写回行 {write_lines}，读取行 {read_lines}，状态版本 {state_tok}；"
                  f"第154/155行产生不同值版本 {v154[0].get('token') if v154 else '?'} / {v155[0].get('token') if v155 else '?'}；"
                  f"加法第 {add_line} 行的两个输入槽 {add_uses}；读取的 STATE_IN 均指向写回状态={read_state_ok}，值流来自该状态内容={flux_ok}。")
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
    mov w0, #0x12345678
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
        # Query localization on the reopened snapshot.
        q = search_snapshot(reopened, "ARM64 O2 wide_preserve 的值版本", limit=100)
        query_ok = bool(q.get("total", 0) >= 3 and any(r.get("kind") == "value_version" for r in q.get("results", [])))
        ok = bool(fg_ok and preserve_ok and zero_ok and unknown_ok and reverse_ok and query_ok)
        detail = (f"wide_preserve 最终值 {p_v.get('token') if p_v else '?'} 高位来源={p_high}（全写值 {full_tok}）；"
                  f"wide_zero 高位来源={z_high}、值={z_v.get('value') if z_v else '?'}；"
                  f"wide_unknown 最终值 {u_v.get('token') if u_v else '?'} 保留 unknown 高位={unknown_ok}、status={u_v.get('status') if u_v else '?'}；"
                  f"定义逆查(最终写/全写/ret 使用)={reverse_ok}；查询命中 {q.get('total', 0)} 条。")
        return _item("T28", title, "值版本与状态", "pass" if ok else "fail", detail,
                     "合成 ARM64：mov x0,x1 后 movk 低两段保留高位 vs mov w0,#imm 清零高位；另 movk x10 未初始化检查未知位不沿用旧值。")
    except Exception as error:
        return _item("T28", title, "值版本与状态", "fail", f"T28 检查异常：{type(error).__name__}: {error}", "")


_PLACEHOLDERS: List[Tuple[str, str, str, str]] = [
    ("T29", "同址/分离/部分重叠别名下写后重读", "存储与别名", "尚未实现通用对象/别名模型；仅寄存器与私有定长栈槽版本已发布。"),
    ("T30", "非对齐小端字节重叠写读 513", "存储与别名", "当前栈槽按定长槽记录；未建模字节级部分覆盖/重组。"),
    ("T31", "同地址复用、多实例与未知布局", "存储与别名", "未实现堆分配/对象生命期/布局模型。"),
    ("T32", "回调干扰下 captured_read / pre_write / entry_exit 三基准", "存储与别名", "Python 字段路径已有 captured_read 部分结论；入口出口净变化与通用状态版本尚未完成。"),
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
                                   ("T28", "宽寄存器部分写入的保留/清零/未知高位来源可区分并逆查定义", "值版本与状态", _t28)]:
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
