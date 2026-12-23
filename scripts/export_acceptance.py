#!/usr/bin/env python3
"""Regenerate docs/ACCEPTANCE.md from the live T01–T26 acceptance checks.

Uses a throw-away SQLite database so generated docs never depend on the user's
local annotations or snapshot history.
"""
from __future__ import annotations

import tempfile
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from codeatlas.server import AppState
from codeatlas.acceptance import GROUPS


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="codeatlas-acceptance-doc-") as tmp:
        app = AppState(ROOT, db_path=Path(tmp) / "doc.sqlite3", seed=True)
        acc = app.acceptance_view()
    lines = [
        "# 验收矩阵 · T01–T26",
        "",
        "> 由 `python3 scripts/export_acceptance.py` 在临时数据库上重新构建快照并运行实时检查生成；不依赖本机批注或历史。",
        "",
        f"**结果：{acc['passed']} 通过 / {acc['partial']} 部分 / {acc['failed']} 未通过，共 {acc['total']} 项。**",
        "",
        "`partial` 不是“平均分”，而是明确的能力边界：已交付部分可复核，未交付部分在此列出，不冒充已证。",
        "",
    ]
    by_group = {}
    for item in acc["items"]:
        by_group.setdefault(item["group"], []).append(item)
    for group in GROUPS:
        if group not in by_group:
            continue
        lines += [f"## {group}", "", "| 编号 | 验收场景 | 状态 | 依据与已知边界 |", "|---|---|---|---|"]
        for it in by_group[group]:
            mark = {"pass": "通过", "partial": "部分通过", "fail": "未通过"}.get(it["status"], it["status"])
            detail = str(it.get("detail", "")).replace("|", "\\|").replace("\n", " ")
            evidence = str(it.get("evidence", "")).replace("|", "\\|").replace("\n", " ")
            lines.append(f"| {it['id']} | {it['title']} | **{mark}** | {detail} 依据：{evidence} |")
        lines.append("")
    ext = acc.get("extended") or {}
    if ext.get("items"):
        lines += ["## v0.3 扩展验收（T27–T40，独立于产品 26 项矩阵）", "",
                  f"**扩展结果：{ext.get('passed', 0)} 通过 / {ext.get('partial', 0)} 部分 / {ext.get('failed', 0)} 失败 / {ext.get('not_run', 0)} 未运行，共 {ext.get('total', 0)} 项。** 未运行项不计入通过数。", "",
                  "| 编号 | 扩展场景 | 状态 | 依据与缺口 |", "|---|---|---|---|"]
        emark = {"pass": "通过", "partial": "部分通过", "fail": "未通过", "not_run": "未运行"}
        for it in ext["items"]:
            detail = str(it.get("detail", "")).replace("|", "\\|").replace("\n", " ")
            evidence = str(it.get("evidence", "")).replace("|", "\\|").replace("\n", " ")
            lines.append(f"| {it['id']} | {it['title']} | **{emark.get(it['status'], it['status'])}** | {detail} 依据：{evidence} |")
        lines.append("")
    own = acc.get("ownership_acceptance") or {}
    if own.get("items"):
        lines += ["## T01 补充验收：多重归属与路径上下文（单独记录，不计入 26 项）", "",
                  f"**结果：{own.get('passed', 0)} 通过 / {own.get('partial', 0)} 部分 / {own.get('failed', 0)} 失败，共 {own.get('total', 0)} 项（状态：{own.get('status')}）。** {own.get('note', '')}", "",
                  "| 编号 | 检查 | 状态 | 结果与边界 |", "|---|---|---|---|"]
        omark = {"pass": "通过", "partial": "部分通过", "fail": "未通过", "not_run": "未运行"}
        for it in own["items"]:
            detail = str(it.get("detail", "")).replace("|", "\\|").replace("\n", " ")
            evidence = str(it.get("evidence", "")).replace("|", "\\|").replace("\n", " ")
            lines.append(f"| {it['id']} | {it['title']} | **{omark.get(it['status'], it['status'])}** | {detail} 依据：{evidence} |")
        lines.append("")
    lines += [
        "## 如何复跑",
        "",
        "```sh",
        "python3 -m unittest discover -s tests -v       # 自动化测试",
        "python3 -m codeatlas acceptance --verbose      # 实时验收矩阵（本机 data/ 数据库）",
        "python3 scripts/export_acceptance.py           # 重新生成本文件（临时数据库）",
        "```",
        "",
        "实时验收在服务端每次查询当前发布版本、生效批注与任务状态时重新计算；缓存键包含来源摘要、快照、批注与任务状态。",
        "",
    ]
    out = ROOT / "docs" / "ACCEPTANCE.md"
    out.write_text("\n".join(lines), encoding="utf-8")
    print(f"wrote {out} · {acc['passed']} pass / {acc['partial']} partial / {acc['failed']} fail")


if __name__ == "__main__":
    main()
