"""Headless CodeAtlas CLI: build snapshots, query SQLite indexes, and analyze files.

Strictly decoupled from ``codeatlas.server`` and any HTTP/UI/demo state:
- Never imports ``codeatlas.server``.
- Never touches ``web/dist`` or injects demo observations.
- Uses read-only SQLite connections for ``locate / inspect / trace / compare``.
"""
from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import APP_NAME, __version__
from .engine import AnalysisInputError, analyze_entry
from .frontends import parse_source
from .store import Store, now_iso


def _resolve_db(root: Path, db_arg: Optional[str]) -> Path:
    return Path(db_arg).resolve() if db_arg else (root / "data" / "codeatlas.sqlite3")


def _open_read_store(root_arg: str, db_arg: Optional[str]) -> Store:
    root = Path(root_arg).resolve()
    db_path = _resolve_db(root, db_arg)
    if not db_path.exists():
        raise FileNotFoundError(f"未找到索引数据库 {db_path}；请先运行 `codeatlas build {root}`")
    return Store(db_path, root, project_name=APP_NAME, read_only=True)


# ---------------- build & snapshots ----------------

def _cmd_build(args: argparse.Namespace) -> int:
    from . import pipeline

    root = Path(args.root).resolve()
    db_path = _resolve_db(root, args.db)
    store = Store(db_path, root, project_name=APP_NAME)
    mode = args.mode
    if mode == "stream":
        try:
            result = store.publish_workspace(label=args.label or "流式语法快照", config_path=args.config)
        except Exception as error:
            print(f"流式构建失败：{error}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        stats = result.get("stats", {})
        rb = result.get("rebuild", {})
        print(f"已发布流式快照 {result['snapshot_id']}")
        print(
            f"  文件 {stats.get('files')} · 函数 {stats.get('functions')} · 字段 {stats.get('fields')} "
            f"· 操作 {stats.get('operations')} · 关系 {stats.get('relations')} · 复用分区 {rb.get('reused_partitions', 0)}"
        )
        return 0

    initial = store.current_snapshot_id() is None
    if initial:
        mode = "full"
    with store.get_analysis_cache() as cache:
        seq = store.next_seq()
        current = store.current_snapshot_id()
        sid = f"snap_{seq:06d}_{uuid.uuid4().hex[:8]}"
        try:
            snapshot = pipeline.build_snapshot(
                root,
                mode=mode,
                analysis_cache=cache,
                snapshot_id=sid,
                seq=seq,
                label=args.label or ("初始静态快照" if initial else ("增量构建" if mode == "incremental" else "全量构建")),
                parent_id=None if initial else current,
                config_path=args.config,
                created_at=now_iso(),
            )
            store.save_snapshot(snapshot, set_current=True)
            store.save_analysis_cache(cache, cache.entries)
        except Exception as error:
            print(f"构建失败：{error}", file=sys.stderr)
            return 1

    if args.json:
        print(json.dumps({
            "snapshot_id": sid,
            "stats": snapshot.get("stats", {}),
            "rebuild": snapshot.get("rebuild", {}),
        }, ensure_ascii=False, indent=2))
        return 0

    stats = snapshot.get("stats", {})
    rb = snapshot.get("rebuild", {})
    print(f"已发布快照 {sid}")
    print(
        f"  文件 {stats.get('files')} · 函数 {stats.get('functions')} · 字段 {stats.get('fields')} "
        f"· 关系 {stats.get('relations')} · 结论 {stats.get('claims')} · 操作 {stats.get('operations')}"
    )
    print(
        f"  模式 {rb.get('mode')} · 分析 {rb.get('analyzed_functions')} / 复用 {rb.get('reused_functions')} 个函数 "
        f"· {rb.get('duration_ms')} ms"
    )
    diags = snapshot.get("diagnostics") or []
    errs = [d for d in diags if d.get("severity") == "error"]
    if errs:
        print(f"  诊断：{len(errs)} 个错误 / {len(diags)} 条（未中断其他输入）")
    return 0


def _cmd_snapshots(args: argparse.Namespace) -> int:
    try:
        store = _open_read_store(args.root, args.db)
    except FileNotFoundError as error:
        print(str(error), file=sys.stderr)
        return 1
    current = store.current_snapshot_id()
    rows = store.list_snapshot_summaries()
    if args.json:
        print(json.dumps({"current_snapshot_id": current, "snapshots": rows}, ensure_ascii=False, indent=2))
        return 0
    if not rows:
        print("（当前数据库尚无快照）")
        return 0
    for r in rows:
        mark = "*" if r["id"] == current else " "
        stats = r.get("stats") or {}
        print(
            f"{mark} S{r.get('seq')}  {r['id']}  {r.get('created_at') or ''}  "
            f"文件={stats.get('files', '?')} 函数={stats.get('functions', '?')} 操作={stats.get('operations', '?')}  "
            f"{r.get('label') or ''}"
        )
    return 0


# ---------------- indexed queries: locate / inspect / trace / compare ----------------

def _run_indexed_query(op: str, args: argparse.Namespace) -> int:
    try:
        store = _open_read_store(args.root, args.db)
    except FileNotFoundError as error:
        print(str(error), file=sys.stderr)
        return 1

    kwargs: Dict[str, Any] = {"snapshot_id": args.snapshot}
    if getattr(args, "peer", None):
        kwargs["peer_target"] = args.peer
    else:
        kwargs["limit"] = args.limit
        kwargs["offset"] = getattr(args, "offset", 0)
        if getattr(args, "detail_offset", 0):
            kwargs["detail_offset"] = args.detail_offset
        for opt_name in ("anchor_entity", "anchor_path", "expected_type", "kind", "module", "shape"):
            val = getattr(args, opt_name, None)
            if val:
                kwargs[opt_name] = val

    try:
        res = store.query_indexed(op, args.target, **kwargs)
    except Exception as error:
        print(f"查询失败：{error}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    _print_indexed_result(op, args.target, res)
    return 0


def _print_indexed_result(op: str, target: str, res: Dict[str, Any]) -> None:
    rows = res.get("rows") or []
    page = res.get("page") or {}
    sid = res.get("snapshot") or "?"
    if not rows:
        print(f"[{op}] {target}  （快照 {sid} 中无匹配项）")
        return

    if op == "locate":
        print(f"[locate] {target}  · 快照 {sid} · 返回 {len(rows)} 项")
        for idx, r in enumerate(rows, 1):
            owner = f" ({r['owner_type']})" if r.get("owner_type") else ""
            loc = f"{r.get('path') or '?'}:{r.get('line') or '?'}"
            print(f"  {idx:>2}. [{r.get('kind')}] {r.get('qualified') or r.get('name')}{owner}  @ {loc}  ({r.get('matched_by')})")
            print(f"      id: {r.get('id')}")
    elif op == "inspect":
        for r in rows:
            loc = f"{r.get('path') or '?'}:{r.get('line') or '?'}"
            title = r.get("qualified") or r.get("name") or r.get("label") or r.get("id")
            print(f"[inspect] [{r.get('kind')}] {title}  @ {loc}")
            print(f"  id: {r.get('id')}")
            if r.get("source_line"):
                print(f"  源码: {r['source_line'].strip()}")
            counts = r.get("counts") or []
            if counts:
                summary = "，".join(f"{c['module']}:{c['kind']}×{c['n']}" for c in counts)
                more = " …(还有更多)" if r.get("more_counts") else ""
                print(f"  分布: {summary}{more}")
            edges = r.get("edges") or []
            if edges:
                print(f"  关联边 ({len(edges)}{'+' if r.get('more_edges') else ''}):")
                for e in edges:
                    ploc = e.get("peer_location") or {}
                    where = f" @ {ploc.get('path')}:{ploc.get('line')}" if ploc.get("path") else ""
                    guards = f" when {e['guards']}" if e.get("guards") else ""
                    print(f"    - {e.get('kind')} [{e.get('certainty')}] {e.get('src')} -> {e.get('dst')}{where}{guards}")
    elif op == "trace":
        for r in rows:
            loc = f"{r.get('path') or '?'}:{r.get('line') or '?'}"
            print(f"[trace] [{r.get('kind')}] {r.get('qualified') or r.get('name')}  @ {loc}  (id: {r.get('id')})")
            counts = r.get("counts") or []
            if counts:
                print("  分布: " + "，".join(f"{c['module']}:{c['kind']}×{c['n']}" for c in counts))
            ops = r.get("operations") or []
            if not ops:
                print("  （当前筛选条件下无操作记录）")
            for idx, item in enumerate(ops, 1):
                iloc = f"{item.get('path') or '?'}:{item.get('line') or '?'}"
                guards = f"  [条件: {', '.join(str(g) for g in item['guards'])}]" if item.get("guards") else ""
                src = (item.get("source_line") or item.get("label") or "").strip()
                print(f"  {idx:>2}. [{item.get('kind')}] {iloc}  {src}{guards}")
                if item.get("shape"):
                    print(f"      结构: {item['shape']}  调用方: {item.get('caller') or '—'}")
            if r.get("more_operations"):
                print("  … 还有更多操作（使用 --detail-offset 继续翻页）")
    elif op == "compare":
        first = rows[0]
        if "shared" in first and "left" in first and "right" in first:
            left, right = first["left"], first["right"]
            counts = first.get("counts") or {}
            print(
                f"[compare 双函数对照] {left.get('qualified') or left.get('name')} ({left.get('path')}:{left.get('line')}) "
                f" vs  {right.get('qualified') or right.get('name')} ({right.get('path')}:{right.get('line')})"
            )
            print(
                f"  统计: 左侧={counts.get('left')} · 右侧={counts.get('right')} · "
                f"共享骨架={counts.get('shared')} · 仅左侧={counts.get('left_only')} · 仅右侧={counts.get('right_only')} · "
                f"次序变化={'是' if first.get('shared_order_changed') else '否'}"
            )
            for item in first.get("shared") or []:
                slots = item.get("slot_differences") or []
                slot_txt = "；".join(f"{s['slot']}: {s['left']} ≠ {s['right']}" for s in slots) or "槽位一致"
                print(f"  [共享] #{item['left_position']}↔#{item['right_position']} [{item['kind']}] {item['shape']}  ({slot_txt})")
            for item in first.get("left_only") or []:
                print(f"  [仅左] L{item.get('line')} [{item.get('kind')}] {(item.get('source_line') or item.get('label') or '').strip()}")
            for item in first.get("right_only") or []:
                print(f"  [仅右] L{item.get('line')} [{item.get('kind')}] {(item.get('source_line') or item.get('label') or '').strip()}")
        else:
            for r in rows:
                loc = f"{r.get('path') or '?'}:{r.get('line') or '?'}"
                print(f"[compare 结构聚类·少见优先] [{r.get('kind')}] {r.get('qualified') or r.get('name')}  @ {loc}")
                groups = r.get("groups") or []
                if not groups:
                    print("  （无结构分组）")
                for idx, g in enumerate(groups, 1):
                    ex = g.get("example") or {}
                    eloc = f"{ex.get('path') or '?'}:{ex.get('line') or '?'}"
                    src = (ex.get("source_line") or ex.get("label") or "").strip()
                    print(f"  {idx:>2}. [{g.get('kind')}] ×{g.get('count')} 处  结构={ex.get('shape') or '(未提取骨架)'}")
                    print(f"      代表项 @ {eloc}: {src}")
                if r.get("more_groups"):
                    print("  … 还有更多结构分组（使用 --detail-offset 继续翻页）")

    if not page.get("complete", True) and page.get("next_offset") is not None:
        print(f"  … 还有更多候选主体（下一页 --offset {page['next_offset']}）")


# ---------------- direct single-file analyze & legacy search ----------------

def _cmd_analyze(args: argparse.Namespace) -> int:
    bindings: Dict[str, str] = {}
    for item in args.assume or []:
        param, sep, target = item.partition("=")
        if not sep or not param or not target:
            print("--assume 格式应为 PARAM=FUNCTION", file=sys.stderr)
            return 2
        bindings[param] = target
    all_reports: List[Dict[str, Any]] = []
    for source in args.sources:
        path = Path(source)
        try:
            text = path.read_text(encoding="utf-8")
            program = parse_source(text, path=str(source))
        except OSError as error:
            print(f"无法读取 {source}：{error}", file=sys.stderr)
            return 1
        except Exception as error:
            print(f"无法解析 {source}：{error}", file=sys.stderr)
            return 1
        entries = [args.entry] if args.entry else list(program.functions)
        if args.entry and program.domain == "syntax" and args.entry not in program.functions:
            matches = [key for key, meta in program.extra["syntax"].items() if meta["name"] == args.entry]
            if len(matches) > 1:
                print(f"入口有歧义，请指定完整名称 {'、'.join(matches)}", file=sys.stderr)
                return 1
            if matches:
                entries = matches
        if args.entry and entries[0] not in program.functions:
            print(f"{source} 中没有入口 {args.entry}", file=sys.stderr)
            return 1
        for name in entries:
            try:
                report = analyze_entry(program, name, bindings or None)
            except AnalysisInputError as error:
                print(f"{source}: {error}", file=sys.stderr)
                return 2
            all_reports.append(report)
            if not args.json:
                _print_report(report)
    if args.json:
        print(json.dumps(all_reports, ensure_ascii=False, indent=2))
    return 0


def _print_report(report: Dict[str, Any]) -> None:
    print(f"{report['name']}  [{report['domain']}, {report['status']}]  {report['path']}:{report['span']['start_line']}")
    if report.get("syntactic"):
        print("  " + report["summary"])
        for group in ("calls", "reads", "writes", "branches"):
            for site in report[group]:
                title = site.get("callee_expr") or site.get("display") or site.get("test")
                print(f"  {site['line']}:{site['col']} {site['category']} {title}")
        return
    for note in report.get("assumptions", []):
        print("  前提  " + note)
    if report.get("result") is not None:
        print("  正常返回  " + str(report["result"]))
    else:
        print("  未解    " + str(report.get("reason") or "正常返回值未确定"))
    for eff in report.get("effects", []):
        guard = " && ".join(eff.get("when") or []) or "无附加分支条件"
        print(f"  保留  {eff['result']} = {eff['call']}  [{guard}，{eff['reason']}]")
    for w in report.get("writes", []):
        if w.get("f02"):
            f02 = w["f02"]
            print(f"  写回 {w['display']}: {w['old_value']} → {w['new_value']}")
            print(f"       严格下降当 {' 且 '.join(f02['strict_decrease_when'])}；非增当 {' 且 '.join(f02['non_increasing_when'])}")
    for gap in report.get("proof_gaps", []):
        print("  证明缺口  " + str(gap.get("message")))
    for step in report.get("steps", []):
        print("  推导  " + step)
    if report.get("effects"):
        print("  说明  未展开调用的目标、写入、异常与终止性未知；返回式仅在正常返回时成立。")
    print()


def _cmd_search(args: argparse.Namespace) -> int:
    from . import labels, proof_policy, search as search_engine

    try:
        store = _open_read_store(args.root, args.db)
    except FileNotFoundError as error:
        print(str(error), file=sys.stderr)
        return 1

    sid = args.snapshot or store.current_snapshot_id()
    if not sid:
        print("当前数据库尚未发布快照，请先执行 `codeatlas build`。", file=sys.stderr)
        return 1
    raw = store.get_snapshot_raw(sid)
    if raw is None:
        print(f"找不到快照 {sid}", file=sys.stderr)
        return 1
    anns = store.list_annotations()
    try:
        decorated = labels.decorate_snapshot(raw, anns)
    except Exception:
        decorated = dict(raw, annotations=[], effective_labels={"entities": {}, "operations": {}})
    decorated, _ = proof_policy.isolate_snapshot_for_current_use(decorated)
    query = " ".join(args.query)
    result = search_engine.search_snapshot(decorated, query, limit=args.limit)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    parsed = result.get("parsed") or {}
    print(f"查询：{result.get('query')}")
    print(f"意图：{parsed.get('intent')}  词项：{parsed.get('terms')}  说明：{parsed.get('explanation')}")
    results = result.get("results") or []
    if not results:
        print("（当前已分析范围内没有符合的命中）")
        return 0
    for idx, r in enumerate(results, 1):
        loc = r.get("location") or {}
        loc_s = loc.get("label") or f"{loc.get('path', '?')}:{loc.get('line', '?')}"
        print(f"{idx:>2}. [{r.get('strength_label') or r.get('strength')}] {r.get('title')} · {loc_s}")
        if r.get("behavior"):
            print("    " + str(r["behavior"]))
        if r.get("reason"):
            print("    命中：" + str(r["reason"]))
    print(f"\n共 {result.get('total', len(results))} 条（展示上限 {args.limit}）")
    return 0


# ---------------- parser ----------------

def _add_store_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--root", default=".", help="工作区根目录（默认当前目录）")
    p.add_argument("--db", default=None, help="SQLite 索引数据库路径（默认 <root>/data/codeatlas.sqlite3）")
    p.add_argument("--snapshot", default=None, help="指定快照 ID（默认当前发布版本）")
    p.add_argument("--json", action="store_true", help="输出结构化 JSON")


def _add_anchor_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--anchor-entity", default=None, help="优先排序与该实体直接关联的结果")
    p.add_argument("--anchor-path", default=None, help="优先排序该源码路径中的结果")
    p.add_argument("--expected-type", default=None, help="优先排序声明属主类型匹配的结果")
    p.add_argument("--limit", type=int, default=12, help="每页返回上限（1..100，默认 12）")
    p.add_argument("--offset", type=int, default=0, help="候选主体翻页偏移")


def build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="codeatlas",
        description=f"{APP_NAME} CLI — 本地代码关系与结构索引命令行工具（与 Web 界面独立；启动 Web 请用 `codeatlas-web`）",
    )
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {__version__}")
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("build", help="分析项目并构建本地 SQLite 索引快照")
    p.add_argument("root", nargs="?", default=".", help="项目根目录（默认当前目录）")
    p.add_argument("--mode", choices=["full", "incremental", "stream"], default="full",
                   help="full=全量构建，incremental=增量构建，stream=大型 C#/JS 两遍流式低内存构建")
    p.add_argument("--label", default=None, help="快照备注标签")
    p.add_argument("--db", default=None, help="SQLite 数据库路径")
    p.add_argument("--config", default=None, help="工作区配置文件路径")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    p.set_defaults(func=_cmd_build)

    p = sub.add_parser("locate", help="按精确名、驼峰/下划线词元或前缀定位函数、字段与类型")
    p.add_argument("target", help="目标名称、词元或前缀（如 hp、hurt、Player）")
    _add_store_args(p)
    _add_anchor_args(p)
    p.set_defaults(func=lambda a: _run_indexed_query("locate", a))

    p = sub.add_parser("inspect", help="查看单个实体或操作的定义位置、模块操作分布与直接邻接关系")
    p.add_argument("target", help="目标符号名、限定名或实体/操作 ID")
    _add_store_args(p)
    _add_anchor_args(p)
    p.add_argument("--detail-offset", type=int, default=0, help="关系边或计数明细翻页偏移")
    p.add_argument("--kind", default=None, help="按操作类型筛选计数（write/read/call/branch）")
    p.add_argument("--module", default=None, help="按目录模块筛选计数")
    p.set_defaults(func=lambda a: _run_indexed_query("inspect", a))

    p = sub.add_parser("trace", help="追踪某个字段或函数的读写、调用与分支位置（支持按模块和结构下钻）")
    p.add_argument("target", help="目标字段或函数名、限定名或实体 ID")
    _add_store_args(p)
    _add_anchor_args(p)
    p.add_argument("--detail-offset", type=int, default=0, help="操作明细翻页偏移")
    p.add_argument("--kind", default=None, help="按操作类型筛选（write/read/call/branch）")
    p.add_argument("--module", default=None, help="按所在目录筛选")
    p.add_argument("--shape", default=None, help="按 compare 返回的参数化结构骨架下钻")
    p.set_defaults(func=lambda a: _run_indexed_query("trace", a))

    p = sub.add_parser("compare", help="按参数化结构骨架聚类（少见结构优先），或对比两个函数的结构差异")
    p.add_argument("target", help="目标字段/函数名，或双函数对比时的左侧函数")
    p.add_argument("peer", nargs="?", default=None, help="可选：右侧对比函数名或实体 ID（传入后执行双函数结构对比）")
    _add_store_args(p)
    _add_anchor_args(p)
    p.add_argument("--detail-offset", type=int, default=0, help="结构分组翻页偏移")
    p.add_argument("--kind", default=None, help="按操作类型筛选分组（write/read/call/branch）")
    p.set_defaults(func=lambda a: _run_indexed_query("compare", a))

    p = sub.add_parser("snapshots", help="列出数据库中的已发布快照版本")
    _add_store_args(p)
    p.set_defaults(func=_cmd_snapshots)

    p = sub.add_parser("analyze", help="直接分析单个或多个源码文件（不写数据库）")
    p.add_argument("sources", nargs="+")
    p.add_argument("--entry", default=None)
    p.add_argument("--assume", action="append", default=[], metavar="PARAM=FUNCTION")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_analyze)

    p = sub.add_parser("search", help="在完整快照上运行全文与行为语义检索")
    p.add_argument("query", nargs="+")
    _add_store_args(p)
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=_cmd_search)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_cli_parser()
    if not raw_argv:
        parser.print_help()
        return 0
    args = parser.parse_args(raw_argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 2
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        return 130


def entrypoint() -> None:
    raise SystemExit(main())


if __name__ == "__main__":
    entrypoint()
