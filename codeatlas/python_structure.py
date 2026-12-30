"""Syntax-only Python structure extraction for CodeAtlas.

This module is deliberately independent from the semantic evaluator.  It only
uses :func:`ast.parse` (standard library) on the supplied text; the analysed
file is never imported, compiled or executed.  Everything returned here is a
*syntax-level* fact or candidate, not a proof about runtime bindings.

公共接口
========

``analyze_file(path, text) -> dict``
    解析一个 Python 源文件，返回函数定义、全部 ``ast.Call`` 调用点、导入声明
    以及少量便于集成的辅助信息。语法错误不抛异常，而是返回 ``ok=False``。

``resolve_import_targets(caller_path, imports, known_paths) -> list[dict]``
    把 ``analyze_file(...)["imports"]`` 展开为逐条 (import, name) 的解析结果。
    只依据调用方路径与已存在的 ``.py`` 路径做确定性匹配；不能唯一确定时为
    ``None``，不猜。

``resolve_call_candidates(call, file_info, project_symbols, known_paths=None) -> dict``
    可选的保守候选解析 helper：给出语法上可支持的调用目标候选及依据（basis）。
    它不声称运行时绑定；不处理动态分派/变量别名/``getattr`` 等。

``analyze_file`` 返回结构（JSON-friendly）
==========================================

* ``path``: 传入的路径字符串。
* ``ok``: ``bool``；``error``: ``None`` 或错误字符串。
* ``line_count``: ``len(text.splitlines())``。
* ``functions`` / ``calls`` / ``imports``: 见下。
* ``classes``: 类定义列表（可选扩展）；``top_level``: 模块词法层直接定义的
  函数/类（含模块级 ``if``/``try`` 中直接定义的）按源码顺序排列的列表；
  ``exports``: 不以下划线开头的顶层函数/类简单名列表；``duplicate_keys``:
  发生重名去重的函数 qualname 基础键；``duplicate_class_keys``: 类的同类信息。

函数项（``functions``）
-----------------------

``key``
    文件内唯一键。常规规则：顶层 ``name``；类体直接定义的方法 ``Class.method``；
    函数内嵌套 ``outer.inner``；更深层用点号连接。方法内的嵌套函数为
    ``Class.method.inner``；函数内局部类的方法为 ``outer.Local.method``；
    嵌套类为 ``Outer.Inner.method``。同一定义在多个分支/重载中重复时，首次
    保留基础键，后续依次加 ``#2``、``#3`` ...（如 ``foo``、``foo#2``）。
    ``qualname`` 仍是源码层面的点式名（重复项相同），调用点通过
    ``caller_key`` 指向具体实例的 ``key``。

``name`` / ``qualname`` / ``span`` / ``parent_key`` / ``class_name``
    ``parent_key`` 是最近的外层函数 key（方法没有外层函数时为 ``None``）。
    ``class_name`` 是最近的外层类简单名（即使函数嵌套在方法内也保留，便于
    归属）；``class_qualname``/``class_key`` 是对应类的完整限定名/实例键
    （无则为 ``None``）。``line`` 等于 ``span["start_line"]``。

``is_method`` / ``is_nested`` / ``is_async``
    ``is_method`` 仅当函数**直接定义在类体中**时为真（包括类体 ``if`` 内的
    定义）；方法内的嵌套函数不是 method。``is_nested`` 等价于
    ``parent_key is not None``（词法上位于另一个函数内；局部类的方法也为真）。
    ``is_async`` 对应 ``ast.AsyncFunctionDef``；lambda 不进入 ``functions``。

``decorators`` / ``params`` / ``returns`` / ``default_count``
    装饰器、参数注解、返回注解是去掉 ``@`` 后的表达式文本，使用
    ``ast.unparse`` 规范化（多行装饰器等会变成单行；字符串前向引用保留引号）。
    ``params`` 按源码顺序列 posonly / arg / vararg / kwonly / kwarg，每项
    ``{"name", "annotation", "kind"}``，``kind`` 取
    ``posonly|arg|kwonly|vararg|kwarg``。``default_count`` =
    ``len(args.defaults) + 非空 kw_defaults 的数量``。

``span``
    所有 span 都是 ``{"start_line","start_col","end_line","end_col",
    "start_offset","end_offset"}``；行从 1 开始，列从 1 开始（``col_offset+1``，
    与现有 frontend 的 Span 一致），结束位置是 AST 的 ``end_*`` 加 1。
    ``start_offset``/``end_offset`` 目前固定为 0（AST 不提供字符偏移）。
    函数 span 从 ``def`` 行开始，不包含装饰器行。

调用项（``calls``）
-------------------

每个 ``ast.Call`` 节点一条，按 ``(line, col, end_line, end_col)`` 排序，
同一 (line, col) 的链式调用（如 ``f()()``）全部保留。

``caller_key`` / ``caller_qualname``
    最近的外层函数（词法上位于其 **body** 内）。模块级或仅类体上下文为 ``""``。
    注意求值作用域：函数装饰器、默认参数、注解里的调用在**外层**求值，因此
    归到外层函数（模块级为 ``""``），而不是被定义函数；lambda 不建立调用者
    边界，其函数体内的调用归最近外层 ``def``。``caller_key`` 必为
    ``functions`` 中某项的 ``key`` 或 ``""``。重复键函数的各实例分别归属。

``callee_spelling`` / ``callee_name`` / ``callee_base`` / ``is_attribute``
    Name 调用的拼写/id 是标识符；Attribute 调用的 ``callee_name`` 是最后一段
    attr，``callee_spelling`` 是完整点式拼写（如 ``self.foo``、
    ``pipeline.build_snapshot``），``callee_base`` 是最后一个点之前的表达式
    拼写（如 ``self``、``pipeline``、``get()``）。``is_attribute`` 仅对
    ``ast.Attribute`` 为真。其余可调用表达式（Subscript、Call 结果、lambda 等）
    ``callee_name=""``，``callee_spelling`` 是源代码摘要（``ast.unparse``）。

``line`` / ``col`` / ``end_line`` / ``end_col`` / ``span``
    1-based；与 AST 的 ``lineno/col_offset+1/end_lineno/end_col_offset+1`` 一致。

``args_count`` / ``has_star_args`` / ``has_kwargs`` 及扩展计数
    ``args_count = len(node.args) + len(node.keywords)``：含 ``*x`` / ``**kw``
    各占一位；``positional_count`` 与 ``keyword_count`` 分别单列。``has_star_args``
    为 ``any(isinstance(a, ast.Starred) for a in node.args)``；``has_kwargs`` 为
    ``any(k.arg is None for k in node.keywords)``（即存在 ``**kw``）。

导入项（``imports``）
---------------------

收集文件中所有 ``Import`` / ``ImportFrom``（模块级、类体、函数体、嵌套函数体）。
每项 ``{"kind","module","names":[{"name","alias"}],"level","line","inside_key"}``。
``inside_key`` 是最近包围函数 key，模块级/类体为 ``None``。

* ``from a import fee, x as y`` → 一条：kind=from，module="a"，level=0，
  names=[{"name":"fee","alias":None},{"name":"x","alias":"y"}]。
* ``from . import pipeline`` → kind=from，module=""，level=1，name="pipeline"。
* ``from .server import AppState`` → kind=from，module="server"，level=1。
* ``import a.b as m`` → 一条：kind=import，module="a.b"，
  names=[{"name":"a.b","alias":"m"}]，level=0。
* ``import a, b.c`` → 为保持每个条目 module 明确，拆成两条（每个 alias 一条，
  names 各只有一项）。

导入解析边界（``resolve_import_targets``）
==========================================

所有路径按 POSIX 相对路径处理（反斜杠转 ``/``，去掉前导 ``./``，normpath）。
``known_paths`` 中的非 ``.py`` 项与 ``__pycache__`` 下的项忽略；返回的
``caller_path`` 与 ``target_path`` 是规范化后的相对路径（或 ``known_paths``
中原本的绝对形式）。返回列表严格按 ``imports`` 顺序及 names 顺序展开；kind
为 ``import`` 时每个 name 也各返回一条。结果字段固定为
``caller_path, module, name, alias, target_path, level, kind``。

绝对导入（level=0，以及所有 ``import``）
    对模块路径 ``a.b``，依次尝试：
    1. 调用方所在目录（``caller_dir``）下的 ``a/b.py`` 或 ``a/b/__init__.py``；
    2. 工作区根目录（相对路径 ``""``）下的同名文件/包；
    3. 任意已知路径中以 ``a/b.py`` 或 ``a/b/__init__.py`` 结尾者。
    每一步内必须恰好一个候选，否则立即返回 ``None``（优先级的上级目录中
    有多候选时不会偷偷回退）。第 3 步全库仅一个才采用。

相对导入（level>=1，仅 ``from``）
    严格以调用方所在包目录为锚：level=1 是 ``dirname(caller_path)``，
    每增加 1 向上跳一级；越出工作区根目录则 ``None``。**不做**全库后缀回退。
    例：caller ``codeatlas/sub/mod.py`` 且 level=2 时模块 ``pkg.x`` →
    ``codeatlas/pkg/x.py`` 或 ``codeatlas/pkg/x/__init__.py``。

``from ... import name`` 的目标（name 优先按子模块解析）
    * 模块本身解析成功且是普通模块（.py 文件）→ 该文件。
    * 模块本身解析成功且是包（``.../__init__.py``）：若 ``name`` 在包目录下
      有唯一子模块（``name.py`` 或 ``name/__init__.py``），返回子模块路径；
      否则返回包的 ``__init__.py``（导入的是包内属性）。子模块候选若有两个
      （``name.py`` 与 ``name/__init__.py`` 同时存在）则 ``None``。
    * 模块本身未解析到文件/包（可能是 namespace package）：尝试把
      ``module.name`` 作为模块解析；唯一时才返回。
    * ``module=""``（``from . import pipeline``）：在调用方包目录下先找
      ``pipeline.py`` / ``pipeline/__init__.py``，唯一则返回；若没有子模块但
      包 ``__init__.py`` 存在，返回 ``__init__.py``（包属性导入）；否则 ``None``。
    * ``from . import *``：返回包的 ``__init__.py``（不存在则 ``None``）。
    * 模块解析有歧义（如 ``a.py`` 与 ``a/__init__.py`` 同时存在、或全库后缀
      匹配到多个）时一律 ``None``，不猜。

``import x.y as z``（kind=import）
    按绝对导入规则解析 ``x.y`` → ``x/y.py`` 或 ``x/y/__init__.py``。结果中
    ``module`` 与 ``name`` 都是 ``x.y``，``alias`` 为 ``z``。``import`` 不支持
    相对层级（``level`` 视为 0）。

``resolve_call_candidates`` 的保守规则
======================================

输入 ``call`` 为 ``calls`` 中的一项，``file_info`` 为 ``analyze_file`` 结果，
``project_symbols`` 为 ``{name: [entity_dict, ...]}``（也接受单个 entity/值）。
若要进行导入解析，请传入第 4 个参数 ``known_paths``（否则导入类依据无法得到
目标文件）。返回 ``{"target_module","target_symbol","basis","candidates"}``：

* ``target_module`` 是目标文件相对路径或 ``None``（**不是**点式模块名）；
  ``target_symbol`` 是目标简单名或 ``None``；``candidates`` 是候选 entity
  列表（本地定义时为 ``file_info`` 中的函数/类字典）。

证据优先级：

1. ``local_definition``：同文件同名函数/类候选。按词法可访问性筛选
   （模块级只取顶层定义；函数内可取本函数/外层函数内的嵌套函数与顶层定义）。
   ``self.foo`` / ``cls.foo`` 取 caller 所在类的同名方法。
2. ``explicit_import``：``from m import original [as local]`` 的符号导入，
   或 ``from m import submodule [as local]`` 后的直接调用；``target_symbol``
   是导入的原始名。
3. ``module_import_attribute``：``import pipeline [as p]``、``import pkg.mod as p``
   或 ``from . import pipeline`` 解出的模块绑定，调用 ``pipeline.build(...)``
   时取 attr 为 ``target_symbol``。
4. ``unique_global_name``：仅普通 Name 调用，且 ``project_symbols[name]`` 恰好
   一个候选。

不解析属性基座为局部变量/表达式、类实例方法（除 self/cls）、动态分派；
证据不足时 ``basis=None``、``candidates=[]``。候选不等于已证绑定：调用方应
把它作为“语法候选/未核实”展示，不应升级为语义结论。
"""

