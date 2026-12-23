"""Restricted C -> CodeAtlas IR, using pycparser.  No preprocessor, compiler or execution."""
from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Optional, Tuple

from ..ir import (Expr, FieldModel, FunctionModel, Param, ProgramModel, Span, Stmt, Target,
                  TypeModel, const, name_ident, unknown_expr)

_COMMENT = re.compile(r"//[^\n]*|/\*.*?\*/", re.S)


class _Unsupported(Exception):
    pass


def _blank_comments(text: str) -> str:
    def repl(match: "re.Match[str]") -> str:
        return "".join("\n" if ch == "\n" else " " for ch in match.group(0))
    return _COMMENT.sub(repl, text)


def _span(node: Any, end_line: Optional[int] = None, end_col: Optional[int] = None) -> Span:
    coord = getattr(node, "coord", None)
    line = getattr(coord, "line", 1) or 1
    col = getattr(coord, "column", 1) or 1
    return Span(line, col, end_line or line, end_col or col, 0, 0)


def _find_matching_brace(lines: List[str], start_line: int) -> Tuple[int, int]:
    """Return (end_line, end_col) for the function starting on or after start_line."""
    depth = 0
    started = False
    for idx in range(start_line - 1, len(lines)):
        line = lines[idx]
        for col, ch in enumerate(line):
            if ch == "{":
                depth += 1
                started = True
            elif ch == "}":
                depth -= 1
                if started and depth == 0:
                    return idx + 1, col + 2
    return len(lines), (len(lines[-1]) + 1 if lines else 1)


