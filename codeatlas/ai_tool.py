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
from collections import Counter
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
    **kwargs: Any,
) -> Dict[str, Any]:
    """Call `store.query_indexed` with forward-compatible `context_lines` support."""
    context_lines = max(0, min(3, int(context_lines or 0)))
    call_kwargs = dict(kwargs)
    if context_lines > 0 and _supports_context_lines(store):
        call_kwargs["context_lines"] = context_lines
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

    # 3. On `trace`: when 2+ distinct caller functions operate on the traced symbol, suggest `compare`.
    if op == "trace":
        callers: List[str] = []
        for r in rows:
            for item in r.get("operations") or []:
                c = item.get("caller")
                if c and c not in callers and not c.endswith(":<module>"):
                    callers.append(c)
        if len(callers) >= 2:
            return (
                f"[提示] 该目标涉及 {len(callers)} 个操作函数 ({'、'.join(callers[:3])}) — "
                f"可直接并排对比结构差异: `{cli_prefix}compare {callers[0]} {callers[1]}`"
            )
    return None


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
            out.append(f"[trace] [{r.get('kind')}] {r.get('qualified') or r.get('name')}  @ {loc}  (id: {r.get('id')})")
            counts = r.get("counts") or []
            if counts:
                out.append("  分布: " + "，".join(f"{c['module']}:{c['kind']}×{c['n']}" for c in counts))
            ops = r.get("operations") or []
            if not ops:
                out.append("  （当前筛选条件下无操作记录）")
            for idx, item in enumerate(ops, 1):
                iloc = f"{item.get('path') or '?'}:{item.get('line') or '?'}"
                guards = f"  [条件: {', '.join(str(g) for g in item['guards'])}]" if item.get("guards") else ""
                src = (item.get("source_line") or item.get("label") or "").strip()
                out.append(f"  {idx:>2}. [{item.get('kind')}] {iloc}  {src}{guards}")
                if item.get("shape"):
                    out.append(f"      结构: {item['shape']}  调用方: {item.get('caller') or '—'}")
                if item.get("context"):
                    append_context(item["context"], indent="      ")
            if r.get("more_operations"):
                out.append("  … 还有更多操作（使用 --detail-offset 继续翻页）")

    elif op == "compare":
        first = rows[0]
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
                for s_item in (diff.get("shared") or [])[:6]:
                    slots = s_item.get("slot_differences") or []
                    if slots or s_item.get("left_only_guards") or s_item.get("right_only_guards"):
                        slot_txt = "；".join(f"{s['slot']}: {s['left']} ≠ {s['right']}" for s in slots)
                        out.append(f"    · 共享异槽 [{s_item['kind']}] {s_item['shape']} ({slot_txt or '守卫差异'})")
                seen_lo: Set[Tuple[Any, str]] = set()
                lo_shown = 0
                for lo_item in diff.get("left_only") or []:
                    src_l = (lo_item.get("source_line") or lo_item.get("label") or "").strip()
                    key_l = (lo_item.get("line"), src_l)
                    if key_l in seen_lo:
                        continue
                    seen_lo.add(key_l)
                    out.append(f"    · 仅左 L{lo_item.get('line')} [{lo_item.get('kind')}] {src_l}")
                    lo_shown += 1
                    if lo_shown >= 4:
                        break
                seen_ro: Set[Tuple[Any, str]] = set()
                ro_shown = 0
                for ro_item in diff.get("right_only") or []:
                    src_r = (ro_item.get("source_line") or ro_item.get("label") or "").strip()
                    key_r = (ro_item.get("line"), src_r)
                    if key_r in seen_ro:
                        continue
                    seen_ro.add(key_r)
                    out.append(f"    · 仅右 L{ro_item.get('line')} [{ro_item.get('kind')}] {src_r}")
                    ro_shown += 1
                    if ro_shown >= 4:
                        break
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
                slots = item.get("slot_differences") or []
                lg = item.get("left_only_guards") or []
                rg = item.get("right_only_guards") or []
                if not slots and not lg and not rg:
                    identical_shared += 1
                    continue
                slot_txt = "；".join(f"{s['slot']}: {s['left']} ≠ {s['right']}" for s in slots) or "守卫条件差异"
                out.append(f"  [共享异槽] #{item['left_position']}↔#{item['right_position']} [{item['kind']}] {item['shape']}  ({slot_txt})")
            if identical_shared:
                out.append(f"  （另有 {identical_shared} 项共享骨架槽位与守卫完全一致，已折叠）")
            seen_fn_lo: Set[Tuple[Any, str]] = set()
            for item in first.get("left_only") or []:
                src_l = (item.get("source_line") or item.get("label") or "").strip()
                key_l = (item.get("line"), src_l)
                if key_l in seen_fn_lo:
                    continue
                seen_fn_lo.add(key_l)
                out.append(f"  [仅左] L{item.get('line')} [{item.get('kind')}] {src_l}")
            seen_fn_ro: Set[Tuple[Any, str]] = set()
            for item in first.get("right_only") or []:
                src_r = (item.get("source_line") or item.get("label") or "").strip()
                key_r = (item.get("line"), src_r)
                if key_r in seen_fn_ro:
                    continue
                seen_fn_ro.add(key_r)
                out.append(f"  [仅右] L{item.get('line')} [{item.get('kind')}] {src_r}")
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

    def __init__(
        self,
        root: str | Path,
        *,
        db_path: Optional[str | Path] = None,
        snapshot_id: Optional[str] = None,
        max_read_lines: int = 45,
        default_context: int = 2,
        dedup_reads: bool = True,
    ):
        self.root = Path(root).resolve()
        self.db_path = Path(db_path).resolve() if db_path else (self.root / "data" / "codeatlas.sqlite3")
        self.store = Store(self.db_path, self.root, project_name=APP_NAME, read_only=True)
        self.snapshot_id = snapshot_id or self.store.current_snapshot_id()
        self.max_read_lines = max(10, min(120, int(max_read_lines)))
        self.default_context = max(0, min(3, int(default_context)))
        self.dedup_reads = bool(dedup_reads)
        self._seen_read_slices: Set[Tuple[str, int, int]] = set()
        self._source_cache: Optional[List[Tuple[str, str]]] = None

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
                "detail_offset", "context", "peer", "force",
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

            # 1. Bare class name in `compare ClassA with ClassB`: prefer unique `type` node over constructor!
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

        peer = kv.get("peer") or (pos[1] if op == "compare" and len(pos) >= 2 else None)
        target = self._resolve_shorthand_target(target, prefer_type_over_ctor=bool(op == "compare" and peer))
        if peer:
            peer = self._resolve_shorthand_target(peer, prefer_type_over_ctor=(op == "compare"))
        kwargs: Dict[str, Any] = {"snapshot_id": self.snapshot_id}
        if peer:
            kwargs["peer_target"] = peer
            ctx_n = 0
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

        try:
            res = query_with_context(self.store, op, target, context_lines=ctx_n, **kwargs)
        except Exception as error:
            return f"{op} 查询失败: {error}"
        formatted = format_indexed_text(op, target, res, cli_prefix="")
        if op == "trace":
            slot_supplement = self._string_slot_supplement(target, kv.get("kind"), res)
            if slot_supplement:
                formatted = formatted + "\n" + slot_supplement
        return formatted

    def _iter_indexed_sources(self, scope_substr: str = ""):
        """Stream `(path, content)` across ALL indexed partitions without any 500-file cap."""
        import zlib

        scope_norm = (scope_substr or "").strip().casefold()
        if self._source_cache is None:
            loaded: List[Tuple[str, str]] = []
            with self.store.read() as db:
                sid = self.snapshot_id or self.store.current_snapshot_id()
                if sid:
                    sid_key = lookup(db, sid)
                    if sid_key is not None:
                        rows = db.execute(
                            """
                            SELECT s.value AS path, p.source AS blob
                            FROM ca_files f
                            JOIN ca_partition p ON p.id = f.part
                            JOIN ca_string s ON s.id = p.path
                            WHERE f.sid = ? AND p.source IS NOT NULL
                            ORDER BY s.value
                            """,
                            (sid_key,),
                        ).fetchall()
                        for r in rows:
                            path = r["path"] or ""
                            blob = r["blob"]
                            if not path or not blob:
                                continue
                            try:
                                content = zlib.decompress(blob).decode("utf-8", errors="replace")
                            except Exception:
                                continue
                            if content:
                                loaded.append((path, content))
            self._source_cache = loaded

        for path, content in self._source_cache:
            if scope_norm and scope_norm not in path.casefold():
                continue
            yield path, content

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
