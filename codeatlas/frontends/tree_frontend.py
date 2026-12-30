"""C# and JavaScript syntax -> common IR and source-located observations.

The IR describes the supported expressions. The separate syntax walk also sees
calls inside unsupported constructs (try, await, JSX, etc.). No AST nodes or
parser instances survive parsing. Offsets and one-based columns are UTF-8 bytes.
"""
from __future__ import annotations

import hashlib
from collections import defaultdict

from . import cs_js_recovery
from ..ir import (Expr, FieldModel, FunctionModel, Param, ProgramModel, Span, Stmt,
                  Target, TypeModel, const, name_ident, unknown_expr)
from ..syntax_index import link_syntax
from ..skeleton import skeleton as operation_skeleton

_TYPES = {"class_declaration", "struct_declaration", "record_declaration",
          "interface_declaration", "enum_declaration", "class"}
_FUNCTIONS = {"function_declaration", "function_expression", "arrow_function",
              "generator_function", "generator_function_declaration", "method_definition",
              "method_declaration", "constructor_declaration", "local_function_statement",
              "lambda_expression", "anonymous_method_expression", "operator_declaration",
              "conversion_operator_declaration", "destructor_declaration"}
_CALLS = {"invocation_expression", "call_expression", "new_expression", "object_creation_expression"}
_MEMBERS = {"member_expression", "member_access_expression", "conditional_access_expression",
            "subscript_expression"}
_ASSIGN = {"assignment_expression", "augmented_assignment_expression"}
_COND = {"if_statement", "conditional_expression", "ternary_expression"}
_LOOPS_TREE = {"for_statement", "for_in_statement", "foreach_statement",
               "while_statement", "do_statement"}
_SWITCHES = {"switch_statement"}
_BLOCKS = {"block", "statement_block", "else_clause", "global_statement"}
_UPDATES = {"update_expression", "prefix_unary_expression", "postfix_unary_expression"}
_DECLS = {"lexical_declaration", "variable_declaration", "local_declaration_statement"}
_SEQUENCES = {"program", "compilation_unit", "block", "statement_block",
              "else_clause", "global_statement"}
_EXIT_STATEMENTS = {"return_statement", "throw_statement", "break_statement",
                    "continue_statement"}


def _f(node, *fields):
    if node is not None:
        for key in fields:
            child = node.child_by_field_name(key)
            if child is not None:
                return child
    return None


def _kids(node):
    return [c for c in node.named_children if c.type != "comment"] if node else []


def _first(node):
    return next(iter(_kids(node)), None)


def _text(node):
    return node.text.decode("utf8") if node else ""


def _span_ref(node):
    """Compact [start_line, start_col, end_line, end_col, start_byte, end_byte]."""
    if node is None:
        return None
    sp = _span(node)
    return [sp.start_line, sp.start_col, sp.end_line, sp.end_col,
            sp.start_offset, sp.end_offset]


def _for_fields(node, *names):
    # C# repeats field names for comma-separated expressions. JS also
    # tags separators and empty statements as initializer/condition.
    for name in names:
        items = [c for c in node.children_by_field_name(name)
                 if c.is_named and c.type not in ("empty_statement", "comment")]
        if items:
            return items
    return []


def _phase_span(items):
    if not items:
        return None
    span = _span_ref(items[0])
    last = items[-1]
    span[2:4] = [last.end_point.row + 1, last.end_point.column + 1]
    span[5] = last.end_byte
    return span


def _switch_label(section):
    # Only the section's own colon ends a label. Nested expressions such
    # as "case enabled ? 1 : 2:" may themselves contain colons.
    colon = next((c for c in section.children if c.type == ":"), None)
    if colon is None or colon.is_missing:
        return None
    head = section.text[:colon.start_byte - section.start_byte].decode("utf8").strip()
    if head.startswith("default"):
        return {"kind": "default", "text": "", "line": section.start_point.row + 1,
                "col": section.start_point.column + 1}
    if head.startswith("case"):
        return {"kind": "case", "text": head[4:].strip(),
                "line": section.start_point.row + 1,
                "col": section.start_point.column + 1}
    return None


def _span(n):
    return Span(n.start_point.row + 1, n.start_point.column + 1,
                n.end_point.row + 1, n.end_point.column + 1, n.start_byte, n.end_byte)


def _op(n):
    return _text(_f(n, "operator")) or next((c.type for c in n.children if not c.is_named), "")


def _init(n):
    # The C# grammar has no "value" field on variable_declarator.
    val = _f(n, "value")
    if val is None and any(c.type == "=" for c in n.children):
        val = _kids(n)[-1]
    return val


def _args(n):
    return _kids(_f(n, "arguments"))


def _callee(n):
    return _f(n, "function", "constructor", "type")


def _member(n):
    """Return receiver, name node, literal name. A computed key is never a name."""
    base = _f(n, "object", "expression", "condition")
    name = _f(n, "name", "property")
    if n.type == "conditional_access_expression":
        if base and base.type == "await_expression":
            base = _first(base)
        name = _f(_kids(n)[-1], "name")
    if n.type == "subscript_expression":
        index = _f(n, "index")
        if index and index.type == "string" and len(_kids(index)) == 1:
            fragment = _first(index)
            if fragment.type == "string_fragment":
                name = fragment
    if name and name.type == "generic_name":
        name = _first(name)
    return base, name, _text(name)


