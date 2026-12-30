"""Function-local evidence flow facts (ca-local-flow-1).

The full-file extractor (``frontends.flow_facts.flows_for_source``) stays the
reference implementation.  This module adds an independent on-demand path for
large clean JavaScript/C# files:

* build time (``analyze_program``) records compact per-function metadata and
  the first-seen order of lexical binding names.  Only file metadata rows are
  persisted; no source text, AST or flow JSON is stored.
* query time (``local_flows_for_call``) reads the target declaration (and, for
  a method, its class field declarations) from the immutable source blocks,
  parses a small synthetic translation unit with the same frontend, remaps all
  offsets/lines/columns to the original file and verifies the result.  Any
  uncertainty raises ``LocalFlowFallback`` so evidence falls back to the full
  file path instead of returning partial/wrong facts.
"""
from __future__ import annotations

import bisect
import json
import re
import threading
import zlib
from collections import OrderedDict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

LOCAL_FLOW_VERSION = "ca-local-flow-1"
LOCAL_META_RULES = "ca-local-meta-1"
MIN_LOCAL_BYTES = 256
LOCAL_OPMETA_MIN_BYTES = 768 << 10
META_CHUNK_OPS = 1024
MAX_SOURCE_DECODE_BYTES = 1 << 20
MAX_META_DECODE_BYTES = 2 << 20
MAX_CACHED_FLOWS = 8
MAX_CACHED_BYTES = 16 << 20

_FUNCTION_TYPES = {"function_declaration", "function_expression", "arrow_function",
                   "generator_function", "generator_function_declaration",
                   "method_definition", "method_declaration",
                   "constructor_declaration", "local_function_statement",
                   "lambda_expression", "anonymous_method_expression",
                   "operator_declaration"}
_DECL_FUNCTION_TYPES = {"function_declaration", "generator_function_declaration",
                        "local_function_statement"}
_FIELD_TYPES_JS = {"field_definition", "public_field_definition", "property_declaration"}
_FIELD_TYPES_CS = {"field_declaration", "event_field_declaration", "property_declaration"}
_TYPES = {"class_declaration", "struct_declaration", "record_declaration",
          "interface_declaration", "enum_declaration", "class"}
_JS_RESERVED = {
    "await", "break", "case", "catch", "class", "const", "continue", "debugger",
    "default", "delete", "do", "else", "enum", "export", "extends", "false",
    "finally", "for", "function", "if", "implements", "import", "in",
    "instanceof", "interface", "let", "new", "null", "package", "private",
    "protected", "public", "return", "static", "super", "switch", "this",
    "throw", "true", "try", "typeof", "var", "void", "while", "with", "yield",
}
_IDENT_RE = re.compile(r"[^\W\d]\w*\$?|\$[^\W\d]*\w*", re.UNICODE)
_BINDING_ID_RE = re.compile(r"b:(field|local|param|global):(@?[^@]+?)(?:@(\d+))?$")
_EVENT_ID_RE = re.compile(r"^ev:(\d+):([^:]+):(.*)$")
_BINDING_IN_EVENT_RE = re.compile(
    r"b:(?:field:this:[^@]+|(?:local|param|global):@?[^@]+(?:@\d+)?)")
_BLOCK_SCOPE_RE = re.compile(r"^block:(\d+)$")