from __future__ import annotations

import ast
import gc
import os
import posixpath
import sys
import threading
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

__all__ = ["analyze_file", "resolve_import_targets", "resolve_call_candidates"]


_FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)


# ---------------------------------------------------------------------------
# Small AST helpers
# ---------------------------------------------------------------------------

def _span(node: ast.AST) -> Dict[str, int]:
    """Return the 1-based span used by every record in this module."""
    start_line = int(getattr(node, "lineno", 1) or 1)
    start_col = int(getattr(node, "col_offset", 0) or 0) + 1
    end_line = int(getattr(node, "end_lineno", None) or start_line)
    end_col_offset = getattr(node, "end_col_offset", None)
    if end_col_offset is None:
        end_col_offset = getattr(node, "col_offset", 0) or 0
    end_col = int(end_col_offset) + 1
    if end_col < 1:
        end_col = 1
    return {
        "start_line": start_line,
        "start_col": start_col,
        "end_line": end_line,
        "end_col": end_col,
        "start_offset": 0,
        "end_offset": 0,
    }


def _dotted(expr: ast.AST) -> Optional[str]:
    """Return ``a.b.c`` for a pure Name/Attribute chain, else ``None``."""
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        base = _dotted(expr.value)
        if base is not None:
            return base + "." + expr.attr
    return None