def _expr(n):
    if not n:
        return unknown_expr("缺少表达式", Span())
    sp, t = _span(n), n.type
    if t == "argument":
        kids = _kids(n)
        if kids:
            return _expr(kids[-1])
        raw = _text(n).strip()
        if raw == "this":
            return name_ident("this", sp)
        return unknown_expr(raw or "缺少实参表达式", sp)
    if t in {"parenthesized_expression", "arrow_expression_clause"}:
        kids = _kids(n)
        return _expr(kids[-1]) if kids else unknown_expr("空表达式", sp)
    if t in {"identifier", "this", "base", "generic_name"}:
        return name_ident(_text(n), sp)
    if t in {"number", "integer_literal"}:
        try:
            return const(int(_text(n).replace("_", ""), 0), sp)
        except ValueError:
            return unknown_expr("非简单整数", sp)
    if t in {"true", "false", "boolean_literal"}:
        return const(_text(n) == "true", sp)
    if t in _MEMBERS:
        base, _, name = _member(n)
        if not name:
            return unknown_expr("动态成员名", sp)
        return Expr("attr", sp, args=(_expr(base),), attr=name)
    if t in _CALLS:
        return Expr("call", sp, func=_expr(_callee(n)), args=tuple(map(_expr, _args(n))))
    if t in _COND:
        return Expr("ifexp", sp, args=tuple(_expr(_f(n, k)) for k in
                                           ("condition", "consequence", "alternative")))
    if t == "binary_expression":
        op = _op(n)
        tag = ("compare" if op in {"==", "!=", "===", "!==", "<", ">", "<=", ">="}
               else "boolop" if op in {"&&", "||"} else "binop")
        return Expr(tag, sp, op=op, args=(_expr(_f(n, "left")), _expr(_f(n, "right"))))
    if t in {"unary_expression", "prefix_unary_expression"} and _op(n) in {"!", "-", "+"}:
        return Expr("unary", sp, op=_op(n), args=(_expr(_first(n)),))
    return unknown_expr(t, sp)


def _target(n):
    if n.type == "identifier":
        return Target("name", _span(n), name=_text(n))
    if n.type in _MEMBERS:
        base, _, name = _member(n)
        if name:
            return Target("field", _span(n), base=_text(base), field=name)
    return Target("unsupported", _span(n), reason=n.type)


def _stmts(n, clean=None):
    if n is None:
        return []
    t, sp = n.type, _span(n)
    if t in _BLOCKS or t in _DECLS:
        out = []
        for c in _kids(n):
            if t not in _BLOCKS and c.type not in {"variable_declaration", "variable_declarator"}:
                continue
            if clean is not None and not clean(c):
                continue
            out.extend(_stmts(c, clean))
        return out
    if t == "if_statement":
        test = _f(n, "condition")
        if test is None or (clean is not None and not clean(test)):
            return []
        return [Stmt("if", sp, test=_expr(test), body=_stmts(_f(n, "consequence"), clean),
                     orelse=_stmts(_f(n, "alternative"), clean))]
    if t in {"while_statement", "do_statement", "for_statement", "for_in_statement", "foreach_statement"}:
        test = _f(n, "condition")
        if test is not None and clean is not None and not clean(test):
            return []
        return [Stmt("loop", sp, test=_expr(test) if test else None,
                     body=_stmts(_f(n, "body"), clean), reason=t)]
    if clean is not None and not clean(n):
        return []
    if t == "return_statement":
        return [Stmt("return", sp, value=_expr(_first(n)) if _first(n) else None)]
    if t == "variable_declarator" and _f(n, "name") and _init(n):
        return [Stmt("assign", sp, target=_target(_f(n, "name")), value=_expr(_init(n)))]
    if t == "expression_statement":
        ex = _first(n)
        if ex and ex.type in _ASSIGN:
            op = _op(ex)
            return [Stmt("assign" if op == "=" else "augassign", sp, target=_target(_f(ex, "left")),
                         op=None if op == "=" else op[:-1], value=_expr(_f(ex, "right")))]
        return [Stmt("expr", sp, value=_expr(ex))]
    return [Stmt("unsupported", sp, reason=t)]


def _binding_identifiers(node):
    """Yield identifiers bound by a JS object/array pattern (not member keys)."""
    if node is None:
        return
    t = node.type
    if t in {"identifier", "shorthand_property_identifier_pattern"}:
        yield _text(node)
    elif t in {"rest_pattern", "rest_element"}:
        for c in _kids(node):
            yield from _binding_identifiers(c)
    elif t in {"assignment_pattern", "object_assignment_pattern"}:
        yield from _binding_identifiers(_f(node, "left"))
    elif t == "pair_pattern":
        yield from _binding_identifiers(_f(node, "value"))
    elif t in {"object_pattern", "array_pattern"}:
        for c in _kids(node):
            yield from _binding_identifiers(c)
    elif t == "parenthesized_expression":
        for c in _kids(node):
            yield from _binding_identifiers(c)


