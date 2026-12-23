"""CodeAtlas command line: serve the workbench, build snapshots, analyze, search, verify."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import APP_NAME, __version__
from .engine import AnalysisInputError, analyze_entry
from .frontends import parse_source
from .store import Store, now_iso


def _cmd_serve(args: argparse.Namespace) -> int:
    from .server import AppState, make_server
    app = AppState(args.root, db_path=args.db, config_path=args.config,
                   dist_dir=args.dist, seed=not args.no_seed)
    try:
        server = make_server(app, host=args.host, port=args.port)
    except OSError as error:
        print(f"无法监听 {args.host}:{args.port}：{error}", file=sys.stderr)
        return 2
    host, port = server.server_address[:2]
    url = f"http://{host}:{port}"
    print(f"\n  {APP_NAME} v{__version__}  ·  跨语言静态语义分析工作台")
    print(f"  → {url}")
    print("  数据库：%s" % app.db_path)
    print("  静态构建、检索与阅读不需要模型；默认 provider=disabled。")
    print("  按 Ctrl+C 停止。\n", flush=True)
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        print("\n正在关闭 CodeAtlas…")
    finally:
        server.server_close()
    return 0


def _cmd_build(args: argparse.Namespace) -> int:
    from .server import AppState
    app = AppState(args.root, db_path=args.db, config_path=args.config, seed=False)
    mode = args.mode
    initial = app.store.current_snapshot_id() is None
    if initial:
        mode = "full"
    result = app.rebuild_snapshot(mode, args.label or ("初始静态快照" if initial else None), initial=initial)
    if initial:
        app.ensure_demo_observation()
    snap = result["snapshot"]
    stats = snap.get("stats", {})
    rb = snap.get("rebuild", {})
    print(f"已发布快照 {result['snapshot_id']}")
    print(f"  文件 {stats.get('files')} · 函数 {stats.get('functions')} · 字段 {stats.get('fields')} · 关系 {stats.get('relations')} · 结论 {stats.get('claims')} · 操作 {stats.get('operations')}")
    print(f"  构建 {stats.get('assembly_builds')} 个汇编制品 · 模式 {rb.get('mode')} · 分析 {rb.get('analyzed_functions')} / 复用 {rb.get('reused_functions')} 个函数 · {rb.get('duration_ms')} ms")
    fams = (snap.get("structure") or {}).get("families") or []
    if fams:
        print("  结构族：" + "；".join(f"{f.get('title')}（{len(f.get('members') or [])}）" for f in fams[:5]))
    diags = snap.get("diagnostics") or []
    errs = [d for d in diags if d.get("severity") == "error"]
    if errs:
        print(f"  诊断：{len(errs)} 个错误 / {len(diags)} 条（未中断其他输入）")
    return 0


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
        if args.entry and args.entry not in program.functions:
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
    from .server import AppState
    app = AppState(args.root, db_path=args.db, config_path=args.config, seed=True)
    query = " ".join(args.query)
    result = app.search(query, snapshot_id=args.snapshot, limit=args.limit)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    parsed = result.get("parsed") or {}
    print(f"查询：{result.get('query')}")
    print(f"意图：{parsed.get('intent')}  词项：{parsed.get('terms')}  说明：{parsed.get('explanation')}")
    results = result.get("results") or []
    if not results:
        print("（当前已分析范围内没有符合的命中）")
        cov = result.get("coverage") or {}
        if cov.get("note"):
            print("范围：" + str(cov["note"]))
        return 0
    for idx, r in enumerate(results, 1):
        loc = r.get("location") or {}
        loc_s = loc.get("label") or f"{loc.get('path', '?')}:{loc.get('line', '?')}"
        print(f"{idx:>2}. [{r.get('strength_label') or r.get('strength')}] {r.get('title')} · {loc_s}")
        if r.get("behavior"):
            print("    " + str(r["behavior"]))
        if r.get("reason"):
            print("    命中：" + str(r["reason"]))
        if r.get("gaps"):
            print("    缺口：" + "；".join(str(g) for g in r["gaps"][:3]))
    print(f"\n共 {result.get('total', len(results))} 条（展示上限 {args.limit}）")
    return 0


def _cmd_acceptance(args: argparse.Namespace) -> int:
    from .server import AppState
    app = AppState(args.root, db_path=args.db, config_path=args.config, seed=True)
    result = app.acceptance_view(args.snapshot)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    print(f"验收矩阵：通过 {result.get('passed', 0)} · 部分 {result.get('partial', 0)} · 失败 {result.get('failed', 0)} / 共 {result.get('total', 0)}")
    current_group = None
    for item in result.get("items") or []:
        if item.get("group") != current_group:
            current_group = item.get("group")
            print(f"\n[{current_group}]")
        mark = {"pass": "PASS", "partial": "PART", "fail": "FAIL"}.get(str(item.get("status")), "?")
        print(f"  {item.get('id')}  {mark}  {item.get('title')}")
        if not args.verbose and item.get("status") == "pass":
            continue
        if item.get("detail"):
            print("       " + str(item["detail"]))
        if item.get("evidence"):
            print("       证据：" + str(item["evidence"]))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="codeatlas", description=f"{APP_NAME} — 跨语言静态代码搜索与语义传播工作台")
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {__version__}")
    sub = parser.add_subparsers(dest="command")
    p = sub.add_parser("serve", help="启动本地 Web 工作台与 API（默认命令）")
    p.add_argument("--root", default=".", help="工作区根目录（默认当前目录）")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--db", default=None, help="SQLite 数据库路径（默认 data/codeatlas.sqlite3）")
    p.add_argument("--config", default=None, help="工作区配置文件（默认 codeatlas.config.json）")
    p.add_argument("--dist", default=None, help="前端构建产物目录（默认 web/dist）")
    p.add_argument("--no-seed", action="store_true", help="不自动构建初始快照（仅调试空库）")
    p.set_defaults(func=_cmd_serve)
    p = sub.add_parser("demo", help="以示例工作区启动工作台（同 serve）")
    p.add_argument("--root", default=".")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--db", default=None)
    p.add_argument("--config", default=None)
    p.add_argument("--dist", default=None)
    p.add_argument("--no-seed", action="store_true")
    p.set_defaults(func=_cmd_serve)
    p = sub.add_parser("build", help="分析工作区并发布一个新的不可变快照")
    p.add_argument("root", nargs="?", default=".")
    p.add_argument("--mode", choices=["incremental", "full"], default="full")
    p.add_argument("--label", default=None)
    p.add_argument("--db", default=None)
    p.add_argument("--config", default=None)
    p.set_defaults(func=_cmd_build)
    p = sub.add_parser("analyze", help="直接分析 .py / .c / JSON IR 文件，不写入数据库")
    p.add_argument("sources", nargs="+")
    p.add_argument("--entry", default=None)
    p.add_argument("--assume", action="append", default=[], metavar="PARAM=FUNCTION")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_analyze)
    p = sub.add_parser("search", help="在已发布快照上执行检索（可限定入口/构建/强度）")
    p.add_argument("query", nargs="+")
    p.add_argument("--root", default=".")
    p.add_argument("--db", default=None)
    p.add_argument("--config", default=None)
    p.add_argument("--snapshot", default=None)
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_search)
    p = sub.add_parser("acceptance", help="运行 T01–T26 验收矩阵")
    p.add_argument("--root", default=".")
    p.add_argument("--db", default=None)
    p.add_argument("--config", default=None)
    p.add_argument("--snapshot", default=None)
    p.add_argument("--json", action="store_true")
    p.add_argument("--verbose", action="store_true")
    p.set_defaults(func=_cmd_acceptance)
    return parser


def main(argv: Optional[List[str]] = None) -> None:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    if not argv or argv[0].startswith("-") and argv[0] not in ("-h", "--help", "--version"):
        argv = ["serve"] + argv
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        raise SystemExit(2)
    try:
        code = args.func(args)
    except KeyboardInterrupt:
        code = 130
    raise SystemExit(code or 0)


if __name__ == "__main__":
    main()
