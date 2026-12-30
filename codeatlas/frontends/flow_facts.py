"""Lexical flow facts (ca-flow-1) for the C#/JavaScript tree frontends.

The extractor walks the same recovery-cleaned AST as the syntax site walker
and emits per-function facts only from AST nodes: lexical parameters/locals/
fields, ordered assignment/initializer events with guards/loop/try flags, and
site refs bound to those lexical bindings.  It never scans source text for
assignments, and functions touching recovered/broken regions emit no facts;
evidence must then report an explicit gap instead of guessing.
"""
from __future__ import annotations

from collections import defaultdict

# Local copies keep this module independent from tree_frontend's private names;
# the node-type sets mirror the IR/site walker so sites stay aligned.
_TYPES = {"class_declaration", "struct_declaration", "record_declaration",
          "interface_declaration", "enum_declaration", "class"}
_FUNCTIONS = {"function_declaration", "function_expression", "arrow_function",
              "generator_function", "generator_function_declaration", "method_definition",
              "method_declaration", "constructor_declaration", "local_function_statement",
              "lambda_expression", "anonymous_method_expression", "operator_declaration"}
_CALLS = {"invocation_expression", "call_expression", "new_expression", "object_creation_expression"}
_MEMBERS = {"member_expression", "member_access_expression", "conditional_access_expression",
            "subscript_expression"}
_ASSIGN = {"assignment_expression", "augmented_assignment_expression"}
_COND = {"if_statement", "conditional_expression", "ternary_expression"}
_BLOCKS = {"block", "statement_block", "switch_body"}
_SEQUENCES = {"program", "compilation_unit", "block", "statement_block", "else_clause",
              "global_statement", "switch_body"}
_LOOPS = {"for_statement", "for_in_statement", "foreach_statement",
          "while_statement", "do_statement"}
_EXITS = {"return_statement", "throw_statement", "break_statement", "continue_statement"}
_KEYWORDS = {"true", "false", "null", "undefined", "None", "True", "False"}

# Common external/static roots that are not local objects: calls through them are
# treated as known-style calls (no callback/alias taint of caller bindings).
_STATIC_ROOTS = {
    "console", "Math", "JSON", "Object", "Array", "Date", "Number", "String", "Boolean",
    "Promise", "Set", "Map", "WeakMap", "WeakSet", "Symbol", "Reflect", "RegExp", "Error",
    "process", "Buffer", "require", "parseInt", "parseFloat", "isNaN", "isFinite",
    "Console", "Convert", "Task", "Environment", "File", "Path", "Directory", "Enumerable",
    "JsonSerializer", "Debug", "Trace", "Regex", "Guid", "DateTime", "TimeSpan", "Encoding",
    "StringBuilder", "Array", "List", "Dictionary", "Math", "Int32", "Int64", "Double",
    "Exception", "InvalidOperationException", "ArgumentException",
}
_SCALAR_RHS = None


def _f(node, *fields):
    if node is not None:
        for key in fields:
            child = node.child_by_field_name(key)
            if child is not None:
                return child
    return None


def _kids(node):
    return [c for c in node.named_children if c.type != "comment"] if node else []


def _text(node):
    return node.text.decode("utf8") if node else ""


def _first_named(node):
    return next(iter(_kids(node)), None)


def _init(node):
    val = _f(node, "value")
    if val is None and any(c.type == "=" for c in node.children):
        kids = _kids(node)
        val = kids[-1] if kids else None
    return val


def _op_text(node):
    if node is None:
        return ""
    return _text(_f(node, "operator")) or next(
        (c.type for c in node.children if not c.is_named and c.type not in ("(", ")")), "")


def _join(*parts):
    return ".".join(p for p in parts if p)


def _identifiers(node, _depth=0):
    """Yield identifier-like nodes bound by a JS pattern (keys skipped)."""
    if node is None or _depth > 64:
        return
    t = node.type
    if t in {"identifier", "shorthand_property_identifier_pattern"}:
        yield node
    elif t in {"rest_pattern", "rest_element", "rest_parameter"}:
        for c in _kids(node):
            yield from _identifiers(c, _depth + 1)
    elif t in {"assignment_pattern", "object_assignment_pattern"}:
        yield from _identifiers(_f(node, "left") or _first_named(node), _depth + 1)
    elif t == "pair_pattern":
        yield from _identifiers(_f(node, "value") or (_kids(node)[-1] if _kids(node) else None),
                                _depth + 1)
    elif t in {"object_pattern", "array_pattern", "parenthesized_expression"}:
        for c in _kids(node):
            yield from _identifiers(c, _depth + 1)
    elif t == "rest_property_pattern":
        yield from _identifiers(_f(node, "value") or (_kids(node)[-1] if _kids(node) else None),
                                _depth + 1)


def _member_parts(node):
    """Return (base_node, literal_name, name_node, name_text) for members."""
    if node is None:
        return None
    t = node.type
    if t == "member_expression":
        base = _f(node, "object")
        name = _f(node, "property")
        return base, _text(name), name, _text(name)
    if t == "member_access_expression":
        base = _f(node, "expression")
        name = _f(node, "name")
        if name is not None and name.type == "generic_name":
            inner = _first_named(name)
            if inner is not None:
                name = inner
        return base, _text(name), name, _text(name)
    if t == "conditional_access_expression":
        base = _f(node, "expression", "condition")
        if base is not None and base.type == "await_expression":
            base = _first_named(base)
        last = _kids(node)[-1] if _kids(node) else None
        name = _f(last, "name") if last is not None else None
        return base, _text(name), name, _text(name)
    if t == "subscript_expression":
        base = _f(node, "object")
        index = _f(node, "index")
        if index is not None and index.type == "string":
            kids = _kids(index)
            if len(kids) == 1 and kids[0].type == "string_fragment":
                return base, _text(kids[0]), index, _text(kids[0])
        return base, None, index, ""
    return None


def _arg_expr(arg):
    """Strip C# argument wrappers (name:/ref/out) to the value expression."""
    if arg is None:
        return None
    if arg.type != "argument":
        return arg
    name_node = _f(arg, "name")
    kids = [c for c in _kids(arg) if c is not name_node]
    if not kids:
        return None
    expr = kids[-1]
    return None if expr is arg else expr


def _call_callee(node):
    return _f(node, "function", "constructor", "type")


def _call_args(node):
    args_node = _f(node, "arguments")
    return _kids(args_node) if args_node is not None else []


def _leftmost_identifier(node):
    cur = node
    seen = 0
    while cur is not None and seen < 64:
        seen += 1
        t = cur.type
        if t == "identifier":
            return cur
        if t in _MEMBERS:
            parts = _member_parts(cur)
            if parts is None or parts[0] is None:
                return None
            cur = parts[0]
            continue
        if t in _CALLS:
            cur = _call_callee(cur)
            continue
        kids = _kids(cur)
        if not kids:
            return None
        cur = kids[0]
    return None


class _Binding:
    __slots__ = ("id", "name", "kind", "line", "col", "offset", "scope", "receiver",
                 "field", "visible_from", "owner_function", "owner_class", "reasons",
                 "alias_this", "alias_source", "owner_flow")

    def __init__(self, bid, name, kind, line, col, offset, scope, *, receiver=None,
                 field=None, visible_from=0, owner_function=None, owner_class=None):
        self.id = bid
        self.name = name
        self.kind = kind
        self.line = line
        self.col = col
        self.offset = offset
        self.scope = scope
        self.receiver = receiver
        self.field = field
        self.visible_from = visible_from
        self.owner_function = owner_function
        self.owner_class = owner_class
        self.reasons = set()
        self.alias_this = False
        self.alias_source = None
        self.owner_flow = None

    def mark(self, reason):
        self.reasons.add(reason)

    def public(self):
        data = {"id": self.id, "name": self.name, "kind": self.kind,
                "line": self.line, "col": self.col, "offset": self.offset,
                "scope": self.scope}
        if self.kind == "field":
            data["receiver"] = self.receiver or "this"
            data["field"] = self.field or self.name
        data["escaped"] = bool(self.reasons)
        return data


class _Scope:
    __slots__ = ("kind", "start", "end", "parent", "fn_key", "scope_out", "bindings")

    def __init__(self, kind, start, end, parent, fn_key, scope_out):
        self.kind = kind
        self.start = start
        self.end = end
        self.parent = parent
        self.fn_key = fn_key
        self.scope_out = scope_out
        self.bindings = defaultdict(list)