def _object_key(node):
    """Literal property key for a destructuring pattern; computed keys stay dynamic."""
    if node is None:
        return None
    t = node.type
    if t == "computed_property_name":
        return None
    if t == "string":
        kids = _kids(node)
        if len(kids) == 1 and kids[0].type == "string_fragment":
            return _text(kids[0])
        return _text(node)[1:-1]
    if t in {"property_identifier", "shorthand_property_identifier_pattern",
             "identifier", "number", "private_property_identifier"}:
        return _text(node)
    return None


def _is_require_module_call(node):
    if node is None or node.type != "call_expression":
        return False
    fn = _f(node, "function")
    args = _args(node)
    return (fn is not None and _text(fn) == "require" and len(args) == 1
            and args[0].type == "string")


def _params(n):
    args = _kids(_f(n, "parameters")) or ([_f(n, "parameter")] if _f(n, "parameter") else [])
    params = []
    for i, arg in enumerate(args):
        name = _text(_f(arg, "name", "left") or arg)
        typ = _text(_f(arg, "type"))
        params.append(Param(name, "unknown", typ, typ, i))
    return params


def _join(*parts):
    return ".".join(p for p in parts if p)


def _name(n):
    parent = n.parent
    if parent and parent.type in {"variable_declarator", "field_definition", "pair"}:
        return _text(_f(parent, "name", "property", "key"))
    if parent and parent.type == "assignment_expression":
        lhs = _text(_f(parent, "left"))
        return lhs.rsplit(".", 1)[-1] if lhs.startswith(("exports.", "module.exports.")) else lhs
    return _text(_f(n, "name")) or f"<{n.type}@{n.start_point.row+1}:{n.start_point.column+1}>"