def _unparse(node: Optional[ast.AST]) -> Optional[str]:
    """Deterministic text for a syntax node (never reads source lines)."""
    if node is None:
        return None
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        dotted = _dotted(node)
        if dotted is not None:
            return dotted
    try:
        return ast.unparse(node)
    except Exception:
        return type(node).__name__


def _callee_parts(func: ast.AST) -> Tuple[str, str, bool, Optional[str]]:
    """Return (spelling, simple name, is_attribute, base spelling)."""
    if isinstance(func, ast.Name):
        return func.id, func.id, False, None
    if isinstance(func, ast.Attribute):
        base = _dotted(func.value)
        if base is not None:
            return base + '.' + func.attr, func.attr, True, base
        base = _unparse(func.value) or ""
        spelling = (base + "." + func.attr) if base else func.attr
        return spelling, func.attr, True, base or None
    summary = _unparse(func) or ""
    return summary, "", False, None


def _alloc_key(base: str, used: set) -> Tuple[str, Optional[str]]:
    """Allocate a unique key; return (key, duplicated_base_or_None)."""
    if base not in used:
        used.add(base)
        return base, None
    index = 2
    while "%s#%d" % (base, index) in used:
        index += 1
    key = "%s#%d" % (base, index)
    used.add(key)
    return key, base


def _param(arg: ast.arg, kind: str) -> Dict[str, Any]:
    return {
        "name": arg.arg,
        "annotation": _unparse(arg.annotation),
        "kind": kind,
    }


def _risky_fstring_node(node: ast.JoinedStr, wanted: Sequence[type]) -> bool:
    """Whether one f-string has unreliable inner positions for Python <3.12."""
    formatted = [sub for sub in ast.walk(node)
                 if isinstance(sub, ast.FormattedValue)]
    if not formatted:
        return False
    risky = bool(node.end_lineno and node.lineno
                 and node.end_lineno > node.lineno)
    if not risky:
        for value in formatted:
            if value.conversion not in (-1, None) or value.format_spec is not None:
                risky = True
                break
            for sub in ast.walk(value):
                if sub is not value and isinstance(sub, ast.JoinedStr):
                    risky = True
                    break
            if risky:
                break
    if not risky:
        return False
    return wanted is None or any(isinstance(sub, tuple(wanted))
                                 for sub in ast.walk(node))


