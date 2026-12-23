"""Command-line reader. Never loads an input file as a Python module."""
import argparse
import json

from . import analyze
from .frontends import as_dict, load


def display(report):
    print(f"{report['entry']}  [{report['domain']}, {report['status']}]")
    for note in report["assumptions"]:
        print("  前提  " + note)
    if report["status"] == "unknown":
        print("  未建模  " + report["reason"])
    else:
        print("  正常返回值  " + report["result"])
    for event in report["effects"]:
        guard = " && ".join(event["when"]) or "无附加分支条件"
        print(f"  保留  {event['result']} = {event['call']}  [{guard}，{event['reason']}]")
    if report["effects"]:
        print("  未确定调用的副作用、异常及终止性。返回值仅在正常返回时成立。")
    for step in report["steps"]:
        print("  推导  " + step)
    locations = [f"{n}@{line}" if line else n for n, line in report["sources"].items()]
    print("  来源  " + "、".join(locations))


def main():
    parser = argparse.ArgumentParser(description="生成静态阅读视图，不运行目标程序")
    parser.add_argument("source", help=".py、.c 或 .json")
    parser.add_argument("entry", nargs="?", help="入口函数，默认逐个报告")
    parser.add_argument("--assume", action="append", default=[], metavar="PARAM=FUNCTION",
                        help="显式指定入口回调指向的本地函数，可重复")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--json", action="store_true", help="输出机器可读报告")
    group.add_argument("--emit-ir", action="store_true", help="导出独立于前端的 JSON IR")
    args = parser.parse_args()
    try:
        program = load(args.source)
        if args.emit_ir:
            if args.entry or args.assume:
                parser.error("导出 IR 时请只指定源文件")
            print(json.dumps(as_dict(program), ensure_ascii=False, indent=2))
            return
        if args.assume and not args.entry:
            parser.error("添加前提时需指定入口函数")
        bindings = {}
        for item in args.assume:
            param, _, target = item.partition("=")
            if not target or param in bindings:
                parser.error("回调前提格式应为 PARAM=FUNCTION，且不可重复")
            bindings[param] = target
        entries = [args.entry] if args.entry else program.functions
        reports = [analyze(program, name, bindings) for name in entries]
        if args.json:
            print(json.dumps(reports, ensure_ascii=False, indent=2))
        else:
            for report in reports:
                display(report)
    except (OSError, ImportError, SyntaxError, ValueError, RecursionError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