class _Unit:
    def __init__(self, program, index_only, recovery=None):
        self.index_only = index_only
        self.p = program
        self.js = program.language == "javascript"
        self.recovery = recovery or cs_js_recovery.Recovery(program.language)
        self.meta = program.extra["syntax"] = {}
        self.exports = program.extra["exports"] = {}
        self.field_names = defaultdict(set)
        self.scopes = {}
        self.locals = defaultdict(dict)
        self.saw_clean_decl = False
        self.promoted_ids = self.recovery.promoted_ids
        self._promoted_by_container = defaultdict(list)
        for node in self.recovery.promotions:
            container = self.recovery.containers.get(node.id)
            if container is not None:
                self._promoted_by_container[container.id].append(node)

    def clean(self, node):
        return self.recovery.node_clean(node)

    def _walk_kids(self, node):
        """Children for declaration/site walks, with recovered JS promotions."""
        base = [c for c in _kids(node) if c.id not in self.promoted_ids]
        extra = self._promoted_by_container.get(node.id)
        if not extra:
            return base
        return sorted(base + list(extra), key=lambda n: (n.start_byte, n.end_byte))

    def _decl_name(self, n):
        if n.id in self.promoted_ids:
            own = _f(n, "name")
            if own is not None:
                return _text(own)
        if n.type in ("operator_declaration", "conversion_operator_declaration"):
            op = _f(n, "operator")
            if op is not None:
                return _text(op)
        return _name(n)

    def _decl_span(self, n):
        """Declaration span, trimmed past recovered semicolon-type prefixes."""
        trimmed = self.recovery.trim_points.get(n.id)
        if trimmed is not None:
            return Span(trimmed[0], trimmed[1], n.end_point.row + 1,
                        n.end_point.column + 1,
                        self.recovery.trim_starts[n.id], n.end_byte)
        return _span(n)

    def _register_recovered_types(self, node, ns, owner):
        for spec in self.recovery.type_specs_for(node.id):
            name = _join(owner or ns, spec["name"])
            if not name or name in self.p.types:
                continue
            span = Span(spec["start_line"], spec["start_col"], spec["end_line"],
                        spec["end_col"], spec["start_byte"], spec["end_byte"])
            self.p.types[name] = TypeModel(name, [], span, self.p.language)

    def _program_level(self, n):
        """Whether ``n`` is (or was recovered as) a top-level module item."""
        if n.id in self.promoted_ids:
            container = self.recovery.containers.get(n.id)
            return container is not None and container.parent is None
        parent = n.parent
        return parent is not None and parent.parent is not None and parent.parent.type == "program"

    def field(self, owner, n, typ="", inferred=False):
        name = _text(n)
        if owner and name and name not in self.field_names[owner]:
            self.field_names[owner].add(name)
            self.p.types[owner].fields.append(FieldModel(name, typ, "unknown", _span(n)))
            if inferred:
                self.p.extra.setdefault("inferred_fields", {})[f"{owner}.{name}"] = True

    def function(self, n, owner, parent, ns):
        name = self._decl_name(n)
        body = _f(n, "body")
        if n.type == "property_declaration":
            body = _f(n, "value")
            name = "get_" + name
        if n.type == "method_definition" and n.children[0].type in {"get", "set"}:
            self.field(owner, _f(n, "name"))
            name = n.children[0].type + "_" + name
        if n.type == "accessor_declaration":
            accessor = _text(_f(n, "name") or n.children[0])
            parent_decl = n.parent.parent if n.parent is not None else None
            if parent_decl is not None and parent_decl.type == "indexer_declaration":
                name = accessor + "_Item"
            else:
                name = accessor + "_" + _name(parent_decl)
        key = _join(parent or owner, name)
        if key in self.p.functions:
            key += f"@{n.start_point.row+1}:{n.start_point.column+1}"
        self.scopes[n.id] = key
        params = _params(n)
        self.locals[key].update({p.name: p.type_name for p in params})
        # JS destructuring formal parameters bind their identifiers in this
        # function scope even though the common IR Param is one formal slot.
        formal_args = _kids(_f(n, "parameters")) or ([_f(n, "parameter")] if _f(n, "parameter") else [])
        for arg in formal_args:
            if arg is not None and arg.type in {"object_pattern", "array_pattern"}:
                for bound in _binding_identifiers(arg):
                    self.locals[key][bound] = ""
        ret = _text(_f(n, "returns", "type"))
        if self.index_only:
            stmts = []
        elif body and body.type not in _BLOCKS and not self.clean(body):
            stmts = []
        elif body and body.type not in _BLOCKS:
            stmts = [Stmt("expr" if ret == "void" else "return", _span(body), value=_expr(body))]
        else:
            stmts = _stmts(body, self.clean)
        self.p.functions[key] = FunctionModel(key, params, "void" if ret == "void" else "unknown",
                                              ret, stmts, self._decl_span(n), "syntax", self.p.language,
                                              class_name=owner or None)
        self.meta[key] = dict(name=name, parent=parent, namespace=ns, sites=[], locals=self.locals[key])
        if self.js and not parent and not owner:
            export = n.parent
            if export and export.type == "variable_declarator":
                export = export.parent.parent
            if export and export.type == "export_statement":
                self.exports["default" if any(c.type == "default" for c in export.children) else name] = name
        return key

    def module_info(self, n):
        t = n.type
        if t == "using_directive":
            self.p.imports.append(dict(kind="using", module=_text(_first(n))))
        if t == "export_statement" and _f(n, "source"):
            src = _text(_f(n, "source"))[1:-1]
            reexports = self.p.extra.setdefault("reexports", {})
            for clause in _kids(n):
                if clause.type == "export_clause":
                    for item in _kids(clause):
                        if item.type == "export_specifier":
                            imported = _text(_f(item, "name"))
                            alias_node = _f(item, "alias")
                            exported = _text(alias_node) if alias_node is not None else imported
                            if imported and exported:
                                reexports[exported] = (src, imported)
            return
        if t == "import_statement":
            src = _text(_f(n, "source"))[1:-1]
            clause = _first(n)
            for item in _kids(clause) if clause and clause.type == "import_clause" else []:
                for spec in (_kids(item) if item.type == "named_imports" else [item]):
                    name = _text(_f(spec, "name")) or ("*" if spec.type == "namespace_import" else "default")
                    alias = _text(_f(spec, "alias", "name") or (_first(spec) if name == "*" else spec))
                    self.p.imports.append(dict(kind="import", module=src, name=name, alias=alias))
        if t == "export_statement" and not _f(n, "source"):
            for clause in _kids(n):
                if clause.type == "export_clause":
                    for item in _kids(clause):
                        self.exports[_text(_f(item, "alias", "name"))] = _text(_f(item, "name"))
            val = _f(n, "value")
            if val and val.type == "identifier":
                self.exports["default"] = _text(val)

    def commonjs(self, n):
        # Only literal module names and direct, top-level bindings.
        if n.type == "variable_declarator" and self._program_level(n):
            value, binding = _init(n), _f(n, "name")
            if (not value or value.type != "call_expression" or _text(_callee(value)) != "require"
                    or not self.clean(value) or not self.clean(binding)):
                return
            args = _args(value)
            if len(args) != 1 or args[0].type != "string":
                return
            module = _text(args[0])[1:-1]
            if binding.type == "identifier":
                self.p.imports.append(dict(kind="import", module=module, name="require", alias=_text(binding)))
            elif binding.type == "object_pattern":
                for prop in _kids(binding):
                    if prop.type == "pair_pattern":
                        imported = _object_key(_f(prop, "key"))
                        value = _f(prop, "value")
                    elif prop.type == "object_assignment_pattern":
                        imported = _object_key(_f(prop, "left"))
                        value = _f(prop, "left")
                    else:
                        imported = _object_key(prop)
                        value = prop
                    if value is not None and value.type in {"assignment_pattern", "object_assignment_pattern"}:
                        value = _f(value, "left")
                    alias = _object_key(value) if value is not None else None
                    if imported and alias and not isinstance(value, (list, tuple)):
                        self.p.imports.append(dict(kind="import", module=module, name=imported, alias=alias))
        if (n.type != "assignment_expression" or not self._program_level(n) or _op(n) != "="
                or not self.clean(n)):
            return
        left, right = _text(_f(n, "left")), _f(n, "right")
        if left == "module.exports" and right.type == "object":
            for prop in _kids(right):
                name = _text(_f(prop, "key", "name") or prop)
                val = _f(prop, "value")
                self.exports[name] = _text(val) if val and val.type == "identifier" else name
        elif left == "module.exports" or left.startswith(("exports.", "module.exports.")):
            name = "default" if left == "module.exports" else left.rsplit(".", 1)[1]
            self.exports[name] = _text(right) if right.type == "identifier" else _name(right)

    def declare(self, n, ns="", owner="", parent=""):
        t = n.type
        if n.id in self.recovery.type_scopes:
            self._register_recovered_types(n, ns, owner)
        if n.id in self.recovery.empty_merged:
            return
        if t == "ERROR" or n.is_missing or n.id in self.recovery.error_ids:
            return
        if t in {"variable_declarator", "assignment_expression"} and self.clean(n):
            if t == "assignment_expression" or self.clean(n.parent):
                self.saw_clean_decl = True
        if self.js and t in {"variable_declarator", "assignment_expression"}:
            if self.clean(n):
                self.commonjs(n)
        if t in {"using_directive", "import_statement", "export_statement"}:
            if self.clean(n):
                self.module_info(n)
        if t == "namespace_declaration":
            ns = _join(ns, _text(_f(n, "name")))
        if t in _TYPES:
            owner = _join(owner or ns, self._decl_name(n))
            self.p.types.setdefault(owner, TypeModel(owner, [], self._decl_span(n), self.p.language))
            if self.js and n.parent and n.parent.type == "export_statement":
                self.exports["default" if any(c.type == "default" for c in n.parent.children) else owner] = owner
        if t == "field_declaration":
            decl = next((c for c in _kids(n) if c.type == "variable_declaration"), None)
            for v in _kids(decl):
                if v.type == "variable_declarator":
                    self.field(owner, _f(v, "name"), _text(_f(decl, "type")))
        if t in {"field_definition", "property_declaration"}:
            self.field(owner, _f(n, "property", "name"), _text(_f(n, "type")))
        if (t in _FUNCTIONS or (t == "accessor_declaration" and _f(n, "body"))
                or (t == "property_declaration" and _f(n, "value")
                    and _f(n, "value").type == "arrow_expression_clause")):
            # Only arrows inherit JavaScript's surrounding this.
            if self.js and parent and t != "arrow_function":
                owner = ""
            parent = self.function(n, owner, parent, ns)
        if t == "variable_declarator" and n.parent.parent.type != "field_declaration":
            name_node, value = _f(n, "name"), _init(n)
            name = _text(name_node)
            typ = _text(_f(n.parent, "type"))
            if value and value.type in {"new_expression", "object_creation_expression"}:
                typ = _text(_callee(value))
            if name_node is not None and self.clean(name_node):
                if name_node.type in {"object_pattern", "array_pattern"}:
                    for bound in _binding_identifiers(name_node):
                        self.locals[parent][bound] = ""
                else:
                    self.locals[parent][name] = typ
                if not parent:
                    self.p.extra["module_locals"] = self.locals[parent]
        if (self.js and t == "assignment_expression"
                and _f(n, "left") is not None
                and _f(n, "left").type in {"object_pattern", "array_pattern"}
                and self.clean(_f(n, "left"))):
            for bound in _binding_identifiers(_f(n, "left")):
                self.locals[parent][bound] = ""
            if not parent:
                self.p.extra["module_locals"] = self.locals[parent]
        for c in self._walk_kids(n):
            self.declare(c, ns, owner, parent)

    def _destructure_read(self, key, guards, node, receiver, field, display, details=()):
        self.site(key, node, "read", guards, guard_details=details,
                  receiver=receiver, field=field,
                  display=display, operator="")

    def destructure(self, pattern, value_node, key, guards, details=()):
        """Emit member reads for JS object/array destructuring patterns.

        Only literal property keys and positional array indices are named.
        Computed keys and rest properties remain unnamed (no guessing);
        default expressions are still traversed by the normal syntax walk.
        """
        if pattern is None or value_node is None or _is_require_module_call(value_node):
            return
        base = _text(value_node)
        if not base:
            return
        self._pattern_reads(pattern, base, base, key, guards, details)

    def _pattern_reads(self, pattern, base_display, base_receiver, key, guards, details=()):
        t = pattern.type
        if t == "object_pattern":
            for prop in _kids(pattern):
                if prop.type == "shorthand_property_identifier_pattern":
                    field = _object_key(prop)
                    if field:
                        display = f"{base_display}.{field}"
                        self._destructure_read(key, guards, prop, base_receiver, field, display, details)
                elif prop.type == "object_assignment_pattern":
                    left = _f(prop, "left")
                    field = _object_key(left)
                    if field:
                        display = f"{base_display}.{field}"
                        self._destructure_read(key, guards, prop, base_receiver, field, display, details)
                        if left is not None and left.type in {"object_pattern", "array_pattern"}:
                            self._pattern_reads(left, display, display, key, guards, details)
                elif prop.type == "pair_pattern":
                    field = _object_key(_f(prop, "key"))
                    if field is None:
                        continue
                    display = f"{base_display}.{field}"
                    self._destructure_read(key, guards, prop, base_receiver, field, display, details)
                    value = _f(prop, "value")
                    if value is not None:
                        if value.type in {"object_pattern", "array_pattern"}:
                            self._pattern_reads(value, display, display, key, guards, details)
                        elif value.type in {"assignment_pattern", "object_assignment_pattern"}:
                            left = _f(value, "left")
                            if left is not None and left.type in {"object_pattern", "array_pattern"}:
                                self._pattern_reads(left, display, display, key, guards, details)
                # rest_pattern / computed_property_name: unnamed, not guessed.
        elif t == "array_pattern":
            # Index by the number of direct comma separators before each
            # element so sparse arrays like [a, , c] still read items[2] for c.
            commas = 0
            for child in pattern.children:
                if child.type == ",":
                    commas += 1
                    continue
                if not child.is_named or child.type == "comment":
                    continue
                if child.type in {"rest_pattern", "rest_element"}:
                    break
                index = commas
                field = f"[{index}]"
                display = f"{base_display}[{index}]"
                self._destructure_read(key, guards, child, base_receiver, field, display, details)
                if child.type in {"object_pattern", "array_pattern"}:
                    self._pattern_reads(child, display, display, key, guards, details)
                elif child.type in {"assignment_pattern", "object_assignment_pattern"}:
                    left = _f(child, "left")
                    if left is not None and left.type in {"object_pattern", "array_pattern"}:
                        self._pattern_reads(left, display, display, key, guards, details)

    def _condition_detail(self, test):
        """Original condition text and line, without if-statement delimiters."""
        node = test
        if (self.js and node.type == "parenthesized_expression"
                and node.parent is not None and node.parent.type == "if_statement"):
            kids = [c for c in _kids(node) if c.type != "comment"]
            if len(kids) == 1:
                node = kids[0]
        return _text(node), node.start_point.row + 1

    def _detail(self, test, taken):
        text, line = self._condition_detail(test)
        return {"text": text, "taken": taken, "line": line}

    def _exit_details(self, node):
        """Definite exits plus the implied fall-through path conditions.

        Only straight-line ``return``/``throw``/``break``/``continue`` and
        ``if`` statements whose branches are clean are considered.  Loops,
        switches, try/catch and error-tainted statements stay conservative.
        """
        if node is None or not self.clean(node):
            return False, ()
        t = node.type
        if t in _EXIT_STATEMENTS:
            return True, ()
        if t in {"block", "statement_block", "else_clause", "global_statement"}:
            pending = []
            for child in self._walk_kids(node):
                exits, fall = self._exit_details(child)
                if exits:
                    return True, ()
                if fall:
                    pending.extend(fall)
            return False, tuple(pending)
        if t == "if_statement":
            cond = _f(node, "condition")
            if cond is None or not self.clean(cond):
                return False, ()
            cons = _f(node, "consequence")
            alt = _f(node, "alternative")
            cons_exit, cons_fall = self._exit_details(cons)
            alt_exit, alt_fall = self._exit_details(alt) if alt is not None else (False, ())
            if cons_exit and alt_exit:
                return True, ()
            if cons_exit and not alt_exit:
                return False, (self._detail(cond, False),) + alt_fall
            if alt_exit and not cons_exit:
                return False, (self._detail(cond, True),) + cons_fall
            return False, ()
        return False, ()

    def _loop_kind(self, n):
        t = n.type
        if t == "for_in_statement":
            for child in n.children:
                if not child.is_named and child.type == "in":
                    return "for_in"
                if not child.is_named and child.type == "of":
                    return "foreach"
            return "for_in"
        if t == "foreach_statement":
            return "foreach"
        if t == "for_statement":
            return "for"
        if t == "while_statement":
            return "while"
        if t == "do_statement":
            return "do"
        return "switch"

    def _control_branch(self, n, key, guards, details):
        """Record a conservative control region for loops and switch statements.

        The legacy ``guards``/``guard_details`` stay outer-if-only: historical
        matching treats loop predicates in a separate loop-context channel.
        The optional ``control`` record carries exact phase/region spans and
        switch labels so evidence, strict verification and comparison can all
        read one observed structure without re-guessing from source text.
        """
        t = n.type
        is_loop = t in _LOOPS_TREE
        kind = self._loop_kind(n)
        regions = {}
        test_node = None
        if t == "for_statement":
            conditions = _for_fields(n, "condition")
            test_node = conditions[0] if conditions else None
            regions["init"] = _phase_span(_for_fields(n, "initializer"))
            regions["condition"] = _span_ref(test_node)
            regions["update"] = _phase_span(_for_fields(n, "update", "increment"))
            regions["body"] = _span_ref(_f(n, "body"))
        elif t in ("for_in_statement", "foreach_statement"):
            test_node = _f(n, "right", "value")
            regions["iterable"] = _span_ref(test_node)
            regions["target"] = _span_ref(_f(n, "left"))
            regions["body"] = _span_ref(_f(n, "body"))
        elif t == "while_statement":
            test_node = _f(n, "condition")
            regions["condition"] = _span_ref(test_node)
            regions["body"] = _span_ref(_f(n, "body"))
        elif t == "do_statement":
            test_node = _f(n, "condition")
            regions["condition"] = _span_ref(test_node)
            regions["body"] = _span_ref(_f(n, "body"))
        else:
            test_node = _f(n, "value")
            regions["selector"] = _span_ref(test_node)
            regions["body"] = _span_ref(_f(n, "body"))
        test = _text(test_node).strip() if test_node is not None else ""
        control = {"kind": kind, "test": test,
                   "head": "loop" if is_loop else "switch",
                   "regions": {k: v for k, v in regions.items() if v is not None}}
        if is_loop:
            if t == "for_statement" and test_node is None:
                control["condition_absent"] = True
            elif t == "do_statement":
                control["first_entry"] = "before_condition"
            else:
                control["zero_iterations"] = True
            if t in ("while_statement", "for_statement"):
                control["condition_repeated"] = True
        else:
            labels = []
            body = _f(n, "body")
            if body is not None:
                for child in _kids(body):
                    if child.type in ("switch_section", "switch_case", "switch_default"):
                        label = _switch_label(child)
                        if label is not None:
                            labels.append(label)
            control["labels"] = labels
        uncertain = not self.clean(n) or (
            test_node is not None and not self.clean(test_node))
        if uncertain:
            control["uncertain_reason"] = "syntax_partial"
        if key not in self.meta:
            self.meta[key] = dict(name="<module>", sites=[], parent="",
                                  namespace="", locals=self.locals.get(key, {}))
        sp = _span(n)
        record = dict(category="branch", caller=key, line=sp.start_line,
                      col=sp.start_col, span=sp.to_dict(), guards=list(guards),
                      guard_details=[dict(d) for d in details],
                      op_key=f"{key}:branch:{sp.start_offset}:{sp.end_offset}",
                      test=test, kind=kind, control=control)
        self.meta[key].setdefault("controls", []).append(record)

    def observe(self, n, key="", guards=(), details=()):
        if n is None:
            return
        t = n.type
        if t == "ERROR" or n.is_missing or n.id in self.recovery.error_ids:
            return
        if t in {"expression_statement", "lexical_declaration", "variable_declaration",
                 "local_declaration_statement", "return_statement", "throw_statement",
                 "if_statement", "for_statement", "for_in_statement", "while_statement",
                 "do_statement", "try_statement", "switch_statement", "import_statement",
                 "export_statement"} and self.clean(n):
            self.saw_clean_decl = True
        if n.id in self.scopes:
            key, guards, details = self.scopes[n.id], (), ()
        if t in {"comment", "import_statement", "using_directive"}:
            return
        if t in _SEQUENCES:
            pending = []
            for child in self._walk_kids(n):
                self.observe(child, key, guards, details + tuple(pending))
                _exits, fall = self._exit_details(child)
                if fall:
                    pending.extend(fall)
            return
        if self.js and t == "variable_declarator":
            name_node, value = _f(n, "name"), _init(n)
            if (name_node is not None and name_node.type in {"object_pattern", "array_pattern"}
                    and self.clean(name_node) and (value is not None and self.clean(value))):
                self.destructure(name_node, value, key, guards, details)
        if self.js and t == "assignment_expression":
            left, right = _f(n, "left"), _f(n, "right")
            if (left is not None and left.type in {"object_pattern", "array_pattern"}
                    and self.clean(left) and (right is not None and self.clean(right))):
                self.destructure(left, right, key, guards, details)
        if t == "binary_expression" and _op(n) in {"&&", "||"}:
            left, right = _f(n, "left"), _f(n, "right")
            if left is not None and right is not None and self.clean(left):
                self.observe(left, key, guards, details)
                taken = _op(n) == "&&"
                guard = _text(left) if taken else "!(" + _text(left) + ")"
                self.observe(right, key, guards + (guard,), details + (self._detail(left, taken),))
                return
        if t in _LOOPS_TREE or t in _SWITCHES:
            self._control_branch(n, key, guards, details)
        if t in _COND:
            test = _f(n, "condition")
            if test is None or not self.clean(test):
                return
            text = _text(test)
            self.site(key, n, "branch", guards, guard_details=details, test=text,
                      kind="if" if t == "if_statement" else "ternary")
            self.observe(test, key, guards, details)
            for field, guard, taken in (("consequence", text, True),
                                        ("alternative", "!(" + text + ")", False)):
                child = _f(n, field)
                if child:
                    detail = self._detail(test, taken)
                    self.observe(child, key, guards + (guard,), details + (detail,))
            return
        if t in _CALLS and self.clean(n):
            fn = _callee(n)
            if fn and fn.type in _MEMBERS:
                base, _, name = _member(fn)
            else:
                base = None
                name = _text(_first(fn) if fn and fn.type == "generic_name" else fn)
            enclosing = n.parent
            while enclosing and enclosing.type == 'parenthesized_expression':
                enclosing = enclosing.parent
            self.site(key, n, "call", guards, guard_details=details,
                      callee_expr=_text(fn), callee_name=name or _text(fn),
                      awaited=bool(enclosing and enclosing.type == 'await_expression'),
                      receiver=_text(base), args=list(map(_text, _args(n))),
                      constructor=t in {"new_expression", "object_creation_expression"})
        if t in _MEMBERS or (t == "identifier" and key and not self.js):
            self.access(n, key, guards, details)
        for c in self._walk_kids(n):
            self.observe(c, key, guards, details)

    def site(self, key, node, category, guards, guard_details=(), **data):
        if not key and key not in self.meta:
            self.meta[key] = dict(name="<module>", sites=[], parent="", namespace="", locals=self.locals[""])
        sp = _span(node)
        site = dict(category=category, caller=key, line=sp.start_line,
            col=sp.start_col, span=sp.to_dict(), guards=list(guards),
            guard_details=[dict(d) for d in guard_details],
            op_key=f"{key}:{category}:{sp.start_offset}:{sp.end_offset}", **data)
        self.meta[key]["sites"].append(site)
        if self.flow_nodes is not None:
            self.flow_nodes[id(site)] = node

    def access(self, n, key, guards, details=()):
        if not self.clean(n):
            return
        par = n.parent
        if not par or (par.type in _CALLS and _callee(par) == n):
            return
        owner = self.p.functions[key].class_name if key else None
        if n.type in _MEMBERS:
            base, name_node, name = _member(n)
            if not name:
                return
            receiver = _text(base)
        else:
            name = _text(n)
            if (not owner or name not in self.field_names[owner] or name in self.locals[key]
                    or n in (_f(par, "name"), _f(par, "type"), _f(par, "returns"))
                    or par.type in {"qualified_name", "generic_name", "attribute", "type_argument_list"}):
                return
            receiver = "this"
        target = n
        while par.type == "parenthesized_expression":
            target, par = par, par.parent
        assign = par.type in _ASSIGN and _f(par, "left") == target
        update = par.type in _UPDATES and _op(par) in {"++", "--"}
        if (assign or update) and not self.clean(par):
            return
        op = _op(par) if assign or update else ""
        if self.js and receiver == "this" and owner and (assign or update):
            self.field(owner, name_node, inferred=True)
        access = dict(receiver=receiver, field=name, display=_text(n), operator=op)
        if not assign or op != "=":
            self.site(key, n, "read", guards, guard_details=details, **access)
        if assign or update:
            self.site(key, n, "write", guards, guard_details=details,
                      source=_text(par), **access)


