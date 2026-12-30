"""Structure-first unified AI query shell & decision guide for CodeAtlas.

Designed from empirical findings across 75 multi-turn LLM code investigations:
1. Compact (<220-token) routing playbook (`AI_GUIDE_TEXT`) that steers models
   toward `trace` / `compare` instead of blind `grep` + 80-line `read`.
2. Dynamic inline signposts (`[提示]`) suggesting `compare` when parallel
   implementations exist, or `trace`/`compare` when `grep` hits a heavily used
   indexed symbol.
3. Surgical bounded `read` window (default max 45 lines) with session-level
   slice deduplication so models do not re-read identical lines repeatedly.
4. Zero dependency on `codeatlas.server` or `get_snapshot_raw()`.
"""
from __future__ import annotations

import inspect
import re
import shlex
from collections import Counter, OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from . import APP_NAME, index_browse
from .partitions import lookup
from .store import Store


AI_GUIDE_TEXT = """CodeAtlas AI 调查指南（结构优先 · 少读原文）
1. 路由规则：
   - 定位符号/拆词召回 -> `locate <词元>`（支持驼峰/下划线拆词与前缀）
   - 追踪读写与调用点 -> `trace <目标> --kind write|read|call --context 2`
   - 重复写法找少见异类 -> `compare <目标>`
   - 对比平行函数/类/文件 -> `compare <左> <右>`（支持 类名、文件路径、路径::函数、实体ID）
   - 单实体分布与邻接边 -> `inspect <目标> --context 2`
   - `grep` 仅搜常量/注释/报错串，禁止盲搜业务逻辑。
2. 省上下文规则：
   - `trace --context 2` 与 `compare` 已含源码行与守卫条件，够用即停，勿重复整段 `read`。
   - 留意末尾 `[提示]`，有平行实现时直接 `compare` 拿差异。"""


def build_unified_tool_spec(tool_name: str = "codeatlas") -> Dict[str, Any]:
    """OpenAI / MCP compatible function-calling specification."""
    return {
        "type": "function",
        "function": {
            "name": tool_name,
            "description": (
                "CodeAtlas 本地代码结构与因果索引工具（单次最多 6 条命令）。\n"
                "【优先用结构命令，避免盲目 grep 与大段 read】：\n"
                "1) `locate <词元> [type=<属主类型>] [in=<路径>]`：按精确名、驼峰/下划线拆词或前缀定位函数、字段、类\n"
                "2) `trace <目标> [kind=write|read|call|branch] [in=<目录>] [shape=<骨架>] [context=2] [offset=N]`："
                "追踪读写与调用点并附带前后守卫源码行（通常无需再 read 原文件）\n"
                "3) `compare <目标>`（单目标按结构骨架折叠、少见异类置顶）或 `compare <左目标> with <右目标>`"
                "（对比两个函数、两个类或两个文件的共享骨架与差异槽位）\n"
                "4) `inspect <目标> [context=2]`：查看定义位置、模块操作分布、直接上下游边与平行实现提示\n"
                "5) 兜底原文命令：`files [路径子串]`、`grep <字面词或正则> [in=<路径子串>]`（仅搜常量/注释）、"
                "`read <文件路径> <起始行> [结束行]`（单次限 45 行局部窗口，同会话重复读自动去重）"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "commands": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "待执行的查询命令列表（每次最多 6 条）",
                    }
                },
                "required": ["commands"],
            },
        },
    }


def _supports_context_lines(store: Store) -> bool:
    from . import relational

    try:
        return "context_lines" in inspect.signature(relational.query).parameters
    except (TypeError, ValueError):
        return False


def _supports_evidence(store: Store) -> bool:
    from . import relational

    try:
        return "evidence" in inspect.signature(relational.query).parameters
    except (TypeError, ValueError):
        return False


def attach_fallback_context(
    store: Store,
    snapshot_id: Optional[str],
    res: Dict[str, Any],
    context_lines: int,
) -> Dict[str, Any]:
    """Populate `context` from indexed partitions if `relational.query` hasn't added it yet."""
    if context_lines <= 0:
        return res
    src_cache: Dict[str, List[str]] = {}

    def get_lines(path: Optional[str]) -> List[str]:
        if not path:
            return []
        if path not in src_cache:
            rec = index_browse.browse_source(store, path, snapshot_id)
            src_cache[path] = (rec["content"].splitlines() if rec and rec.get("content") else [])
        return src_cache[path]

    def build_slice(path: Optional[str], line: Optional[int]) -> List[Dict[str, Any]]:
        if not path or not line or line <= 0:
            return []
        lines = get_lines(path)
        if not lines or line > len(lines):
            return []
        lo = max(1, line - context_lines)
        hi = min(len(lines), line + context_lines)
        return [
            {"line": ln, "text": lines[ln - 1][:1024], "is_target": ln == line}
            for ln in range(lo, hi + 1)
        ]

    for row in res.get("rows") or []:
        if "context" not in row and row.get("path") and row.get("line"):
            ctx = build_slice(row.get("path"), row.get("line"))
            if ctx:
                row["context"] = ctx
        for op in row.get("operations") or []:
            if "context" not in op and op.get("path") and op.get("line"):
                ctx = build_slice(op.get("path"), op.get("line"))
                if ctx:
                    op["context"] = ctx
    return res


