"""Python AST -> CodeAtlas IR.  Reads syntax only; the module is never imported."""
from __future__ import annotations

import ast
import hashlib
import re
from typing import Any, Dict, List, Optional, Tuple

from ..ir import (Expr, FieldModel, FunctionModel, Param, ProgramModel, Span, Stmt, Target,
                  TypeModel, const, name_ident, unknown_expr)

_TYPE_MAP = {"int": "num", "bool": "bool", "Rule": "rule", "None": "void"}


class _Unsupported(Exception):
    pass


def _span(node: ast.AST) -> Span:
    sl = getattr(node, "lineno", 1) or 1
    sc = getattr(node, "col_offset", 0) + 1
    el = getattr(node, "end_lineno", sl) or sl
    ec = getattr(node, "end_col_offset", getattr(node, "col_offset", 0) + 1) + 1
    return Span(sl, sc, el, max(ec, sc), 0, 0)


def _annotation_name(node: Optional[ast.AST], classes: Dict[str, TypeModel]) -> Tuple[str, str]:
    """Return (type_name, kind). Unknown annotations return ('', 'unknown')."""
    if node is None:
        return "", "unknown"
    raw = None
    if isinstance(node, ast.Name):
        raw = node.id
    elif isinstance(node, ast.Constant) and isinstance(node.value, str):
        raw = node.value.strip()
    elif isinstance(node, ast.Attribute):
        raw = node.attr
    if raw is None:
        return "", "unknown"
    raw = raw.strip().strip('"').strip("'")
    normalized = {"bool": "bool", "BOOL": "bool", "int": "int", "INT": "int",
                  "Rule": "Rule", "None": "None"}.get(raw, raw)
    if normalized in _TYPE_MAP:
        return normalized, _TYPE_MAP[normalized]
    if normalized in classes:
        return normalized, "obj"
    return raw, "unknown"


def _doc_directives(doc: Optional[str]) -> Tuple[List[str], List[str]]:
    assumptions: List[str] = []
    preconditions: List[str] = []
    if not doc:
        return assumptions, preconditions
    for line in doc.splitlines():
        text = line.strip()
        if text.startswith("@pre "):
            preconditions.append(text[5:].strip())
        elif text.startswith("@assume "):
            assumptions.append(text[8:].strip())
    return assumptions, preconditions


def _module_info(tree: ast.Module) -> Tuple[str, List[str], str]:
    domain = "int"
    assumptions: List[str] = []
    doc = ast.get_docstring(tree, clean=True) or ""
    for line in doc.splitlines():
        text = line.strip()
        if text.startswith("@domain "):
            value = text[8:].strip()
            if value in ("int", "u32"):
                domain = value
        elif text.startswith("@assume "):
            assumptions.append(text[8:].strip())
    return domain, assumptions, doc


