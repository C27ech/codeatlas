"""Language-neutral syntax model used by source frontends and the symbolic engine.

This module never imports, compiles or executes the analysed program. Frontends
translate their concrete AST into these plain dataclasses while preserving
original source positions. The model is deliberately small and JSON-friendly.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


@dataclass(frozen=True)
class Span:
    start_line: int = 1
    start_col: int = 1
    end_line: int = 1
    end_col: int = 1
    start_offset: int = 0
    end_offset: int = 0
    address: Optional[int] = None
    address_hex: Optional[str] = None
    section: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "start_line": self.start_line, "start_col": self.start_col,
            "end_line": self.end_line, "end_col": self.end_col,
            "start_offset": self.start_offset, "end_offset": self.end_offset,
        }
        if self.address is not None:
            data["address"] = self.address
        if self.address_hex is not None:
            data["address_hex"] = self.address_hex
        if self.section is not None:
            data["section"] = self.section
        return data

    def label(self, path: str = "") -> str:
        if self.address_hex:
            return (path + ":" if path else "") + self.address_hex
        return f"{path}:{self.start_line}" if path else f"L{self.start_line}"


@dataclass
class Expr:
    tag: str
    span: Span
    name: Optional[str] = None
    value: Any = None
    op: Optional[str] = None
    args: Tuple["Expr", ...] = ()
    attr: Optional[str] = None
    func: Optional["Expr"] = None
    kwargs: Tuple[Tuple[str, "Expr"], ...] = ()
    reason: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tag": self.tag, "span": self.span.to_dict(), "name": self.name,
            "value": _json_value(self.value), "op": self.op,
            "args": [a.to_dict() for a in self.args], "attr": self.attr,
            "func": self.func.to_dict() if self.func else None,
            "kwargs": [[k, v.to_dict()] for k, v in self.kwargs],
            "reason": self.reason,
        }


def _json_value(value: Any) -> Any:
    if isinstance(value, (int, float, str, bool)) or value is None:
        return value
    return str(value)


@dataclass
class Target:
    """Assignment destination. Only simple locals and one-level object fields are modeled."""
    kind: str                 # name | field | unsupported
    span: Span
    name: Optional[str] = None
    base: Optional[str] = None
    field: Optional[str] = None
    reason: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {"kind": self.kind, "span": self.span.to_dict(), "name": self.name,
                "base": self.base, "field": self.field, "reason": self.reason}


@dataclass
class Stmt:
    tag: str
    span: Span
    target: Optional[Target] = None
    value: Optional[Expr] = None
    op: Optional[str] = None
    test: Optional[Expr] = None
    body: List["Stmt"] = field(default_factory=list)
    orelse: List["Stmt"] = field(default_factory=list)
    reason: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tag": self.tag, "span": self.span.to_dict(),
            "target": self.target.to_dict() if self.target else None,
            "value": self.value.to_dict() if self.value else None,
            "op": self.op,
            "test": self.test.to_dict() if self.test else None,
            "body": [s.to_dict() for s in self.body],
            "orelse": [s.to_dict() for s in self.orelse],
            "reason": self.reason,
        }


@dataclass
class Param:
    name: str
    kind: str                 # num | bool | rule | obj | void
    type_name: str = ""
    annotation: str = ""
    index: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "kind": self.kind, "type": self.type_name,
                "annotation": self.annotation, "index": self.index}


@dataclass
class FunctionModel:
    name: str
    params: List[Param]
    return_kind: str          # num | bool | void
    return_type: str
    body: List[Stmt]
    span: Span
    domain: str
    language: str
    doc: str = ""
    preconditions: List[str] = field(default_factory=list)
    class_name: Optional[str] = None
    parse_error: Optional[str] = None
    assumptions: List[str] = field(default_factory=list)
    module_path: Optional[str] = None

    def signature(self) -> str:
        parts = []
        for p in self.params:
            if p.type_name:
                parts.append(f"{p.name}: {p.type_name}")
            else:
                parts.append(p.name)
        return "(" + ", ".join(parts) + ") -> " + (self.return_type or self.return_kind)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name, "params": [p.to_dict() for p in self.params],
            "return_kind": self.return_kind, "return_type": self.return_type,
            "body": [s.to_dict() for s in self.body], "span": self.span.to_dict(),
            "domain": self.domain, "language": self.language, "doc": self.doc,
            "preconditions": self.preconditions, "class_name": self.class_name,
            "parse_error": self.parse_error, "assumptions": self.assumptions,
            "module_path": self.module_path,
        }


@dataclass
class FieldModel:
    name: str
    type_name: str
    kind: str                 # num | bool | unknown
    span: Span


@dataclass
class TypeModel:
    name: str
    fields: List[FieldModel]
    span: Span
    language: str


@dataclass
class ProgramModel:
    path: str
    language: str
    domain: str
    functions: Dict[str, FunctionModel] = field(default_factory=dict)
    types: Dict[str, TypeModel] = field(default_factory=dict)
    assumptions: List[str] = field(default_factory=list)
    diagnostics: List[Dict[str, Any]] = field(default_factory=list)
    source_hash: str = ""
    imports: List[Dict[str, Any]] = field(default_factory=list)
    imported_functions: Dict[str, "FunctionModel"] = field(default_factory=dict)
    extra: Dict[str, Any] = field(default_factory=dict)

    def function(self, name: str) -> Optional[FunctionModel]:
        return self.functions.get(name)

    def type_of(self, name: str) -> Optional[TypeModel]:
        return self.types.get(name)


def const(value: Any, span: Span) -> Expr:
    return Expr("const", span, value=value)


def name_ident(name: str, span: Span) -> Expr:
    return Expr("name", span, name=name)


def unknown_expr(reason: str, span: Span) -> Expr:
    return Expr("unknown", span, reason=reason)