def _has_recovered(program, unit, namespace):
    if any(key != "<module>" for key in program.functions):
        return True
    if program.types or program.imports or namespace:
        return True
    if program.extra.get("exports") or program.extra.get("reexports"):
        return True
    if unit.saw_clean_decl:
        return True
    meta = program.extra.get("syntax") or {}
    return any(info.get("sites") for info in meta.values())


def _syntax_error(path, node):
    return SyntaxError(
        f"{path}:{node.start_point.row+1}:{node.start_point.column+1} 语法错误或语法未支持",
        (path, node.start_point.row+1, node.start_point.column+1, ""))


def parse(text: str, path: str, language: str, *, index_only=False, _flow_only=False) -> ProgramModel:
    try:
        from tree_sitter import Language, Parser
        if language == "csharp":
            import tree_sitter_c_sharp as grammar
        else:
            import tree_sitter_javascript as grammar
    except ImportError as exc:
        raise ValueError("请运行 python3 -m pip install -r requirements.txt 安装语法前端") from exc
    data = text.encode("utf8")
    parser = Parser(Language(grammar.language()))
    root = parser.parse(data).root_node
    if language == "csharp" and root.has_error:
        root = cs_js_recovery.retry_contextual_elements(parser, root, data)
    recovery = cs_js_recovery.analyze(root, text, path, language)
    if root.has_error and recovery.bad_sites:
        # Unbalanced delimiters or unclosed strings leave no trustworthy
        # boundary to recover from; keep the strict failure semantics.
        reason = cs_js_recovery.fatal_reason(text, language)
        if reason:
            first = min(recovery.bad_sites,
                        key=lambda n: (n.start_byte, n.end_byte))
            raise _syntax_error(path, first)
        recovery = cs_js_recovery.with_promotions(recovery, root, text, language)
    p = ProgramModel(path, language, "syntax", source_hash=hashlib.sha256(data).hexdigest())
    # Evidence needs lexical facts, not a second IR body or a linking pass.
    unit = _Unit(p, index_only or _flow_only, recovery)
    unit.flow_nodes = {} if _flow_only else None
    ns = next((_text(_f(n, "name")) for n in _kids(root)
               if n.type == "file_scoped_namespace_declaration"), "")
    try:
        unit.declare(root, ns)
        unit.observe(root)
    except RecursionError as exc:
        raise ValueError("语法嵌套过深，未索引此文件") from exc
    if "" in unit.meta:
        meta = unit.meta["<module>"] = unit.meta.pop("")
        for site in meta["sites"]:
            site["caller"] = "<module>"
        p.functions["<module>"] = FunctionModel("<module>", [], "unknown", "", [], _span(root),
                                                 "syntax", language)
    # ca-flow-1 lexical flow facts are built for direct parses only.  Index
    # publication (index_only=True) keeps snapshots compact; evidence extracts
    # the facts on demand from immutable source when a query needs them.
    if not index_only:
        from .flow_facts import build_flows
        flows = build_flows(unit, root)
        if flows:
            p.extra["flows"] = flows
    if root.has_error and recovery.bad_sites:
        gaps = recovery.gaps(path)
        p.extra["syntax_state"] = "partial"
        p.extra["syntax_gaps"] = gaps
        for gap in gaps:
            p.diagnostics.append({
                "severity": "warning",
                "code": "syntax-recovered",
                "path": path,
                "line": gap["line"],
                "col": gap["col"],
                "end_line": gap["end_line"],
                "end_col": gap["end_col"],
                "stage": gap["stage"],
                "message": gap["message"],
                "recoverable": True,
            })
        if not _has_recovered(p, unit, ns):
            first = min(recovery.bad_sites,
                        key=lambda n: (n.start_byte, n.end_byte))
            raise _syntax_error(path, first)
    else:
        p.extra["syntax_state"] = "ok"
        p.extra["syntax_gaps"] = []
    if not index_only and not _flow_only:
        link_syntax({path: p})
    return p