def query_with_context(
    store: Store,
    op: str,
    target: str,
    *,
    context_lines: int = 0,
    evidence: bool = False,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Call `store.query_indexed` with forward-compatible `context_lines` & `evidence` support."""
    context_lines = max(0, min(3, int(context_lines or 0)))
    call_kwargs = dict(kwargs)
    if context_lines > 0 and _supports_context_lines(store):
        call_kwargs["context_lines"] = context_lines
    if evidence and _supports_evidence(store):
        call_kwargs["evidence"] = True
    res = store.query_indexed(op, target, **call_kwargs)
    if context_lines > 0:
        attach_fallback_context(store, res.get("snapshot") or kwargs.get("snapshot_id"), res, context_lines)
    return res


def extract_parallel_compare_hint(op: str, rows: List[Dict[str, Any]], cli_prefix: str = "codeatlas ") -> Optional[str]:
    """Build a 1-line dynamic signpost when parallel implementations are visible."""
    if not rows or op not in ("locate", "inspect", "trace"):
        return None

    # 1. Prefer backend-computed `peers` on function rows (from GPT's index_reader upgrade).
    for r in rows:
        if r.get("kind") != "function":
            continue
        peers = r.get("peers") or []
        if peers:
            owner_t = r.get("owner_type") or ""
            peer0 = peers[0]
            peer0_owner = peer0.get("owner_type") or ""
            # If the matched symbol is a class constructor (method name == short class name),
            # suggest comparing the enclosing types (`container_pair`) instead of 1-line constructors!
            if (
                owner_t
                and peer0_owner
                and owner_t != peer0_owner
                and r.get("name") == owner_t.rsplit(".", 1)[-1]
                and peer0.get("name") == peer0_owner.rsplit(".", 1)[-1]
            ):
                type_names = "、".join(
                    dict.fromkeys([owner_t] + [p.get("owner_type") or "?" for p in peers[:3]])
                )
                return (
                    f"[提示] 发现平行类型 ({len(peers) + 1} 个): {type_names} — "
                    f"可直接批量对比类内全部同名方法: `{cli_prefix}compare {owner_t} {peer0_owner}`"
                )
            self_ref = r.get("qualified") or r.get("id") or r.get("name")
            peer_ref = peer0.get("qualified") or peer0.get("id") or peer0.get("name")
            names = "、".join(
                (p.get("qualified") or p.get("name") or p.get("id") or "?")
                for p in peers[:3]
            )
            more = f" 等 {len(peers)} 个" if len(peers) > 3 else f" ({len(peers)} 个)"
            return (
                f"[提示] 发现平行实现{more}: {names} — "
                f"可直接对比差异: `{cli_prefix}compare {self_ref} {peer_ref}`"
            )

    # 2. Fallback: multiple functions in `locate` results sharing same method name across owners/files.
    by_name: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        if r.get("kind") == "function" and r.get("name"):
            by_name.setdefault(r["name"], []).append(r)
    for fn_name, group in by_name.items():
        distinct = []
        seen_ids = set()
        for g in group:
            gid = g.get("id")
            if gid and gid not in seen_ids:
                seen_ids.add(gid)
                distinct.append(g)
        if len(distinct) >= 2:
            a = distinct[0].get("id") or distinct[0].get("qualified") or fn_name
            b = distinct[1].get("id") or distinct[1].get("qualified") or fn_name
            labels = "、".join(
                (x.get("qualified") or f"{x.get('path')}:{x.get('name')}")
                for x in distinct[:3]
            )
            return (
                f"[提示] 检测到 {len(distinct)} 个同名平行函数 ({labels}) — "
                f"可直接对比结构差异: `{cli_prefix}compare {a} {b}`"
            )

    # 3. On `trace`: when 2+ distinct external caller functions operate on the traced symbol, suggest `compare`.
    if op == "trace":
        callers: List[str] = []
        for r in rows:
            self_id = r.get("id")
            for item in r.get("operations") or []:
                c = item.get("caller")
                if c and c != self_id and c not in callers and not c.endswith(":<module>"):
                    callers.append(c)
        if len(callers) >= 2:
            return (
                f"[提示] 该目标存在 {len(callers)} 个外部调用/操作函数 ({'、'.join(callers[:3])}) — "
                f"可直接并排对比结构差异: `{cli_prefix}compare {callers[0]} {callers[1]}`"
            )
    return None


def _format_edge_brief(edge: Dict[str, Any]) -> str:
    kind = edge.get("kind") or "?"
    cert = edge.get("certainty") or "?"
    tgt = edge.get("target_name") or edge.get("dst") or edge.get("target") or "?"
    g = edge.get("guards") or []
    g_txt = f" when {g}" if g else ""
    return f"{kind}[{cert}]->{tgt}{g_txt}"


def _format_shared_diff_reasons(s_item: Dict[str, Any]) -> List[str]:
    """Return all non-empty difference dimensions on an aligned `shared` operation pair.
    A pair may ONLY be folded when this returns an empty list (values/slots, guards,
    guard order, relation targets, and certainty all match).
    """
    reasons: List[str] = []
    for s in s_item.get("slot_differences") or []:
        reasons.append(f"{s['slot']}: {s['left']} ≠ {s['right']}")
    lg = s_item.get("left_only_guards") or []
    rg = s_item.get("right_only_guards") or []
    if lg:
        reasons.append("仅左条件: " + ", ".join(str(x) for x in lg))
    if rg:
        reasons.append("仅右条件: " + ", ".join(str(x) for x in rg))
    if s_item.get("guard_order_changed"):
        l_all = (s_item.get("left") or {}).get("guards") or []
        r_all = (s_item.get("right") or {}).get("guards") or []
        reasons.append(f"守卫顺序不同: 左{l_all} ≠ 右{r_all}")
    le = s_item.get("left_only_edges") or []
    re_ = s_item.get("right_only_edges") or []
    if le:
        reasons.append("仅左目标边: " + ", ".join(_format_edge_brief(e) for e in le))
    if re_:
        reasons.append("仅右目标边: " + ", ".join(_format_edge_brief(e) for e in re_))
    return reasons


_UNEXTRACTED_CONDITION_GAPS = {
    "evidence_build_failed",
    "evidence_metadata_unavailable",
    "flow_facts_unavailable",
    "operation_not_modelled",
}


def _norm_cond_expr(expr: str) -> str:
    s = re.sub(r"\s+", " ", (expr or "").strip())
    while len(s) >= 2 and s[0] == "(" and s[-1] == ")":
        depth = 0
        wrapped = True
        for idx, ch in enumerate(s):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and idx < len(s) - 1:
                    wrapped = False
                    break
        if not wrapped:
            break
        s = s[1:-1].strip()
    return s


def _format_operation_condition_tag(item: Dict[str, Any]) -> str:
    """Render operation conditions while preserving polarity (`taken`), line, and source,
    deduplicating `evidence.conditions` against `item.guards`, and strictly distinguishing:
      1. verified no local conditions (`无局部前置条件`),
      2. conditions unextracted / evidence not requested (`条件未提取`),
      3. evidence omitted due to request budget (`证据因预算省略`).
    """
    raw_guards = [str(g).strip() for g in (item.get("guards") or []) if str(g).strip()]
    ev = item.get("evidence")
    op_id = item.get("id") or "?"

    if isinstance(ev, dict):
        gaps = [str(g) for g in (ev.get("gaps") or []) if g]
        if ev.get("omitted") or "evidence_budget" in gaps:
            if raw_guards:
                g_str = ", ".join(raw_guards)
                return f"  [条件(来源=index_guard): {g_str}；细粒度证据因预算省略，可 `inspect {op_id}` 单独取证]"
            return f"  [条件状态: 证据因预算省略（可 `inspect {op_id}` 单独取证）]"

        ev_conds = ev.get("conditions") or []
        parts: List[str] = []
        covered: Set[str] = set()
        for c in ev_conds:
            txt = str(c.get("text") or "").strip()
            if not txt:
                continue
            ln = f"L{c['line']}" if c.get("line") else "L?"
            src_tag = str(c.get("source") or "evidence")
            taken = c.get("taken")
            norm_txt = _norm_cond_expr(txt)
            if taken is True:
                parts.append(f"{ln} 分支成立(taken=true, 来源={src_tag}): {txt}")
                covered.add(norm_txt)
            elif taken is False:
                parts.append(f"{ln} 提前返回未触发(taken=false, 来源={src_tag}): !({txt})")
                covered.update({
                    norm_txt,
                    _norm_cond_expr(f"!({txt})"),
                    _norm_cond_expr(f"!{txt}"),
                    _norm_cond_expr(f"not ({txt})"),
                    _norm_cond_expr(f"not {txt}"),
                })
            else:
                parts.append(f"{ln} 方向未决(taken=unknown, 来源={src_tag}): {txt}")
                covered.add(norm_txt)

        for rg in raw_guards:
            norm_rg = _norm_cond_expr(rg)
            if norm_rg not in covered:
                parts.append(f"索引守卫(来源=index_guard): {rg}")
                covered.add(norm_rg)

        if "conditions_truncated" in gaps:
            parts.append("注: 条件受预算截断(conditions_truncated)")

        if parts:
            return "  [条件: " + "；".join(parts) + "]"

        unext = [g for g in gaps if g in _UNEXTRACTED_CONDITION_GAPS]
        if unext:
            return f"  [条件状态: 条件未完整提取（缺口={','.join(unext)}）]"
        return "  [条件状态: 无局部前置条件（来源=evidence）]"

    # `ev is None`: fine-grained evidence was not attached/requested.
    if raw_guards:
        return "  [条件(来源=index_guard): " + ", ".join(raw_guards) + "]"
    return "  [条件状态: 未请求细粒度证据（默认索引守卫为空）]"


def _format_operation_evidence_details(item: Dict[str, Any], indent: str = "      ") -> List[str]:
    """Render concise local value provenance, target binding, and unresolved gaps from `evidence`."""
    ev = item.get("evidence")
    if not isinstance(ev, dict) or ev.get("omitted"):
        return []
    lines: List[str] = []
    tgt = ev.get("target") or {}
    val = ev.get("value") or {}
    inputs = ev.get("inputs") or []
    gaps = [str(g) for g in (ev.get("gaps") or []) if g]

    prov_bits: List[str] = []
    if tgt.get("text") or tgt.get("binding"):
        t_label = tgt.get("text") or tgt.get("entity_id") or "?"
        t_bind = tgt.get("binding") or "?"
        prov_bits.append(f"目标={t_label}[{t_bind}]")
    if val.get("text"):
        prov_bits.append(f"写入/表达式={val['text']}")
    inp_bits: List[str] = []
    for inp in inputs[:4]:
        orig = inp.get("origin") or {}
        chain = orig.get("chain") or []
        multi = " [多来源]" if (inp.get("multi_source") or orig.get("multi_source")) else ""
        if chain:
            c0 = chain[0]
            c_ln = f"L{c0['line']}" if c0.get("line") else "L?"
            inp_bits.append(f"{inp.get('text') or '?'}←{c_ln}({c0.get('kind') or 'assign'}): {c0.get('text') or orig.get('text') or '?'}{multi}")
        elif orig.get("kind"):
            o_ln = f"@L{orig['line']}" if orig.get("line") else ""
            o_desc = orig.get("text") or orig.get("name") or orig.get("kind")
            inp_bits.append(f"{inp.get('text') or '?'}←{orig['kind']}{o_ln}({o_desc}){multi}")
    if inp_bits:
        prov_bits.append("来源: " + "；".join(inp_bits))
    if prov_bits:
        lines.append(indent + " · ".join(prov_bits))
    if gaps:
        lines.append(indent + "未决缺口: " + ", ".join(gaps))
    return lines


def format_indexed_text(op: str, target: str, res: Dict[str, Any], *, cli_prefix: str = "codeatlas ") -> str:
    """Format `query_indexed` output into high-density decision-complete cards."""
    rows = res.get("rows") or []
    page = res.get("page") or {}
    sid = res.get("snapshot") or "?"
    if not rows:
        return f"[{op}] {target}  （快照 {sid} 中无匹配项）"

    out: List[str] = []

    def append_context(ctx_list: Optional[List[Dict[str, Any]]], indent: str = "      ") -> None:
        if not ctx_list:
            return
        for c in ctx_list:
            mark = ">" if c.get("is_target") else " "
            out.append(f"{indent}{mark} L{c.get('line')}: {str(c.get('text') or '').rstrip()}")

    if op == "locate":
        out.append(f"[locate] {target}  · 快照 {sid} · 返回 {len(rows)} 项")
        for idx, r in enumerate(rows, 1):
            owner = f" ({r['owner_type']})" if r.get("owner_type") else ""
            loc = f"{r.get('path') or '?'}:{r.get('line') or '?'}"
            out.append(f"  {idx:>2}. [{r.get('kind')}] {r.get('qualified') or r.get('name')}{owner}  @ {loc}  ({r.get('matched_by')})")
            out.append(f"      id: {r.get('id')}")

    elif op == "inspect":
        for r in rows:
            loc = f"{r.get('path') or '?'}:{r.get('line') or '?'}"
            title = r.get("qualified") or r.get("name") or r.get("label") or r.get("id")
            out.append(f"[inspect] [{r.get('kind')}] {title}  @ {loc}")
            out.append(f"  id: {r.get('id')}")
            if r.get("context"):
                out.append("  上下文:")
                append_context(r["context"], indent="    ")
            elif r.get("source_line"):
                out.append(f"  源码: {r['source_line'].strip()}")
            if "evidence" in r or r.get("kind") in ("write", "read", "call", "branch"):
                out.append(" " + _format_operation_condition_tag(r).lstrip())
                out.extend(_format_operation_evidence_details(r, indent="  "))
            counts = r.get("counts") or []
            if counts:
                summary = "，".join(f"{c['module']}:{c['kind']}×{c['n']}" for c in counts)
                more = " …(还有更多)" if r.get("more_counts") else ""
                out.append(f"  分布: {summary}{more}")
            edges = r.get("edges") or []
            if edges:
                out.append(f"  关联边 ({len(edges)}{'+' if r.get('more_edges') else ''}):")
                for e in edges:
                    ploc = e.get("peer_location") or {}
                    where = f" @ {ploc.get('path')}:{ploc.get('line')}" if ploc.get("path") else ""
                    guards = f" when {e['guards']}" if e.get("guards") else ""
                    out.append(f"    - {e.get('kind')} [{e.get('certainty')}] {e.get('src')} -> {e.get('dst')}{where}{guards}")

    elif op == "trace":
        for r in rows:
            loc = f"{r.get('path') or '?'}:{r.get('line') or '?'}"
            self_id = r.get("id")
            is_fn_target = r.get("kind") == "function"
            out.append(f"[trace] [{r.get('kind')}] {r.get('qualified') or r.get('name')}  @ {loc}  (id: {self_id})")
            counts = r.get("counts") or []
            if counts:
                out.append("  分布: " + "，".join(f"{c['module']}:{c['kind']}×{c['n']}" for c in counts))
            ops = r.get("operations") or []
            if not ops:
                out.append("  （当前筛选条件下无操作记录）")
            if is_fn_target and ops:
                in_n = sum(1 for it in ops if it.get("caller") != self_id)
                out_n = len(ops) - in_n
                out.append(f"  方向统计（本页）: 指入(外部调用/引用它)={in_n} · 指出(其内部操作)={out_n}")
            for idx, item in enumerate(ops, 1):
                iloc = f"{item.get('path') or '?'}:{item.get('line') or '?'}"
                dir_tag = ""
                if is_fn_target:
                    dir_tag = "[指出·内部] " if item.get("caller") == self_id else "[指入·外部] "
                cond_tag = _format_operation_condition_tag(item)
                src = (item.get("source_line") or item.get("label") or "").strip()
                op_id = item.get("id") or "?"
                out.append(f"  {idx:>2}. {dir_tag}[{item.get('kind')}] {iloc}  {src}{cond_tag}  (op: {op_id})")
                if item.get("shape") or item.get("caller"):
                    out.append(f"      结构: {item.get('shape') or '(未提取骨架)'}  调用方: {item.get('caller') or '—'}")
                out.extend(_format_operation_evidence_details(item, indent="      "))
                if item.get("context"):
                    append_context(item["context"], indent="      ")
            if r.get("more_operations"):
                out.append("  … 还有更多操作（使用 --detail-offset 继续翻页）")

    elif op == "compare":
        first = rows[0]
        if "left" in first and "right" in first:
            left_ent = first.get("left") or {}
            right_ent = first.get("right") or {}
            same_id = bool(left_ent.get("id") and left_ent.get("id") == right_ent.get("id"))
            same_loc = bool(
                left_ent.get("path")
                and left_ent.get("path") == right_ent.get("path")
                and left_ent.get("line") == right_ent.get("line")
                and (left_ent.get("qualified") or left_ent.get("name"))
                == (right_ent.get("qualified") or right_ent.get("name"))
            )
            if same_id or same_loc:
                resolved_desc = (
                    f"{left_ent.get('qualified') or left_ent.get('name') or left_ent.get('path') or '?'} "
                    f"@ {left_ent.get('path') or '?'}:{left_ent.get('line') or '?'}"
                )
                return (
                    f"[compare 无效自比拦截] 左右两侧目标最终解析到了同一个实体：{resolved_desc} "
                    f"(id: {left_ent.get('id') or '?'})。\n"
                    "  已阻止输出“差异为 0”的误导结论；其中一侧可能未进入索引（如解析失败或名称不匹配），"
                    "请先用 `locate` 分别确认两侧实体 ID，或用 `files`/`read` 核查源码文件。"
                )
        if first.get("mode") == "container_pair" or ("paired_functions" in first and "left" in first):
            left, right = first["left"], first["right"]
            c = first.get("counts") or {}
            out.append(
                f"[compare 类/文件批量对照] {left.get('qualified') or left.get('name') or left.get('path')} "
                f" vs  {right.get('qualified') or right.get('name') or right.get('path')}"
            )
            out.append(
                f"  统计: 配对函数={c.get('paired', 0)} · 存在差异={c.get('changed_pairs', 0)} · "
                f"骨架一致={c.get('identical_skeleton_pairs', 0)} · "
                f"仅左侧={c.get('left_only_functions', 0)} · 仅右侧={c.get('right_only_functions', 0)}"
            )
            for pf in first.get("paired_functions") or []:
                lf = pf.get("left_function") or {}
                rf = pf.get("right_function") or {}
                diff = pf.get("diff") or {}
                dc = diff.get("counts") or {}
                if not pf.get("has_differences", True):
                    out.append(f"  [一致] {pf.get('name')} ({lf.get('path')}:{lf.get('line')} ↔ {rf.get('path')}:{rf.get('line')})")
                    continue
                out.append(
                    f"  [差异] {pf.get('name')} ({lf.get('path')}:{lf.get('line')} ↔ {rf.get('path')}:{rf.get('line')}) "
                    f"共享={dc.get('shared', 0)} 仅左={dc.get('left_only', 0)} 仅右={dc.get('right_only', 0)}"
                )
                if diff.get("shared_order_changed"):
                    out.append("    · 共享操作执行次序发生变化")
                diff_shared_items = [
                    (s_item, _format_shared_diff_reasons(s_item))
                    for s_item in (diff.get("shared") or [])
                ]
                non_empty_shared = [(s, r_list) for s, r_list in diff_shared_items if r_list]
                for s_item, r_list in non_empty_shared[:6]:
                    l_op = s_item.get("left") or {}
                    r_op = s_item.get("right") or {}
                    coords = f"L{l_op.get('line') or '?'}({l_op.get('id') or '?'})↔L{r_op.get('line') or '?'}({r_op.get('id') or '?'})"
                    out.append(
                        f"    · 共享差异 {coords} [{s_item['kind']}] {s_item['shape']} ({'；'.join(r_list)})"
                    )
                if len(non_empty_shared) > 6:
                    out.append(
                        f"    · … 另有 {len(non_empty_shared) - 6} 项共享差异未展开（运行 `compare {lf.get('id')} {rf.get('id')}` 查看全部）"
                    )
                lo_all = diff.get("left_only") or []
                for lo_item in lo_all[:6]:
                    src_l = (lo_item.get("source_line") or lo_item.get("label") or "").strip()
                    out.append(
                        f"    · 仅左 L{lo_item.get('line')} [{lo_item.get('kind')}] {src_l}  (op: {lo_item.get('id') or '?'})"
                    )
                if len(lo_all) > 6:
                    out.append(f"    · … 另有 {len(lo_all) - 6} 项仅左侧操作未展开")
                ro_all = diff.get("right_only") or []
                for ro_item in ro_all[:6]:
                    src_r = (ro_item.get("source_line") or ro_item.get("label") or "").strip()
                    out.append(
                        f"    · 仅右 L{ro_item.get('line')} [{ro_item.get('kind')}] {src_r}  (op: {ro_item.get('id') or '?'})"
                    )
                if len(ro_all) > 6:
                    out.append(f"    · … 另有 {len(ro_all) - 6} 项仅右侧操作未展开")
            for fn in first.get("left_only_functions") or []:
                out.append(f"  [仅左侧函数] {fn.get('qualified') or fn.get('name')} @ {fn.get('path')}:{fn.get('line')}")
            for fn in first.get("right_only_functions") or []:
                out.append(f"  [仅右侧函数] {fn.get('qualified') or fn.get('name')} @ {fn.get('path')}:{fn.get('line')}")
            if first.get("ambiguous_functions"):
                out.append("  [同名重载未自动配对] " + "、".join(str(x) for x in first["ambiguous_functions"]))

        elif "shared" in first and "left" in first and "right" in first:
            left, right = first["left"], first["right"]
            counts = first.get("counts") or {}
            out.append(
                f"[compare 双函数对照] {left.get('qualified') or left.get('name')} ({left.get('path')}:{left.get('line')}) "
                f" vs  {right.get('qualified') or right.get('name')} ({right.get('path')}:{right.get('line')})"
            )
            out.append(
                f"  统计: 左侧={counts.get('left')} · 右侧={counts.get('right')} · "
                f"共享骨架={counts.get('shared')} · 仅左侧={counts.get('left_only')} · 仅右侧={counts.get('right_only')} · "
                f"次序变化={'是' if first.get('shared_order_changed') else '否'}"
            )
            identical_shared = 0
            for item in first.get("shared") or []:
                reasons = _format_shared_diff_reasons(item)
                if not reasons:
                    identical_shared += 1
                    continue
                l_op = item.get("left") or {}
                r_op = item.get("right") or {}
                coords = (
                    f"L{l_op.get('line') or '?'}({l_op.get('id') or '?'})"
                    f"↔L{r_op.get('line') or '?'}({r_op.get('id') or '?'})"
                )
                out.append(
                    f"  [共享差异] #{item.get('left_position', '?')}↔#{item.get('right_position', '?')} {coords} "
                    f"[{item['kind']}] {item['shape']}  ({'；'.join(reasons)})"
                )
            if identical_shared:
                out.append(f"  （另有 {identical_shared} 项共享骨架在槽位、条件、顺序、目标边与确定度上均一致，已折叠）")
            for item in first.get("left_only") or []:
                src_l = (item.get("source_line") or item.get("label") or "").strip()
                e_txt = (
                    "  目标边: " + ", ".join(_format_edge_brief(e) for e in (item.get("edges") or []))
                    if item.get("edges")
                    else ""
                )
                g_txt = f"  条件: {item['guards']}" if item.get("guards") else ""
                out.append(
                    f"  [仅左] L{item.get('line')} [{item.get('kind')}] {src_l}{g_txt}{e_txt}  (op: {item.get('id') or '?'})"
                )
            for item in first.get("right_only") or []:
                src_r = (item.get("source_line") or item.get("label") or "").strip()
                e_txt = (
                    "  目标边: " + ", ".join(_format_edge_brief(e) for e in (item.get("edges") or []))
                    if item.get("edges")
                    else ""
                )
                g_txt = f"  条件: {item['guards']}" if item.get("guards") else ""
                out.append(
                    f"  [仅右] L{item.get('line')} [{item.get('kind')}] {src_r}{g_txt}{e_txt}  (op: {item.get('id') or '?'})"
                )
        else:
            for r in rows:
                loc = f"{r.get('path') or '?'}:{r.get('line') or '?'}"
                out.append(f"[compare 结构聚类·少见优先] [{r.get('kind')}] {r.get('qualified') or r.get('name')}  @ {loc}")
                groups = r.get("groups") or []
                if not groups:
                    out.append("  （无结构分组）")
                for idx, g in enumerate(groups, 1):
                    ex = g.get("example") or {}
                    eloc = f"{ex.get('path') or '?'}:{ex.get('line') or '?'}"
                    src = (ex.get("source_line") or ex.get("label") or "").strip()
                    out.append(f"  {idx:>2}. [{g.get('kind')}] ×{g.get('count')} 处  结构={ex.get('shape') or '(未提取骨架)'}")
                    out.append(f"      代表项 @ {eloc}: {src}")
                if r.get("more_groups"):
                    out.append("  … 还有更多结构分组（使用 --detail-offset 继续翻页）")

    if not page.get("complete", True) and page.get("next_offset") is not None:
        out.append(f"  … 还有更多候选主体（下一页 --offset {page['next_offset']}）")

    hint = extract_parallel_compare_hint(op, rows, cli_prefix=cli_prefix)
    if hint:
        out.append(hint)
    return "\n".join(out)


class CodeAtlasAITool:
    """Unified structure-first tool executor for AI Agent / MCP sessions."""

    MAX_COMMANDS_PER_BATCH = 6

    DEFAULT_MAX_SOURCE_CACHE_BYTES = 8 * 1024 * 1024  # 8 MiB cap to stay safe on multi-GB repos

    def __init__(
        self,
        root: str | Path,
        *,
        db_path: Optional[str | Path] = None,
        snapshot_id: Optional[str] = None,
        max_read_lines: int = 45,
        default_context: int = 2,
        dedup_reads: bool = True,
        max_source_cache_bytes: int = DEFAULT_MAX_SOURCE_CACHE_BYTES,
    ):
        self.root = Path(root).resolve()
        self.db_path = Path(db_path).resolve() if db_path else (self.root / "data" / "codeatlas.sqlite3")
        self.store = Store(self.db_path, self.root, project_name=APP_NAME, read_only=True)
        self.snapshot_id = snapshot_id or self.store.current_snapshot_id()
        self.max_read_lines = max(10, min(120, int(max_read_lines)))
        self.default_context = max(0, min(3, int(default_context)))
        self.dedup_reads = bool(dedup_reads)
        self.max_source_cache_bytes = max(0, int(max_source_cache_bytes))
        self._seen_read_slices: Set[Tuple[str, int, int]] = set()
        self._source_cache: "OrderedDict[str, Tuple[str, int]]" = OrderedDict()
        self._source_cache_bytes: int = 0
        self._source_cache_complete: bool = False

    def execute_batch(self, commands: List[str]) -> str:
        outputs = []
        for cmd in list(commands)[: self.MAX_COMMANDS_PER_BATCH]:
            c = str(cmd).strip()
            if not c:
                continue
            outputs.append(f"$ {c}\n{self.execute_one(c)}")
        return "\n\n".join(outputs) if outputs else "空命令列表。可运行 `guide` 查看命令规则。"

    def execute_one(self, command: str) -> str:
        cmd = (command or "").strip()
        if not cmd:
            return "空命令。"
        try:
            parts = shlex.split(cmd)
        except ValueError:
            parts = cmd.split()
        op = parts[0].lower()
        rest = parts[1:]

        if op in ("guide", "help", "--help"):
            return AI_GUIDE_TEXT
        if op in ("locate", "inspect", "trace", "compare"):
            return self._exec_structural(op, rest)
        if op == "files":
            return self._exec_files(rest)
        if op == "grep":
            return self._exec_grep(rest)
        if op == "read":
            return self._exec_read(rest)
        return f"未知命令 '{op}'。支持: locate / trace / compare / inspect / files / grep / read / guide"

    def _parse_kv_and_pos(self, tokens: List[str]) -> Tuple[List[str], Dict[str, str]]:
        pos: List[str] = []
        kv: Dict[str, str] = {}
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if tok == "in" and i + 1 < len(tokens):
                kv["in"] = tokens[i + 1]
                i += 2
                continue
            if tok == "with" and i + 1 < len(tokens):
                kv["peer"] = tokens[i + 1]
                i += 2
                continue
            if tok.startswith("--") and len(tok) > 2:
                k = tok[2:].replace("-", "_")
                if "=" in k:
                    kk, vv = k.split("=", 1)
                    kv[kk] = vv
                    i += 1
                elif i + 1 < len(tokens):
                    kv[k] = tokens[i + 1]
                    i += 2
                else:
                    kv[k] = "1"
                    i += 1
                continue
            if "=" in tok and tok.split("=", 1)[0] in (
                "kind", "in", "module", "shape", "type", "expected_type",
                "anchor", "anchor_entity", "anchor_path", "limit", "offset",
                "detail_offset", "context", "peer", "force", "evidence", "no_evidence",
            ):
                kk, vv = tok.split("=", 1)
                kv[kk] = vv
                i += 1
                continue
            pos.append(tok)
            i += 1
        return pos, kv

    def _resolve_shorthand_target(self, target: str, *, prefer_type_over_ctor: bool = False) -> str:
        """Resolve dotted namespace-omitted shorthands (e.g. `PublishContentTask.ExecuteAsync`
        -> unique `fn:...` ID) and bare C#/JS class names in `compare` (`PublishContentTask`
        -> unique `type:...` ID instead of its constructor).
        """
        if not target or ":" in target or "/" in target:
            return target
        with self.store.read() as db:
            sid = self.snapshot_id or self.store.current_snapshot_id()
            if not sid:
                return target
            sid_key = lookup(db, sid)
            if sid_key is None:
                return target

            # 1. Bare class name in `inspect ClassA` or `compare ClassA with ClassB`: prefer unique `type` node over constructor!
            if prefer_type_over_ctor and "." not in target:
                type_key = lookup(db, "type")
                if type_key is not None:
                    t_rows = db.execute(
                        """
                        SELECT id_s.value AS eid
                        FROM ca_files f
                        JOIN ca_node n ON n.part = f.part
                        JOIN ca_string q_s ON q_s.id = n.qualified
                        JOIN ca_string id_s ON id_s.id = n.id
                        WHERE f.sid = ? AND n.kind = ?
                          AND (q_s.value = ? OR q_s.value LIKE ?)
                        LIMIT 3
                        """,
                        (sid_key, type_key, target, "%." + target),
                    ).fetchall()
                    if len(t_rows) == 1:
                        return t_rows[0]["eid"]

            # 2. File basename/suffix shorthand (`audittrail-disabledcontent.js` -> unique `file:<path>`)
            if re.search(r"\.(?:py|cs|js|mjs|cjs|jsx|ts|tsx|gd|c|h)$", target, re.IGNORECASE):
                f_res = index_browse.browse_files(self.store, sid, q=target, limit=20)
                cands = [
                    c["path"]
                    for c in (f_res.get("files") or [])
                    if c["path"] == target or c["path"].endswith("/" + target)
                ]
                if len(cands) == 1:
                    return f"file:{cands[0]}"

            # 2. Dotted shorthand (`Owner.Member` without full C#/module namespace prefix)
            if "." in target:
                exact_key = lookup(db, target)
                if exact_key is not None:
                    has_exact = db.execute(
                        "SELECT 1 FROM ca_files f JOIN ca_node n ON n.part=f.part WHERE f.sid=? AND (n.qualified=? OR n.name=?) LIMIT 1",
                        (sid_key, exact_key, exact_key),
                    ).fetchone()
                    if has_exact:
                        return target
                d_rows = db.execute(
                    """
                    SELECT id_s.value AS eid
                    FROM ca_files f
                    JOIN ca_node n ON n.part = f.part
                    JOIN ca_string q_s ON q_s.id = n.qualified
                    JOIN ca_string id_s ON id_s.id = n.id
                    WHERE f.sid = ? AND q_s.value LIKE ?
                    LIMIT 3
                    """,
                    (sid_key, "%." + target),
                ).fetchall()
                if len(d_rows) == 1:
                    return d_rows[0]["eid"]
        return target

    def _exec_structural(self, op: str, tokens: List[str]) -> str:
        pos, kv = self._parse_kv_and_pos(tokens)
        if not pos:
            return f"{op} 错误: 缺少目标参数。"
        target = pos[0]

        # Guard against turning `inspect` into raw line-range file reading!
        if op == "inspect" and re.match(r"^[^\s:]+:\d+-\d+$", target):
            p_part, rng = target.rsplit(":", 1)
            lo_s, hi_s = rng.split("-", 1)
            return (
                f"inspect 用于查看符号结构与关系边，不支持行范围 `{target}`；"
                f"读局部原文请用 `read {p_part} {lo_s} {hi_s}`，查函数结构请传函数名或 `路径:单行号`。"
            )

        raw_target = target
        raw_peer = kv.get("peer") or (pos[1] if op == "compare" and len(pos) >= 2 else None)
        peer = raw_peer
        target = self._resolve_shorthand_target(
            target,
            prefer_type_over_ctor=bool(op == "inspect" or (op == "compare" and peer)),
        )
        if peer:
            peer = self._resolve_shorthand_target(peer, prefer_type_over_ctor=(op == "compare"))
        kwargs: Dict[str, Any] = {"snapshot_id": self.snapshot_id}
        if peer:
            kwargs["peer_target"] = peer
            ctx_n = 0
            want_ev = False
        else:
            kwargs["limit"] = max(1, min(50, int(kv.get("limit") or 12)))
            kwargs["offset"] = max(0, int(kv.get("offset") or 0))
            if kv.get("detail_offset"):
                kwargs["detail_offset"] = max(0, int(kv["detail_offset"]))
            if kv.get("kind"):
                kwargs["kind"] = kv["kind"]
            if kv.get("expected_type") or kv.get("type"):
                kwargs["expected_type"] = kv.get("expected_type") or kv.get("type")
            if kv.get("anchor_entity") or kv.get("anchor"):
                kwargs["anchor_entity"] = kv.get("anchor_entity") or kv.get("anchor")
            in_val = kv.get("module") or kv.get("in") or kv.get("anchor_path")
            if in_val:
                if op == "trace":
                    kwargs["module"] = in_val
                else:
                    kwargs["anchor_path"] = in_val
            if op == "trace" and kv.get("shape"):
                kwargs["shape"] = kv["shape"]
            default_ctx = self.default_context if op in ("trace", "inspect") else 0
            ctx_n = int(kv.get("context", default_ctx))
            want_ev = (
                op in ("trace", "inspect")
                and kv.get("evidence", "1") not in ("0", "false", "no")
                and kv.get("no_evidence") not in ("1", "true", "yes")
            )

        try:
            res = query_with_context(self.store, op, target, context_lines=ctx_n, evidence=want_ev, **kwargs)
        except Exception as error:
            return f"{op} 查询失败: {error}"
        formatted = format_indexed_text(op, target, res, cli_prefix="")
        if op == "compare" and raw_peer and formatted.startswith("[compare 无效自比拦截]"):
            formatted = f"[compare 输入] 左侧=`{raw_target}`  右侧=`{raw_peer}`\n" + formatted
        if op == "trace":
            slot_supplement = self._string_slot_supplement(target, kv.get("kind"), res)
            if slot_supplement:
                formatted = formatted + "\n" + slot_supplement
        return formatted

    def _cache_source_if_fits(self, path: str, content: str) -> bool:
        """Store `(content, byte_len)` in the bounded LRU cache if within budget.
        Returns True if kept in cache, False if skipped/evicted due to byte limit.
        """
        if self.max_source_cache_bytes <= 0:
            return False
        nbytes = len(content.encode("utf-8", errors="ignore"))
        if nbytes > self.max_source_cache_bytes:
            return False
        if path in self._source_cache:
            _, old_nbytes = self._source_cache.pop(path)
            self._source_cache_bytes -= old_nbytes
        evicted = False
        while self._source_cache and (self._source_cache_bytes + nbytes > self.max_source_cache_bytes):
            _, (_, ev_bytes) = self._source_cache.popitem(last=False)
            self._source_cache_bytes -= ev_bytes
            evicted = True
        self._source_cache[path] = (content, nbytes)
        self._source_cache_bytes += nbytes
        return not evicted

    def _iter_indexed_sources(self, scope_substr: str = ""):
        """Stream `(path, content)` across ALL indexed partitions with a byte-bounded LRU cache.
        Avoids loading entire multi-GB repositories into memory.
        """
        import zlib

        scope_norm = (scope_substr or "").strip().casefold()
        if self._source_cache_complete:
            for path, (content, _) in list(self._source_cache.items()):
                if scope_norm and scope_norm not in path.casefold():
                    continue
                yield path, content
            return

        fits_all = not scope_norm and self.max_source_cache_bytes > 0
        with self.store.read() as db:
            sid = self.snapshot_id or self.store.current_snapshot_id()
            if not sid:
                return
            sid_key = lookup(db, sid)
            if sid_key is None:
                return
            cur = db.execute(
                """
                SELECT s.value AS path, p.source AS blob
                FROM ca_files f
                JOIN ca_partition p ON p.id = f.part
                JOIN ca_string s ON s.id = p.path
                WHERE f.sid = ? AND p.source IS NOT NULL
                ORDER BY s.value
                """,
                (sid_key,),
            )
            for r in cur:
                path = r["path"] or ""
                if not path:
                    continue
                if scope_norm and scope_norm not in path.casefold():
                    continue
                cached = self._source_cache.get(path)
                if cached is not None:
                    self._source_cache.move_to_end(path)
                    yield path, cached[0]
                    continue
                blob = r["blob"]
                if not blob:
                    continue
                try:
                    content = zlib.decompress(blob).decode("utf-8", errors="replace")
                except Exception:
                    continue
                if not content:
                    continue
                if not self._cache_source_if_fits(path, content):
                    fits_all = False
                yield path, content
        if fits_all:
            self._source_cache_complete = True

    def _string_slot_supplement(
        self,
        target: str,
        requested_kind: Optional[str],
        res: Dict[str, Any],
    ) -> str:
        """When `trace` finds zero static write operations on a bare symbol (e.g.
        properties backed by string-keyed attribute/ORM tables like `get_attr("speed_scale")`
        or `db_set("status", ...)`), surface exact string-literal slot references clearly
        labeled as candidate clues.
        """
        if requested_kind and requested_kind not in ("write",):
            return ""
        sym = target.split("::")[-1].split(".")[-1].strip()
        if not re.match(r"^[A-Za-z_]\w{2,}$", sym):
            return ""
        rows = res.get("rows") or []
        has_static_writes = any(
            any(o.get("kind") == "write" for o in (r.get("operations") or []))
            for r in rows
        )
        if has_static_writes:
            return ""

        rx = re.compile(rf'''(?:&?["']){re.escape(sym)}["']''')
        clues: List[Tuple[str, int, str]] = []
        for fpath, content in self._iter_indexed_sources(""):
            for ln, line_txt in enumerate(content.splitlines(), 1):
                if rx.search(line_txt):
                    clues.append((fpath, ln, line_txt.strip()[:140]))
                    if len(clues) >= 10:
                        break
            if len(clues) >= 10:
                break
        if not clues:
            return ""
        lines = [f"  [字符串键/动态属性槽线索（候选·静态未直接绑定写入，共检出 {len(clues)}{'+' if len(clues)==10 else ''} 处）]:"]
        for p, ln, txt in clues[:8]:
            lines.append(f"    · {p}:{ln}: {txt}")
        return "\n".join(lines)

    def _exec_files(self, tokens: List[str]) -> str:
        pos, kv = self._parse_kv_and_pos(tokens)
        q = pos[0] if pos else kv.get("in", "")
        offset = max(0, int(kv.get("offset") or 0))
        limit = max(1, min(100, int(kv.get("limit") or 40)))
        res = index_browse.browse_files(self.store, self.snapshot_id, q=q, limit=limit, offset=offset)
        files = res.get("files") or []
        if not files:
            return f"files '{q}': 0 个匹配文件。"
        lines = [f"[files] 共 {res.get('total', len(files))} 个文件匹配（显示 {len(files)} 个）:"]
        for f in files:
            lines.append(f"  {f['path']}  ({f.get('language') or 'src'}, 符号={f['entities']}, 操作={f['operations']})")
        if res.get("has_more"):
            lines.append(f"  … 还有更多文件（下一页 `files {q} offset={offset + limit}`）")
        return "\n".join(lines)

    def _exec_grep(self, tokens: List[str]) -> str:
        pos, kv = self._parse_kv_and_pos(tokens)
        if not pos:
            return "grep 错误: 缺少检索词。"
        pattern = pos[0]
        scope = (kv.get("in") or "").casefold()
        try:
            rx = re.compile(pattern, re.IGNORECASE)
            matcher = lambda s: bool(rx.search(s))
        except re.error:
            pl = pattern.casefold()
            matcher = lambda s: pl in s.casefold()

        hits: List[Tuple[str, int, str]] = []
        for fpath, content in self._iter_indexed_sources(scope):
            for ln, text in enumerate(content.splitlines(), 1):
                if matcher(text):
                    hits.append((fpath, ln, text.strip()[:120]))

        if not hits:
            return f"grep '{pattern}': 0 命中。"

        shown = hits[:18]
        out = [f"[grep] '{pattern}' 共 {len(hits)} 处命中（显示前 {len(shown)} 处）:"]
        for p, ln, txt in shown:
            out.append(f"  {p}:{ln}: {txt}")
        if len(hits) > 18:
            mods = Counter(str(Path(p).parent) for p, _, _ in hits[18:])
            dist = "，".join(f"{m}({n})" for m, n in mods.most_common(5))
            out.append(f"  … 其余 {len(hits) - 18} 处分布在: {dist}")

        # Structure-first nudge when the model greps an indexed identifier!
        if re.match(r"^[A-Za-z_]\w*$", pattern) and len(hits) >= 4:
            try:
                loc_res = self.store.query_indexed("locate", pattern, snapshot_id=self.snapshot_id, limit=3)
                if loc_res.get("rows"):
                    out.append(
                        f"[提示] '{pattern}' 是已索引符号；查写入/调用请优先用 `trace {pattern} kind=write` "
                        f"或 `compare {pattern}` 按结构折叠查看，无需逐行读文件。"
                    )
            except Exception:
                pass
        return "\n".join(out)

    def _exec_read(self, tokens: List[str]) -> str:
        pos, kv = self._parse_kv_and_pos(tokens)
        if not pos:
            return "read 错误: 请使用 `read <文件路径> <起始行> [结束行]`。"
        force = kv.get("force") in ("1", "true", "yes")

        m_colon = re.match(r"^([^\s:]+):(\d+)(?:-(\d+))?$", pos[0])
        if m_colon:
            raw_path = m_colon.group(1)
            lo = int(m_colon.group(2))
            hi = int(m_colon.group(3) or (lo + self.max_read_lines - 1))
        else:
            raw_path = pos[0]
            lo = int(pos[1]) if len(pos) >= 2 and pos[1].isdigit() else 1
            hi = int(pos[2]) if len(pos) >= 3 and pos[2].isdigit() else (lo + self.max_read_lines - 1)

        lo = max(1, lo)
        hi = max(lo, min(hi, lo + self.max_read_lines - 1))

        # Resolve exact or unique suffix path from indexed files
        norm_raw = raw_path.strip().strip("'\"").lstrip("./")
        src = index_browse.browse_source(self.store, norm_raw, self.snapshot_id)
        resolved_path = norm_raw
        if src is None:
            f_res = index_browse.browse_files(self.store, self.snapshot_id, q=norm_raw, limit=100)
            cands = f_res.get("files") or []
            exact_suf = [c["path"] for c in cands if c["path"].endswith("/" + norm_raw) or c["path"] == norm_raw]
            if len(exact_suf) > 1:
                shown_cands = ", ".join(exact_suf[:6])
                return f"read 路径存在 {len(exact_suf)} 个同名候选，请指定更长后缀路径: {shown_cands}"
            chosen = exact_suf[0] if len(exact_suf) == 1 else (cands[0]["path"] if len(cands) == 1 else None)
            if chosen:
                resolved_path = chosen
                src = index_browse.browse_source(self.store, chosen, self.snapshot_id)
        if src is None:
            return f"read 错误: 未找到已索引文件 '{raw_path}'（可用 `files 关键词` 查路径）。"

        lines = (src.get("content") or "").splitlines()
        hi = min(len(lines), hi)
        slice_key = (resolved_path, lo, hi)
        if self.dedup_reads and not force and slice_key in self._seen_read_slices:
            return f"[已读复用] {resolved_path}:L{lo}-L{hi} 在本轮会话前文已完整读取，无需重复消耗上下文（确需重看请加 `force=1`）。"
        self._seen_read_slices.add(slice_key)

        ops_by_line: Dict[int, List[str]] = {}
        for op in src.get("operations") or []:
            ln = op.get("line")
            if ln and lo <= ln <= hi:
                tag = {"write": "写", "read": "读", "call": "调", "branch": "支"}.get(op.get("kind"), op.get("kind") or "")
                if tag and tag not in ops_by_line.setdefault(ln, []):
                    ops_by_line[ln].append(tag)

        out = [f"[read] {resolved_path} L{lo}-L{hi}（共 {len(lines)} 行，单次窗口上限 {self.max_read_lines} 行）"]
        for ln in range(lo, hi + 1):
            tags = f"[{'/'.join(ops_by_line[ln])}]" if ln in ops_by_line else ""
            out.append(f"{ln:4d} {tags:>5s} | {lines[ln - 1]}")
        if hi < len(lines):
            out.append(f"  … [继续读取: `read {resolved_path} {hi + 1} {min(len(lines), hi + self.max_read_lines)}`]")
        return "\n".join(out)
