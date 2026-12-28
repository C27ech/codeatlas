"""C# and JavaScript syntax -> common IR and source-located observations.

The IR describes the supported expressions. The separate syntax walk also sees
calls inside unsupported constructs (try, await, JSX, etc.). No AST nodes or
parser instances survive parsing. Offsets and one-based columns are UTF-8 bytes.
"""
from __future__ import annotations

import hashlib
from collections import defaultdict

from ..ir import (Expr, FieldModel, FunctionModel, Param, ProgramModel, Span, Stmt,
                  Target, TypeModel, const, name_ident, unknown_expr)
from ..syntax_index import link_syntax
from ..skeleton import skeleton as operation_skeleton

_TYPES = {"class_declaration", "struct_declaration", "record_declaration",
          "interface_declaration", "class"}
_FUNCTIONS = {"function_declaration", "function_expression", "arrow_function",
              "generator_function", "generator_function_declaration", "method_definition",
              "method_declaration", "constructor_declaration", "local_function_statement",
              "lambda_expression", "anonymous_method_expression", "operator_declaration"}
_CALLS = {"invocation_expression", "call_expression", "new_expression", "object_creation_expression"}
_MEMBERS = {"member_expression", "member_access_expression", "conditional_access_expression",
            "subscript_expression"}
_ASSIGN = {"assignment_expression", "augmented_assignment_expression"}
_COND = {"if_statement", "conditional_expression", "ternary_expression"}
_BLOCKS = {"block", "statement_block", "else_clause", "global_statement"}
_UPDATES = {"update_expression", "prefix_unary_expression", "postfix_unary_expression"}
_DECLS = {"lexical_declaration", "variable_declaration", "local_declaration_statement"}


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