class LocalFlowFallback(Exception):
    """Local extraction is unsafe for this request; use the full path."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


_CS_RESERVED = {
    "abstract", "as", "base", "bool", "break", "byte", "case", "catch", "char",
    "checked", "class", "const", "continue", "decimal", "default", "delegate",
    "do", "double", "else", "enum", "event", "explicit", "extern", "false",
    "finally", "fixed", "float", "for", "foreach", "goto", "if", "implicit",
    "in", "int", "interface", "internal", "is", "lock", "long", "namespace",
    "new", "null", "object", "operator", "out", "override", "params", "private",
    "protected", "public", "readonly", "ref", "return", "sbyte", "sealed",
    "short", "sizeof", "stackalloc", "static", "string", "struct", "switch",
    "this", "throw", "true", "try", "typeof", "uint", "ulong", "unchecked",
    "unsafe", "ushort", "using", "virtual", "void", "volatile", "while",
}


def _valid_ident(language: str, name: str) -> bool:
    if not isinstance(name, str) or not name:
        return False
    if language == "javascript":
        if name in _JS_RESERVED:
            return False
        return name.replace("$", "_").isidentifier()
    if name in _CS_RESERVED:
        return False
    return name.isidentifier()


def _valid_dotted_ident(language: str, name: str) -> bool:
    if not isinstance(name, str) or "." not in name:
        return False
    parts = name.split(".")
    return all(_valid_ident(language, p) for p in parts)


def rules_identity(language: str) -> str:
    from . import ANALYSIS_VERSION, RULES_VERSION
    try:
        from .evidence import EVIDENCE_VERSION
    except Exception:
        EVIDENCE_VERSION = "ca-evidence-1"
    try:
        from .coverage import parser_identity
        parser = "/".join(str(x) for x in parser_identity(language))
    except Exception:
        parser = "unknown"
    return "|".join((LOCAL_FLOW_VERSION, LOCAL_META_RULES, ANALYSIS_VERSION,
                     str(RULES_VERSION), "ca-flow-1", str(EVIDENCE_VERSION), parser))


# ---------------------------------------------------------------------------
# tree-sitter helpers (build metadata only; same grammars as tree_frontend)
# ---------------------------------------------------------------------------

_PARSER_LOCAL = threading.local()


def _parser(language: str):
    cache = getattr(_PARSER_LOCAL, "parsers", None)
    if cache is None:
        cache = {}
        _PARSER_LOCAL.parsers = cache
    if language in cache:
        return cache[language]
    try:
        from tree_sitter import Language, Parser
        if language == "csharp":
            import tree_sitter_c_sharp as grammar
        else:
            import tree_sitter_javascript as grammar
    except ImportError as exc:  # pragma: no cover - environment error
        raise ValueError("请运行 python3 -m pip install -r requirements.txt 安装语法前端") from exc
    parser = Parser(Language(grammar.language()))
    cache[language] = parser
    return parser


def _raw_parse(text_bytes: bytes, language: str):
    parser = _parser(language)
    return parser.parse(text_bytes).root_node


def _accept_parse(root, data: bytes, language: str) -> bool:
    """Accept only trees the full frontend treats as clean/benign."""
    if not root.has_error:
        return True
    try:
        from .frontends import cs_js_recovery
        text = data.decode("utf8", errors="replace")
        recovery = cs_js_recovery.analyze(root, text, "", language)
        return not recovery.bad_sites
    except Exception:
        return False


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


def _walk_kids(node):
    return [c for c in node.named_children if c.type != "comment"] if node else []


def _walk_descendants(node, node_type):
    stack = [node]
    while stack:
        cur = stack.pop()
        for child in _kids(cur):
            if child.type == node_type:
                yield child
            stack.append(child)


def _is_arrow_property(node) -> bool:
    if node is None or node.type != "property_declaration":
        return False
    value = _f(node, "value")
    return value is not None and value.type == "arrow_expression_clause"


def _is_flow_function(node) -> bool:
    if node is None:
        return False
    t = node.type
    if t in _FUNCTION_TYPES:
        return True
    if t == "accessor_declaration" and _f(node, "body") is not None:
        return True
    if _is_arrow_property(node):
        return True
    return False


def _identifiers(node, _depth=0):
    """Mirror flow_facts._identifiers for JS binding patterns."""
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


def _parameter_nodes(node, language: str):
    params_node = _f(node, "parameters")
    if params_node is not None:
        kids = _kids(params_node)
        if language == "javascript":
            return kids
        return [c for c in kids if c.type == "parameter"] or kids
    single = _f(node, "parameter")
    return [single] if single is not None else []


def _own_binding_names(fn_node, language: str) -> set:
    """Return {(kind,name)} declared by this function (collect phase)."""
    out: set = set()
    js = language == "javascript"

    def add(kind, node):
        if node is not None:
            name = _text(node)
            if name:
                out.add((kind, name))

    # Parameters.
    for pnode in _parameter_nodes(fn_node, language):
        if js:
            if pnode.type == "identifier":
                idents = [pnode]
            elif pnode.type in ("assignment_pattern", "object_assignment_pattern"):
                left = _f(pnode, "left") or _first_named(pnode)
                idents = list(_identifiers(left)) if left is not None else []
            elif pnode.type in ("rest_pattern", "rest_element", "rest_parameter"):
                idents = list(_identifiers(pnode))
            else:
                idents = list(_identifiers(pnode))
        else:
            name_node = _f(pnode, "name")
            if name_node is None and pnode.type == "identifier":
                name_node = pnode
            idents = [name_node] if name_node is not None else []
        for ident in idents:
            add("param", ident)

    body = _f(fn_node, "body")
    if body is None and fn_node.type == "property_declaration":
        body = _f(fn_node, "value")
    if body is None:
        return out
    if _flat_simple_body(body, language):
        # Flat expression/return-only bodies cannot contain declarations,
        # nested functions, lambdas or types (checked from the body bytes).
        return out

    def add_declarator(node):
        name_node = _f(node, "name")
        if name_node is None:
            return
        if name_node.type == "identifier":
            add("local", name_node)
        else:
            for ident in _identifiers(name_node):
                add("local", ident)

    def walk(node, depth=0):
        if node is None or depth > 400:
            return
        t = node.type
        if t == "comment":
            return
        if t in _TYPES:
            # Types nested in a function are rare; bindings inside them are
            # owned by their own functions.  Field declarators do not allocate
            # bindings for the enclosing function.
            return
        if _is_flow_function(node) and node is not fn_node:
            if t in _DECL_FUNCTION_TYPES:
                add("local", _f(node, "name"))
            return
        if t == "variable_declarator":
            # Class field declarators are only reachable through a type body,
            # already pruned above.
            parent = node.parent
            if not (parent is not None and parent.parent is not None
                    and parent.parent.type == "field_declaration"):
                add_declarator(node)
            for child in _kids(node):
                walk(child, depth + 1)
            return
        if t == "catch_clause":
            if js:
                pnode = _f(node, "parameter")
                if pnode is not None:
                    idents = ([pnode] if pnode.type == "identifier"
                              else list(_identifiers(pnode)))
                    for ident in idents:
                        add("local", ident)
            else:
                decl = next((c for c in _kids(node) if c.type == "catch_declaration"), None)
                name_node = _f(decl, "name") if decl is not None else None
                add("local", name_node)
            for child in _kids(node):
                walk(child, depth + 1)
            return
        if t == "for_in_statement" and js:
            left = _f(node, "left")
            kind_node = _f(node, "kind")
            kind = (_text(kind_node) or "").strip() if kind_node is not None else ""
            if left is not None and kind:
                idents = ([left] if left.type == "identifier" else list(_identifiers(left)))
                for ident in idents:
                    add("local", ident)
            for child in _kids(node):
                walk(child, depth + 1)
            return
        if t == "foreach_statement" and not js:
            left = _f(node, "left")
            if left is not None:
                idents = ([left] if left.type == "identifier" else list(_identifiers(left)))
                for ident in idents:
                    add("local", ident)
            for child in _kids(node):
                walk(child, depth + 1)
            return
        for child in _kids(node):
            walk(child, depth + 1)

    walk(body)
    return out


def _flat_simple_body(body, language: str) -> bool:
    """True only for a braces-flat body of plain expression/return statements."""
    if body is None or body.type not in ("block", "statement_block"):
        return False
    try:
        text = body.text
    except Exception:
        return False
    # No nested brace, arrow, nested function or type construct can hide a
    # declaration in such a body.
    if b"{" in text[1:]:
        return False
    if b"=>" in text or b"class" in text:
        return False
    if language == "javascript" and b"function" in text:
        return False
    simple = {"expression_statement", "return_statement", "throw_statement",
              "break_statement", "continue_statement", "empty_statement"}
    for child in _kids(body):
        if child.type not in simple:
            return False
    return True


# ---------------------------------------------------------------------------
# Build-time metadata extraction
# ---------------------------------------------------------------------------

def _line_col(text_bytes: bytes, offset: int, base_line: int, base_col: int) -> Tuple[int, int]:
    """Map an offset inside a span to the original 1-based line/byte-column."""
    prefix = text_bytes[:offset]
    nl = prefix.rfind(b"\n")
    if nl < 0:
        return base_line, base_col + offset
    return base_line + prefix.count(b"\n"), 1 + (offset - nl - 1)


def _span_fields(span) -> Tuple[int, int, int, int]:
    if isinstance(span, dict):
        return (int(span.get("start_offset") or 0), int(span.get("end_offset") or 0),
                int(span.get("start_line") or 1), int(span.get("start_col") or 1))
    if hasattr(span, "start_offset"):
        return (int(span.start_offset or 0), int(span.end_offset or 0),
                int(span.start_line or 1), int(span.start_col or 1))
    return 0, 0, 1, 1


class _MetadataError(Exception):
    pass


def _field_decl_nodes(type_node, language: str) -> List[Any]:
    body = _f(type_node, "body")
    if body is None:
        return []
    wanted = _FIELD_TYPES_JS if language == "javascript" else _FIELD_TYPES_CS
    return [child for child in _walk_kids(body) if child.type in wanted]


def _declared_field_names_from_nodes(decl_nodes, language: str) -> List[str]:
    names: List[str] = []
    if language == "javascript":
        for child in decl_nodes:
            name_node = _f(child, "property", "name")
            if name_node is not None:
                name = _text(name_node)
                if name:
                    names.append(name)
    else:
        for child in decl_nodes:
            if child.type in ("field_declaration", "event_field_declaration"):
                for inner in _walk_descendants(child, "variable_declarator"):
                    name_node = _f(inner, "name")
                    if name_node is not None:
                        name = _text(name_node)
                        if name:
                            names.append(name)
            elif child.type == "property_declaration":
                name_node = _f(child, "name", "property")
                if name_node is not None:
                    name = _text(name_node)
                    if name:
                        names.append(name)
    return names


def _parse_span_ast(span_bytes: bytes, language: str, candidates):
    """Parse a span with wrapper candidates; return (root, base, node match fn)."""
    for prefix, suffix in candidates:
        prefix_b = prefix.encode("utf8")
        suffix_b = suffix.encode("utf8")
        data = prefix_b + span_bytes + suffix_b
        try:
            parser = _parser(language)
            root = parser.parse(data).root_node
            if language == "csharp" and root.has_error:
                from .frontends import cs_js_recovery
                root = cs_js_recovery.retry_contextual_elements(parser, root, data)
        except Exception:
            continue
        if not _accept_parse(root, data, language):
            continue
        target_start = len(prefix_b)
        target_end = target_start + len(span_bytes)
        yield root, prefix_b, suffix_b, target_start, target_end


def _type_wrappers(language: str):
    if language == "javascript":
        return [("const __LocalT = (", ");\n"), ("", "\n")]
    return [("", "\n"), ("class __LocalOuter {\n", "\n}\n")]


def _function_wrappers(language: str, shape_hint: str):
    if language == "javascript":
        if shape_hint == "top_object_method":
            return [("const __LocalObj = ({", "});\n"), ("class __LocalK {\n", "\n}\n"),
                    ("const __LocalF = (", ");\n")]
        if shape_hint == "top_expr":
            return [("const __LocalF = (", ");\n"), ("const __LocalObj = ({", "});\n")]
        if shape_hint == "top_function":
            return [("", "\n"), ("const __LocalF = (", ");\n")]
        return [("const __LocalF = (", ");\n"), ("const __LocalObj = ({", "});\n"),
                ("class __LocalK {\n", "\n}\n")]
    return [("class __LocalK {\n", "\n}\n"),
            ("class __LocalK {\n void __LocalM() {\n", "\n}\n}\n")]


def analyze_program(program, source_text: str) -> Optional[Dict[str, Any]]:
    """Return compact metadata for one clean JS/C# program, or None.

    None means this file must keep the full-file evidence path (small file,
    other language, recovered syntax, unsupported constructs, or any ambiguity
    in function/field boundaries).  Never returns best-effort partial metadata.
    """
    try:
        language = str(getattr(program, "language", "") or "")
        if language not in ("javascript", "csharp"):
            return None
        if getattr(program, "domain", "") != "syntax":
            return None
        extra = getattr(program, "extra", None) or {}
        if extra.get("syntax_state") != "ok" or extra.get("syntax_gaps"):
            return None
        source_bytes = source_text.encode("utf8") if isinstance(source_text, str) else bytes(source_text)
        if len(source_bytes) < MIN_LOCAL_BYTES:
            return None
        functions = getattr(program, "functions", None) or {}
        if not functions:
            return None
        syntax = extra.get("syntax") or {}
        types = getattr(program, "types", None) or {}
        meta_out: Dict[str, Any] = {
            "version": LOCAL_FLOW_VERSION,
            "rules": rules_identity(language),
            "language": language,
            "source_bytes": len(source_bytes),
            "source_hash": str(getattr(program, "source_hash", "") or ""),
            "functions": {},
            "seen": [],
            "types": {},
            "names": [],
        }

        fn_items = list(functions.items())
        span_to_key: Dict[Tuple[int, int], str] = {}
        fn_info: Dict[str, Dict[str, Any]] = {}
        for order, (key, fn) in enumerate(fn_items):
            start, end, line, col = _span_fields(fn.span)
            if end <= start or end > len(source_bytes):
                return None
            pair = (start, end)
            if pair in span_to_key:
                return None
            span_to_key[pair] = key
            meta = syntax.get(key) or {}
            parent = str(meta.get("parent") or "")
            namespace = str(meta.get("namespace") or "")
            class_name = fn.class_name or ""
            fn_info[key] = {
                "key": key, "ord": order, "start": start, "end": end,
                "line": line, "col": col, "parent": parent, "namespace": namespace,
                "owner": str(class_name), "shape": None, "reason": None,
                "localizable": False, "node_kind": None,
            }

        # Locate type declaration nodes and map them to owner keys by span.
        type_spans: Dict[Tuple[int, int], str] = {}
        for owner, typ in types.items():
            start, end, line, col = _span_fields(typ.span)
            if end <= start or end > len(source_bytes):
                return None
            type_spans[(start, end)] = str(owner)
        # A type span may not correspond to a declaration (e.g. recovered type);
        # those are excluded because syntax_state == "ok" files do not recover.

        bindings: Dict[str, set] = {}
        if "<module>" in functions:
            # Synthetic module-level flow: tree_frontend adds the pseudo-entry
            # for observed module sites, but it owns no lexical bindings.
            bindings["<module>"] = set()
        parsed_type_nodes: Dict[Tuple[int, int], Any] = {}
        type_meta: Dict[str, Dict[str, Any]] = {}
        seen_type_owner: Dict[str, int] = {}
        owner_has_method: set = set()

        # First parse each outermost type declaration span (nested types are
        # included in the outer parse).  Class span bytes exclude surrounding
        # namespace/export wrappers, which do not affect fields or methods.
        type_ranges = sorted(type_spans.items())
        outer_types = []
        for (start, end), owner in type_ranges:
            if any(s <= start and end <= e and (s, e) != (start, end)
                   for (s, e), _ in type_ranges):
                continue
            outer_types.append(((start, end), owner))
        for (start, end), owner in outer_types:
            span_bytes = source_bytes[start:end]
            base_line = int(types[owner].span.start_line)
            base_col = int(types[owner].span.start_col)
            matched = None
            for root, prefix_b, _suffix_b, tstart, tend in _parse_span_ast(
                    span_bytes, language, _type_wrappers(language)):
                for node in _iter_nodes(root, language):
                    if not _is_flow_function(node):
                        continue
                    nstart = node.start_byte - len(prefix_b) + start
                    nend = node.end_byte - len(prefix_b) + start
                    if (nstart, nend) not in span_to_key:
                        # A function node the full frontend did not register
                        # (or a shift mismatch) makes the file ambiguous.
                        matched = None
                        break
                    bindings[span_to_key[(nstart, nend)]] = _own_binding_names(node, language)
                    fn_info[span_to_key[(nstart, nend)]]["node_kind"] = node.type
                else:
                    matched = (root, prefix_b, tstart, tend)
                if matched is not None:
                    break
            if matched is None:
                return None
            root, prefix_b, _tstart, _tend = matched
            # Find the type node itself by span match.
            type_node = None
            for node in _iter_nodes(root, language):
                if node.type in _TYPES:
                    nstart = node.start_byte - len(prefix_b) + start
                    nend = node.end_byte - len(prefix_b) + start
                    if (nstart, nend) == (start, end):
                        type_node = node
                        break
            if type_node is None:
                return None
            parsed_type_nodes[(start, end)] = type_node
            # Record field declaration spans and names for every type node in
            # this subtree (including nested types), mapping to owner keys.
            for node in _iter_nodes(root, language):
                if node.type not in _TYPES:
                    continue
                nstart = node.start_byte - len(prefix_b) + start
                nend = node.end_byte - len(prefix_b) + start
                t_owner = type_spans.get((nstart, nend))
                if t_owner is None:
                    return None
                seen_type_owner[t_owner] = seen_type_owner.get(t_owner, 0) + 1
                decl_nodes = _field_decl_nodes(node, language)
                decls = []
                for d in decl_nodes:
                    dstart = d.start_byte - len(prefix_b) + start
                    dend = d.end_byte - len(prefix_b) + start
                    # JS field_definition nodes exclude their trailing
                    # semicolon; keep it so adjacent fields stay separated in
                    # the synthetic class body.
                    if (dend < len(source_bytes)
                            and source_bytes[dend:dend + 1] == b";"
                            and source_bytes[max(dstart, dend - 1):dend] != b";"):
                        dend += 1
                    # Original line/col computed from the original source span
                    # base for the outer type; nested offsets are absolute bytes.
                    dline, dcol = _line_col(source_bytes[start:end],
                                            dstart - start, base_line, base_col)
                    decls.append([dstart, dend, dline, dcol])
                declared_names = _declared_field_names_from_nodes(decl_nodes, language)
                fields = []
                typ = types.get(t_owner)
                type_start = None
                if typ is not None:
                    tsp = _span_fields(typ.span)
                    type_start = [tsp[0], tsp[2], tsp[3]]
                    for f in typ.fields:
                        fsp = _span_fields(f.span)
                        fields.append([f.name, fsp[0], fsp[2], fsp[3]])
                old = type_meta.get(t_owner)
                if old is not None:
                    # Duplicate declarations (partial classes): retain last
                    # consistently with flow_facts classes[owner] overwrite,
                    # but flag the owner so target methods fall back.
                    old["duplicate"] = True
                type_meta[t_owner] = {
                    "decls": decls, "decl_names": declared_names,
                    "fields": fields, "duplicate": bool(old),
                    "start": type_start,
                    "end": int(end),
                }

        # Functions not covered by any parsed type (top-level functions,
        # top-level arrows/function expressions, object-literal methods).
        for key, fn in fn_items:
            if key in bindings:
                continue
            info = fn_info[key]
            if info["parent"]:
                return None
            start, end = info["start"], info["end"]
            span_bytes = source_bytes[start:end]
            base_line, base_col = info["line"], info["col"]
            text_head = span_bytes.lstrip()[:32]
            shape_hint = "top_function"
            if language == "javascript":
                stripped = text_head
                if b"=>" in span_bytes[:200] and not stripped.startswith((b"function", b"async function")):
                    shape_hint = "top_expr"
                elif stripped.startswith((b"function", b"async function", b"function*", b"async function*")):
                    shape_hint = "top_function"
                elif _valid_ident(language, info["key"]):
                    shape_hint = "top_expr"
                else:
                    shape_hint = "top_object_method"
            matched_fn = None
            for root, prefix_b, _suffix_b, _ts, _te in _parse_span_ast(
                    span_bytes, language, _function_wrappers(language, shape_hint)):
                fn_nodes = []
                for node in _iter_nodes(root, language):
                    if not _is_flow_function(node):
                        continue
                    nstart = node.start_byte - len(prefix_b) + start
                    nend = node.end_byte - len(prefix_b) + start
                    if (nstart, nend) == (start, end):
                        fn_nodes.append(node)
                    elif (nstart, nend) in span_to_key:
                        # Nested function discovered while parsing this span:
                        # record it too so every key has a binding set.
                        bindings[span_to_key[(nstart, nend)]] = _own_binding_names(node, language)
                        fn_info[span_to_key[(nstart, nend)]]["node_kind"] = node.type
                if len(fn_nodes) == 1:
                    matched_fn = fn_nodes[0]
                    break
            if matched_fn is None:
                return None
            bindings[key] = _own_binding_names(matched_fn, language)
            info["node_kind"] = matched_fn.type
            if language == "javascript":
                if matched_fn.type == "method_definition":
                    info["shape"] = "top_object_method"
                elif matched_fn.type in ("arrow_function", "function_expression",
                                         "generator_function"):
                    info["shape"] = "top_expr"
                elif matched_fn.type in ("function_declaration", "generator_function_declaration"):
                    info["shape"] = "top_function"
                else:
                    info["shape"] = None
            else:
                info["shape"] = None

        # Every registered function must have an exact binding-set extraction.
        if set(bindings) != set(functions):
            return None

        # Detect owner names declared more than once in this file (C# generic
        # and non-generic types share the same simple owner key; partial
        # declarations do too).  flow_facts unions their p.types fields and
        # overwrites classes[owner] with the last declaration, so no single
        # declaration wrapper can reproduce those flows safely.
        for owner, tm in type_meta.items():
            if tm.get("duplicate"):
                continue
            start = tm.get("start")
            end = tm.get("end")
            if not start or end is None:
                tm["duplicate"] = True
                continue
            tstart, tend = int(start[0]), int(end)
            for field in tm.get("fields") or []:
                if not field:
                    continue
                off = int(field[1])
                if not (tstart <= off < tend):
                    tm["duplicate"] = True
                    break
            if not tm.get("duplicate"):
                for info in fn_info.values():
                    if info["owner"] == owner and not (
                            tstart <= info["start"] and info["end"] <= tend):
                        tm["duplicate"] = True
                        break

        # Classify functions and marker eligibility.
        for key, info in fn_info.items():
            if info["parent"]:
                info["reason"] = "nested_function"
                continue
            if info.get("node_kind") == "accessor_declaration":
                info["reason"] = "accessor_declaration"
                continue
            cls = info["owner"]
            if cls:
                tm = type_meta.get(cls)
                if tm is None or tm.get("duplicate"):
                    info["reason"] = "unsupported_type" if tm is None else "duplicate_type"
                    continue
                info["shape"] = "class_method"
                info["type_chain"] = _type_chain(cls, info["namespace"], language)
                if not info["type_chain"]:
                    info["reason"] = "unsupported_type_chain"
                    continue
                # C# expression-bodied properties are also class_info fields.
                if any(info["start"] == d[0] and info["end"] in (d[1], d[1] - 1)
                       for d in tm["decls"]):
                    info["shape"] = "class_property"
                elif any(d[0] <= info["start"] and info["end"] <= d[1]
                         for d in tm["decls"]):
                    info["reason"] = "class_field_initializer_function"
                    continue
            else:
                if info["shape"] is None:
                    info["reason"] = "unsupported_shape"
                    continue
            if "<" in key and ">" in key or "@" in key or key in ("", "<module>"):
                info["reason"] = "anonymous_or_duplicate_function"
                continue
            if info["shape"] in ("top_expr", "top_object_method"):
                if not (_valid_ident(language, key)
                        or (language == "javascript" and info["shape"] == "top_expr"
                            and _valid_dotted_ident(language, key))):
                    info["reason"] = "unsupported_function_key"
                    continue
            if info["shape"] == "class_method" or info["shape"] == "class_property":
                # Target class field initializer arrows are kept on the full
                # path; class methods/properties are supported below.
                pass
            if info["shape"] not in ("class_method", "class_property",
                                     "top_function", "top_expr", "top_object_method"):
                info["reason"] = info["reason"] or "unsupported_shape"
                continue
            info["localizable"] = True

        # First-seen order of every owned binding key, in collect order.
        first_seen: Dict[Tuple[str, str], int] = {}
        for order, (key, _fn) in enumerate(fn_items):
            for kind, name in sorted(bindings.get(key) or ()):
                if (kind, name) not in first_seen:
                    first_seen[(kind, name)] = order
        meta_out["seen"] = [[kind, name, first_seen[(kind, name)]]
                            for kind, name in sorted(first_seen)]
        known_short = {(key.rsplit(".", 1)[-1], 0) for key in functions}

        # Persistable function/type records.  Unsupported functions keep a row
        # with an explicit reason so evidence can report why the full path was
        # used instead of silently treating the target as absent.
        for key, info in fn_info.items():
            row = {
                "key": key, "ord": info["ord"],
                "shape": info["shape"] if info.get("localizable") else "unsupported",
                "reason": None if info.get("localizable") else (info.get("reason") or "unsupported"),
                "start": info["start"], "end": info["end"],
                "line": info["line"], "col": info["col"],
                "owner": info["owner"] or None,
                "namespace": info["namespace"] or None,
                "chain": info.get("type_chain") or None,
            }
            meta_out["functions"][key] = row
        for owner, tm in type_meta.items():
            meta_out["types"][owner] = tm
        meta_out["names"] = [[name] for name, _ord in sorted(known_short)]
        return meta_out
    except Exception:
        return None


def _type_chain(owner: str, namespace: str, language: str = "javascript") -> List[str]:
    ns = (namespace or "").strip(".")
    if ns:
        if owner == ns:
            return []
        prefix = ns + "."
        if not owner.startswith(prefix):
            # A nested namespace/type layout not representable by a simple
            # prefix is not safely wrappable.
            return []
        rest = owner[len(prefix):]
    else:
        rest = owner
    parts = [p for p in rest.split(".") if p]
    if not parts or any(not _valid_ident(language, p) for p in parts):
        return []
    return parts


def _iter_nodes(root, language: str = ""):
    stack = [root]
    while stack:
        node = stack.pop()
        if node is not root and not node.is_named:
            continue
        yield node
        if language and _is_flow_function(node) and _flat_simple_body(
                _f(node, "body") or (_f(node, "value") if node.type == "property_declaration" else None),
                language):
            continue
        children = node.named_children
        for i in range(len(children) - 1, -1, -1):
            child = children[i]
            # Only containers can hold type/function/field declarations;
            # skipping leaf tokens keeps metadata parsing linear and cheap.
            if child.named_child_count:
                stack.append(child)


# ---------------------------------------------------------------------------
# Persistence helpers
# ---------------------------------------------------------------------------

def write_metadata(db, part: int, meta: Optional[Dict[str, Any]]) -> None:
    """Replace metadata rows for ``part`` (idempotent, additive tables only)."""
    if not isinstance(meta, dict) or meta.get("version") != LOCAL_FLOW_VERSION:
        return
    file_payload = json.dumps({
        "version": LOCAL_FLOW_VERSION,
        "rules": meta.get("rules"),
        "language": meta.get("language"),
        "source_bytes": meta.get("source_bytes"),
        "source_hash": meta.get("source_hash"),
    }, ensure_ascii=False, separators=(",", ":")).encode("utf8")
    type_rows = []
    for owner, tm in (meta.get("types") or {}).items():
        payload = json.dumps({
            "decls": tm.get("decls") or [],
            "decl_names": tm.get("decl_names") or [],
            "fields": tm.get("fields") or [],
            "duplicate": bool(tm.get("duplicate")),
            "start": tm.get("start"),
        }, ensure_ascii=False, separators=(",", ":")).encode("utf8")
        type_rows.append((int(part), owner, payload))
    seen_rows = [(int(part), kind, name, int(order))
                 for kind, name, order in (meta.get("seen") or [])]
    seen_rows.extend((int(part), "known", str(row[0]), 0)
                     for row in (meta.get("names") or []) if row)
    fn_rows = []
    for key, row in (meta.get("functions") or {}).items():
        fn_rows.append((int(part), key, int(row["ord"]), str(row["shape"]),
                        int(row["start"]), int(row["end"]), int(row["line"]), int(row["col"]),
                        row.get("owner"), row.get("namespace"),
                        json.dumps(row.get("chain") or [], ensure_ascii=False),
                        row.get("reason")))
    db.execute("DELETE FROM ca_local_file WHERE part=?", (int(part),))
    db.execute("DELETE FROM ca_local_fn WHERE part=?", (int(part),))
    db.execute("DELETE FROM ca_local_seen WHERE part=?", (int(part),))
    db.execute("DELETE FROM ca_local_type WHERE part=?", (int(part),))
    db.execute("INSERT INTO ca_local_file(part,version,lang,rules,payload) VALUES(?,?,?,?,?)",
               (int(part), LOCAL_FLOW_VERSION, str(meta.get("language") or ""),
                str(meta.get("rules") or ""), zlib.compress(file_payload, 6)))
    if fn_rows:
        db.executemany(
            "INSERT INTO ca_local_fn(part,key,ord,shape,start_byte,end_byte,line,col,owner,namespace,type_chain,reason) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", fn_rows)
    if seen_rows:
        db.executemany("INSERT INTO ca_local_seen(part,kind,name,first_ord) VALUES(?,?,?,?)",
                       seen_rows)
    if type_rows:
        db.executemany("INSERT INTO ca_local_type(part,owner,payload) VALUES(?,?,?)", type_rows)


def write_opmeta(db, part: int, path: str, records) -> None:
    """Store compact per-caller op metadata chunks for a large partition.

    ``records`` is an iterable of ``(op_id, caller_entity_id, meta_record)``.
    Only called for files >= LOCAL_OPMETA_MIN_BYTES so small files keep the
    historical block path.  Chunks are bounded to META_CHUNK_OPS operations;
    tiny functions are packed together.  No source/AST is stored here.
    """
    part = int(part)
    prefix = "fn:%s:" % path
    groups: "OrderedDict[str, List[Tuple[str, Dict[str, Any]]]]" = OrderedDict()
    for oid, caller_entity, rec in records:
        if not oid or not rec:
            continue
        caller_entity = str(caller_entity or "")
        key = caller_entity[len(prefix):] if caller_entity.startswith(prefix) else caller_entity
        if not key:
            continue
        groups.setdefault(key, []).append((str(oid), rec))
    db.execute("DELETE FROM ca_local_meta WHERE part=?", (part,))
    db.execute("UPDATE ca_local_fn SET meta_chunks=NULL WHERE part=?", (part,))
    chunks: List[List[Tuple[str, Dict[str, Any]]]] = []
    current: List[Tuple[str, Dict[str, Any]]] = []
    current_count = 0
    caller_chunks: Dict[str, List[int]] = {}

    def flush():
        nonlocal current, current_count
        if current:
            chunks.append(current)
            current = []
            current_count = 0

    for key, items in groups.items():
        for start in range(0, len(items), META_CHUNK_OPS):
            piece = items[start:start + META_CHUNK_OPS]
            if current_count and current_count + len(piece) > META_CHUNK_OPS:
                flush()
            chunk_idx = len(chunks)
            current.extend(piece)
            current_count += len(piece)
            caller_chunks.setdefault(key, []).append(chunk_idx)
            if current_count >= META_CHUNK_OPS:
                flush()
    if current:
        chunks.append(current)
    rows = []
    for idx, chunk in enumerate(chunks):
        payload = zlib.compress(json.dumps(dict(chunk), ensure_ascii=False,
                                           separators=(",", ":")).encode("utf8"), 3)
        rows.append((part, idx, payload))
    if rows:
        db.executemany("INSERT OR REPLACE INTO ca_local_meta(part,chunk,payload) VALUES(?,?,?)",
                       rows)
    for key, idxs in caller_chunks.items():
        db.execute("UPDATE ca_local_fn SET meta_chunks=? WHERE part=? AND key=?",
                   (json.dumps(idxs, separators=(",", ":")), part, key))


def fn_op_meta(reader, part: int, path: str, caller_id: str) -> Optional[Dict[str, Any]]:
    """Return the compact op metadata map for one caller of a large partition.

    Returns None for small files, old databases without the new table/column,
    unsupported callers, or corrupt/missing chunks; callers then fall back to
    the historical whole-part ``_meta_for`` reader.  Decoded bytes are charged
    to the request-local stats budget.
    """
    key = _caller_key(caller_id, path)
    if not key:
        return None
    cache = getattr(reader, "_evidence_fn_opmeta", None)
    if cache is None:
        cache = {}
        try:
            setattr(reader, "_evidence_fn_opmeta", cache)
        except Exception:
            pass
    ck = (int(part), key)
    if ck in cache:
        return cache[ck]
    try:
        row = reader.db.execute(
            "SELECT meta_chunks FROM ca_local_fn WHERE part=? AND key=?", (int(part), key)).fetchone()
    except Exception:
        row = None
    if not row or not row[0]:
        cache[ck] = None
        return None
    try:
        chunk_ids = json.loads(row[0])
        if not isinstance(chunk_ids, list) or not chunk_ids:
            cache[ck] = None
            return None
        stats = _state(reader)
        out: Dict[str, Any] = {}
        for idx in chunk_ids:
            crow = reader.db.execute(
                "SELECT payload FROM ca_local_meta WHERE part=? AND chunk=?",
                (int(part), int(idx))).fetchone()
            if crow is None or crow[0] is None:
                cache[ck] = None
                return None
            raw = zlib.decompress(crow[0])
            stats["meta_bytes"] = int(stats.get("meta_bytes") or 0) + len(raw)
            data = json.loads(raw.decode("utf8"))
            if not isinstance(data, dict):
                cache[ck] = None
                return None
            out.update(data)
        cache[ck] = out
        return out
    except Exception:
        cache[ck] = None
        return None


# ---------------------------------------------------------------------------
# Query-time local extraction
# ---------------------------------------------------------------------------

def _state(reader) -> Dict[str, Any]:
    stats = getattr(reader, "_local_flow_stats", None)
    if stats is None:
        stats = {"mode": None, "reason": None, "source_bytes": 0, "meta_bytes": 0,
                 "blocks": 0, "reads": 0, "ranges": [], "cache": None}
        try:
            setattr(reader, "_local_flow_stats", stats)
        except Exception:
            pass
    return stats


def _meta_statement(reader, stats: Dict[str, Any], sql: str, args=()):
    row = reader.db.execute(sql, args).fetchone()
    return row


def _decode_meta(stats: Dict[str, Any], payload, compressed: bool = False) -> Any:
    if payload is None:
        return None
    if compressed:
        try:
            raw = zlib.decompress(payload)
        except Exception as exc:
            raise LocalFlowFallback("metadata_corrupt") from exc
        consumed = len(raw)
    else:
        raw = payload if isinstance(payload, (bytes, bytearray)) else str(payload).encode("utf8")
        consumed = len(raw)
    if stats["meta_bytes"] + consumed > MAX_META_DECODE_BYTES:
        raise LocalFlowFallback("metadata_budget")
    stats["meta_bytes"] += consumed
    try:
        return json.loads(raw.decode("utf8"))
    except Exception as exc:
        raise LocalFlowFallback("metadata_corrupt") from exc


class _SourceReader:
    def __init__(self, reader, part: int, stats: Dict[str, Any]):
        self.db = reader.db
        self.part = int(part)
        self.stats = stats
        self.meta = None
        self.bs = None
        self.blob = None
        self.block_mode = False

    def _prepare(self):
        if self.meta is not None or self.blob is not None:
            return
        from .source_blocks import blocks_present, load_meta, BlockSource
        if blocks_present(self.db, self.part):
            self.meta = load_meta(self.db, self.part, stats=self.stats)
            if self.meta is None:
                raise LocalFlowFallback("source_metadata_missing")
            if (self.stats.get("meta_bytes", 0)
                    + self.stats.get("metadata_decompress_bytes", 0)) > MAX_META_DECODE_BYTES:
                raise LocalFlowFallback("metadata_budget")
            self.bs = BlockSource(self.db, self.part, self.meta, cache={}, stats=self.stats)
            self.block_mode = True
            return
        row = self.db.execute("SELECT source FROM ca_partition WHERE id=?", (self.part,)).fetchone()
        if row is None or row[0] is None:
            raise LocalFlowFallback("source_blob_missing")
        try:
            self.blob = zlib.decompress(row[0])
        except Exception as exc:
            raise LocalFlowFallback("source_blob_corrupt") from exc
        consumed = len(self.blob)
        if self.stats["source_bytes"] + consumed > MAX_SOURCE_DECODE_BYTES:
            raise LocalFlowFallback("source_budget")
        self.stats["source_bytes"] += consumed
        self.stats["blocks"] += 1

    def read(self, start: int, end: int) -> bytes:
        self._prepare()
        if end <= start:
            return b""
        if self.block_mode:
            # Account the actual decompressed block bytes (not just the
            # requested slice) before reading.  Blocks already decoded by this
            # reader are cached and are not counted twice.
            starts = self.bs.starts
            total = self.bs.total_bytes
            s = max(0, min(int(start), total))
            e = max(0, min(int(end), total))
            if e > s and starts:
                si = max(0, min(bisect.bisect_right(starts, s) - 1, len(starts) - 1))
                ei = max(0, min(bisect.bisect_right(starts, e - 1) - 1, len(starts) - 1))
                needed = 0
                for idx in range(si, ei + 1):
                    if idx not in self.bs._cache:
                        block_end = starts[idx + 1] if idx + 1 < len(starts) else total
                        needed += max(0, block_end - starts[idx])
                if self.stats["source_bytes"] + needed > MAX_SOURCE_DECODE_BYTES:
                    raise LocalFlowFallback("source_budget")
            remaining = MAX_SOURCE_DECODE_BYTES - self.stats["source_bytes"]
            try:
                raw = self.bs.read_range(start, end, max_bytes=max(0, remaining))
            except Exception as exc:
                raise LocalFlowFallback("source_read_failed") from exc
            if len(raw) != end - start:
                raise LocalFlowFallback("source_read_truncated")
            self.stats["source_bytes"] += int(needed)
            self.stats["blocks"] += int(needed > 0)
            self.stats["reads"] += 1
            self.stats["ranges"].append([start, end])
            return raw
        if end > len(self.blob):
            raise LocalFlowFallback("source_range_out_of_bounds")
        raw = self.blob[start:end]
        if len(raw) != end - start:
            raise LocalFlowFallback("source_read_truncated")
        self.stats["reads"] += 1
        self.stats["ranges"].append([start, end])
        return raw


class _Region:
    __slots__ = ("s_start", "s_end", "o_start", "o_end", "o_line", "o_col",
                 "s_line", "s_col", "data", "nl", "o_nl", "line_count")

    def __init__(self, s_start: int, s_end: int, s_line: int, s_col: int,
                 o_start: int, o_end: int, o_line: int, o_col: int, data: bytes):
        self.s_start = s_start
        self.s_end = s_end
        self.s_line = s_line
        self.s_col = s_col
        self.o_start = o_start
        self.o_end = o_end
        self.o_line = o_line
        self.o_col = o_col
        self.data = data
        self.nl = [i for i, b in enumerate(data) if b == 10]
        self.line_count = len(self.nl) + (0 if data.endswith(b"\n") and self.nl and self.nl[-1] == len(data) - 1 and False else 1)
        # Number of lines a tree-sitter point can occupy: newline count + 1,
        # except a trailing newline does not start a new token line for our
        # spans (spans never end with a newline in practice).
        self.line_count = len(self.nl) + 1 if data else 0

    def synth_offset(self, line: int, col: int) -> Optional[int]:
        if not self.data:
            return None
        idx = line - self.s_line
        if idx < 0 or idx >= self.line_count:
            return None
        line_start = 0 if idx == 0 else self.nl[idx - 1] + 1
        base_col = self.s_col if idx == 0 else 1
        rel_col = col - base_col
        if rel_col < 0:
            return None
        line_end = self.nl[idx] if idx < len(self.nl) else len(self.data)
        off = line_start + rel_col
        if off < 0 or off > len(self.data):
            return None
        if off > line_end:
            return None
        return self.s_start + off

    def map_offset(self, off: int) -> Optional[Tuple[int, int, int]]:
        if off < self.s_start or off > self.s_end:
            return None
        rel = off - self.s_start
        idx = bisect.bisect_right(self.nl, rel - 1) if rel > 0 else 0
        line = self.o_line + idx
        line_start = 0 if idx == 0 else self.nl[idx - 1] + 1
        if idx == 0:
            col = self.o_col + rel
        else:
            col = 1 + (rel - line_start)
        return self.o_start + rel, line, col


class _Mapper:
    def __init__(self):
        self.regions: List[_Region] = []

    def add(self, s_start: int, s_line: int, s_col: int, data: bytes,
            o_start: int, o_line: int, o_col: int) -> _Region:
        region = _Region(s_start, s_start + len(data), s_line, s_col,
                         o_start, o_start + len(data), o_line, o_col, data)
        self.regions.append(region)
        return region

    def by_offset(self, off: int) -> Optional[Tuple[int, int, int]]:
        for region in self.regions:
            got = region.map_offset(off)
            if got is not None:
                return got
        return None

    def by_pos(self, line: int, col: int) -> Optional[Tuple[int, int, int]]:
        for region in self.regions:
            off = region.synth_offset(line, col)
            if off is not None:
                return region.map_offset(off)
        return None

    def by_line(self, line: int) -> Optional[int]:
        for region in self.regions:
            if region.s_line <= line < region.s_line + region.line_count:
                return region.o_line + (line - region.s_line)
        return None


class _SynthBuilder:
    def __init__(self):
        self.buf = bytearray()
        self.line = 1
        self.col = 1

    def _advance(self, data: bytes):
        nl = data.rfind(b"\n")
        if nl < 0:
            self.col += len(data)
        else:
            self.line += data.count(b"\n")
            self.col = len(data) - nl

    def add(self, data: bytes) -> Tuple[int, int, int]:
        start = len(self.buf)
        sline, scol = self.line, self.col
        self.buf.extend(data)
        self._advance(data)
        return start, sline, scol

    def text(self, text: str) -> Tuple[int, int, int]:
        return self.add(text.encode("utf8"))

    def data(self) -> bytes:
        return bytes(self.buf)


def _read_target_meta(reader, part: int, path: str, key: str, stats: Dict[str, Any]):
    row = _meta_statement(
        reader, stats,
        "SELECT f.version,f.lang,f.rules,f.payload,p.digest "
        "FROM ca_local_file f JOIN ca_partition p ON p.id=f.part WHERE f.part=?", (part,))
    if row is None:
        raise LocalFlowFallback("no_local_metadata")
    version, lang, rules, payload, digest = row
    if version != LOCAL_FLOW_VERSION:
        raise LocalFlowFallback("local_metadata_version")
    file_meta = _decode_meta(stats, payload, compressed=True)
    if not isinstance(file_meta, dict) or file_meta.get("version") != LOCAL_FLOW_VERSION:
        raise LocalFlowFallback("local_metadata_version")
    if rules != file_meta.get("rules") or rules != rules_identity(lang):
        raise LocalFlowFallback("local_metadata_rules_stale")
    frow = _meta_statement(
        reader, stats,
        "SELECT ord,shape,start_byte,end_byte,line,col,owner,namespace,type_chain,reason "
        "FROM ca_local_fn WHERE part=? AND key=?", (part, key))
    if frow is None:
        raise LocalFlowFallback("function_not_indexed")
    if frow[9]:
        raise LocalFlowFallback(str(frow[9]))
    fn = {
        "ord": int(frow[0]), "shape": frow[1], "start": int(frow[2]), "end": int(frow[3]),
        "line": int(frow[4]), "col": int(frow[5]), "owner": frow[6],
        "namespace": frow[7], "chain": json.loads(frow[8] or "[]"),
    }
    return lang, file_meta, fn, digest


def _fetch_seen(reader, part: int, target_ord: int, keys: Iterable[Tuple[str, str]],
                stats: Dict[str, Any]) -> set:
    wanted = list(dict.fromkeys(keys))
    if not wanted:
        return set()
    seen = set()
    # Chunk the IN list to keep SQL parameters bounded.
    for i in range(0, len(wanted), 128):
        chunk = wanted[i:i + 128]
        marks = ",".join("(?,?)" for _ in chunk)
        args: List[Any] = [int(part)]
        for kind, name in chunk:
            args.extend((kind, name))
        args.append(int(target_ord))
        rows = reader.db.execute(
            "SELECT kind,name FROM ca_local_seen WHERE part=? AND (kind,name) IN (%s) "
            "AND first_ord<?" % marks, args).fetchall()
        for kind, name in rows:
            seen.add((kind, name))
    return seen


def _known_short(reader, part: int, candidates: set, stats: Dict[str, Any]) -> set:
    """Return the subset of ``candidates`` that are function short names."""
    wanted = sorted(c for c in candidates if c)
    out = set()
    for i in range(0, len(wanted), 128):
        chunk = wanted[i:i + 128]
        marks = ",".join("?" for _ in chunk)
        rows = reader.db.execute(
            "SELECT name FROM ca_local_seen WHERE part=? AND kind='known' AND name IN (%s)" % marks,
            (int(part), *chunk)).fetchall()
        for (name,) in rows:
            out.add(name)
            stats["meta_bytes"] = stats["meta_bytes"] + len(name.encode("utf8"))
            if stats["meta_bytes"] > MAX_META_DECODE_BYTES:
                raise LocalFlowFallback("metadata_budget")
    return out


def _identifiers_in_bytes(data: bytes) -> set:
    try:
        text = data.decode("utf8")
    except Exception:
        return set()
    return set(_IDENT_RE.findall(text))


def _build_synthetic(lang: str, key: str, fn: Dict[str, Any], target_bytes: bytes,
                     type_payload: Optional[Dict[str, Any]], field_bytes: List[Tuple[bytes, List[int]]],
                     stub_names: set) -> Tuple[bytes, _Mapper, Dict[str, Any]]:
    b = _SynthBuilder()
    mapper = _Mapper()
    regions = []
    shape = fn["shape"]

    def add_region(data: bytes, o_start: int, o_line: int, o_col: int):
        b.text("\n")
        s_start, s_line, s_col = b.add(data)
        reg = mapper.add(s_start, s_line, s_col, data, o_start, o_line, o_col)
        regions.append(reg)
        b.text("\n")
        return reg

    target_is_field = False
    if shape in ("class_method", "class_property"):
        chain = list(fn.get("chain") or [])
        ns = fn.get("namespace") or ""
        type_start = (type_payload or {}).get("start")
        class_at_origin = bool(type_start and len(type_start) >= 3
                               and int(type_start[1]) == 1 and int(type_start[2]) == 1)
        # flow_facts treats a class node starting at (line 1, col 1) as
        # "unset" when a dynamically discovered this.field needs a fallback
        # position; otherwise it uses the class declaration position.  Match
        # that distinction in the wrapper's own geometry.
        if not class_at_origin:
            b.text("\n")
        if not chain:
            raise LocalFlowFallback("invalid_type_chain")
        dotted_js = lang == "javascript" and len(chain) > 1
        if lang == "csharp" and ns:
            b.text("namespace %s {\n" % ns)
        if dotted_js:
            # JavaScript classes assigned to dotted properties
            # (``frappe.ui.form.ControlAttach = class { ... }``) are not
            # nested class declarations.  Reproduce the assignment shape so
            # the frontend derives the same dotted owner/key.
            for part_name in chain:
                if not _valid_ident(lang, part_name):
                    raise LocalFlowFallback("invalid_type_chain")
            b.text("%s = class {\n" % ".".join(chain))
        else:
            for part_name in chain:
                if not _valid_ident(lang, part_name):
                    raise LocalFlowFallback("invalid_type_chain")
                b.text("class %s {\n" % part_name)
        # Field declarations first (original verbatim; preserves class_info
        # ordering and initializer AST), then dummy declarations for declared
        # field names that only exist through inference/getters.
        declared = set(type_payload.get("decl_names") or [])
        field_positions = {row[0]: (int(row[1]), int(row[2]), int(row[3]))
                           for row in (type_payload.get("fields") or []) if row}
        for data, loc in field_bytes:
            o_start, o_line, o_col = int(loc[0]), int(loc[1]), int(loc[2])
            reg = add_region(data, o_start, o_line, o_col)
            if o_start == fn["start"] and o_start + len(data) == fn["end"]:
                target_is_field = True
        for name in field_positions:
            if name in declared:
                continue
            if not _valid_ident(lang, name):
                raise LocalFlowFallback("unsupported_field_name")
            if lang == "csharp":
                b.text("object %s;\n" % name)
            else:
                b.text("%s;\n" % name)
        if not target_is_field:
            add_region(target_bytes, fn["start"], fn["line"], fn["col"])
    elif shape == "top_function":
        add_region(target_bytes, fn["start"], fn["line"], fn["col"])
    elif shape == "top_expr":
        dotted = lang == "javascript" and "." in key
        if dotted:
            if not _valid_dotted_ident(lang, key):
                raise LocalFlowFallback("unsupported_function_key")
        elif not _valid_ident(lang, key):
            raise LocalFlowFallback("unsupported_function_key")
        # Keep the function expression as the direct initializer so the
        # frontend derives the same function key from the variable declarator.
        if dotted:
            b.text("%s = " % key)
        else:
            b.text("const %s = " % key)
        s_start, s_line, s_col = b.add(target_bytes)
        mapper.add(s_start, s_line, s_col, target_bytes, fn["start"], fn["line"], fn["col"])
        b.text(";\n")
    elif shape == "top_object_method":
        if not _valid_ident(lang, key):
            raise LocalFlowFallback("unsupported_function_key")
        b.text("const __LocalObj = ({\n")
        add_region(target_bytes, fn["start"], fn["line"], fn["col"])
        b.text("});\n")
    else:
        raise LocalFlowFallback("unsupported_shape")

    # Close wrappers.
    if shape in ("class_method", "class_property"):
        chain = list(fn.get("chain") or [])
        if lang == "javascript" and len(chain) > 1:
            b.text("};\n")
        else:
            for _ in chain:
                b.text("}\n")
            if lang == "csharp" and fn.get("namespace"):
                b.text("}\n")

    # known_short stubs (top-level functions / dummy class methods).  Only
    # names already present in the file's own function names are stubbed.
    stubs = sorted(n for n in stub_names if n)
    if lang == "javascript":
        if stubs:
            b.text("const __LocalKnown = ({\n")
            for idx, name in enumerate(stubs):
                if not _valid_ident(lang, name):
                    raise LocalFlowFallback("unsupported_known_name")
                b.text("%s() {}%s\n" % (name, "," if idx + 1 < len(stubs) else ""))
            b.text("});\n")
    else:
        if stubs:
            wrapper = "__LocalKnown"
            while wrapper in stubs:
                wrapper += "_"
            b.text("class %s {\n" % wrapper)
            for name in stubs:
                if not _valid_ident(lang, name):
                    raise LocalFlowFallback("unsupported_known_name")
                b.text("void %s() {}\n" % name)
            b.text("}\n")
    return b.data(), mapper, {"type_positions": None}


def _map_flow(flow: Dict[str, Any], key: str, mapper: _Mapper,
              seen_before: set, type_payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if flow.get("function") != key:
        raise LocalFlowFallback("function_key_mismatch")
    if flow.get("version") != "ca-flow-1":
        raise LocalFlowFallback("flow_version_mismatch")
    bindings = flow.get("bindings")
    events = flow.get("events")
    sites = flow.get("sites")
    if not isinstance(bindings, list) or not isinstance(events, list) or not isinstance(sites, dict):
        raise LocalFlowFallback("flow_shape_unexpected")

    def map_off(off: Any) -> Tuple[int, int, int]:
        if not isinstance(off, int):
            raise LocalFlowFallback("invalid_offset")
        got = mapper.by_offset(off)
        if got is None:
            raise LocalFlowFallback("unmapped_offset:%s" % (off,))
        return got

    def map_line(line: Any) -> int:
        if not isinstance(line, int):
            raise LocalFlowFallback("invalid_line")
        got = mapper.by_line(line)
        if got is None:
            raise LocalFlowFallback("unmapped_line")
        return got

    for b in bindings:
        if b.get("kind") == "global":
            raise LocalFlowFallback("global_binding")
    field_positions = {}
    type_start = None
    if type_payload:
        if type_payload.get("start"):
            type_start = [int(x) for x in type_payload["start"]]
        for row in type_payload.get("fields") or []:
            if row:
                field_positions[row[0]] = (int(row[1]), int(row[2]), int(row[3]))

    id_map: Dict[str, str] = {}
    for b in bindings:
        old = b.get("id")
        if not isinstance(old, str):
            raise LocalFlowFallback("invalid_binding_id")
        m = _BINDING_ID_RE.match(old)
        if not m:
            raise LocalFlowFallback("invalid_binding_id")
        kind, name, suffix = m.group(1), m.group(2), m.group(3)
        if kind == "field":
            new_id = old
        else:
            new_off = None
            if suffix is not None:
                new_off = map_off(int(suffix))[0]
                new_id = f"b:{kind}:{name}@{new_off}"
            else:
                if (kind, name) in seen_before:
                    new_off = map_off(int(b.get("offset") or 0))[0]
                    new_id = f"b:{kind}:{name}@{new_off}"
                else:
                    new_id = f"b:{kind}:{name}"
        id_map[old] = new_id

    def remap_binding_ref(bid: Any) -> Any:
        if bid is None:
            return None
        new = id_map.get(bid)
        if new is None:
            raise LocalFlowFallback("unmapped_binding_reference:%s" % (bid,))
        return new

    # The full extractor can share one ref dict between events (e.g. operand
    # refs reused by two assignment events).  Map each object once so the
    # second encounter never re-maps an already translated offset.
    mapped_refs: set = set()

    def map_ref(ref: Dict[str, Any]) -> None:
        key = id(ref)
        if key in mapped_refs:
            return
        mapped_refs.add(key)
        off, line, col = map_off(int(ref.get("offset") or 0))
        ref["offset"], ref["line"], ref["col"] = off, line, col
        ref["binding"] = remap_binding_ref(ref.get("binding"))

    # Bindings: map coordinates, field positions and scope markers.
    for b in bindings:
        b["id"] = id_map[b["id"]]
        if b.get("kind") == "field":
            pos = field_positions.get(b.get("name"))
            if pos is not None:
                b["offset"], b["line"], b["col"] = pos
            elif (type_start and len(type_start) >= 3
                  and (type_start[1], type_start[2]) != (1, 1)):
                b["offset"], b["line"], b["col"] = type_start[0], type_start[1], type_start[2]
            else:
                off, line, col = map_off(int(b.get("offset") or 0))
                b["offset"], b["line"], b["col"] = off, line, col
        else:
            off, line, col = map_off(int(b.get("offset") or 0))
            b["offset"], b["line"], b["col"] = off, line, col
        scope = b.get("scope")
        if isinstance(scope, str) and scope.startswith("block:"):
            m = _BLOCK_SCOPE_RE.match(scope)
            if m:
                b["scope"] = "block:%d" % map_off(int(m.group(1)))[0]
            else:
                raise LocalFlowFallback("unmapped_scope")

    def map_guards(guards):
        if not isinstance(guards, list):
            return guards
        for g in guards:
            if isinstance(g, dict) and g.get("line") is not None:
                g["line"] = map_line(g["line"])
        return guards

    for ev in events:
        off, line, col = map_off(int(ev.get("offset") or 0))
        ev["offset"], ev["line"], ev["col"] = off, line, col
        end_off = ev.get("end_offset")
        if end_off is not None:
            # end_offset may equal offset or point one past the last byte; use
            # a direct linear mapping through the same region.
            mapped_end = None
            for region in mapper.regions:
                if region.s_start <= int(end_off) <= region.s_end:
                    mapped_end = region.o_start + (int(end_off) - region.s_start)
                    break
            if mapped_end is None:
                raise LocalFlowFallback("unmapped_end_offset")
            ev["end_offset"] = mapped_end
        ev["binding"] = remap_binding_ref(ev.get("binding"))
        old_id = ev.get("id")
        if isinstance(old_id, str):
            m = _EVENT_ID_RE.match(old_id)
            if not m:
                raise LocalFlowFallback("invalid_event_id")
            new_ev_off = map_off(int(m.group(1)))[0]
            tail = _BINDING_IN_EVENT_RE.sub(
                lambda mm: remap_binding_ref(mm.group(0)), m.group(3))
            ev["id"] = f"ev:{new_ev_off}:{m.group(2)}:{tail}"
        map_guards(ev.get("guards"))
        for ref in ev.get("refs") or []:
            map_ref(ref)

    for p in flow.get("params") or []:
        off, line, col = map_off(int(p.get("offset") or 0))
        p["offset"], p["line"], p["col"] = off, line, col
        p["binding"] = remap_binding_ref(p.get("binding"))

    new_sites = {}
    for old_key, site in sites.items():
        sl, sc = int(site.get("line") or 1), int(site.get("col") or 1)
        off, line, col = mapper.by_pos(sl, sc)
        site["line"], site["col"] = line, col
        map_guards(site.get("guards"))
        target = site.get("target")
        if isinstance(target, dict):
            target["binding"] = remap_binding_ref(target.get("binding"))
        for ref in site.get("refs") or []:
            map_ref(ref)
        new_key = f"{site['line']}:{site['col']}:{site.get('category')}"
        if new_key in new_sites:
            raise LocalFlowFallback("duplicate_site_key")
        new_sites[new_key] = site

    flow["bindings"] = sorted(bindings, key=lambda b: (b.get("offset") or 0, b.get("id") or ""))
    flow["events"] = sorted(events, key=lambda e: (e.get("offset") or 0, e.get("line") or 0,
                                                   e.get("col") or 0, e.get("id") or ""))
    flow["params"] = sorted(flow.get("params") or [],
                            key=lambda p: (p.get("offset") or 0, p.get("name") or ""))
    flow["sites"] = {k: new_sites[k] for k in sorted(
        new_sites, key=lambda k: (new_sites[k]["line"], new_sites[k]["col"],
                                  new_sites[k].get("category")))}
    return flow


def _cache_key(reader, part: int, path: str, lang: str, key: str) -> Any:
    try:
        sid = getattr(reader, "snapshot_id", "") or ""
    except Exception:
        sid = ""
    try:
        project = getattr(reader, "project_id", "") or ""
    except Exception:
        project = ""
    identity = getattr(reader, "_local_db_identity", None)
    if identity is None:
        dbfile = ""
        try:
            rows = reader.db.execute("PRAGMA database_list").fetchall()
            for row in rows:
                if row[1] == "main":
                    dbfile = str(row[2] or "")
                    break
        except Exception:
            dbfile = ""
        if dbfile:
            try:
                import os
                st = os.stat(dbfile)
                identity = (dbfile, st.st_dev, st.st_ino)
            except Exception:
                identity = (dbfile,)
        else:
            identity = ("memory", id(reader.db))
        try:
            setattr(reader, "_local_db_identity", identity)
        except Exception:
            pass
    return (identity, project, str(sid), int(part), path, lang,
            rules_identity(lang), key, "local")


_CACHE_LOCK = threading.Lock()
_FLOW_CACHE: "OrderedDict[Any, str]" = OrderedDict()
_FLOW_CACHE_BYTES = 0


def clear_cache() -> None:
    global _FLOW_CACHE_BYTES
    with _CACHE_LOCK:
        _FLOW_CACHE.clear()
        _FLOW_CACHE_BYTES = 0


def cache_stats() -> Dict[str, Any]:
    with _CACHE_LOCK:
        return {"entries": len(_FLOW_CACHE), "bytes": _FLOW_CACHE_BYTES}


def _cache_get(key):
    global _FLOW_CACHE_BYTES
    with _CACHE_LOCK:
        val = _FLOW_CACHE.get(key)
        if val is not None:
            _FLOW_CACHE.move_to_end(key)
        return val


def _cache_put(key, val: str):
    global _FLOW_CACHE_BYTES
    size = len(val)
    if size > MAX_CACHED_BYTES:
        return
    with _CACHE_LOCK:
        old = _FLOW_CACHE.pop(key, None)
        if old is not None:
            _FLOW_CACHE_BYTES -= len(old)
        _FLOW_CACHE[key] = val
        _FLOW_CACHE_BYTES += size
        while len(_FLOW_CACHE) > MAX_CACHED_FLOWS or _FLOW_CACHE_BYTES > MAX_CACHED_BYTES:
            _k, _v = _FLOW_CACHE.popitem(last=False)
            _FLOW_CACHE_BYTES -= len(_v)


def local_flows_for_call(reader, part: int, path: str, language: str,
                         caller_id: str, *, cache: bool = True) -> Optional[Dict[str, Any]]:
    """Return ca-flow-1 facts for one caller, or None when unsupported.

    Never reads the full source for a chunked file and never parses unrelated
    functions.  Raises nothing: all failures are recorded on the reader's
    local stats and reported as a fallback reason.
    """
    stats = _state(reader)
    stats["mode"] = "full_fallback"
    stats["reason"] = None
    stats["cache"] = None
    if language not in ("javascript", "csharp"):
        stats["reason"] = "unsupported_language"
        return None
    key = _caller_key(caller_id, path)
    if not key:
        stats["reason"] = "unsupported_caller"
        return None
    try:
        lang, file_meta, fn, digest = _read_target_meta(reader, int(part), path, key, stats)
    except LocalFlowFallback as exc:
        stats["reason"] = exc.reason
        return None
    except Exception:
        stats["reason"] = "local_metadata_unavailable"
        return None

    # An in-place SQLite restore can preserve the path, inode and every
    # numeric ID. Only reuse a flow for the same source and bound facts.
    cache = cache and isinstance(digest, bytes) and len(digest) == 32
    ckey = (_cache_key(reader, int(part), path, lang, key), digest) if cache else None
    if cache:
        cached = _cache_get(ckey)
        if cached is not None:
            try:
                flow = json.loads(cached)
            except Exception:
                flow = None
            if isinstance(flow, dict):
                stats["mode"] = "local_cache"
                stats["cache"] = "hit"
                stats["reason"] = None
                _record_decision(reader, key, "local_cache", None)
                return flow
        stats["cache"] = "miss"
    else:
        stats["cache"] = "disabled"

    try:
        source = _SourceReader(reader, int(part), stats)
        target_bytes = source.read(fn["start"], fn["end"])
        if len(target_bytes) != fn["end"] - fn["start"]:
            raise LocalFlowFallback("source_read_truncated")
        try:
            target_bytes.decode("utf8")
        except Exception as exc:
            raise LocalFlowFallback("source_utf8_invalid") from exc
        type_payload = None
        field_bytes: List[Tuple[bytes, List[int]]] = []
        if fn["shape"] in ("class_method", "class_property"):
            owner = fn.get("owner") or ""
            trow = _meta_statement(
                reader, stats,
                "SELECT payload FROM ca_local_type WHERE part=? AND owner=?", (int(part), owner))
            if trow is None:
                raise LocalFlowFallback("type_metadata_missing")
            type_payload = _decode_meta(stats, trow[0], compressed=False)
            if not isinstance(type_payload, dict) or type_payload.get("duplicate"):
                raise LocalFlowFallback("type_metadata_invalid")
            for decl in type_payload.get("decls") or []:
                if not isinstance(decl, list) or len(decl) < 4:
                    raise LocalFlowFallback("type_metadata_invalid")
                ds, de, dl, dc = int(decl[0]), int(decl[1]), int(decl[2]), int(decl[3])
                if de <= ds:
                    raise LocalFlowFallback("type_metadata_invalid")
                data = source.read(ds, de)
                if len(data) != de - ds:
                    raise LocalFlowFallback("source_read_truncated")
                field_bytes.append((data, [ds, dl, dc]))
        # Candidate known_short names come only from the target/fields bytes;
        # the persistent table is queried only for those candidates, so a huge
        # file's complete function-name list is never decoded per request.
        candidates = _identifiers_in_bytes(target_bytes)
        for data, _loc in field_bytes:
            candidates |= _identifiers_in_bytes(data)
        stub_names = _known_short(reader, int(part), candidates, stats)
        synthetic, mapper, ctx = _build_synthetic(
            lang, key, fn, target_bytes, type_payload, field_bytes, stub_names)
        from .frontends import tree_frontend
        try:
            program = tree_frontend.parse(synthetic.decode("utf8"), path, lang, _flow_only=True)
        except (SyntaxError, ValueError) as exc:
            raise LocalFlowFallback("fragment_parse_failed") from exc
        if program.extra.get("syntax_state") != "ok":
            raise LocalFlowFallback("fragment_partial")
        flows = program.extra.get("flows") or {}
        flow = flows.get(key)
        if not isinstance(flow, dict):
            raise LocalFlowFallback("target_flow_missing")
        seen_before = _fetch_seen(reader, int(part), fn["ord"],
                                  [(b.get("kind"), b.get("name")) for b in flow.get("bindings") or []
                                   if b.get("kind") in ("local", "param", "global")],
                                  stats)
        mapped = _map_flow(flow, key, mapper, seen_before, type_payload)
        if cache:
            try:
                encoded = json.dumps(mapped, ensure_ascii=False, separators=(",", ":"))
                _cache_put(ckey, encoded)
            except Exception:
                pass
        stats["mode"] = "local"
        stats["reason"] = None
        _record_decision(reader, key, "local", None)
        return mapped
    except LocalFlowFallback as exc:
        stats["reason"] = exc.reason
        stats["mode"] = "full_fallback"
        _record_decision(reader, key, "full_fallback", exc.reason)
        return None
    except Exception:
        stats["reason"] = "local_extraction_error"
        stats["mode"] = "full_fallback"
        _record_decision(reader, key, "full_fallback", "local_extraction_error")
        return None


def _caller_key(caller_id: str, path: str) -> str:
    if not caller_id:
        return ""
    prefix = f"fn:{path}:"
    if caller_id.startswith(prefix):
        return caller_id[len(prefix):]
    return caller_id


def _record_decision(reader, key: str, mode: str, reason: Optional[str]) -> None:
    try:
        trail = getattr(reader, "_local_flow_decisions", None)
        if trail is None:
            trail = []
            setattr(reader, "_local_flow_decisions", trail)
        trail.append({"function": key, "mode": mode, "reason": reason})
    except Exception:
        pass