class _FunctionInfo:
    __slots__ = ("key", "node", "owner_class", "parent_key", "parent_scope", "scope",
                 "params", "flow", "pending_events")

    def __init__(self, key, node, owner_class, parent_key, parent_scope, scope):
        self.key = key
        self.node = node
        self.owner_class = owner_class
        self.parent_key = parent_key
        self.parent_scope = parent_scope
        self.scope = scope
        self.params = []
        self.flow = None
        self.pending_events = []


class _Flow:
    def __init__(self, builder, info):
        self.builder = builder
        self.info = info
        self.key = info.key
        self.language = builder.lang
        self.params = []
        self.fields_by_name = {}
        self.bindings_out = {}
        self.events = []
        self.sites = {}
        self.event_seq = 0
        self.capture_keys = set()
        self.all_fields_escaped_reason = None

    def add_binding(self, binding):
        if binding is not None:
            self.bindings_out[binding.id] = binding

    def field_binding(self, name, node=None, create=True):
        binding = self.fields_by_name.get(name)
        if binding is not None:
            return binding
        if not create:
            return None
        builder = self.builder
        line = col = 1
        offset = 0
        owner = self.info.owner_class
        typ = builder.p.types.get(owner) if owner else None
        if typ is not None:
            for fld in typ.fields:
                if fld.name == name:
                    line, col = fld.span.start_line, fld.span.start_col
                    offset = fld.span.start_offset or 0
                    break
        class_info = builder.classes.get(owner) if owner else None
        if (line, col) == (1, 1) and class_info:
            fdata = class_info["fields"].get(name)
            if fdata and fdata.get("name_node") is not None:
                fnode = fdata["name_node"]
                line, col = fnode.start_point.row + 1, fnode.start_point.column + 1
                offset = fnode.start_byte
            elif class_info.get("node") is not None:
                cnode = class_info["node"]
                line, col = cnode.start_point.row + 1, cnode.start_point.column + 1
                offset = cnode.start_byte
        if (line, col) == (1, 1) and node is not None:
            line, col = node.start_point.row + 1, node.start_point.column + 1
            offset = node.start_byte
        binding = _Binding(f"b:field:this:{name}", name, "field", line, col, offset, "fn",
                           receiver="this", field=name, visible_from=0,
                           owner_function=self.key, owner_class=owner)
        binding.owner_flow = self
        self.fields_by_name[name] = binding
        self.add_binding(binding)
        if self.all_fields_escaped_reason:
            binding.mark(self.all_fields_escaped_reason)
        return binding