def _stmts(n):
    if n is None:
        return []
    t, sp = n.type, _span(n)
    if t in _BLOCKS or t in _DECLS:
        return [s for c in _kids(n) if t in _BLOCKS or c.type in {"variable_declaration", "variable_declarator"}
                for s in _stmts(c)]
    if t == "if_statement":
        return [Stmt("if", sp, test=_expr(_f(n, "condition")), body=_stmts(_f(n, "consequence")),
                     orelse=_stmts(_f(n, "alternative")))]
    if t in {"while_statement", "do_statement", "for_statement", "for_in_statement", "foreach_statement"}:
        test = _f(n, "condition")
        return [Stmt("loop", sp, test=_expr(test) if test else None, body=_stmts(_f(n, "body")), reason=t)]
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
    def __init__(self, program, index_only):
        self.index_only = index_only
        self.p = program
        self.js = program.language == "javascript"
        self.meta = program.extra["syntax"] = {}
        self.exports = program.extra["exports"] = {}
        self.field_names = defaultdict(set)
        self.scopes = {}
        self.locals = defaultdict(dict)

    def field(self, owner, n, typ="", inferred=False):
        name = _text(n)
        if owner and name and name not in self.field_names[owner]:
            self.field_names[owner].add(name)
            self.p.types[owner].fields.append(FieldModel(name, typ, "unknown", _span(n)))
            if inferred:
                self.p.extra.setdefault("inferred_fields", {})[f"{owner}.{name}"] = True

    def function(self, n, owner, parent, ns):
        name = _name(n)
        body = _f(n, "body")
        if n.type == "property_declaration":
            body = _f(n, "value")
            name = "get_" + name
        if n.type == "method_definition" and n.children[0].type in {"get", "set"}:
            self.field(owner, _f(n, "name"))
            name = n.children[0].type + "_" + name
        if n.type == "accessor_declaration":
            name = _text(_f(n, "name") or n.children[0]) + "_" + _name(n.parent.parent)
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
        elif body and body.type not in _BLOCKS:
            stmts = [Stmt("expr" if ret == "void" else "return", _span(body), value=_expr(body))]
        else:
            stmts = _stmts(body)
        self.p.functions[key] = FunctionModel(key, params, "void" if ret == "void" else "unknown",
                                              ret, stmts, _span(n), "syntax", self.p.language,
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
                            exported = _text(_f(item, "alias") or imported)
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
        if n.type == "variable_declarator" and n.parent.parent.type == "program":
            value, binding = _init(n), _f(n, "name")
            if not value or value.type != "call_expression" or _text(_callee(value)) != "require":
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
        if n.type != "assignment_expression" or n.parent.parent.type != "program" or _op(n) != "=":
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
        if self.js and t in {"variable_declarator", "assignment_expression"}:
            self.commonjs(n)
        if t in {"using_directive", "import_statement", "export_statement"}:
            self.module_info(n)
        if t == "namespace_declaration":
            ns = _join(ns, _text(_f(n, "name")))
        if t in _TYPES:
            owner = _join(owner or ns, _name(n))
            self.p.types.setdefault(owner, TypeModel(owner, [], _span(n), self.p.language))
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
            if name_node is not None and name_node.type in {"object_pattern", "array_pattern"}:
                for bound in _binding_identifiers(name_node):
                    self.locals[parent][bound] = ""
            else:
                self.locals[parent][name] = typ
            if not parent:
                self.p.extra["module_locals"] = self.locals[parent]
        if (self.js and t == "assignment_expression"
                and _f(n, "left") is not None
                and _f(n, "left").type in {"object_pattern", "array_pattern"}):
            for bound in _binding_identifiers(_f(n, "left")):
                self.locals[parent][bound] = ""
            if not parent:
                self.p.extra["module_locals"] = self.locals[parent]
        for c in _kids(n):
            self.declare(c, ns, owner, parent)

    def _destructure_read(self, key, guards, node, receiver, field, display):
        self.site(key, node, "read", guards, receiver=receiver, field=field,
                  display=display, operator="")

    def destructure(self, pattern, value_node, key, guards):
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
        self._pattern_reads(pattern, base, base, key, guards)

    def _pattern_reads(self, pattern, base_display, base_receiver, key, guards):
        t = pattern.type
        if t == "object_pattern":
            for prop in _kids(pattern):
                if prop.type == "shorthand_property_identifier_pattern":
                    field = _object_key(prop)
                    if field:
                        display = f"{base_display}.{field}"
                        self._destructure_read(key, guards, prop, base_receiver, field, display)
                elif prop.type == "object_assignment_pattern":
                    left = _f(prop, "left")
                    field = _object_key(left)
                    if field:
                        display = f"{base_display}.{field}"
                        self._destructure_read(key, guards, prop, base_receiver, field, display)
                        if left is not None and left.type in {"object_pattern", "array_pattern"}:
                            self._pattern_reads(left, display, display, key, guards)
                elif prop.type == "pair_pattern":
                    field = _object_key(_f(prop, "key"))
                    if field is None:
                        continue
                    display = f"{base_display}.{field}"
                    self._destructure_read(key, guards, prop, base_receiver, field, display)
                    value = _f(prop, "value")
                    if value is not None:
                        if value.type in {"object_pattern", "array_pattern"}:
                            self._pattern_reads(value, display, display, key, guards)
                        elif value.type in {"assignment_pattern", "object_assignment_pattern"}:
                            left = _f(value, "left")
                            if left is not None and left.type in {"object_pattern", "array_pattern"}:
                                self._pattern_reads(left, display, display, key, guards)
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
                self._destructure_read(key, guards, child, base_receiver, field, display)
                if child.type in {"object_pattern", "array_pattern"}:
                    self._pattern_reads(child, display, display, key, guards)
                elif child.type in {"assignment_pattern", "object_assignment_pattern"}:
                    left = _f(child, "left")
                    if left is not None and left.type in {"object_pattern", "array_pattern"}:
                        self._pattern_reads(left, display, display, key, guards)

    def observe(self, n, key="", guards=()):
        t = n.type
        if n.id in self.scopes:
            key, guards = self.scopes[n.id], ()
        if t in {"comment", "import_statement", "using_directive"}:
            return
        if self.js and t == "variable_declarator":
            name_node, value = _f(n, "name"), _init(n)
            if name_node is not None and name_node.type in {"object_pattern", "array_pattern"}:
                self.destructure(name_node, value, key, guards)
        if self.js and t == "assignment_expression":
            left, right = _f(n, "left"), _f(n, "right")
            if left is not None and left.type in {"object_pattern", "array_pattern"}:
                self.destructure(left, right, key, guards)
        if t in _COND:
            test = _f(n, "condition")
            text = _text(test)
            self.site(key, n, "branch", guards, test=text, kind="if" if t == "if_statement" else "ternary")
            self.observe(test, key, guards)
            for field, guard in (("consequence", text), ("alternative", "!(" + text + ")")):
                child = _f(n, field)
                if child:
                    self.observe(child, key, guards + (guard,))
            return
        if t in _CALLS:
            fn = _callee(n)
            if fn and fn.type in _MEMBERS:
                base, _, name = _member(fn)
            else:
                base = None
                name = _text(_first(fn) if fn and fn.type == "generic_name" else fn)
            enclosing = n.parent
            while enclosing and enclosing.type == 'parenthesized_expression':
                enclosing = enclosing.parent
            self.site(key, n, "call", guards, callee_expr=_text(fn), callee_name=name or _text(fn),
                      awaited=bool(enclosing and enclosing.type == 'await_expression'),
                      receiver=_text(base), args=list(map(_text, _args(n))),
                      constructor=t in {"new_expression", "object_creation_expression"})
        if t in _MEMBERS or (t == "identifier" and key and not self.js):
            self.access(n, key, guards)
        for c in _kids(n):
            self.observe(c, key, guards)

    def site(self, key, node, category, guards, **data):
        if not key and key not in self.meta:
            self.meta[key] = dict(name="<module>", sites=[], parent="", namespace="", locals=self.locals[""])
        sp = _span(node)
        self.meta[key]["sites"].append(dict(category=category, caller=key, line=sp.start_line,
            col=sp.start_col, span=sp.to_dict(), guards=list(guards),
            op_key=f"{key}:{category}:{sp.start_offset}:{sp.end_offset}", **data))

    def access(self, n, key, guards):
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
        op = _op(par) if assign or update else ""
        if self.js and receiver == "this" and owner and (assign or update):
            self.field(owner, name_node, inferred=True)
        access = dict(receiver=receiver, field=name, display=_text(n), operator=op)
        if not assign or op != "=":
            self.site(key, n, "read", guards, **access)
        if assign or update:
            self.site(key, n, "write", guards, source=_text(par), **access)


def parse(text: str, path: str, language: str, *, index_only=False) -> ProgramModel:
    try:
        from tree_sitter import Language, Parser
        if language == "csharp":
            import tree_sitter_c_sharp as grammar
        else:
            import tree_sitter_javascript as grammar
    except ImportError as exc:
        raise ValueError("请运行 python3 -m pip install -r requirements.txt 安装语法前端") from exc
    data = text.encode("utf8")
    root = Parser(Language(grammar.language())).parse(data).root_node
    p = ProgramModel(path, language, "syntax", source_hash=hashlib.sha256(data).hexdigest())
    if root.has_error:
        bad = root
        while not (bad.is_error or bad.is_missing):
            child = next((c for c in bad.children if c.has_error), None)
            if not child:
                break
            bad = child
        raise SyntaxError(f"{path}:{bad.start_point.row+1}:{bad.start_point.column+1} 语法错误或语法未支持",
                          (path, bad.start_point.row+1, bad.start_point.column+1, ""))
    unit = _Unit(p, index_only)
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
    if not index_only:
        link_syntax({path: p})
    return p
