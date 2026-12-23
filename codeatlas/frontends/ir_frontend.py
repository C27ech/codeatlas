"""External JSON IR v1 -> CodeAtlas IR, with strict validation and lossless replay."""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List

from ..ir import Expr, FunctionModel, Param, ProgramModel, Span, Stmt, const, name_ident, unknown_expr

_KINDS = {"num": "num", "bool": "bool", "rule": "rule"}


class IRFormatError(ValueError):
    pass


def _unique_pairs(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise IRFormatError("JSON 有重复字段")
    return result


def _expr(raw: Any, span: Span) -> Expr:
    if type(raw) is bool:
        return const(raw, span)
    if type(raw) is int:
        return const(raw, span)
    if isinstance(raw, str):
        if not raw or not raw.replace("_", "").isidentifier():
            raise IRFormatError(f"非法名称 {raw!r}")
        return name_ident(raw, span)
    if not isinstance(raw, list) or not raw:
        raise IRFormatError("表达式应为整数、布尔、名称或非空操作数组")
    op, *args = raw
    if not isinstance(op, str):
        raise IRFormatError("操作名称应为字符串")
    if op in ("+", "-", "*"):
        if len(args) != 2:
            raise IRFormatError(f"{op} 需要两个操作数")
        return Expr("binop", span, op=op, args=(_expr(args[0], span), _expr(args[1], span)))
    if op == "if":
        if len(args) != 3:
            raise IRFormatError("if 需要三个操作数")
        return Expr("ifexp", span, args=tuple(_expr(a, span) for a in args))
    if op == "call":
        if not args:
            raise IRFormatError("call 缺少被调用者")
        return Expr("call", span, func=_expr(args[0], span), args=tuple(_expr(a, span) for a in args[1:]))
    if op == "let":
        if len(args) != 3 or not isinstance(args[0], str) or not args[0].isidentifier():
            raise IRFormatError("let 需要 (名称, 值, 表达式)")
        return Expr("let", span, name=args[0], args=(_expr(args[1], span), _expr(args[2], span)))
    if op == "unknown":
        if len(args) != 1 or not isinstance(args[0], str):
            raise IRFormatError("unknown 需要一个说明字符串")
        return unknown_expr(args[0], span)
    raise IRFormatError(f"不支持的 IR 操作 {op!r}")


def parse(text: str, path: str = "<memory>") -> ProgramModel:
    source_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    try:
        data = json.loads(text, object_pairs_hook=_unique_pairs)
        if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
            raise IRFormatError("需要 version 为 1 的 JSON IR")
        if set(data) - {"version", "domain", "functions", "assumptions"}:
            raise IRFormatError("IR 含未声明字段：" + ", ".join(sorted(set(data) - {"version", "domain", "functions", "assumptions"})))
        domain = data.get("domain")
        if domain not in ("int", "u32"):
            raise IRFormatError("数值域应为 int 或 u32")
        raw_functions = data.get("functions")
        if not isinstance(raw_functions, dict) or not raw_functions:
            raise IRFormatError("缺少 functions 对象")
        assumptions = data.get("assumptions", [])
        if not isinstance(assumptions, list) or not all(isinstance(x, str) for x in assumptions):
            raise IRFormatError("assumptions 应为字符串列表")
        functions: Dict[str, FunctionModel] = {}
        for name, raw in raw_functions.items():
            if not isinstance(name, str) or not name.isidentifier():
                raise IRFormatError(f"非法函数名 {name!r}")
            if not isinstance(raw, dict):
                raise IRFormatError(f"{name} 应为对象")
            if set(raw) - {"params", "body", "line"}:
                raise IRFormatError(f"{name} 含未声明字段：" + ", ".join(sorted(set(raw) - {"params", "body", "line"})))
            pairs = raw.get("params")
            if not isinstance(pairs, list) or "body" not in raw:
                raise IRFormatError(f"{name} 缺少 params 或 body")
            params: List[Param] = []
            seen = set()
            for idx, item in enumerate(pairs):
                if not (isinstance(item, list) and len(item) == 2 and all(isinstance(x, str) for x in item)):
                    raise IRFormatError(f"{name} 的参数应为 [名称, 类型] 对")
                pname, pkind = item
                if pname in seen or not pname.isidentifier() or pkind not in _KINDS:
                    raise IRFormatError(f"{name} 的参数 {pname!r} 非法或重复")
                seen.add(pname)
                params.append(Param(pname, pkind, pkind, pkind, idx))
            line = raw.get("line")
            if line is not None and (type(line) is not int or line < 1):
                raise IRFormatError(f"{name}.line 应为正整数")
            line = line or 1
            span = Span(line, 1, line, 1, 0, 0)
            body_expr = _expr(raw["body"], span)
            functions[name] = FunctionModel(
                name=name, params=params, return_kind="num", return_type="num",
                body=[Stmt("return", span, value=body_expr)], span=span, domain=domain,
                language="ir", assumptions=["来自 JSON IR v1；语义由调用方显式声明"],
            )
        return ProgramModel(path=path, language="ir", domain=domain, functions=functions,
                            assumptions=list(assumptions), source_hash=source_hash)
    except (ValueError, IRFormatError) as error:
        return ProgramModel(path=path, language="ir", domain="int",
                            diagnostics=[{"severity": "error", "code": "ir-format",
                                          "path": path, "line": 1, "message": f"JSON IR 格式错误：{error}"}],
                            source_hash=source_hash)


def parse_file(path: str) -> ProgramModel:
    with open(path, "r", encoding="utf-8") as handle:
        return parse(handle.read(), path=path)