class _FlowBuilder:
    def __init__(self, unit, root):
        self.unit = unit
        self.p = unit.p
        self.root = root
        self.lang = unit.p.language
        self.js = self.lang == "javascript"
        self.scope_by_node = {}
        self.node_binding = {}
        self.catch_params = {}
        self.loop_vars = {}
        self.fn_infos = []
        self.fn_by_key = {}
        self.flows = {}
        self.classes = {}
        self.bindings_owned = defaultdict(list)
        self.name_counts = defaultdict(int)
        self.global_scope = _Scope("global", root.start_byte, root.end_byte, None, None, "global")
        self.type_by_span = {}
        self.type_by_position = {}
        for name, typ in self.p.types.items():
            sp = typ.span
            self.type_by_span[(sp.start_offset, sp.end_offset)] = name
            self.type_by_position[(sp.start_line, sp.start_col)] = name
        self.known_short = set()
        self.methods_by_owner = defaultdict(set)
        for key in self.p.functions:
            short = key.rsplit(".", 1)[-1]
            self.known_short.add(short)
            if "." in key:
                self.methods_by_owner[key.rsplit(".", 1)[0]].add(short)
        self._walk_kids = unit._walk_kids

    # ------------------------------------------------------------------ ids
    def _next_id(self, kind, name, offset):
        key = (kind, name)
        count = self.name_counts[key]
        self.name_counts[key] = count + 1
        if count == 0:
            return f"b:{kind}:{name}"
        return f"b:{kind}:{name}@{offset}"

    def _nearest_fn_scope(self, scope):
        cur = scope
        while cur is not None and cur.kind != "fn":
            cur = cur.parent
        return cur or self.global_scope

    def _lookup(self, name, offset, scope, flow, *, csharp_field=True):
        cur = scope
        while cur is not None:
            matches = cur.bindings.get(name)
            if matches:
                visible = [b for b in matches if b.visible_from <= offset]
                if visible:
                    return visible[-1]
                # A lexical declaration later in this block shadows outer
                # names for static binding purposes; keep resolving outward so
                # we never bind to a declaration that is not yet in scope.
            cur = cur.parent
        if not self.js and csharp_field and flow is not None:
            return flow.fields_by_name.get(name)
        return None

    def _make_binding(self, scope, name_node, kind, visible_from, owner_fn, *,
                      receiver=None, field=None):
        offset = name_node.start_byte
        name = _text(name_node)
        if kind in ("local", "param"):
            bid = self._next_id(kind, name, offset)
        else:
            bid = f"b:{kind}:{name}@{offset}"
        binding = _Binding(bid, name, kind, name_node.start_point.row + 1,
                           name_node.start_point.column + 1, offset, scope.scope_out,
                           receiver=receiver, field=field, visible_from=visible_from,
                           owner_function=owner_fn,
                           owner_class=owner_fn and self._owner_of_fn(owner_fn))
        scope.bindings[name].append(binding)
        self.node_binding[name_node.id] = binding
        if owner_fn is not None:
            self.bindings_owned[owner_fn].append(binding)
        return binding

    def _owner_of_fn(self, fn_key):
        info = self.fn_by_key.get(fn_key)
        return info.owner_class if info is not None else None

    def _ensure_global_binding(self, name, node, scope, flow):
        existing = self._lookup(name, node.start_byte, scope, flow, csharp_field=False)
        if existing is not None:
            return existing
        binding = _Binding(self._next_id("global", name, node.start_byte), name, "global",
                           node.start_point.row + 1, node.start_point.column + 1,
                           node.start_byte, "fn", visible_from=flow.info.scope.start,
                           owner_function=flow.key)
        binding.mark("global")
        fn_scope = flow.info.scope
        fn_scope.bindings[name].append(binding)
        flow.add_binding(binding)
        return binding

    # -------------------------------------------------------------- pass one
    def collect(self):
        self._collect(self.root, self.global_scope, "", "", None, False)

    def _collect(self, node, scope, ns, owner, fn, in_field):
        if node is None:
            return
        if node.type == "comment" or node.is_missing:
            return
        if node.id in self.unit.scopes:
            self._enter_function(node, scope, ns, owner, fn)
            return
        if node.type in _TYPES:
            self._enter_type(node, scope, ns, owner, fn)
            return
        t = node.type
        if t in ("block", "statement_block", "switch_body"):
            block = _Scope("block", node.start_byte, node.end_byte, scope,
                           fn.key if fn else None, f"block:{node.start_byte}")
            self.scope_by_node[node.id] = block
            for child in self._walk_kids(node):
                self._collect(child, block, ns, owner, fn, False)
            return
        if t in _LOOPS:
            loop_scope = _Scope("loop", node.start_byte, node.end_byte, scope,
                                fn.key if fn else None, f"block:{node.start_byte}")
            self.scope_by_node[node.id] = loop_scope
            if fn is not None:
                if self.js and t == "for_in_statement":
                    self._declare_for_in(node, loop_scope, fn)
                elif (not self.js) and t == "foreach_statement":
                    self._declare_foreach(node, loop_scope, fn)
            for child in self._walk_kids(node):
                self._collect(child, loop_scope, ns, owner, fn, in_field)
            return
        if t == "catch_clause":
            catch_scope = _Scope("block", node.start_byte, node.end_byte, scope,
                                 fn.key if fn else None, f"block:{node.start_byte}")
            self.scope_by_node[node.id] = catch_scope
            params = []
            if fn is not None:
                if self.js:
                    pnode = _f(node, "parameter")
                    for ident in _identifiers(pnode) if pnode is not None and pnode.type != "identifier" else ([pnode] if pnode is not None else []):
                        if ident is not None:
                            binding = self._make_binding(catch_scope, ident, "local",
                                                         catch_scope.start, fn.key)
                            binding.mark("catch_parameter")
                            params.append((ident, binding))
                else:
                    decl = next((c for c in _kids(node) if c.type == "catch_declaration"), None)
                    name_node = _f(decl, "name") if decl is not None else None
                    if name_node is not None:
                        binding = self._make_binding(catch_scope, name_node, "local",
                                                     catch_scope.start, fn.key)
                        binding.mark("catch_parameter")
                        params.append((name_node, binding))
            if params:
                self.catch_params[node.id] = params
            for child in self._walk_kids(node):
                self._collect(child, catch_scope, ns, owner, fn, False)
            return
        if t == "variable_declarator":
            if fn is not None and not in_field:
                self._declare_declarator(node, scope, fn)
            for child in self._walk_kids(node):
                self._collect(child, scope, ns, owner, fn, False)
            return
        for child in self._walk_kids(node):
            self._collect(child, scope, ns, owner, fn, in_field)

    def _enter_type(self, node, scope, ns, owner, fn):
        computed = _join(owner or ns, self.unit._decl_name(node))
        owner_name = computed
        if owner_name not in self.p.types:
            span = self.unit._decl_span(node)
            owner_name = (self.type_by_span.get((span.start_offset, span.end_offset))
                          or self.type_by_position.get((span.start_line, span.start_col))
                          or computed)
        class_info = {"node": node, "owner": owner_name, "fields": {}}
        self.classes[owner_name] = class_info
        self._scan_class_fields(class_info, node)
        body = _f(node, "body")
        if body is not None:
            for child in self._walk_kids(body):
                is_field = child.type in {"field_declaration", "field_definition",
                                          "public_field_definition", "event_field_declaration"}
                self._collect(child, scope, ns, owner_name, fn, is_field)

    def _scan_class_fields(self, class_info, node):
        body = _f(node, "body")
        children = self._walk_kids(body) if body is not None else []
        fields = class_info["fields"]

        def add(name_node, value_node):
            if name_node is None:
                return
            name = _text(name_node)
            if name:
                fields[name] = {"name_node": name_node, "value_node": value_node}

        for child in children:
            t = child.type
            if self.js:
                if t in ("field_definition", "public_field_definition"):
                    add(_f(child, "property", "name"), _f(child, "value"))
                elif t == "property_declaration":
                    add(_f(child, "property", "name"), _f(child, "value"))
            else:
                if t in ("field_declaration", "event_field_declaration"):
                    for decl in children:
                        pass
                    for inner in _walk_descendants(child, "variable_declarator"):
                        add(_f(inner, "name"), _init(inner))
                elif t == "property_declaration":
                    add(_f(child, "name", "property"), _f(child, "value"))

    def _enter_function(self, node, scope, ns, owner, fn):
        key = self.unit.scopes.get(node.id)
        if key is None:
            return
        if key in self.fn_by_key:
            return
        if not self.unit.clean(node):
            return
        parent_key = fn.key if fn is not None else None
        owner_fn = "" if (self.js and fn is not None and node.type != "arrow_function") else owner
        fn_scope = _Scope("fn", node.start_byte, node.end_byte, scope, key, "fn")
        self.scope_by_node[node.id] = fn_scope
        info = _FunctionInfo(key, node, owner_fn or "", parent_key, scope, fn_scope)
        self.fn_infos.append(info)
        self.fn_by_key[key] = info
        # A named function declaration is also a lexical binding in its
        # enclosing function/block.
        if fn is not None and node.type in ("function_declaration", "generator_function_declaration",
                                            "local_function_statement"):
            name_node = _f(node, "name")
            if name_node is not None:
                target = self._nearest_fn_scope(scope) if self.js else scope
                binding = self._make_binding(target, name_node, "local", target.start, fn.key)
                binding.mark("function_value")
        # Parameters.
        for pnode in self._parameter_nodes(node):
            if self.js:
                idents = [pnode] if pnode.type == "identifier" else list(_identifiers(pnode))
                if pnode.type in ("assignment_pattern", "object_assignment_pattern"):
                    left = _f(pnode, "left") or _first_named(pnode)
                    idents = list(_identifiers(left)) if left is not None else []
                elif pnode.type in ("rest_pattern", "rest_element", "rest_parameter"):
                    idents = list(_identifiers(pnode))
            else:
                name_node = _f(pnode, "name")
                if name_node is None and pnode.type == "identifier":
                    name_node = pnode
                idents = [name_node] if name_node is not None else []
            for ident in idents:
                ident = ident if ident.type == "identifier" or ident.type == "shorthand_property_identifier_pattern" else ident
                binding = self._make_binding(fn_scope, ident, "param", fn_scope.start, key)
                info.params.append((ident, binding))
        # Body (no extra block scope at the function body top level).
        body = _f(node, "body")
        if body is None and node.type == "property_declaration":
            body = _f(node, "value")
        if body is not None:
            if body.type in ("block", "statement_block"):
                for child in self._walk_kids(body):
                    self._collect(child, fn_scope, ns, owner_fn, info, False)
            else:
                self._collect(body, fn_scope, ns, owner_fn, info, False)

    def _parameter_nodes(self, node):
        params_node = _f(node, "parameters")
        if params_node is not None:
            kids = _kids(params_node)
            if self.js:
                return kids
            return [c for c in kids if c.type == "parameter"] or kids
        single = _f(node, "parameter")
        return [single] if single is not None else []

    def _declare_for_in(self, node, loop_scope, fn):
        left = _f(node, "left")
        kind_node = _f(node, "kind")
        kind = _text(kind_node).strip() if kind_node is not None else ""
        if left is None or not kind:
            return
        target = self._nearest_fn_scope(loop_scope) if kind == "var" else loop_scope
        idents = [left] if left.type == "identifier" else list(_identifiers(left))
        bindings = []
        for ident in idents:
            b = self._make_binding(target, ident, "local",
                                   target.start if kind == "var" else ident.start_byte, fn.key)
            bindings.append((ident, b))
        if bindings:
            self.loop_vars[node.id] = (left, bindings, True)

    def _declare_foreach(self, node, loop_scope, fn):
        left = _f(node, "left")
        if left is None:
            return
        idents = [left] if left.type == "identifier" else list(_identifiers(left))
        bindings = []
        for ident in idents:
            b = self._make_binding(loop_scope, ident, "local", loop_scope.start, fn.key)
            b.mark("foreach_variable")
            bindings.append((ident, b))
        if bindings:
            self.loop_vars[node.id] = (left, bindings, True)

    def _declare_declarator(self, node, scope, fn):
        name_node = _f(node, "name")
        if name_node is None:
            return
        parent = node.parent
        if self.js:
            if parent is not None and parent.type == "lexical_declaration":
                kind = _text(_f(parent, "kind")).strip()
                if kind == "var":
                    target = self._nearest_fn_scope(scope)
                    hoisted = True
                else:
                    target = scope
                    hoisted = False
            elif parent is not None and parent.type == "variable_declaration":
                target = self._nearest_fn_scope(scope)
                hoisted = True
            else:
                target = scope
                hoisted = False
        else:
            target = scope
            hoisted = False
        idents = [name_node] if name_node.type == "identifier" else list(_identifiers(name_node))
        for ident in idents:
            visible = target.start if hoisted else ident.start_byte
            self._make_binding(target, ident, "local", visible, fn.key)

    # -------------------------------------------------------------- flows
    def build(self):
        self.collect()
        for info in self.fn_infos:
            info.flow = _Flow(self, info)
            self.flows[info.key] = info.flow
        for info in self.fn_infos:
            flow = info.flow
            for binding in self.bindings_owned.get(info.key, []):
                flow.add_binding(binding)
            for name_node, binding in info.params:
                flow.add_binding(binding)
                flow.params.append({"name": binding.name, "binding": binding.id,
                                    "line": name_node.start_point.row + 1,
                                    "col": name_node.start_point.column + 1,
                                    "offset": name_node.start_byte})
            self._prepare_fields(flow)
            self._param_events(flow)
            self._field_initializers(flow)
            self._walk_events(flow)
            self._build_sites(flow)
        self._captures()
        return self._serialize()

    def _prepare_fields(self, flow):
        info = flow.info
        owner = info.owner_class
        if not owner:
            return
        names = set(self.unit.field_names.get(owner, set()))
        typ = self.p.types.get(owner)
        if typ is not None:
            names.update(f.name for f in typ.fields)
        class_info = self.classes.get(owner)
        if class_info:
            names.update(class_info["fields"].keys())
        for name in sorted(names):
            flow.field_binding(name)

    def _field_initializers(self, flow):
        info = flow.info
        owner = info.owner_class
        class_info = self.classes.get(owner) if owner else None
        if not class_info:
            return
        for name, fdata in class_info["fields"].items():
            value_node = fdata.get("value_node")
            if value_node is None:
                continue
            name_node = fdata.get("name_node") or class_info["node"]
            binding = flow.field_binding(name, name_node)
            unknown = value_node.type in _FUNCTIONS
            refs = []
            if value_node.type not in _FUNCTIONS:
                self._collect_refs(value_node, "value", None, flow, None, refs)
                self._analyze_call(value_node, flow, None)
            ev = self._make_event(flow, binding, "field_init", name_node,
                                  _init_end(name_node, value_node), "=", name,
                                  _text(value_node).strip(), [], False, False,
                                  unknown, refs)
            flow.events.append(ev)

    def _param_events(self, flow):
        for name_node, binding in flow.info.params:
            ev = self._make_event(flow, binding, "param", name_node, name_node.end_byte,
                                  "=", _text(name_node).strip(), "", (), False, False,
                                  False, [])
            flow.events.append(ev)

    def _event_id(self, flow, offset, kind, binding):
        return f"ev:{offset}:{kind}:{binding.id if binding is not None else 'unknown'}"

    def _make_event(self, flow, binding, kind, node, end_offset, op, target, rhs_text,
                    guards, loop, try_, unknown, refs, *, node_override=None):
        line = node.start_point.row + 1
        col = node.start_point.column + 1
        offset = node.start_byte
        ev_id = self._event_id(flow, offset, kind, binding)
        if any(e.get("id") == ev_id for e in flow.events[-6:]):
            flow.event_seq += 1
            ev_id = f"{ev_id}:{flow.event_seq}"
        return {
            "id": ev_id, "binding": binding.id if binding is not None else None,
            "name": binding.name if binding is not None else target,
            "kind": kind, "line": line, "col": col, "offset": offset,
            "end_offset": max(offset, int(end_offset if end_offset is not None else offset)),
            "op": op, "target": target, "rhs_text": rhs_text,
            "guards": [dict(g) for g in guards], "loop": bool(loop), "try": bool(try_),
            "unknown": bool(unknown), "refs": refs,
        }

    # --------------------------------------------------------- ref collection
    def _make_ref(self, node, binding, name, display, role, arg_index):
        return {"name": name or "", "display": display or "", "binding": binding.id if binding else None,
                "offset": node.start_byte, "line": node.start_point.row + 1,
                "col": node.start_point.column + 1, "role": role, "arg_index": arg_index}

    def _resolve_identifier(self, node, flow, scope, *, csharp_field=True):
        if node is None:
            return None
        name = _text(node)
        if name in ("this", "self", "base", "super") or name in _KEYWORDS:
            return None
        if scope is None:
            if not self.js and flow is not None:
                binding = flow.fields_by_name.get(name)
                if binding is not None:
                    flow.add_binding(binding)
                return binding
            return None
        binding = self._lookup(name, node.start_byte, scope, flow, csharp_field=csharp_field)
        if binding is not None and flow is not None:
            flow.add_binding(binding)
        return binding

    def _resolve_member(self, node, flow, scope, writing=False, create_field=True):
        parts = _member_parts(node)
        if parts is None:
            return {"binding": None, "name": "", "receiver": "", "display": _text(node).strip(),
                    "root_binding": None, "known_this_field": False}
        base, name, name_node, _name_text = parts
        display = _text(node).strip()
        binding = None
        receiver = ""
        root_binding = None
        known_this_field = False
        base_text = _text(base).strip() if base is not None else ""
        is_this = base is not None and (base.type in ("this", "this_expression") or
                                        base_text in ("this", "self") or base_text == "this")
        if is_this:
            receiver = "this"
            if name:
                if create_field or name in flow.fields_by_name:
                    binding = flow.field_binding(name, node)
                    known_this_field = True
        else:
            if base is not None and base.type == "identifier":
                root_binding = self._resolve_identifier(base, flow, scope)
            elif base is not None:
                root_binding = self._root_binding(base, flow, scope)
                if writing:
                    self._mark_chain_fields_escaped(base, flow, "nested_field_write")
            receiver = _text(base).strip() if base is not None else ""
            if root_binding is not None:
                flow.add_binding(root_binding)
                root_binding.mark("unknown_receiver")
                if writing:
                    self._escape_receiver_write(root_binding, flow, name)
                if root_binding.kind == "field" and writing:
                    self._mark_field_binding_escaped(root_binding, "nested_field_write")
                if root_binding.alias_this and writing:
                    self._mark_all_fields_escaped(flow, "alias_this")
        return {"binding": binding, "name": name or "", "receiver": receiver,
                "display": display, "root_binding": root_binding,
                "known_this_field": known_this_field}

    def _root_binding(self, node, flow, scope):
        cur = node
        seen = 0
        while cur is not None and seen < 64:
            seen += 1
            if cur.type == "identifier":
                return self._resolve_identifier(cur, flow, scope)
            if cur.type in _MEMBERS:
                parts = _member_parts(cur)
                if parts is None or parts[0] is None:
                    return None
                base = parts[0]
                if _text(base).strip() in ("this", "self", "base") or base.type in ("this", "this_expression"):
                    return None
                cur = base
                continue
            if cur.type in _CALLS:
                cur = _call_callee(cur)
                continue
            kids = _kids(cur)
            if not kids:
                return None
            cur = kids[0]
        return None

    def _mark_chain_fields_escaped(self, node, flow, reason):
        cur = node
        seen = 0
        while cur is not None and seen < 64:
            seen += 1
            if cur.type in _MEMBERS:
                parts = _member_parts(cur)
                if parts is None:
                    return
                base, name, _n, _t = parts
                base_text = _text(base).strip() if base is not None else ""
                if base is not None and (base.type in ("this", "this_expression") or base_text in ("this", "self")):
                    if name:
                        self._mark_field_escaped(flow, name, reason)
                    return
                cur = base
                continue
            return

    def _escape_receiver_write(self, binding, flow, member_name):
        if binding.alias_this:
            self._mark_all_fields_escaped(flow, "alias_this")
        source = binding.alias_source
        if source is not None:
            source.mark("alias_receiver")
            if source.kind == "field":
                self._mark_field_binding_escaped(source, "alias_receiver")
            elif source.alias_this:
                self._mark_all_fields_escaped(flow, "alias_this")

    def _mark_field_binding_escaped(self, binding, reason):
        if binding is None:
            return
        binding.mark(reason)
        if binding.kind == "field" and binding.owner_flow is not None:
            self._mark_field_escaped(binding.owner_flow, binding.name, reason)

    def _mark_field_escaped(self, flow, name, reason):
        targets = [flow] + self._shared_this_ancestors(flow.info)
        node = flow.info.node
        for target in targets:
            binding = target.field_binding(name, node)
            binding.mark(reason)
            if target.all_fields_escaped_reason is None and False:
                pass

    def _mark_all_fields_escaped(self, flow, reason):
        targets = [flow] + self._shared_this_ancestors(flow.info)
        for target in targets:
            if target.all_fields_escaped_reason is None:
                target.all_fields_escaped_reason = reason
            for name in list(target.fields_by_name):
                target.fields_by_name[name].mark(reason)

    def _shared_this_ancestors(self, info):
        """Ancestor function flows whose ``this`` is the same object."""
        out = []
        cur = self.flows.get(info.parent_key) if info.parent_key else None
        if cur is None:
            return out
        if self.js:
            if info.node.type != "arrow_function":
                return out
            while cur is not None:
                out.append(cur)
                if cur.info.node.type != "arrow_function":
                    break
                cur = self.flows.get(cur.info.parent_key) if cur.info.parent_key else None
        else:
            while cur is not None:
                if cur.info.owner_class == info.owner_class:
                    out.append(cur)
                cur = self.flows.get(cur.info.parent_key) if cur.info.parent_key else None
        return out

    def _collect_refs(self, node, role, arg_index, flow, scope, out):
        if node is None or flow is None:
            return
        depth = getattr(self, "_ref_depth", 0)
        if depth >= 160:
            return
        self._ref_depth = depth + 1
        try:
            self._collect_refs_inner(node, role, arg_index, flow, scope, out)
        finally:
            self._ref_depth = depth

    def _collect_refs_inner(self, node, role, arg_index, flow, scope, out):
        if node is None or flow is None:
            return
        t = node.type
        if t == "comment":
            return
        if t in _FUNCTIONS:
            return
        if t == "identifier":
            name = _text(node)
            if name in ("this", "self", "base", "super") or name in _KEYWORDS:
                return
            binding = self._resolve_identifier(node, flow, scope)
            out.append(self._make_ref(node, binding, name, name, role, arg_index))
            return
        if t == "generic_name":
            name = _text(_first_named(node) or node)
            binding = self._resolve_identifier(_first_named(node) or node, flow, scope) if _first_named(node) else None
            out.append(self._make_ref(node, binding, name, _text(node), role, arg_index))
            return
        if t in ("this", "this_expression", "base", "super", "predefined_type",
                 "number", "integer_literal", "real_literal", "string", "string_literal",
                 "character_literal", "boolean_literal", "true", "false", "null",
                 "undefined", "null_literal", "verbatim_string_literal", "raw_string_literal",
                 "interpolated_string_expression", "template_string"):
            return
        if t in _MEMBERS:
            if t == "subscript_expression":
                base = _f(node, "object")
                index = _f(node, "index")
                self._collect_refs(base, role, arg_index, flow, scope, out)
                self._collect_refs(index, role, arg_index, flow, scope, out)
                return
            info = self._resolve_member(node, flow, scope, writing=False,
                                        create_field=(role != "callee"))
            out.append(self._make_ref(node, info["binding"], info["name"],
                                      info["display"], role, arg_index))
            return
        if t in _CALLS:
            callee = _call_callee(node)
            if callee is not None:
                self._collect_refs(callee, "callee", arg_index, flow, scope, out)
            args = _call_args(node)
            for idx, arg in enumerate(args):
                expr = _arg_expr(arg)
                pass_index = arg_index if arg_index is not None else idx
                self._collect_refs(expr, "argument", pass_index, flow, scope, out)
            return
        if t == "argument":
            self._collect_refs(_arg_expr(node), role, arg_index, flow, scope, out)
            return
        if t == "pair":
            val = _f(node, "value")
            if val is None:
                kids = _kids(node)
                val = kids[-1] if kids else None
            self._collect_refs(val, role, arg_index, flow, scope, out)
            return
        if t in ("assignment_expression", "augmented_assignment_expression"):
            self._collect_refs(_f(node, "right"), role, arg_index, flow, scope, out)
            return
        if t in ("update_expression", "prefix_unary_expression", "postfix_unary_expression"):
            self._collect_refs(_first_named(node), role, arg_index, flow, scope, out)
            return
        # Generic expression container: recurse in source order, skipping
        # type/name-only fields (casts, generics, object initializer keys).
        for i, child in enumerate(node.children):
            if not child.is_named or child.type == "comment":
                continue
            field = node.field_name_for_child(i)
            if field in ("type", "returns", "type_arguments", "constraint", "name", "property",
                         "key", "alias", "target") and t not in ("binary_expression",
                                                                  "ternary_expression",
                                                                  "conditional_expression"):
                continue
            self._collect_refs(child, role, arg_index, flow, scope, out)

    def _expr_root_bindings(self, node, flow, scope):
        """Yield (node, binding) for identifiers/members that can escape."""
        if node is None:
            return
        stack = [node]
        steps = 0
        while stack and steps < 4096:
            steps += 1
            cur = stack.pop()
            if cur is None or cur.type == "comment" or cur.type in _FUNCTIONS:
                continue
            t = cur.type
            if t == "identifier":
                binding = self._resolve_identifier(cur, flow, scope)
                if binding is not None:
                    yield cur, binding
                continue
            if t in _MEMBERS:
                if t == "subscript_expression":
                    base = _f(cur, "object")
                    index = _f(cur, "index")
                    if index is not None:
                        stack.append(index)
                    if base is not None:
                        stack.append(base)
                    continue
                info = self._resolve_member(cur, flow, scope, writing=False)
                if info["binding"] is not None and info["known_this_field"]:
                    yield cur, info["binding"]
                elif info["root_binding"] is not None:
                    yield cur, info["root_binding"]
                continue
            if t in ("this", "this_expression"):
                yield cur, None
                continue
            if t == "pair":
                val = _f(cur, "value") or (_kids(cur)[-1] if _kids(cur) else None)
                if val is not None:
                    stack.append(val)
                continue
            if t in _CALLS:
                continue
            kids = _kids(cur)
            for child in reversed(kids):
                stack.append(child)

    # ----------------------------------------------------------- call escapes
    def _callee_name(self, callee_node):
        if callee_node is None:
            return None, None
        if callee_node.type == "identifier":
            return _text(callee_node), None
        if callee_node.type in _MEMBERS:
            parts = _member_parts(callee_node)
            if parts is not None:
                base, name, _n, _t = parts
                return name, base
        return _text(callee_node), None

    def _callee_is_known(self, callee_node, flow, scope):
        if callee_node is None:
            return False
        if callee_node.type == "identifier":
            binding = self._resolve_identifier(callee_node, flow, scope)
            if binding is not None:
                if "function_value" in getattr(binding, "reasons", ()):
                    return True
                return binding.kind not in ("local", "param")
            return _text(callee_node) in self.known_short
        if callee_node.type in _MEMBERS:
            parts = _member_parts(callee_node)
            if parts is None:
                return False
            base, name, _n, _t = parts
            if base is None:
                return False
            base_text = _text(base).strip()
            if base.type in ("this", "this_expression") or base_text in ("this", "self"):
                owner = flow.info.owner_class
                if owner and name in self.methods_by_owner.get(owner, set()):
                    return True
                return name in self.known_short
            root = _leftmost_identifier(base)
            root_name = _text(root) if root is not None else base_text
            root_text = root_name.split(".")[0]
            if root_text in _STATIC_ROOTS:
                return True
            if (root is not None and self._resolve_identifier(root, flow, scope) is None
                    and root_text in self.known_short):
                return True
            return False
        return False

    def _binding_scalar(self, binding, flow, before_offset):
        if binding is None:
            return False
        events = [e for e in flow.events
                  if e.get("binding") == binding.id and e.get("offset", 0) < before_offset
                  and e.get("kind") not in ("capture", "field_init")]
        if not events:
            return binding.kind not in ("param", "global") and False
        for ev in events:
            if ev["kind"] == "param":
                return False
            text = (ev.get("rhs_text") or "").strip()
            if not text:
                return False
            if not _is_scalar_text(text):
                return False
        return True

    def _analyze_call(self, node, flow, scope):
        if node is None or flow is None:
            return
        call = node if node.type in _CALLS else None
        if call is None:
            return
        callee = _call_callee(call)
        args = _call_args(call)
        known = self._callee_is_known(callee, flow, scope)
        if known:
            return
        # Calling through a local/parameter callback taints that callback.
        callback_callee = False
        if callee is not None and callee.type == "identifier":
            cb = self._resolve_identifier(callee, flow, scope)
            if cb is not None and cb.kind in ("local", "param"):
                cb.mark("unknown_callback")
                callback_callee = True
        if callee is not None and callee.type in _MEMBERS:
            parts = _member_parts(callee)
            if parts is not None and parts[0] is not None:
                base = parts[0]
                base_text = _text(base).strip()
                if base.type in ("this", "this_expression") or base_text in ("this", "self"):
                    if not known:
                        self._mark_all_fields_escaped(flow, "unknown_method_call")
                else:
                    root = self._root_binding(base, flow, scope)
                    if root is not None:
                        root.mark("unknown_receiver")
                        if root.alias_this:
                            self._mark_all_fields_escaped(flow, "alias_this")
                    elif _leftmost_identifier(base) is None:
                        pass
        if not callback_callee:
            # An unresolved callee or unknown receiver does not by itself
            # mean value arguments escape; only calls through a known
            # callback binding propagate argument taint.
            return
        for arg in args:
            expr = _arg_expr(arg)
            if expr is None:
                continue
            if expr.type in _FUNCTIONS:
                continue
            for anode, binding in self._expr_root_bindings(expr, flow, scope):
                if anode.type in ("this", "this_expression"):
                    self._mark_all_fields_escaped(flow, "unknown_call_arg")
                    continue
                if binding is None:
                    continue
                if binding.kind == "field":
                    self._mark_field_binding_escaped(binding, "unknown_call_arg")
                elif binding.kind in ("local", "param"):
                    if not self._binding_scalar(binding, flow, call.start_byte):
                        binding.mark("unknown_call_arg")
                        if binding.alias_this:
                            self._mark_all_fields_escaped(flow, "alias_this")
                else:
                    binding.mark("unknown_call_arg")

    # ------------------------------------------------------------- event walk
    def _walk_events(self, flow):
        info = flow.info
        body = _f(info.node, "body")
        if body is None and info.node.type == "property_declaration":
            body = _f(info.node, "value")
        if body is None:
            return
        if body.type in ("block", "statement_block"):
            self._walk_sequence(flow, body, (), False, False, False, info.scope)
        else:
            self._walk_node(flow, body, (), False, False, False, info.scope)

    def _walk_sequence(self, flow, node, guards, loop, try_, uncertain, scope):
        pending = []
        for child in self._walk_kids(node):
            self._walk_node(flow, child, guards + tuple(pending), loop, try_, uncertain, scope)
            _exits, fall = self.unit._exit_details(child)
            if fall:
                pending.extend(fall)

    def _walk_node(self, flow, node, guards, loop, try_, uncertain, scope):
        depth = getattr(self, "_walk_depth", 0)
        if depth >= 350:
            return
        self._walk_depth = depth + 1
        try:
            self._walk_node_inner(flow, node, guards, loop, try_, uncertain, scope)
        finally:
            self._walk_depth = depth

    def _walk_node_inner(self, flow, node, guards, loop, try_, uncertain, scope):
        if node is None or node.type == "comment" or node.is_missing:
            return
        t = node.type
        if node.id in self.unit.scopes and node.id != flow.info.node.id:
            return  # nested functions/lambdas own flow; writes become capture events
        if t in _TYPES:
            return
        if t in ("block", "statement_block", "switch_body"):
            inner = self.scope_by_node.get(node.id, scope)
            self._walk_sequence(flow, node, guards, loop, try_, uncertain, inner)
            return
        if t in ("program", "compilation_unit", "else_clause", "global_statement"):
            self._walk_sequence(flow, node, guards, loop, try_, uncertain, scope)
            return
        if t == "corresponding_field":
            return
        if t == "binary_expression" and _op_text(node) in {"&&", "||"}:
            left, right = _f(node, "left"), _f(node, "right")
            if left is not None and right is not None and self.unit.clean(left):
                self._walk_node(flow, left, guards, loop, try_, uncertain, scope)
                detail = self.unit._detail(left, _op_text(node) == "&&")
                self._walk_node(flow, right, guards + (detail,), loop, try_, uncertain, scope)
                return
        if t in _COND:
            test = _f(node, "condition")
            if test is None or not self.unit.clean(test):
                return
            self._walk_node(flow, test, guards, loop, try_, uncertain, scope)
            for field, taken in (("consequence", True), ("alternative", False)):
                child = _f(node, field)
                if child is not None:
                    try:
                        detail = self.unit._detail(test, taken)
                    except Exception:
                        detail = {"text": _text(test), "taken": taken,
                                  "line": test.start_point.row + 1}
                    self._walk_node(flow, child, guards + (detail,), loop, try_, uncertain, scope)
            return
        if t in _LOOPS:
            inner = self.scope_by_node.get(node.id, scope)
            self._walk_loop(flow, node, guards, loop, try_, uncertain, inner)
            return
        if t == "try_statement":
            for child in self._walk_kids(node):
                self._walk_node(flow, child, guards, loop, True, uncertain, scope)
            return
        if t == "catch_clause":
            inner = self.scope_by_node.get(node.id, scope)
            for pnode, binding in self.catch_params.get(node.id, ()):
                ev = self._make_event(flow, binding, "init", pnode, pnode.end_byte,
                                      "=", binding.name, "", guards, loop, try_,
                                      True, [])
                flow.events.append(ev)
            for child in self._walk_kids(node):
                self._walk_node(flow, child, guards, loop, True, uncertain, inner)
            return
        if t == "switch_statement":
            cond = _f(node, "condition")
            if cond is not None:
                self._walk_node(flow, cond, guards, loop, try_, uncertain, scope)
            body = _f(node, "body")
            if body is not None:
                self._walk_node(flow, body, guards, loop, try_, True, scope)
            else:
                for child in self._walk_kids(node):
                    if child is not cond:
                        self._walk_node(flow, child, guards, loop, try_, True, scope)
            return
        if t == "variable_declarator":
            if node.parent is not None and node.parent.parent is not None and \
                    node.parent.parent.type in ("field_declaration",):
                return
            self._emit_declarator_event(flow, node, guards, loop, try_, uncertain, scope)
            value = _init(node)
            if value is not None:
                self._walk_node(flow, value, guards, loop, try_, uncertain, scope)
            return
        if t in ("assignment_expression", "augmented_assignment_expression"):
            self._emit_assignment_event(flow, node, guards, loop, try_, uncertain, scope)
            right = _f(node, "right")
            if right is not None:
                self._walk_node(flow, right, guards, loop, try_, uncertain, scope)
            return
        if t in ("update_expression", "prefix_unary_expression", "postfix_unary_expression"):
            op = _text(node)
            if "++" in op or "--" in op:
                self._emit_update_event(flow, node, guards, loop, try_, uncertain, scope)
            return
        if t in ("lexical_declaration", "variable_declaration", "local_declaration_statement"):
            for child in self._walk_kids(node):
                self._walk_node(flow, child, guards, loop, try_, uncertain, scope)
            return
        # Generic statement/expression recursion.
        for child in self._walk_kids(node):
            self._walk_node(flow, child, guards, loop, try_, uncertain, scope)

    def _walk_loop(self, flow, node, guards, loop, try_, uncertain, scope):
        t = node.type
        if t == "for_statement":
            init = _f(node, "initializer")
            if init is not None:
                self._walk_node(flow, init, guards, loop, try_, uncertain, scope)
            for field in ("condition", "update", "body"):
                child = _f(node, field)
                if child is not None:
                    self._walk_node(flow, child, guards, True, try_, uncertain, scope)
            return
        if t == "for_in_statement":
            self._emit_loop_var_event(flow, node, guards, try_, uncertain, scope, True)
            right = _f(node, "right")
            if right is not None:
                self._walk_node(flow, right, guards, loop, try_, uncertain, scope)
            body = _f(node, "body")
            if body is not None:
                self._walk_node(flow, body, guards, True, try_, uncertain, scope)
            return
        if t == "foreach_statement":
            self._emit_loop_var_event(flow, node, guards, try_, uncertain, scope, True)
            right = _f(node, "right")
            if right is not None:
                self._walk_node(flow, right, guards, loop, try_, uncertain, scope)
            body = _f(node, "body")
            if body is not None:
                self._walk_node(flow, body, guards, True, try_, uncertain, scope)
            return
        # while / do
        for field in ("condition", "body"):
            child = _f(node, field)
            if child is not None:
                self._walk_node(flow, child, guards, True, try_, uncertain, scope)

    def _emit_loop_var_event(self, flow, node, guards, try_, uncertain, scope, loop):
        desc = self.loop_vars.get(node.id)
        if desc is not None:
            left, bindings, is_decl = desc
            for ident, binding in bindings:
                ev = self._make_event(flow, binding, "init", ident, ident.end_byte,
                                      "=", _text(ident).strip(), "", guards, loop,
                                      try_, True, [])
                flow.events.append(ev)
            return
        # JS for-of without a declaration: assignment to an existing binding.
        left = _f(node, "left")
        if left is not None and left.type == "identifier":
            binding = self._resolve_identifier(left, flow, scope)
            if binding is None:
                binding = self._ensure_global_binding(_text(left), left, scope, flow)
            if binding is not None:
                ev = self._make_event(flow, binding, "assign", left, left.end_byte,
                                      "=", _text(left).strip(), "", guards, loop,
                                      try_, True, [])
                flow.events.append(ev)

    def _declarator_bindings(self, flow, declarator):
        name_node = _f(declarator, "name")
        if name_node is None:
            return []
        if name_node.type == "identifier":
            binding = self.node_binding.get(name_node.id)
            if binding is None:
                binding = self._resolve_identifier(name_node, flow, flow.info.scope)
            return [(name_node, binding, False)]
        out = []
        for ident in _identifiers(name_node):
            binding = self.node_binding.get(ident.id)
            if binding is None:
                binding = self._resolve_identifier(ident, flow, flow.info.scope)
            out.append((ident, binding, True))
        return out

    def _emit_declarator_event(self, flow, node, guards, loop, try_, uncertain, scope):
        value = _init(node)
        if value is None:
            # for-of / foreach declarations are handled by the loop walker.
            return
        for ident, binding, is_pattern in self._declarator_bindings(flow, node):
            if binding is None:
                continue
            rhs_text = _text(value).strip()
            refs = []
            self._collect_refs(value, "value", None, flow, scope, refs)
            target = _text(ident).strip()
            unknown = bool(is_pattern or uncertain or value.type in _FUNCTIONS
                           or binding.kind == "global")
            ev = self._make_event(flow, binding, "init", ident,
                                  value.end_byte if not is_pattern else ident.end_byte,
                                  "=", target, rhs_text, guards, loop, try_, unknown, refs)
            self._record_alias(flow, binding, value, scope, ev)
            flow.events.append(ev)

    def _emit_assignment_event(self, flow, node, guards, loop, try_, uncertain, scope):
        left = _f(node, "left")
        right = _f(node, "right")
        if left is None:
            return
        op = _op_text(node) or "="
        if not op:
            op = "="
        kind = "assign" if op == "=" else "update"
        rhs_text = _text(right).strip() if right is not None else ""
        if left.type in ("object_pattern", "array_pattern"):
            refs = []
            if right is not None:
                self._collect_refs(right, "value", None, flow, scope, refs)
            for ident in _identifiers(left):
                binding = self._resolve_identifier(ident, flow, scope)
                if binding is None and ident.type == "shorthand_property_identifier_pattern":
                    binding = self._resolve_identifier(ident, flow, scope)
                if binding is None:
                    continue
                ev = self._make_event(flow, binding, kind, ident, ident.end_byte, op,
                                      _text(ident).strip(), rhs_text, guards, loop,
                                      try_, True, list(refs))
                flow.events.append(ev)
            return
        if left.type == "identifier":
            binding = self._resolve_identifier(left, flow, scope)
            if binding is None:
                binding = self._ensure_global_binding(_text(left), left, scope, flow)
            if binding is None:
                return
            refs = []
            if kind == "update":
                target_ref = self._make_ref(left, binding, binding.name, _text(left).strip(),
                                            "target", None)
                refs.append(target_ref)
            if right is not None:
                self._collect_refs(right, "value", None, flow, scope, refs)
            target = _text(left).strip()
            unknown = bool(uncertain or binding.kind == "global") or \
                (right is not None and right.type in _FUNCTIONS)
            ev = self._make_event(flow, binding, kind, left,
                                  right.end_byte if right is not None else left.end_byte,
                                  op, target, rhs_text, guards, loop, try_, unknown, refs)
            if right is not None:
                self._record_alias(flow, binding, right, scope, ev)
            flow.events.append(ev)
            return
        if left.type in _MEMBERS:
            info = self._resolve_member(left, flow, scope, writing=True)
            binding = info["binding"]
            refs = []
            target = _text(left).strip()
            if kind == "update":
                refs.append(self._make_ref(left, binding, info["name"], target, "target", None))
            if right is not None:
                self._collect_refs(right, "value", None, flow, scope, refs)
            unknown = bool(uncertain or binding is None or (right is not None and right.type in _FUNCTIONS))
            ev = self._make_event(flow, binding, kind, left,
                                  right.end_byte if right is not None else left.end_byte,
                                  op, target, rhs_text, guards, loop, try_, unknown, refs)
            if binding is not None and right is not None:
                self._record_alias(flow, binding, right, scope, ev)
            flow.events.append(ev)
            return

    def _emit_update_event(self, flow, node, guards, loop, try_, uncertain, scope):
        target_node = _first_named(node)
        if target_node is None:
            return
        op = "++" if "++" in _text(node) else "--"
        if target_node.type == "identifier":
            binding = self._resolve_identifier(target_node, flow, scope)
            if binding is None:
                binding = self._ensure_global_binding(_text(target_node), target_node, scope, flow)
            if binding is None:
                return
            ref = self._make_ref(target_node, binding, binding.name,
                                 _text(target_node).strip(), "target", None)
            ev = self._make_event(flow, binding, "update", target_node, target_node.end_byte,
                                  op, _text(target_node).strip(), "", guards, loop, try_,
                                  bool(uncertain or binding.kind == "global"), [ref])
            flow.events.append(ev)
            return
        if target_node.type in _MEMBERS:
            info = self._resolve_member(target_node, flow, scope, writing=True)
            binding = info["binding"]
            ref = self._make_ref(target_node, binding, info["name"],
                                 _text(target_node).strip(), "target", None)
            ev = self._make_event(flow, binding, "update", target_node, target_node.end_byte,
                                  op, _text(target_node).strip(), "", guards, loop, try_,
                                  bool(uncertain or binding is None), [ref])
            flow.events.append(ev)

    def _record_alias(self, flow, binding, rhs_node, scope, event):
        if rhs_node is None or binding is None:
            return
        text = _text(rhs_node).strip()
        if rhs_node.type in ("this", "this_expression") or text in ("this", "self"):
            binding.alias_this = True
            binding.mark("alias_this")
            return
        if rhs_node.type in _FUNCTIONS:
            binding.mark("function_value")
            return
        if rhs_node.type == "identifier":
            source = self._resolve_identifier(rhs_node, flow, scope)
            if source is not None and source is not binding:
                binding.alias_source = source
            return
        if rhs_node.type in _MEMBERS:
            info = self._resolve_member(rhs_node, flow, scope, writing=False)
            source = info["binding"] or info["root_binding"]
            if source is not None and source is not binding:
                binding.alias_source = source

    # ------------------------------------------------------------ site facts
    def _scope_at(self, node, info):
        cur = node
        seen = 0
        while cur is not None and seen < 128:
            seen += 1
            scope = self.scope_by_node.get(cur.id)
            if scope is not None:
                return scope
            if cur.id == info.node.id:
                break
            cur = cur.parent
        return info.scope

    def _function_node_index(self, info):
        index = defaultdict(list)
        stack = [info.node]
        while stack:
            n = stack.pop()
            index[(n.start_byte, n.end_byte)].append(n)
            for child in self._walk_kids(n):
                if child.id in self.unit.scopes and child.id != info.node.id:
                    continue
                stack.append(child)
        return index

    def _choose_site_node(self, candidates, category):
        allowed = {
            "branch": _COND,
            "call": _CALLS,
        }.get(category)
        if allowed is not None:
            for n in candidates:
                if n.type in allowed:
                    return n
        for n in candidates:
            if n.type in _MEMBERS or n.type == "identifier" or n.type.endswith("_pattern") \
                    or n.type.endswith("_identifier_pattern"):
                return n
        return candidates[0] if candidates else None

    def _site_flags(self, node, info):
        loop = False
        try_ = False
        cur = node
        seen = 0
        while cur is not None and seen < 128:
            seen += 1
            if cur.type in _LOOPS:
                loop = True
            if cur.type == "try_statement":
                try_ = True
            if cur.id == info.node.id:
                break
            cur = cur.parent
        return loop, try_

    def _site_guards(self, site):
        raw = site.get("guard_details")
        guards = []
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, dict) and item.get("text"):
                    guards.append({"text": str(item.get("text")), "taken": bool(item.get("taken", True)),
                                   "line": int(item.get("line") or site.get("line") or 1)})
        elif site.get("guards"):
            for text in site.get("guards") or []:
                text = str(text)
                taken = True
                if text.startswith("!(") and text.endswith(")"):
                    text = text[2:-1]
                    taken = False
                guards.append({"text": text, "taken": taken,
                               "line": int(site.get("line") or 1)})
        return guards

    def _build_sites(self, flow):
        info = flow.info
        meta = (self.unit.meta.get(info.key) or {}).get("sites") or []
        if not meta:
            return
        # During on-demand evidence extraction the declaration pass already
        # has the exact syntax node. Avoid rebuilding an index of every token.
        nodes = self.unit.flow_nodes
        node_index = None if nodes is not None else self._function_node_index(info)
        for site in meta:
            category = site.get("category")
            line = int(site.get("line") or 1)
            col = int(site.get("col") or 1)
            key = f"{line}:{col}:{category}"
            if key in flow.sites:
                continue
            if nodes is not None:
                node = nodes[id(site)]
            else:
                span = site.get("span") or {}
                candidates = node_index.get((span.get("start_offset"), span.get("end_offset")), [])
                node = self._choose_site_node(candidates, category)
            guards = self._site_guards(site)
            loop, try_ = self._site_flags(node, info) if node is not None else (False, False)
            scope = self._scope_at(node, info) if node is not None else info.scope
            result = {"category": category, "line": line, "col": col, "guards": guards,
                      "loop": loop, "try": try_, "target": {"binding": None, "display": ""},
                      "refs": []}
            if node is not None:
                self._fill_site(flow, result, site, node, scope)
            else:
                result["target"]["display"] = str(site.get("display") or site.get("callee_expr")
                                                  or site.get("test") or "")
            flow.sites[key] = result

    def _fill_site(self, flow, result, site, node, scope):
        category = result["category"]
        if category == "branch":
            test = _f(node, "condition")
            display = str(site.get("test") or (_text(test).strip() if test is not None else ""))
            refs = []
            if test is not None:
                self._collect_refs(test, "condition", None, flow, scope, refs)
            result["target"] = {"binding": None, "display": display}
            result["refs"] = refs
            return
        if category == "call":
            callee = _call_callee(node)
            display = str(site.get("callee_expr") or (_text(callee).strip() if callee is not None else ""))
            binding = None
            if callee is not None:
                if callee.type == "identifier":
                    binding = self._resolve_identifier(callee, flow, scope)
                elif callee.type in _MEMBERS:
                    binding = self._resolve_member(callee, flow, scope, writing=False,
                                                   create_field=False)["binding"]
            refs = []
            if callee is not None:
                self._collect_refs(callee, "callee", None, flow, scope, refs)
            args = _call_args(node)
            for idx, arg in enumerate(args):
                self._collect_refs(_arg_expr(arg), "argument", idx, flow, scope, refs)
            self._analyze_call(node, flow, scope)
            result["target"] = {"binding": binding.id if binding is not None else None,
                                "display": display}
            result["refs"] = refs
            return
        # write / read member or identifier access
        display = str(site.get("display") or _text(node).strip())
        binding = None
        name = ""
        if node.type == "identifier" or node.type.endswith("_pattern") or \
                node.type.endswith("_identifier_pattern"):
            if node.type == "identifier":
                binding = self._resolve_identifier(node, flow, scope)
                name = _text(node)
            elif category == "read" and site.get("field"):
                name = str(site.get("field"))
                receiver = str(site.get("receiver") or "")
                if receiver in ("this", "self"):
                    binding = flow.field_binding(name, node)
                else:
                    root = self._resolve_identifier_named(receiver, node, flow, scope)
                    if root is not None:
                        root.mark("unknown_receiver")
        elif node.type in _MEMBERS:
            info = self._resolve_member(node, flow, scope, writing=(category == "write"))
            binding = info["binding"]
            name = info["name"]
        elif category == "read" and site.get("field"):
            name = str(site.get("field"))
            receiver = str(site.get("receiver") or "")
            if receiver in ("this", "self"):
                binding = flow.field_binding(name, node)
        if category == "write" and node.type in _MEMBERS:
            # ensure receiver alias/unknown writes were processed with writing=True
            self._resolve_member(node, flow, scope, writing=True)
        target = {"binding": binding.id if binding is not None else None, "display": display}
        refs = [self._make_ref(node, binding, name, display, "target", None)]
        if category == "write":
            rhs = None
            parent = node.parent
            wrapped = node
            while parent is not None and parent.type == "parenthesized_expression":
                wrapped, parent = parent, parent.parent
            if parent is not None and parent.type in ("assignment_expression", "augmented_assignment_expression"):
                rhs = _f(parent, "right")
            elif parent is not None and parent.type in ("prefix_unary_expression", "postfix_unary_expression",
                                                         "update_expression"):
                rhs = None
            if rhs is not None:
                self._collect_refs(rhs, "value", None, flow, scope, refs)
            # Unknown receiver writes may still receive RHS references.
            if node.type in _MEMBERS:
                self._resolve_member(node, flow, scope, writing=True)
        result["target"] = target
        result["refs"] = refs

    def _resolve_identifier_named(self, receiver, node, flow, scope):
        if not receiver or receiver in ("this", "self"):
            return None
        root = receiver.strip().split(".")[0].strip()
        if not root:
            return None
        cur = scope
        # Reuse lexical lookup with the receiver root's source offset when it
        # is a simple local/parameter name; other receivers stay unknown.
        return self._lookup(root, node.start_byte, cur, flow)

    # --------------------------------------------------------------- captures
    def _captures(self):
        for flow in list(self.flows.values()):
            for ev in list(flow.events):
                if ev["kind"] not in ("assign", "init", "update"):
                    continue
                binding = None
                bid = ev.get("binding")
                if not bid:
                    continue
                binding = flow.bindings_out.get(bid) or flow.fields_by_name.get(ev.get("name"))
                if binding is None and isinstance(bid, str) and bid.startswith("b:field:this:"):
                    binding = flow.fields_by_name.get(bid.rsplit(":", 1)[-1])
                if binding is None:
                    continue
                if binding.kind == "field":
                    targets = self._shared_this_ancestors(flow.info)
                    for target in targets:
                        self._append_capture(target, binding, ev)
                        self._mark_field_escaped(target, binding.name, "capture")
                        self._mark_field_escaped(flow, binding.name, "capture")
                elif binding.owner_function and binding.owner_function != flow.key:
                    owner = self.flows.get(binding.owner_function)
                    if owner is not None:
                        self._append_capture(owner, binding, ev)
                        binding.mark("capture")
                        fc = flow.bindings_out.get(binding.id)
                        if fc is not None:
                            fc.mark("capture")

    def _append_capture(self, target, binding, source_event):
        key = (binding.id, source_event.get("offset"))
        if key in target.capture_keys:
            return
        target.capture_keys.add(key)
        event = {
            "id": f"ev:{source_event.get('offset')}:capture:{binding.id}",
            "binding": binding.id, "name": binding.name, "kind": "capture",
            "line": source_event.get("line") or 1, "col": source_event.get("col") or 1,
            "offset": source_event.get("offset") or 0,
            "end_offset": source_event.get("end_offset") or source_event.get("offset") or 0,
            "op": "=", "target": source_event.get("target") or binding.name,
            "rhs_text": "", "guards": [], "loop": False, "try": False,
            "unknown": True, "refs": [],
        }
        target.events.append(event)

    # ------------------------------------------------------------ serialise
    def _serialize(self):
        out = {}
        for info in self.fn_infos:
            flow = info.flow
            if not flow.sites:
                continue
            events = sorted(flow.events, key=lambda e: (e.get("offset") or 0,
                                                         e.get("line") or 0,
                                                         e.get("col") or 0,
                                                         e.get("id") or ""))
            bindings = sorted(flow.bindings_out.values(),
                              key=lambda b: (b.offset, b.id))
            sites = {key: flow.sites[key] for key in sorted(
                flow.sites, key=lambda k: (flow.sites[k]["line"], flow.sites[k]["col"],
                                           flow.sites[k]["category"]))}
            out[info.key] = {
                "version": "ca-flow-1",
                "language": self.lang,
                "function": info.key,
                "params": sorted(flow.params, key=lambda p: (p["offset"], p["name"])),
                "bindings": [b.public() for b in bindings],
                "events": events,
                "sites": sites,
            }
        return out