class _Converter:
    def __init__(self, classes: Dict[str, TypeModel]):
        self.classes = classes
        self.parse_error: Optional[str] = None

    # ---- expressions ----
    def expr(self, node: ast.AST) -> Expr:
        sp = _span(node)
        if isinstance(node, ast.Constant):
            val = node.value
            if isinstance(val, bool):
                return const(val, sp)
            if isinstance(val, int):
                return const(val, sp)
            if val is None:
                return const(None, sp)
            return unknown_expr(f"未建模的常量类型 {type(val).__name__}", sp)
        if isinstance(node, ast.Name):
            return name_ident(node.id, sp)
        if isinstance(node, ast.BinOp):
            op = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*"}.get(type(node.op))
            if op is None:
                return unknown_expr(f"未建模的算术运算 {type(node.op).__name__}", sp)
            return Expr("binop", sp, op=op, args=(self.expr(node.left), self.expr(node.right)))
        if isinstance(node, ast.UnaryOp):
            if isinstance(node.op, ast.USub):
                return Expr("unary", sp, op="-", args=(self.expr(node.operand),))
            if isinstance(node.op, ast.UAdd):
                return self.expr(node.operand)
            if isinstance(node.op, ast.Not):
                return Expr("unary", sp, op="not", args=(self.expr(node.operand),))
            return unknown_expr(f"未建模的一元运算 {type(node.op).__name__}", sp)
        if isinstance(node, ast.BoolOp):
            op = "and" if isinstance(node.op, ast.And) else "or"
            return Expr("boolop", sp, op=op, args=tuple(self.expr(v) for v in node.values))
        if isinstance(node, ast.Compare):
            if len(node.ops) != 1 or len(node.comparators) != 1:
                return unknown_expr("暂不支持链式比较", sp)
            op = {ast.Eq: "==", ast.NotEq: "!=", ast.Lt: "<", ast.LtE: "<=",
                  ast.Gt: ">", ast.GtE: ">=", ast.Is: "==", ast.IsNot: "!="}.get(type(node.ops[0]))
            if op is None:
                return unknown_expr(f"未建模的比较 {type(node.ops[0]).__name__}", sp)
            return Expr("compare", sp, op=op,
                        args=(self.expr(node.left), self.expr(node.comparators[0])))
        if isinstance(node, ast.IfExp):
            return Expr("ifexp", sp, args=(self.expr(node.test), self.expr(node.body),
                                           self.expr(node.orelse)))
        if isinstance(node, ast.Call):
            if node.keywords:
                return unknown_expr("暂不支持关键字参数", sp)
            if any(isinstance(a, ast.Starred) for a in node.args):
                return unknown_expr("暂不支持星号展开实参", sp)
            return Expr("call", sp, func=self.expr(node.func),
                        args=tuple(self.expr(a) for a in node.args))
        if isinstance(node, ast.Attribute):
            return Expr("attr", sp, args=(self.expr(node.value),), attr=node.attr)
        name = type(node).__name__
        return unknown_expr(f"未建模的表达式 {name}", sp)

    # ---- targets ----
    def target(self, node: ast.AST) -> Target:
        sp = _span(node)
        if isinstance(node, ast.Name):
            return Target("name", sp, name=node.id)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            return Target("field", sp, base=node.value.id, field=node.attr)
        return Target("unsupported", sp, reason="仅支持简单局部变量或对象字段赋值")

    # ---- statements ----
    def stmts(self, nodes: List[ast.stmt]) -> List[Stmt]:
        out: List[Stmt] = []
        for node in nodes:
            try:
                converted = self.stmt(node)
            except _Unsupported as error:
                converted = [Stmt("unsupported", _span(node), reason=str(error))]
            out.extend(converted)
        return out

    def stmt(self, node: ast.stmt) -> List[Stmt]:
        sp = _span(node)
        if isinstance(node, ast.Pass):
            return []
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            # A stray docstring inside the body: keep no-op.
            return []
        if isinstance(node, ast.Assign):
            if len(node.targets) != 1:
                raise _Unsupported("仅支持单一赋值目标")
            return [Stmt("assign", sp, target=self.target(node.targets[0]),
                         value=self.expr(node.value))]
        if isinstance(node, ast.AnnAssign):
            if node.value is None:
                raise _Unsupported("字段/变量声明缺少赋值")
            return [Stmt("assign", sp, target=self.target(node.target),
                         value=self.expr(node.value))]
        if isinstance(node, ast.AugAssign):
            op = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*"}.get(type(node.op))
            if op is None:
                raise _Unsupported(f"未建模的复合赋值 {type(node.op).__name__}")
            return [Stmt("augassign", sp, target=self.target(node.target), op=op,
                         value=self.expr(node.value))]
        if isinstance(node, ast.Return):
            val = self.expr(node.value) if node.value is not None else const(None, sp)
            return [Stmt("return", sp, value=val)]
        if isinstance(node, ast.Expr):
            return [Stmt("expr", sp, value=self.expr(node.value))]
        if isinstance(node, ast.If):
            return [Stmt("if", sp, test=self.expr(node.test), body=self.stmts(node.body),
                         orelse=self.stmts(node.orelse))]
        if isinstance(node, ast.While):
            return [Stmt("loop", sp, test=self.expr(node.test), body=self.stmts(node.body),
                         orelse=self.stmts(node.orelse),
                         reason="while 循环尚未建模；保留位置、条件与未解缺口")]
        if isinstance(node, ast.For):
            return [Stmt("loop", sp, body=self.stmts(node.body), orelse=self.stmts(node.orelse),
                         reason="for 循环尚未建模；保留位置、迭代器与未解缺口")]
        if isinstance(node, ast.Assert):
            return [Stmt("assert", sp, test=self.expr(node.test), reason="断言作为正常返回前提")]
        if isinstance(node, ast.Raise):
            detail = ast.get_source_segment(getattr(node, "_source", "") or "", node)
            return [Stmt("raise", sp, reason=detail or "显式抛出异常")]
        if isinstance(node, (ast.Break, ast.Continue)):
            return [Stmt("unsupported", sp, reason=f"{type(node).__name__} 仅支持循环内语义")]
        return [Stmt("unsupported", sp, reason=f"未建模的语句 {type(node).__name__}")]

    # ---- class fields ----
    def class_fields(self, cls: ast.ClassDef) -> List[FieldModel]:
        fields: List[FieldModel] = []
        seen = set()

        def add(self_target, value=None, annotation=None, span_node=None):
            if not (isinstance(self_target, ast.Attribute)
                    and isinstance(self_target.value, ast.Name)
                    and self_target.value.id == "self"):
                return
            name = self_target.attr
            if name in seen:
                return
            type_name = ""
            kind = "unknown"
            if annotation is not None:
                type_name, kind = _annotation_name(annotation, self.classes)
                if kind == "obj":
                    kind = "unknown"
            elif isinstance(value, ast.Constant):
                if type(value.value) is int:
                    type_name, kind = "int", "num"
                elif isinstance(value.value, bool):
                    type_name, kind = "bool", "bool"
            fields.append(FieldModel(name, type_name,
                                     kind if kind in ("num", "bool") else "unknown",
                                     _span(span_node or self_target)))
            seen.add(name)

        for item in cls.body:
            if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                name = item.target.id
                type_name, kind = _annotation_name(item.annotation, self.classes)
                if kind == "obj":
                    kind = "unknown"
                fields.append(FieldModel(name, type_name, kind, _span(item)))
                seen.add(name)
            elif isinstance(item, ast.Assign) and len(item.targets) == 1 and isinstance(item.targets[0], ast.Name):
                name = item.targets[0].id
                if name not in seen:
                    kind = "num" if isinstance(item.value, ast.Constant) and isinstance(item.value.value, int) else "unknown"
                    fields.append(FieldModel(name, "int" if kind == "num" else "", kind, _span(item)))
                    seen.add(name)
        # Pull simple `self.field = ...` / `self.field: T = ...` shapes from
        # methods (including __init__) for non-annotated classes.
        for item in cls.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for sub in ast.walk(item):
                    if isinstance(sub, ast.AnnAssign):
                        add(sub.target, None, sub.annotation, sub)
                    elif isinstance(sub, ast.Assign):
                        for tgt in sub.targets:
                            add(tgt, sub.value, None, sub)
                    elif isinstance(sub, ast.AugAssign):
                        add(sub.target, None, None, sub)
        return fields