class _Converter:
    def __init__(self, types: Dict[str, TypeModel], language: str = "c",
                 rule_aliases: Optional[set] = None):
        self.types = types
        self.language = language
        self.rule_aliases = set(rule_aliases or ()) | {"Rule"}

    # ---------- types ----------
    def type_info(self, node: Any) -> Tuple[str, str]:
        """Return (type_name, kind) where kind is num|bool|rule|obj|void|unknown."""
        from pycparser import c_ast as c
        if isinstance(node, c.TypeDecl):
            if node.quals:
                return "", "unknown"
            inner = node.type
            if isinstance(inner, c.IdentifierType):
                raw = " ".join(inner.names)
                normalized = {
                    "unsigned": "unsigned", "unsigned int": "unsigned",
                    "_Bool": "_Bool", "void": "void",
                }.get(raw)
                if normalized == "unsigned":
                    return "unsigned", "num"
                if normalized == "_Bool":
                    return "_Bool", "bool"
                if normalized == "void":
                    return "void", "void"
                if raw in self.rule_aliases:
                    return raw, "rule"
                if raw in self.types:
                    return raw, "obj"
                return raw, "unknown"
            if isinstance(inner, c.Struct):
                return ("struct " + (inner.name or "")).strip(), "unknown"
            if isinstance(inner, c.Enum):
                return ("enum " + (inner.name or "")).strip(), "unknown"
            return "", "unknown"
        if isinstance(node, c.PtrDecl):
            inner = node.type
            if isinstance(inner, c.FuncDecl):
                args = inner.args.params if inner.args else []
                ret_name, ret_kind = self.type_info(inner.type)
                if ret_kind != "num" or len(args) != 1:
                    return "", "unknown"
                arg = args[0]
                if isinstance(arg, c.Typename):
                    _, ak = self.type_info(arg.type)
                else:
                    _, ak = self.type_info(getattr(arg, "type", None))
                if ak == "num":
                    return "Rule", "rule"
            # Pointer to a named struct typedef.
            if isinstance(inner, c.TypeDecl) and isinstance(inner.type, c.IdentifierType):
                raw = " ".join(inner.type.names)
                if raw in self.types:
                    return raw, "obj"
            return "", "unknown"
        return "", "unknown"

    # ---------- expressions ----------
    def expr(self, node: Any) -> Expr:
        from pycparser import c_ast as c
        sp = _span(node)
        if isinstance(node, c.Constant):
            if node.type in ("int", "unsigned int", "long int", "unsigned long int", "long long int", "unsigned long long int"):
                raw = node.value.strip()
                raw = re.sub(r"[uUlL]+$", "", raw)
                try:
                    val = int(raw, 0)
                except ValueError:
                    return unknown_expr(f"无法解析整数常量 {node.value}", sp)
                return const(val, sp)
            return unknown_expr(f"未建模的常量类型 {node.type}", sp)
        if isinstance(node, c.ID):
            return name_ident(node.name, sp)
        if isinstance(node, c.BinaryOp):
            op_map = {"+": "+", "-": "-", "*": "*", "==": "==", "!=": "!=",
                      "<": "<", "<=": "<=", ">": ">", ">=": ">="}
            if node.op in op_map:
                left, right = self.expr(node.left), self.expr(node.right)
                if node.op in ("+", "-", "*"):
                    return Expr("binop", sp, op=node.op, args=(left, right))
                return Expr("compare", sp, op=op_map[node.op], args=(left, right))
            if node.op in ("&&", "||"):
                return Expr("boolop", sp, op=("and" if node.op == "&&" else "or"),
                            args=(self.expr(node.left), self.expr(node.right)))
            return unknown_expr(f"未建模的二元运算 {node.op}", sp)
        if isinstance(node, c.UnaryOp):
            if node.op == "-":
                return Expr("unary", sp, op="-", args=(self.expr(node.expr),))
            if node.op == "!":
                return Expr("unary", sp, op="not", args=(self.expr(node.expr),))
            if node.op == "+":
                return self.expr(node.expr)
            return unknown_expr(f"未建模的一元运算 {node.op}", sp)
        if isinstance(node, c.TernaryOp):
            return Expr("ifexp", sp, args=(self.expr(node.cond), self.expr(node.iftrue),
                                           self.expr(node.iffalse)))
        if isinstance(node, c.FuncCall):
            args = node.args.exprs if node.args is not None else []
            return Expr("call", sp, func=self.expr(node.name),
                        args=tuple(self.expr(a) for a in args))
        if isinstance(node, c.Cast):
            return self.expr(node.expr)
        if isinstance(node, c.StructRef):
            if node.type in (".", "->") and isinstance(node.name, c.ID):
                return Expr("attr", sp, args=(self.expr(node.name),), attr=node.field.name)
            return unknown_expr("仅支持单层字段读取 p->field / p.field", sp)
        name = type(node).__name__
        return unknown_expr(f"未建模的 C 表达式 {name}", sp)

    # ---------- targets ----------
    def target(self, node: Any) -> Target:
        from pycparser import c_ast as c
        sp = _span(node)
        if isinstance(node, c.ID):
            return Target("name", sp, name=node.name)
        if isinstance(node, c.StructRef) and isinstance(node.name, c.ID) and node.type in ("->", "."):
            return Target("field", sp, base=node.name.id if hasattr(node.name, "id") else node.name.name,
                          field=node.field.name)
        return Target("unsupported", sp, reason="仅支持 C 局部变量或对象字段赋值")

    # ---------- statements ----------
    def block(self, node: Any) -> List[Stmt]:
        from pycparser import c_ast as c
        if node is None:
            return []
        if isinstance(node, c.Compound):
            return self.stmts(node.block_items or [])
        return self.stmts([node])

    def stmts(self, nodes: List[Any]) -> List[Stmt]:
        out: List[Stmt] = []
        for node in nodes:
            try:
                out.extend(self.stmt(node))
            except _Unsupported as error:
                out.append(Stmt("unsupported", _span(node), reason=str(error)))
        return out

    def stmt(self, node: Any) -> List[Stmt]:
        from pycparser import c_ast as c
        sp = _span(node)
        if isinstance(node, c.EmptyStatement):
            return []
        if isinstance(node, c.Compound):
            return [Stmt("block", sp, body=self.stmts(node.block_items or []))]
        if isinstance(node, c.Decl):
            out: List[Stmt] = []
            for item in (node.init_decls or []):
                if isinstance(item, c.InitList):
                    raise _Unsupported("暂不支持聚合初始化")
                if item.name is None:
                    raise _Unsupported("声明缺少名称")
                out.append(Stmt("assign", sp, target=Target("name", sp, name=item.name),
                                value=self.expr(item.init)))
            return out
        if isinstance(node, c.Assignment):
            if node.op == "=":
                return [Stmt("assign", sp, target=self.target(node.lvalue),
                             value=self.expr(node.rvalue))]
            if node.op in ("+=", "-=", "*="):
                return [Stmt("augassign", sp, target=self.target(node.lvalue),
                             op=node.op[0], value=self.expr(node.rvalue))]
            raise _Unsupported(f"未建模的复合赋值 {node.op}")
        if isinstance(node, c.Return):
            val = self.expr(node.expr) if node.expr is not None else const(None, sp)
            return [Stmt("return", sp, value=val)]
        if isinstance(node, c.If):
            return [Stmt("if", sp, test=self.expr(node.cond), body=self.block(node.if_true),
                         orelse=self.block(node.if_false))]
        if isinstance(node, c.While):
            return [Stmt("loop", sp, test=self.expr(node.cond), body=self.block(node.stmt),
                         reason="while 循环尚未建模；保留条件与未解缺口")]
        if isinstance(node, c.For):
            return [Stmt("loop", sp, body=self.block(node.stmt),
                         reason="for 循环尚未建模；保留位置与未解缺口")]
        if isinstance(node, c.DoWhile):
            return [Stmt("loop", sp, test=self.expr(node.cond), body=self.block(node.stmt),
                         reason="do-while 循环尚未建模；保留条件与未解缺口")]
        if isinstance(node, c.FuncCall):
            return [Stmt("expr", sp, value=self.expr(node))]
        raise _Unsupported(f"未建模的 C 语句 {type(node).__name__}")