def _walk_descendants(node, node_type):
    stack = [node]
    while stack:
        cur = stack.pop()
        for child in _kids(cur):
            if child.type == node_type:
                yield child
            stack.append(child)


def _init_end(name_node, value_node):
    return value_node.end_byte if value_node is not None else name_node.end_byte


def _is_scalar_text(text):
    if not text:
        return False
    stripped = text.strip()
    if stripped in _KEYWORDS:
        return True
    if stripped[:1] in "0123456789.+-" and all(c in "0123456789xXabcdefABCDEF_+-.eEfFdDmMuUlL" for c in stripped):
        return True
    if len(stripped) >= 2 and stripped[0] in "\"'`" and stripped[-1] == stripped[0]:
        return "`" not in stripped[1:-1] and "${" not in stripped
    return False


def build_flows(unit, root):
    """Return the ca-flow-1 map for clean functions of one parsed file."""
    builder = _FlowBuilder(unit, root)
    try:
        return builder.build()
    finally:
        # The serialized result owns no syntax nodes. Break the reciprocal
        # links now so a large parse does not survive until a later GC cycle.
        for info in builder.fn_infos:
            info.flow = None
        builder.flows.clear()


def flows_for_source(text: str, path: str, language: str = "") -> dict:
    """Parse one source file on demand and return its ca-flow-1 map.

    Used by the shared evidence layer: snapshots do not persist flow facts.
    Frontend parse errors propagate to the caller, which reports an explicit
    ``flow_facts_unavailable`` gap instead of guessing.
    """
    lang = str(language or "")
    if not lang:
        try:
            from ..languages import source_language
            from pathlib import Path
            lang = source_language(Path(path).suffix)
        except Exception:
            lang = ""
    if lang in ("javascript", "csharp"):
        from . import tree_frontend
        program = tree_frontend.parse(text, path, lang, _flow_only=True)
    else:
        from . import parse_source
        program = parse_source(text, path, lang or None)
    extra = getattr(program, "extra", None)
    flows = extra.get("flows") if isinstance(extra, dict) else None
    return flows if isinstance(flows, dict) else {}