def _has_risky_fstrings(tree: ast.AST, wanted: Sequence[type]) -> bool:
    """Detect f-strings whose inner node positions are unreliable on Python <3.12.

    CPython 3.9 reports bogus ``lineno``/``col_offset`` values for expressions
    inside f-strings that use a conversion (``!r``), a format spec, debug ``=``
    or span multiple lines.  Affected files are re-analysed under Python 3.12 so
    call sites and operations keep exact source positions.  ``wanted`` limits
    detection to node types the caller actually reports (for example only
    ``ast.Call`` for the pure structure layer).
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr) and _risky_fstring_node(node, wanted):
            return True
    return False


class _RiskyFStringCall(Exception):
    """Internal signal: host analysis found a risky f-string with a call."""


# ---------------------------------------------------------------------------
# Analyzer
# ---------------------------------------------------------------------------

class _Analyzer:
    """Stateful single-file AST walk (one instance per analyze_file call)."""

    def __init__(self, path: str, text: str, tree: ast.Module,
                 *, detect_risky_fstring_call: bool = False):
        self.path = path
        self.text = text
        self.tree = tree
        self.detect_risky_fstring_call = bool(detect_risky_fstring_call)

        self.functions: List[Dict[str, Any]] = []
        self.calls: List[Dict[str, Any]] = []
        self.imports: List[Dict[str, Any]] = []
        self.classes: List[Dict[str, Any]] = []
        self.top_level: List[Dict[str, str]] = []
        self.exports: List[str] = []
        self.duplicate_keys: List[str] = []
        self.duplicate_class_keys: List[str] = []

        self._used_func_keys: set = set()
        self._used_class_keys: set = set()
        self._scope_path: List[str] = []
        self._scope_kinds: List[str] = []
        self._func_stack: List[Dict[str, Any]] = []
        self._class_stack: List[Dict[str, Any]] = []
        self._raw_imports: List[Tuple[int, int, int, Dict[str, Any]]] = []
        self._seq = 0

    # -- traversal ---------------------------------------------------------

    def walk(self) -> None:
        for node in self.tree.body:
            self._walk(node)
        self.functions.sort(key=lambda f: (f["span"]["start_line"],
                                           f["span"]["start_col"]))
        self.calls.sort(key=lambda c: (c["line"], c["col"],
                                       c["end_line"], c["end_col"]))
        self._raw_imports.sort(key=lambda item: (item[0], item[1], item[2]))
        self.imports = [item[3] for item in self._raw_imports]
        seen_exports = set()
        for item in self.top_level:
            name = item["name"]
            if name.startswith("_"):
                continue
            if name not in seen_exports:
                seen_exports.add(name)
                self.exports.append(name)

    def _walk(self, node: Optional[ast.AST]) -> None:
        if node is None:
            return
        if (self.detect_risky_fstring_call and type(node) is ast.JoinedStr
                and _risky_fstring_node(node, (ast.Call,))):
            raise _RiskyFStringCall()
        # These cannot contain definitions, imports or nested calls. Attribute
        # chains may still start with a call, so continue at their base.
        while type(node) is ast.Attribute:
            node = node.value
        kind = type(node)
        if kind is ast.Name or kind is ast.Constant or not node._fields:
            return
        if kind is ast.Call:
            self._record_call(node)
            # Visit the three Call fields directly, in AST order. Keyword
            # names are strings, but their values may contain nested calls.
            walk = self._walk
            if type(node.func) is not ast.Name:
                walk(node.func)
            for arg in node.args:
                walk(arg)
            for keyword in node.keywords:
                walk(keyword.value)
            return
        if kind in _FUNCTION_NODES:
            self._visit_function(node)
            return
        if kind is ast.ClassDef:
            self._visit_class(node)
            return
        if kind is ast.Import or kind is ast.ImportFrom:
            self._record_import(node)
            return
        # Avoid two nested iterator generators per syntax node on large files.
        walk = self._walk
        for field in node._fields:
            item = getattr(node, field, None)
            if isinstance(item, list):
                for child in item:
                    if isinstance(child, ast.AST):
                        walk(child)
            elif isinstance(item, ast.AST):
                walk(item)

    def _push_scope(self, name: str, kind: str) -> None:
        self._scope_path.append(name)
        self._scope_kinds.append(kind)

    def _pop_scope(self) -> None:
        self._scope_path.pop()
        self._scope_kinds.pop()

    # -- definitions -------------------------------------------------------

    def _visit_function(self, node: ast.AST) -> None:
        name = node.name
        qualname = ".".join(self._scope_path + [name])
        parent = self._func_stack[-1] if self._func_stack else None
        parent_key = parent["key"] if parent is not None else None
        class_frame = self._class_stack[-1] if self._class_stack else None
        is_method = bool(self._scope_kinds) and self._scope_kinds[-1] == "class"
        is_nested = parent_key is not None
        key, duplicate_base = _alloc_key(qualname, self._used_func_keys)
        if duplicate_base is not None and duplicate_base not in self.duplicate_keys:
            self.duplicate_keys.append(duplicate_base)

        args = node.args
        params: List[Dict[str, Any]] = []
        for arg in args.posonlyargs:
            params.append(_param(arg, "posonly"))
        for arg in args.args:
            params.append(_param(arg, "arg"))
        if args.vararg is not None:
            params.append(_param(args.vararg, "vararg"))
        for arg in args.kwonlyargs:
            params.append(_param(arg, "kwonly"))
        if args.kwarg is not None:
            params.append(_param(args.kwarg, "kwarg"))
        default_count = len(args.defaults or []) + sum(
            1 for default in (args.kw_defaults or []) if default is not None
        )

        entry: Dict[str, Any] = {
            "key": key,
            "name": name,
            "qualname": qualname,
            "span": _span(node),
            "parent_key": parent_key,
            "class_name": class_frame["name"] if class_frame is not None else None,
            "class_qualname": (class_frame["qualname"] if class_frame is not None else None),
            "class_key": class_frame["key"] if class_frame is not None else None,
            "is_method": is_method,
            "is_nested": is_nested,
            "is_async": isinstance(node, ast.AsyncFunctionDef),
            "decorators": [_unparse(dec) or "" for dec in node.decorator_list],
            "params": params,
            "returns": _unparse(node.returns),
            "default_count": default_count,
            "line": node.lineno,
        }
        self.functions.append(entry)
        if is_method and class_frame is not None:
            class_frame["method_keys"].append(key)
        if not self._scope_path:
            self.top_level.append({
                "kind": "function", "name": name, "key": key,
                "qualname": qualname, "line": node.lineno,
            })

        # Decorators, annotations and defaults are evaluated in the enclosing
        # scope (before the def binds its name).  Walk them *before* pushing
        # the function frame so their calls get the right caller.
        for decorator in node.decorator_list:
            self._walk(decorator)
        self._walk(args)
        if node.returns is not None:
            self._walk(node.returns)
        for type_param in getattr(node, "type_params", None) or []:
            self._walk(type_param)

        self._push_scope(name, "function")
        self._func_stack.append(entry)
        try:
            for statement in node.body:
                self._walk(statement)
        finally:
            self._func_stack.pop()
            self._pop_scope()

    def _visit_class(self, node: ast.ClassDef) -> None:
        name = node.name
        qualname = ".".join(self._scope_path + [name])
        parent = self._func_stack[-1] if self._func_stack else None
        class_frame = self._class_stack[-1] if self._class_stack else None
        key, duplicate_base = _alloc_key(qualname, self._used_class_keys)
        if duplicate_base is not None and duplicate_base not in self.duplicate_class_keys:
            self.duplicate_class_keys.append(duplicate_base)

        entry: Dict[str, Any] = {
            "key": key,
            "name": name,
            "qualname": qualname,
            "span": _span(node),
            "parent_key": parent["key"] if parent is not None else None,
            "class_name": class_frame["name"] if class_frame is not None else None,
            "class_qualname": (class_frame["qualname"] if class_frame is not None else None),
            "is_nested": bool(self._scope_path),
            "bases": [_unparse(base) or "" for base in node.bases],
            "decorators": [_unparse(dec) or "" for dec in node.decorator_list],
            "method_keys": [],
            "line": node.lineno,
        }
        self.classes.append(entry)
        if not self._scope_path:
            self.top_level.append({
                "kind": "class", "name": name, "key": key,
                "qualname": qualname, "line": node.lineno,
            })

        for decorator in node.decorator_list:
            self._walk(decorator)
        for base in node.bases:
            self._walk(base)
        for keyword in node.keywords:
            self._walk(keyword.value)
        for type_param in getattr(node, "type_params", None) or []:
            self._walk(type_param)

        self._push_scope(name, "class")
        self._class_stack.append(entry)
        try:
            for statement in node.body:
                self._walk(statement)
        finally:
            self._class_stack.pop()
            self._pop_scope()

    # -- calls -------------------------------------------------------------

    def _record_call(self, node: ast.Call) -> None:
        caller = self._func_stack[-1] if self._func_stack else None
        spelling, callee_name, is_attribute, base = _callee_parts(node.func)
        span = _span(node)
        args = node.args
        keywords = node.keywords
        self.calls.append({
            "caller_key": caller["key"] if caller is not None else "",
            "caller_qualname": caller["qualname"] if caller is not None else "",
            "callee_spelling": spelling,
            "callee_name": callee_name,
            "callee_base": base,
            "is_attribute": is_attribute,
            "line": span["start_line"],
            "col": span["start_col"],
            "end_line": span["end_line"],
            "end_col": span["end_col"],
            "span": span,
            "args_count": len(args) + len(keywords),
            "has_star_args": any(isinstance(arg, ast.Starred) for arg in args),
            "has_kwargs": any(keyword.arg is None for keyword in keywords),
            "positional_count": len(args),
            "keyword_count": len(keywords),
        })

    # -- imports -----------------------------------------------------------

    def _record_import(self, node: ast.AST) -> None:
        inside_key = self._func_stack[-1]["key"] if self._func_stack else None
        if isinstance(node, ast.Import):
            for alias in node.names:
                entry = {
                    "kind": "import",
                    "module": alias.name,
                    "names": [{"name": alias.name, "alias": alias.asname}],
                    "level": 0,
                    "line": node.lineno,
                    "inside_key": inside_key,
                }
                self._seq += 1
                self._raw_imports.append((node.lineno, node.col_offset, self._seq, entry))
            return
        entry = {
            "kind": "from",
            "module": node.module or "",
            "names": [{"name": alias.name, "alias": alias.asname}
                      for alias in node.names],
            "level": int(node.level or 0),
            "line": node.lineno,
            "inside_key": inside_key,
        }
        self._seq += 1
        self._raw_imports.append((node.lineno, node.col_offset, self._seq, entry))


# ---------------------------------------------------------------------------
# analyze_file
# ---------------------------------------------------------------------------

def _empty_info(path: str, line_count: int) -> Dict[str, Any]:
    return {
        "path": path,
        "ok": False,
        "error": None,
        "line_count": line_count,
        "functions": [],
        "calls": [],
        "imports": [],
        "classes": [],
        "top_level": [],
        "exports": [],
        "duplicate_keys": [],
        "duplicate_class_keys": [],
    }


def _analyze_tree(path: str, source: str, tree: ast.Module,
                  line_count: int, *,
                  detect_risky_fstring_call: bool = False) -> Dict[str, Any]:
    """Build the public result from an already parsed ``ast.Module``.

    Private helper shared with :mod:`codeatlas.python_syntax`, which analyses
    the same tree for structural operations without re-running this walk.
    The returned mapping is exactly the public ``analyze_file`` shape.
    """
    info = _empty_info(path, line_count)
    analyzer = _Analyzer(path, source, tree,
                         detect_risky_fstring_call=detect_risky_fstring_call)
    analyzer.walk()
    info.update({
        "ok": True,
        "error": None,
        "functions": analyzer.functions,
        "calls": analyzer.calls,
        "imports": analyzer.imports,
        "classes": analyzer.classes,
        "top_level": analyzer.top_level,
        "exports": analyzer.exports,
        "duplicate_keys": analyzer.duplicate_keys,
        "duplicate_class_keys": analyzer.duplicate_class_keys,
    })
    return info


def _compat_structure(path: str, text: str, line_count: int,
                      original_message: str) -> Optional[Dict[str, Any]]:
    """Try the isolated Python 3.12 backend for source the host cannot parse.

    Returns the child result on success, a clear error mapping when the
    compatibility interpreter is unavailable, and ``None`` when no bridge is
    appropriate (host >= 3.12 or already inside a compatibility child).
    """
    try:
        from . import python_compat
    except Exception:  # pragma: no cover - import of our own module failed
        return None
    if not python_compat.should_try_compat_for_syntax_error():
        return None
    try:
        result = python_compat.structure_info(path, text)
    except python_compat.CompatError as error:
        info = _empty_info(path, line_count)
        info["error"] = "%s [compatibility backend: %s]" % (
            original_message or "SyntaxError", error)
        return info
    if not isinstance(result, dict):
        info = _empty_info(path, line_count)
        info["error"] = "%s [compatibility backend returned no structure]" % (
            original_message or "SyntaxError")
        return info
    base = _empty_info(path, line_count)
    for key, default in base.items():
        if key not in result:
            result[key] = default
    return result


def _attach_recovery_stubs(info: Dict[str, Any], source: str, path: str,
                          removed: List[Dict[str, Any]]) -> None:
    try:
        from . import python_recovery
    except Exception:
        return
    existing_keys = {str(f.get("key")) for f in info.get("functions") or []}
    for rem in removed:
        stub = python_recovery.valid_removed_stub(source, rem, path, existing_keys)
        if not stub:
            continue
        existing_keys.add(stub["key"])
        if stub["class_key"]:
            for cls in info.get("classes") or []:
                if cls.get("key") == stub["class_key"]:
                    cls.setdefault("method_keys", []).append(stub["key"])
                    break
        info.setdefault("functions", []).append(stub)
        info["functions"].sort(key=lambda f: (f["span"]["start_line"], f["span"]["start_col"]))
        if not stub["parent_key"] and not stub["class_name"]:
            info.setdefault("top_level", []).append({
                "kind": "function", "name": stub["name"], "key": stub["key"],
                "qualname": stub["qualname"], "line": stub["line"]})
            info["top_level"].sort(key=lambda item: (item.get("line") or 0, item.get("key") or ""))
            if not stub["name"].startswith("_") and stub["name"] not in info.get("exports", []):
                info.setdefault("exports", []).append(stub["name"])


def _recovered_structure(path: str, text: str, source: str,
                          line_count: int) -> Optional[Dict[str, Any]]:
    """Try local block recovery; return partial structure info when trusted
    declarations/calls survive, otherwise None."""
    try:
        from . import python_recovery
    except Exception:
        return None
    tree, gaps, removed = python_recovery.recover_tree(source, path)
    if tree is None:
        return None
    info = _analyze_tree(path, source, tree, line_count)
    # Preserve valid declarations whose bodies could not be parsed ("declared
    # but body unreadable") without inventing any operations for them.
    _attach_recovery_stubs(info, source, path, removed)
    if not info.get("functions") and not info.get("classes") and not info.get("calls"):
        return None
    info.update({
        "partial": True,
        "syntax_state": "partial",
        "syntax_gaps": list(gaps),
        "recovery_gaps": list(gaps),
        "removed_blocks": list(removed),
    })
    return info


def _host_structure(path, source, line_count):
    """Return local results, or the AST needed after a risky f-string."""
    # The temporary AST is acyclic. Collecting while it is live promotes
    # thousands of short-lived objects and repeatedly scans long-lived
    # project data. Defer cyclic GC for one local parse/walk only. Never
    # change another thread's policy or hold it across recovery or IPC.
    defer = (len(source) >= 4096 and sys.implementation.name == "cpython"
             and gc.isenabled() and threading.active_count() == 1)
    if defer:
        gc.disable()
    try:
        tree = ast.parse(source, filename=path or "<unknown>")
        try:
            result = _analyze_tree(path, source, tree, line_count,
                                   detect_risky_fstring_call=sys.version_info[:2] < (3, 12))
        except _RiskyFStringCall:
            return None, tree
        del tree
        return result, None
    finally:
        if defer:
            gc.enable()


def analyze_file(path: str, text: str, *,
                 include_operations: bool = False) -> Dict[str, Any]:
    """Extract syntax-level functions, calls and imports from Python source.

    Never raises for malformed Python: a syntax/parse error produces
    ``ok=False`` and a non-empty ``error`` message with empty result lists.
    The text is only parsed with :func:`ast.parse`.

    When ``include_operations=True`` this delegates to
    :func:`codeatlas.python_syntax.analyze_file` and additionally returns the
    ``operations`` mapping (calls/reads/writes/branches with guards).  The
    default result keeps the exact historical key set.
    """
    if include_operations:
        from . import python_syntax
        return python_syntax.analyze_file(path, text)
    if isinstance(path, os.PathLike):
        path = os.fspath(path)
    elif path is None:
        path = ""
    else:
        path = str(path)
    if text is None:
        text = ""
    elif not isinstance(text, str):
        text = str(text)

    line_count = len(text.splitlines())
    info = _empty_info(path, line_count)
    # A UTF-8 BOM is legal in a Python source file; ast.parse on a str rejects
    # it, so drop it for parsing.  (Offsets on line 1 then ignore the BOM.)
    source = text[1:] if text.startswith("\ufeff") else text
    try:
        result, tree = _host_structure(path, source, line_count)
    except SyntaxError as exc:
        message = str(exc).strip()
        # Python 3.9 (and other pre-3.12 hosts) cannot parse match/case or
        # newer syntax.  Retry under a local Python 3.12 in an isolated child
        # process; the analysed file is only ever supplied as text.
        compat = _compat_structure(path, text, line_count, message)
        if compat is not None and compat.get("ok"):
            return compat
        # A local syntax error inside one block (for example one damaged
        # function body) should not discard independent declarations.
        recovered = _recovered_structure(path, text, source, line_count)
        if recovered is not None:
            return recovered
        if compat is not None:
            return compat
        info["error"] = message or type(exc).__name__
        return info
    except (ValueError, TypeError, RecursionError) as exc:
        message = str(exc).strip()
        info["error"] = message or type(exc).__name__
        return info
    except MemoryError:
        info["error"] = "MemoryError while parsing"
        return info

    if result is not None:
        return result
    # Only risky pre-3.12 f-string calls need a compatibility parse.
    try:
        from . import python_compat
        if python_compat.should_try_compat_for_syntax_error():
            result = python_compat.structure_info(path, text)
            if isinstance(result, dict):
                for key, default in _empty_info(path, line_count).items():
                    result.setdefault(key, default)
                return result
    except Exception:
        # Preserve usable host results if the compatibility backend is absent.
        pass
    return _analyze_tree(path, source, tree, line_count)


# ---------------------------------------------------------------------------
# Import target resolution
# ---------------------------------------------------------------------------

def _norm_path(value: Any) -> str:
    """Normalise a workspace path to POSIX form, keeping it relative."""
    if isinstance(value, os.PathLike):
        value = os.fspath(value)
    elif value is None:
        return ""
    elif not isinstance(value, str):
        value = str(value)
    path = value.replace("\\", "/")
    if not path:
        return ""
    while path.startswith("./"):
        path = path[2:]
    normalised = posixpath.normpath(path)
    return "" if normalised == "." else normalised


def _normalise_known(known_paths: Any) -> List[str]:
    if known_paths is None:
        return []
    if isinstance(known_paths, (str, os.PathLike)):
        known_paths = [known_paths]
    result: List[str] = []
    seen = set()
    for raw in known_paths:
        try:
            path = _norm_path(raw)
        except (TypeError, ValueError):
            continue
        if not path or not path.endswith(".py"):
            continue
        if "__pycache__" in path.split("/"):
            continue
        if path not in seen:
            seen.add(path)
            result.append(path)
    return result


def _module_parts(module: Any) -> Optional[Tuple[str, ...]]:
    """Split a dotted import module; return () for empty, None if invalid."""
    if module is None:
        return ()
    if not isinstance(module, str):
        module = str(module)
    module = module.strip()
    if not module:
        return ()
    parts = tuple(module.split("."))
    for part in parts:
        if not part or not part.isidentifier():
            return None
    return parts


class _TargetResolver:
    def __init__(self, caller_path: Any, known_paths: Any):
        self.caller = _norm_path(caller_path)
        self.caller_dir = posixpath.dirname(self.caller)
        self.known = _normalise_known(known_paths)
        self.known_set = set(self.known)

    # -- candidate helpers ------------------------------------------------

    @staticmethod
    def _pick(candidates: set) -> Tuple[Optional[str], str]:
        if len(candidates) == 1:
            return next(iter(candidates)), "unique"
        if candidates:
            return None, "ambiguous"
        return None, "not_found"

    def _candidates_in(self, base: str, parts: Tuple[str, ...]) -> set:
        rel = "/".join(parts)
        found = set()
        path = posixpath.join(base, rel + ".py") if base else rel + ".py"
        if path in self.known_set:
            found.add(path)
        package_path = (posixpath.join(base, rel + "/__init__.py")
                        if base else rel + "/__init__.py")
        if package_path in self.known_set:
            found.add(package_path)
        return found

    def _resolve_absolute(self, parts: Tuple[str, ...]) -> Tuple[Optional[str], str]:
        """Resolve a dotted module path: caller dir, root, unique suffix."""
        if not parts:
            return None, "not_found"
        local = self._candidates_in(self.caller_dir, parts)
        if local:
            return self._pick(local)
        root = self._candidates_in("", parts)
        if root:
            return self._pick(root)
        suffix_file = "/".join(parts) + ".py"
        suffix_package = "/".join(parts + ("__init__",)) + ".py"
        matches = set()
        for path in self.known:
            if (path == suffix_file or path.endswith("/" + suffix_file)
                    or path == suffix_package or path.endswith("/" + suffix_package)):
                matches.add(path)
        return self._pick(matches)

    def _relative_base(self, level: int) -> Optional[str]:
        base = self.caller_dir
        for _ in range(level - 1):
            if not base:
                return None
            parent = posixpath.dirname(base)
            if parent == base:
                return None
            base = parent
        return base

    # -- public resolution ------------------------------------------------

    def resolve_import(self, module: Any) -> Optional[str]:
        parts = _module_parts(module)
        if not parts:
            return None
        target, _status = self._resolve_absolute(parts)
        return target

    def resolve_from(self, level: int, module: Any, name: str) -> Optional[str]:
        parts = _module_parts(module)
        if parts is None:
            return None
        name = name or ""
        is_identifier = name.isidentifier()
        name_is_star = name == "*"

        if level <= 0:
            if not parts:
                return None
            base_target, status = self._resolve_absolute(parts)
            if status == "ambiguous":
                return None
            if base_target is None:
                # Missing module file may be a namespace package; ``module.name``
                # can still be a real file.
                if is_identifier:
                    sub_target, sub_status = self._resolve_absolute(parts + (name,))
                    if sub_status == "unique":
                        return sub_target
                return None
            if name_is_star or not is_identifier:
                return base_target
            if posixpath.basename(base_target) == "__init__.py":
                package_dir = posixpath.dirname(base_target)
                sub_target, sub_status = self._pick(
                    self._candidates_in(package_dir, (name,))
                )
                if sub_status == "ambiguous":
                    return None
                if sub_target is not None:
                    return sub_target
            return base_target

        # Relative import: anchored to the caller's package directory.
        base_dir = self._relative_base(level)
        if base_dir is None:
            return None
        if parts:
            base_target, status = self._pick(self._candidates_in(base_dir, parts))
            if status == "ambiguous":
                return None
            if base_target is None:
                if is_identifier:
                    sub_target, sub_status = self._pick(
                        self._candidates_in(base_dir, parts + (name,))
                    )
                    if sub_status == "unique":
                        return sub_target
                return None
            if name_is_star or not is_identifier:
                return base_target
            if posixpath.basename(base_target) == "__init__.py":
                package_dir = posixpath.dirname(base_target)
                sub_target, sub_status = self._pick(
                    self._candidates_in(package_dir, (name,))
                )
                if sub_status == "ambiguous":
                    return None
                if sub_target is not None:
                    return sub_target
            return base_target

        # from . import name  (module == "")
        if name_is_star:
            init_path = (posixpath.join(base_dir, "__init__.py")
                         if base_dir else "__init__.py")
            return init_path if init_path in self.known_set else None
        if is_identifier:
            sub_target, sub_status = self._pick(
                self._candidates_in(base_dir, (name,))
            )
            if sub_status == "ambiguous":
                return None
            if sub_target is not None:
                return sub_target
        # No submodule file: the name may be an attribute in the package's
        # __init__.py (target the package file).
        init_path = (posixpath.join(base_dir, "__init__.py")
                     if base_dir else "__init__.py")
        return init_path if init_path in self.known_set else None


def resolve_import_targets(caller_path: str, imports: list,
                           known_paths: list) -> List[Dict[str, Any]]:
    """Resolve every (import, name) pair to a unique existing ``.py`` path.

    Output order follows ``imports`` and each entry's ``names`` order.  See the
    module docstring for the exact search priority and ambiguity rules.  The
    function never raises on missing/malformed inputs: unresolved targets are
    returned as ``None``.
    """
    resolver = _TargetResolver(caller_path, known_paths)
    results: List[Dict[str, Any]] = []
    for imp in imports or []:
        if not isinstance(imp, dict):
            continue
        raw_kind = imp.get("kind", "from")
        kind = "import" if str(raw_kind).lower() == "import" else "from"
        module_raw = imp.get("module", "")
        module = "" if module_raw is None else str(module_raw)
        try:
            level = int(imp.get("level", 0) or 0)
        except (TypeError, ValueError):
            level = 0
        if level < 0:
            level = 0
        if kind == "import":
            level = 0

        raw_names = imp.get("names") or []
        if not raw_names and kind == "import" and module:
            raw_names = [{"name": module, "alias": None}]
        for item in raw_names:
            if isinstance(item, dict):
                raw_name = item.get("name", "")
                alias = item.get("alias")
            else:
                raw_name = item
                alias = None
            name = "" if raw_name is None else str(raw_name)
            if kind == "import":
                # For ``import a.b [as m]`` the imported item *is* the module.
                target_module = name or module
                target_path = resolver.resolve_import(target_module)
                result_name = target_module
                result_module = target_module
            else:
                target_path = resolver.resolve_from(level, module, name)
                result_name = name
                result_module = module
            results.append({
                "caller_path": resolver.caller,
                "module": result_module,
                "name": result_name,
                "alias": alias,
                "target_path": target_path,
                "level": level,
                "kind": kind,
            })
    return results


# ---------------------------------------------------------------------------
# Optional conservative call-candidate helper
# ---------------------------------------------------------------------------

def _entity_path(entity: Any) -> Optional[str]:
    if not isinstance(entity, dict):
        return None
    for key in ("path", "file", "file_path", "source_path"):
        value = entity.get(key)
        if value:
            return _norm_path(value)
    return None


def _entity_name(entity: Any, fallback: str = "") -> str:
    if isinstance(entity, dict):
        for key in ("name", "symbol"):
            value = entity.get(key)
            if value:
                return str(value)
    return fallback


def _symbol_entries(project_symbols: Any, name: str) -> List[Any]:
    """Normalise the accepted ``project_symbols`` shapes for one name."""
    if not project_symbols or not name:
        return []
    value: Any = None
    if isinstance(project_symbols, dict):
        if name not in project_symbols:
            return []
        value = project_symbols.get(name)
    elif isinstance(project_symbols, (list, tuple)):
        out = []
        for entity in project_symbols:
            if isinstance(entity, dict) and entity.get("name") == name:
                out.append(entity)
        return out
    else:
        return []

    if value is None:
        return []
    if isinstance(value, dict):
        raw = [value]
    elif isinstance(value, (list, tuple, set)):
        raw = [item for item in value if item is not None]
    else:
        raw = [value]
    out: List[Any] = []
    for item in raw:
        if isinstance(item, dict):
            out.append(item)
        else:
            out.append({"name": name, "key": str(item)})
    return out


def _matching_import_bindings(file_info: Dict[str, Any],
                              known_paths: Any) -> List[Dict[str, Any]]:
    """Flatten imports into bindings with target paths (when known_paths given)."""
    imports = file_info.get("imports") or []
    known = None if known_paths is None else known_paths
    targets = (resolve_import_targets(file_info.get("path", ""), imports, known)
               if known is not None else [])
    bindings: List[Dict[str, Any]] = []
    target_index = 0
    for imp in imports:
        if not isinstance(imp, dict):
            continue
        kind = "import" if str(imp.get("kind", "from")).lower() == "import" else "from"
        module = "" if imp.get("module") is None else str(imp.get("module"))
        try:
            level = int(imp.get("level", 0) or 0)
        except (TypeError, ValueError):
            level = 0
        raw_names = imp.get("names") or []
        if not raw_names and kind == "import" and module:
            raw_names = [{"name": module, "alias": None}]
        for item in raw_names:
            if isinstance(item, dict):
                name = "" if item.get("name") is None else str(item.get("name"))
                alias = item.get("alias")
            else:
                name = str(item)
                alias = None
            target_path = (targets[target_index]["target_path"]
                           if target_index < len(targets) else None)
            target_index += 1
            if kind == "import":
                imported_module = name or module
                first = imported_module.split(".")[0]
                if alias:
                    bindings.append({
                        "local": str(alias), "imported_name": imported_module,
                        "module_spelling": imported_module, "target_path": target_path,
                        "binding_kind": "module", "kind": "import",
                        "level": 0, "is_submodule": True,
                    })
                else:
                    if "." in imported_module:
                        # ``import a.b`` binds ``a``; the dotted spelling is also
                        # accepted as an attribute-chain base (``a.b.func()``).
                        bindings.append({
                            "local": first, "imported_name": first,
                            "module_spelling": first,
                            "target_path": _resolve_one_module(
                                file_info.get("path", ""), first, known),
                            "binding_kind": "module", "kind": "import",
                            "level": 0, "is_submodule": True,
                        })
                        bindings.append({
                            "local": imported_module,
                            "imported_name": imported_module,
                            "module_spelling": imported_module,
                            "target_path": target_path,
                            "binding_kind": "module", "kind": "import",
                            "level": 0, "is_submodule": True,
                        })
                    else:
                        bindings.append({
                            "local": imported_module,
                            "imported_name": imported_module,
                            "module_spelling": imported_module,
                            "target_path": target_path,
                            "binding_kind": "module", "kind": "import",
                            "level": 0, "is_submodule": True,
                        })
                continue

            local = str(alias) if alias else name
            is_submodule = False
            if target_path:
                basename = posixpath.basename(target_path)
                if basename == (name + ".py"):
                    is_submodule = True
                elif (basename == "__init__.py"
                      and posixpath.basename(posixpath.dirname(target_path)) == name):
                    is_submodule = True
            bindings.append({
                "local": local, "imported_name": name,
                "module_spelling": module, "target_path": target_path,
                "binding_kind": "module" if is_submodule else "symbol",
                "kind": "from", "level": level, "is_submodule": is_submodule,
            })
    return bindings


def _resolve_one_module(caller_path: Any, module: str, known_paths: Any) -> Optional[str]:
    if known_paths is None or not module:
        return None
    fake = [{"kind": "import", "module": module,
             "names": [{"name": module, "alias": None}], "level": 0}]
    resolved = resolve_import_targets(caller_path, fake, known_paths)
    return resolved[0]["target_path"] if resolved else None


_BINDING_CACHE: Dict[str, Any] = {
    "file_info": None, "known_paths": None, "bindings": None,
}


def _cached_import_bindings(file_info: Dict[str, Any],
                            known_paths: Any) -> List[Dict[str, Any]]:
    """Cache bindings for the common per-file loop (builder calls us per call).

    One-entry cache keyed by object identity: a snapshot build resolves thousands
    of calls in the same file with the same known path list; recomputing every
    import target for every call would make the syntax layer needlessly slow.
    """
    if (_BINDING_CACHE.get("file_info") is file_info
            and _BINDING_CACHE.get("known_paths") is known_paths):
        return _BINDING_CACHE["bindings"]
    bindings = _matching_import_bindings(file_info, known_paths)
    _BINDING_CACHE["file_info"] = file_info
    _BINDING_CACHE["known_paths"] = known_paths
    _BINDING_CACHE["bindings"] = bindings
    return bindings


def resolve_call_candidates(call: Dict[str, Any], file_info: Dict[str, Any],
                            project_symbols: Any = None,
                            known_paths: Any = None) -> Dict[str, Any]:
    """Return conservative syntax candidates for one call record.

    See the module docstring for the basis values and precedence.  This is a
    convenience for integrators; it intentionally stops at syntax evidence and
    never claims a verified runtime binding.
    """
    result: Dict[str, Any] = {
        "target_module": None,
        "target_symbol": None,
        "basis": None,
        "candidates": [],
    }
    if not isinstance(call, dict):
        return result
    file_info = file_info if isinstance(file_info, dict) else {}
    functions = file_info.get("functions") or []
    classes = file_info.get("classes") or []
    path = _norm_path(file_info.get("path", "")) if file_info.get("path") else None
    callee_name = str(call.get("callee_name") or "")
    spelling = str(call.get("callee_spelling") or "")
    is_attribute = bool(call.get("is_attribute"))
    base = call.get("callee_base")
    if base is None and is_attribute and "." in spelling:
        base = spelling.rsplit(".", 1)[0]
    base = str(base) if base is not None else ""
    caller_key = str(call.get("caller_key") or "")

    def found(target_module: Optional[str], target_symbol: Optional[str],
              basis: str, candidates: List[Any]) -> Dict[str, Any]:
        result["target_module"] = target_module
        result["target_symbol"] = target_symbol
        result["basis"] = basis
        result["candidates"] = candidates
        return result

    if not callee_name:
        return result

    by_key = {f.get("key"): f for f in functions if isinstance(f, dict)}
    caller = by_key.get(caller_key) if caller_key else None

    # 1. Local definitions (same file, lexically reachable-ish by simple name).
    def local_definition_candidates() -> List[Any]:
        allowed_parents = {None}
        current = caller_key
        while current:
            current_func = by_key.get(current)
            if current_func is None:
                break
            allowed_parents.add(current)
            current = current_func.get("parent_key")
        matched: List[Any] = []
        for func in functions:
            if not isinstance(func, dict) or func.get("name") != callee_name:
                continue
            if func.get("is_method"):
                continue
            if func.get("parent_key") in allowed_parents:
                matched.append(func)
        for cls in classes:
            if not isinstance(cls, dict) or cls.get("name") != callee_name:
                continue
            if cls.get("class_name") is not None:
                continue
            if cls.get("parent_key") in allowed_parents:
                matched.append(cls)
        return matched

    if not is_attribute:
        local = local_definition_candidates()
        if local:
            return found(path, callee_name, "local_definition", local)
    elif base in ("self", "cls") and caller is not None:
        class_id = caller.get("class_qualname") or caller.get("class_name")
        if class_id:
            local_methods = []
            for func in functions:
                if not isinstance(func, dict) or func.get("name") != callee_name:
                    continue
                if not func.get("is_method"):
                    continue
                func_class = func.get("class_qualname") or func.get("class_name")
                if func_class == class_id:
                    local_methods.append(func)
            if local_methods:
                return found(path, callee_name, "local_definition", local_methods)

    # 2/3. Import-based evidence (needs known_paths to know the target file).
    bindings = _cached_import_bindings(file_info, known_paths)

    if is_attribute and base:
        module_matches = []
        for binding in bindings:
            if binding["binding_kind"] != "module":
                continue
            if binding["local"] == base or binding["module_spelling"] == base:
                module_matches.append(binding)
        targets = {binding["target_path"] for binding in module_matches
                   if binding["target_path"]}
        if len(targets) == 1:
            target = next(iter(targets))
            candidates = _matching_project_candidates(
                project_symbols, callee_name, target)
            return found(target, callee_name, "module_import_attribute", candidates)
        if len(targets) > 1:
            return result
        return result

    # Plain call: explicit symbol import first.
    symbol_matches = []
    for binding in bindings:
        if binding["binding_kind"] != "symbol":
            continue
        if binding["local"] != callee_name:
            continue
        if binding["target_path"]:
            symbol_matches.append(binding)
    if symbol_matches:
        targets = {binding["target_path"] for binding in symbol_matches}
        names = {binding["imported_name"] for binding in symbol_matches}
        if len(targets) == 1 and len(names) == 1:
            target = next(iter(targets))
            imported_name = next(iter(names))
            candidates = _matching_project_candidates(
                project_symbols, imported_name, target)
            return found(target, imported_name, "explicit_import", candidates)
        return result

    # 4. Unique global name (plain calls only).
    entries = _symbol_entries(project_symbols, callee_name)
    if len(entries) == 1:
        entity = entries[0]
        return found(_entity_path(entity),
                     _entity_name(entity, callee_name) or callee_name,
                     "unique_global_name", entries)
    return result


def _matching_project_candidates(project_symbols: Any, symbol: str,
                                 target_path: Optional[str]) -> List[Any]:
    entries = _symbol_entries(project_symbols, symbol)
    if not target_path:
        return entries
    matched = []
    for entity in entries:
        entity_path = _entity_path(entity)
        if entity_path is None or entity_path == target_path:
            matched.append(entity)
    return matched