def _syntax_error_program(path: str, source_hash: str, line: int,
                          message: str) -> ProgramModel:
    """ProgramModel for source that could not be parsed at all."""
    return ProgramModel(
        path=path, language="python", domain="int",
        assumptions=["Python 语法子集，注解视为前提"],
        diagnostics=[{"severity": "error", "code": "python-syntax",
                      "path": path, "line": line or 1, "message": message}],
        source_hash=source_hash,
    )


def _compat_program(text: str, path: str, source_hash: str,
                    error: SyntaxError) -> Optional[ProgramModel]:
    """Parse with the isolated Python 3.12 backend when the host is too old.

    Returns the reconstructed ProgramModel on success, an error ProgramModel
    when the compatibility interpreter is unavailable, and ``None`` when no
    fallback applies (host >= 3.12 or already running inside the child).
    """
    try:
        from .. import python_compat
    except Exception:  # pragma: no cover - import of our own module failed
        return None
    if not python_compat.should_try_compat_for_syntax_error():
        return None
    try:
        return python_compat.parse_program(path, text)
    except python_compat.CompatError as compat_error:
        message = ("Python 解析失败：%s [compatibility backend: %s]"
                   % (error.msg, compat_error))
        return _syntax_error_program(path, source_hash, error.lineno or 1, message)