def parse(text: str, path: str = "<memory>") -> ProgramModel:
    source_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    diagnostics: List[Dict[str, Any]] = []
    try:
        from pycparser import c_ast as c, c_parser
        from pycparser.plyparser import ParseError
    except ImportError:
        return ProgramModel(path=path, language="c", domain="u32",
                            diagnostics=[{"severity": "error", "code": "pycparser-missing",
                                          "path": path, "line": 1,
                                          "message": "C 前端需要 pycparser（requirements.txt 中已声明）"}],
                            source_hash=source_hash)
    if "\\\n" in text:
        return ProgramModel(path=path, language="c", domain="u32",
                            diagnostics=[{"severity": "error", "code": "c-line-splice",
                                          "path": path, "line": 1,
                                          "message": "C 输入含反斜杠续行；请提供已展开的预处理结果"}],
                            source_hash=source_hash)
    cleaned = _blank_comments(text)
    if "#" in cleaned:
        line = cleaned[:cleaned.index("#")].count("\n") + 1
        return ProgramModel(path=path, language="c", domain="u32",
                            diagnostics=[{"severity": "error", "code": "c-preprocessor",
                                          "path": path, "line": line,
                                          "message": "请提供不含预处理指令的 C 输入；预处理器未运行"}],
                            source_hash=source_hash)
    try:
        tree = c_parser.CParser().parse(cleaned, filename=path)
    except ParseError as error:
        line = getattr(getattr(error, "coord", None), "line", 1) or 1
        return ProgramModel(path=path, language="c", domain="u32",
                            diagnostics=[{"severity": "error", "code": "c-syntax",
                                          "path": path, "line": line,
                                          "message": f"C 解析失败：{error}"}],
                            source_hash=source_hash)
    except Exception as error:  # pycparser can raise YaccError on unusual input
        return ProgramModel(path=path, language="c", domain="u32",
                            diagnostics=[{"severity": "error", "code": "c-syntax",
                                          "path": path, "line": 1,
                                          "message": f"C 解析失败：{type(error).__name__}: {error}"}],
                            source_hash=source_hash)
    types: Dict[str, TypeModel] = {}
    rule_aliases: set = {"Rule"}
    conv = _Converter(types, rule_aliases=rule_aliases)
    # First pass: collect callback typedef names before resolving function signatures.
    for node in tree.ext:
        if isinstance(node, c.Typedef):
            typ = node.type
            if isinstance(typ, c.PtrDecl) and isinstance(typ.type, c.FuncDecl):
                rule_aliases.add(node.name)
    conv.rule_aliases = rule_aliases
    # Second pass: type definitions (structs) and callback typedef validation.
    for node in tree.ext:
        if isinstance(node, c.Typedef):
            _, kind = conv.type_info(node.type)
            if kind == "rule":
                continue
            typ = node.type
            inner = typ.type if isinstance(typ, c.TypeDecl) else typ
            if isinstance(inner, c.Struct) and inner.decls:
                fields: List[FieldModel] = []
                for decl in inner.decls:
                    if isinstance(decl, c.Decl) and decl.name:
                        tname, tkind = conv.type_info(decl.type)
                        if tkind == "obj":
                            tkind = "unknown"
                        fields.append(FieldModel(decl.name, tname, tkind if tkind in ("num", "bool") else "unknown",
                                                 _span(decl)))
                types[node.name] = TypeModel(node.name, fields, _span(node), "c")
        elif isinstance(node, c.Decl) and isinstance(node.type, c.Struct) and node.type.name and node.type.decls:
            fields = []
            for decl in node.type.decls:
                if isinstance(decl, c.Decl) and decl.name:
                    tname, tkind = conv.type_info(decl.type)
                    if tkind == "obj":
                        tkind = "unknown"
                    fields.append(FieldModel(decl.name, tname, tkind if tkind in ("num", "bool") else "unknown", _span(decl)))
            types[node.type.name] = TypeModel(node.type.name, fields, _span(node), "c")
    functions: Dict[str, FunctionModel] = {}
    lines = text.splitlines()
    for node in tree.ext:
        if not isinstance(node, c.FuncDef):
            continue
        name = node.decl.name
        if name in functions:
            diagnostics.append({"severity": "error", "code": "c-duplicate-function",
                                "path": path, "line": getattr(node.coord, "line", 1) or 1,
                                "message": f"重复函数名 {name}；后续定义未覆盖前一个"})
            continue
        func_decl = node.decl.type
        if not isinstance(func_decl, c.FuncDecl):
            continue
        start_line = getattr(node.coord, "line", None) or getattr(node.decl.coord, "line", 1) or 1
        end_line, end_col = _find_matching_brace(lines, start_line)
        fspan = Span(start_line, getattr(node.coord, "column", 1) or 1, end_line, end_col, 0, 0)
        ret_name, ret_kind = conv.type_info(func_decl.type)
        parse_error: Optional[str] = None
        if ret_kind not in ("num", "bool", "void"):
            parse_error = f"不支持的返回类型 {ret_name or '未知'}"
        args = func_decl.args.params if func_decl.args else []
        params: List[Param] = []
        if len(args) == 1 and isinstance(args[0], c.Typename) and conv.type_info(args[0].type)[1] == "void":
            args = []
        for idx, arg in enumerate(args):
            if not isinstance(arg, c.Decl) or not arg.name:
                parse_error = parse_error or "仅支持命名的固定参数"
                continue
            tname, tkind = conv.type_info(arg.type)
            if tkind == "unknown":
                parse_error = parse_error or f"不支持的参数类型 {tname or '未知'}"
                tkind = "unknown"
            params.append(Param(arg.name, tkind, tname or "unsigned", tname or "unsigned", idx))
        body: List[Stmt] = []
        try:
            raw_stmts = node.body.block_items or [] if isinstance(node.body, c.Compound) else []
            body = conv.stmts(raw_stmts)
            if not body:
                body = [Stmt("nop", fspan)]
        except _Unsupported as error:
            parse_error = parse_error or str(error)
        fn = FunctionModel(
            name=name, params=params, return_kind=ret_kind if ret_kind in ("num", "bool", "void") else "num",
            return_type=ret_name or "unsigned", body=body, span=fspan, domain="u32",
            language="c", doc="", preconditions=[],
            parse_error=parse_error,
        )
        fn.assumptions = ["C 源码为无预处理指令的受限子集，unsigned 为 32 位按 2^32 取模"]
        functions[name] = fn
    return ProgramModel(
        path=path, language="c", domain="u32", functions=functions, types=types,
        assumptions=["unsigned 为 32 位，运算按 2^32 取模", "C 源码有效，定义固定，未建模的语言行为会显式标未知"],
        diagnostics=diagnostics, source_hash=source_hash,
        extra={"rule_aliases": sorted(rule_aliases)},
    )


def parse_file(path: str) -> ProgramModel:
    with open(path, "r", encoding="utf-8") as handle:
        return parse(handle.read(), path=path)