def _build_program(tree: ast.Module, path: str, source_hash: str,
                   recovery=None, *, source_text: Optional[str] = None,
                   original_text: Optional[str] = None) -> ProgramModel:
    text_for_recovery = ""
    domain, assumptions, _ = _module_info(tree)
    # Classes first, so annotations resolve to object types.
    classes: Dict[str, TypeModel] = {}
    conv = _Converter(classes)
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            if node.name in classes:
                continue
            cls_span = _span(node)
            type_model = TypeModel(node.name, [], cls_span, "python")
            classes[node.name] = type_model
            type_model.fields = conv.class_fields(node)
    functions: Dict[str, FunctionModel] = {}
    diagnostics: List[Dict[str, Any]] = []
    imports: List[Dict[str, Any]] = []
    # Preserve explicit imports for cross-file resolution and structural call candidates.
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                imports.append({"kind": "from", "module": node.module or "", "level": int(node.level or 0),
                                "name": alias.name, "alias": alias.asname, "line": node.lineno,
                                "inside_key": None})
            continue
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append({"kind": "import", "module": alias.name, "level": 0,
                                "name": alias.name, "alias": alias.asname, "line": node.lineno,
                                "inside_key": None})
            continue
        if isinstance(node, ast.ClassDef):
            continue
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            continue
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            diagnostics.append({"severity": "info", "code": "python-top-level-skipped",
                                "path": path, "line": getattr(node, "lineno", 1),
                                "message": f"顶层 {type(node).__name__} 未纳入函数分析（原文仍可检索）"})
            continue
        if isinstance(node, ast.AsyncFunctionDef):
            diagnostics.append({"severity": "warning", "code": "python-async-unsupported",
                                "path": path, "line": node.lineno,
                                "message": f"async 函数 {node.name} 仅保留原文与位置"})
            continue
        if node.name in functions:
            diagnostics.append({"severity": "error", "code": "python-duplicate-function",
                                "path": path, "line": node.lineno,
                                "message": f"重复函数名 {node.name}；后续定义未覆盖前一个"})
            continue
        fspan = _span(node)
        doc = ast.get_docstring(node, clean=True) or ""
        fn_assumptions, preconditions = _doc_directives(doc)
        parse_error: Optional[str] = None
        if node.decorator_list:
            parse_error = "暂不支持装饰器"
        args = node.args
        if args.vararg or args.kwarg or args.kwonlyargs:
            parse_error = parse_error or "仅支持固定位置参数"
        defaults = list(args.defaults)
        params: List[Param] = []
        all_args = list(args.posonlyargs) + list(args.args)
        if len(defaults) > len(all_args):
            parse_error = parse_error or "默认参数签名无效"
        for idx, arg in enumerate(all_args):
            type_name, kind = _annotation_name(arg.annotation, classes)
            if idx >= len(all_args) - len(defaults):
                parse_error = parse_error or f"参数 {arg.arg} 的默认值尚未建模"
            params.append(Param(arg.arg, kind, type_name, type_name, idx))
        ret_type, ret_kind = _annotation_name(node.returns, classes)
        if ret_kind == "obj":
            parse_error = parse_error or "返回对象类型尚未建模"
        if parse_error is None and any(p.kind == "unknown" for p in params):
            parse_error = parse_error or "参数缺少可识别的类型注解"
        if parse_error is None and ret_kind == "unknown":
            parse_error = parse_error or "返回值缺少可识别的类型注解"
        body: List[Stmt] = []
        if parse_error is None:
            conv.parse_error = None
            body = conv.stmts(node.body)
            if not body:
                body = [Stmt("nop", fspan)]
            elif conv.parse_error:
                parse_error = conv.parse_error
        fn = FunctionModel(
            name=node.name, params=params, return_kind=ret_kind or "num",
            return_type=ret_type or "int", body=body, span=fspan, domain=domain,
            language="python", doc=doc, preconditions=preconditions,
            parse_error=parse_error, assumptions=fn_assumptions,
        )
        functions[node.name] = fn
    program = ProgramModel(
        path=path, language="python", domain=domain, functions=functions,
        types=classes, assumptions=assumptions, diagnostics=diagnostics,
        source_hash=source_hash, imports=imports,
    )
    if recovery is not None:
        gaps, removed, text_for_recovery = recovery
        try:
            from ..python_recovery import valid_removed_stub
            for rem in removed:
                stub = valid_removed_stub(text_for_recovery, rem, path, set(functions))
                if not stub or stub.get("is_method") or stub.get("is_nested"):
                    continue
                if stub["name"] in functions:
                    continue
                params = [Param(p["name"], "unknown", p.get("annotation") or "",
                                p.get("annotation") or "", idx)
                          for idx, p in enumerate(stub.get("params") or [])]
                sp = stub["span"]
                fn = FunctionModel(
                    name=stub["name"], params=params, return_kind="unknown",
                    return_type=stub.get("returns") or "", body=[],
                    span=Span(sp["start_line"], sp["start_col"], sp["end_line"],
                              sp["end_col"], 0, 0),
                    domain="int", language="python", parse_error="函数体局部语法损坏，仅保留声明",
                    assumptions=["声明位置与签名可定位；函数体未解析"],
                )
                functions[stub["name"]] = fn
        except Exception:
            pass
        new_diags = []
        for gap in gaps:
            new_diags.append({
                "severity": "warning", "code": "syntax-recovered", "path": path,
                "line": gap.get("line", 1), "end_line": gap.get("end_line", gap.get("line", 1)),
                "stage": gap.get("stage", "parse"), "message": gap.get("message", ""),
                "recoverable": True,
            })
        diagnostics[:0] = new_diags
        program.diagnostics = diagnostics
        program.extra.update({
            "syntax_state": "partial", "syntax_gaps": list(gaps),
            "removed_blocks": list(removed),
        })
    # ca-flow-1 facts for the shared evidence layer (R1).  Broken/recovered
    # bodies are omitted; the evidence layer then reports an explicit gap.
    try:
        from .. import python_syntax, python_structure
        flow_source = source_text if source_text is not None else ""
        flow_original = original_text if original_text is not None else flow_source
        if flow_source or flow_original:
            if recovery is None:
                program.extra["flows"] = python_syntax.lazy_flow_facts(
                    path, flow_original, source=flow_source,
                    semantic_keys=set(functions))
            else:
                info = python_structure._analyze_tree(
                    path, flow_source, tree, len(flow_original.splitlines()))
                python_structure._attach_recovery_stubs(
                    info, flow_source, path, list(recovery[1] or []))
                flows = python_syntax.flow_facts(
                    path, flow_original, tree=tree, source=flow_source, info=info,
                    semantic_keys=set(functions))
                if flows:
                    program.extra["flows"] = flows
    except Exception:
        pass
    return program


def parse(text: str, path: str = "<memory>", *, _recovery_text: str = None) -> ProgramModel:
    """Parse Python source without importing or executing it.

    A syntax error confined to one indentation block is recovered by blanking
    only that block; valid independent declarations survive with absolute
    positions.  Lexically untrustworthy inputs remain explicit errors.
    """
    source_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    source = text[1:] if text.startswith("\ufeff") else text
    try:
        tree = ast.parse(text, filename=path)
    except SyntaxError as error:
        compat = _compat_program(text, path, source_hash, error)
        if compat is not None and (compat.extra.get("syntax_state") == "partial"
                                   or compat.functions or compat.types or compat.imports):
            return compat
        recovered = None
        try:
            from .. import python_recovery
            rec_source = text[1:] if text.startswith("\ufeff") else text
            rtree, gaps, removed = python_recovery.recover_tree(rec_source, path)
            if rtree is not None and getattr(rtree, "body", None):
                recovered = (rtree, gaps, removed, rec_source)
        except Exception:
            recovered = None
        if recovered is not None:
            rtree, gaps, removed, rec_source = recovered
            candidate = _build_program(rtree, path, source_hash,
                                       recovery=(gaps, removed, rec_source),
                                       source_text=rec_source, original_text=text)
            removed_lines = {int(rem.get("start_line") or 0) for rem in removed}
            meaningful = bool(candidate.functions or candidate.types or candidate.imports)
            if not meaningful:
                for node in getattr(rtree, "body", []) or []:
                    line = getattr(node, "lineno", 0)
                    if isinstance(node, ast.Pass) and line in removed_lines:
                        continue
                    meaningful = True
                    break
            if meaningful:
                return candidate
        if compat is not None:
            return compat
        return _syntax_error_program(
            path, source_hash, error.lineno or 1,
            f"Python 解析失败：{error.msg}")
    return _build_program(tree, path, source_hash,
                          source_text=source, original_text=text)

def parse_file(path: str) -> ProgramModel:
    with open(path, "r", encoding="utf-8") as handle:
        return parse(handle.read(), path=path)
