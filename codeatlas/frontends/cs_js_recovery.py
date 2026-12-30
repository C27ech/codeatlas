"""Recovery support for the C# and JavaScript tree-sitter frontends.

tree-sitter reports parse errors through ``ERROR``/missing nodes while still
producing usable subtrees.  This module decides which errors are fatal
(unbalanced delimiters, unclosed strings/comments), which are known grammar
artifacts for supported C# collection expressions, and which valid JavaScript
declarations tree-sitter swallowed into a preceding broken expression.

Nothing here rewrites the source or shifts positions.  All spans are the
original byte offsets and one-based, byte-based columns used by the frontend.
"""
from __future__ import annotations

from bisect import bisect_right
import re

# Qualifiers that put JavaScript in a regex-literal position.
_JS_REGEX_WORDS = {"return", "throw", "case", "delete", "void", "typeof",
                   "instanceof", "in", "of", "new", "do", "else", "yield", "await"}
_JS_REGEX_PUNCT = set("(,=:[!&|?{};+-*%^~<>")
_JS_WORD = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_$")

# Node types that can be promoted out of a broken JavaScript expression when
# they begin a line at a clean statement/declaration boundary.
_JS_PROMOTE_TYPES = {
    # declarations / expressions that name themselves
    "function_expression", "generator_function", "class", "class_expression",
    "function_declaration", "generator_function_declaration", "class_declaration",
    # statement-like expression nodes tree-sitter attaches as expression values
    "expression_statement", "lexical_declaration", "variable_declaration",
    "if_statement", "for_statement", "for_in_statement", "while_statement",
    "do_statement", "try_statement", "switch_statement", "return_statement",
    "throw_statement", "import_statement", "export_statement",
    "assignment_expression", "augmented_assignment_expression",
    "call_expression", "update_expression", "await_expression", "new_expression",
}
_JS_CONTAINERS = {"program", "statement_block", "class_body", "switch_body"}

_CS_TYPE_KEYWORDS = {"class", "struct", "interface", "enum", "record"}
_CS_CONTAINERS = {"compilation_unit", "declaration_list"}
_CS_MEMBER_SCOPES = {
    "method_declaration", "field_declaration", "property_declaration",
    "constructor_declaration", "event_declaration", "indexer_declaration",
    "operator_declaration", "conversion_operator_declaration",
    "destructor_declaration",
}
_CS_SEMICOLON_HEADER = re.compile(
    r"^(?:class|struct|interface|enum|record)\s+@?[A-Za-z_][A-Za-z0-9_]*"
    r"(?:\s*<[^{};]*>)?(?:\s*\([^{};]*\))?(?:\s*:\s*[^{};]+)?"
    r"(?:\s+where\s+[^{};]+)?\s*$")


class Recovery:
    """Per-file error classification shared by declaration and site walks."""

    def __init__(self, language, *, raw_sites=(), bad_sites=(), benign_ids=(),
                 promotions=(), containers=None, type_specs=(), type_scopes=None,
                 trim_starts=None, trim_points=None, empty_merged=()):
        self.language = language
        self.raw_sites = list(raw_sites)
        self.bad_sites = list(bad_sites)
        self.benign_ids = set(benign_ids)
        self.error_ids = {n.id for n in self.raw_sites}
        self.promotions = list(promotions)
        self.containers = dict(containers or {})
        self.bad_ranges = sorted(
            (n.start_byte, n.end_byte) for n in self.bad_sites)
        self.promoted_ids = {n.id for n in self.promotions}
        self.type_specs = list(type_specs)
        self.type_scopes = dict(type_scopes or {})
        self.trim_starts = dict(trim_starts or {})
        self.trim_points = dict(trim_points or {})
        self.empty_merged = set(empty_merged or ())

    def type_specs_for(self, node_id):
        return self.type_scopes.get(node_id, ())

    def node_dirty(self, node):
        """True when a non-benign error range intersects ``node``'s span."""
        if node is None or not self.bad_ranges:
            return False
        start, end = node.start_byte, node.end_byte
        for lo, hi in self.bad_ranges:
            if lo == hi:
                if start <= lo <= end:
                    return True
            elif start == end:
                if lo <= start <= hi:
                    return True
            elif lo < end and hi > start:
                return True
        return False

    def node_clean(self, node):
        return node is not None and not self.node_dirty(node)

    def is_error_node(self, node):
        return node is not None and (
            node.id in self.error_ids or node.id in self.benign_ids)

    def gaps(self, path):
        """Merged, deterministic gap records for non-benign parse errors."""
        ordered = sorted(enumerate(self.bad_sites),
                         key=lambda item: (item[1].start_byte, item[1].end_byte, item[0]))
        merged = []
        for _order, node in ordered:
            start, end = node.start_byte, node.end_byte
            if merged and start <= merged[-1]["end_byte"]:
                prev = merged[-1]
                if end > prev["end_byte"]:
                    prev["end_byte"] = end
                    prev["end_node"] = node
                continue
            merged.append({"start_node": node, "end_node": node,
                           "start_byte": start, "end_byte": end})
        gaps = []
        for item in merged:
            first, last = item["start_node"], item["end_node"]
            gaps.append({
                "stage": "parse",
                "code": "syntax_error",
                "path": path,
                "line": first.start_point.row + 1,
                "col": first.start_point.column + 1,
                "end_line": last.end_point.row + 1,
                "end_col": last.end_point.column + 1,
                "message": _error_message(first, last),
            })
        return gaps


def _error_message(first, last):
    kinds = []
    for node in (first, last):
        if node.is_missing:
            kinds.append("缺少语法单元")
        elif node.type == "ERROR":
            kinds.append("无法解析的语法")
        elif node.type == "preproc_pragma":
            kinds.append("未支持的预处理指令")
        else:
            kinds.append("不支持的语法")
    detail = kinds[0] if kinds[0] == kinds[-1] else " / ".join(dict.fromkeys(kinds))
    return f"tree-sitter 报告{detail}；已保留错误区间外的可信结构"


def _postorder_has_error(node):
    return any(child.has_error for child in node.children)


def collect_error_sites(root):
    """Return the smallest ERROR/missing/artifact nodes tree-sitter reports."""
    found = []

    def walk(node):
        if node.type == "ERROR":
            found.append(node)
            return
        if node.is_missing:
            found.append(node)
            return
        if node.has_error and not _postorder_has_error(node):
            found.append(node)
            return
        for child in node.children:
            if child.has_error or child.type == "ERROR" or child.is_missing:
                walk(child)

    walk(root)
    return found


def _strip_cs_comments(text):
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return re.sub(r"//[^\n]*", "", text)


_SINGLETON = re.compile(rb"\[\s*(param|field|method|property|type)\s*\]")


def retry_contextual_elements(parser, root, data):
    """Disambiguate a single C# element from an attribute target.

    The grammar treats e.g. [param] as a malformed attribute even after '='.
    Retry only failed parses, using a same-width identifier in a private
    buffer. The tree retains the buffer, so restore it before reading nodes.
    Accept only a clean tree with the original spelling, byte span and
    element position. A binding that copies its input falls back safely.
    """
    if not root.has_error:
        return root
    candidates = []
    for match in _SINGLETON.finditer(data):
        start, end = match.span(1)
        node = root.descendant_for_byte_range(start, end)
        if node is not None and (node.type == "comment" or "string" in node.type):
            continue
        candidates.append((start, end))
    if not candidates:
        return root
    buf = bytearray(data)
    for start, _ in candidates:
        buf[start] = ord("_")
    recovered = parser.parse(buf).root_node
    if recovered.has_error:
        return root
    for start, _ in candidates:
        buf[start] = data[start]
    for start, end in candidates:
        node = recovered.descendant_for_byte_range(start, end)
        if (node is None or node.type != "identifier" or node.text != data[start:end]
                or node.start_byte != start or node.end_byte != end):
            return root
        # ABI 14 exposes a binding argument, ABI 15 a collection element.
        path = []
        parent = node.parent
        while parent is not None and len(path) < 3:
            path.append(parent.type)
            parent = parent.parent
        if (path[:2] != ["argument", "element_binding_expression"] and
                path != ["expression_element", "collection_element", "collection_expression"]):
            return root
    return recovered


def is_collection_expression_artifact(node):
    """The parser inserts a zero-width token for supported C# ``[]``."""
    if node.type == "ERROR" or node.is_missing:
        return False
    if node.start_byte != node.end_byte:
        return False
    parent = node.parent
    while parent is not None:
        if parent.type == "element_binding_expression":
            inner = _strip_cs_comments(parent.text.decode("utf8", "replace")).strip()
            return inner.startswith("[") and inner.endswith("]") and inner[1:-1].strip() == ""
        parent = parent.parent
    return False


def _at_line_start(data, byte_offset):
    start = data.rfind(b"\n", 0, byte_offset) + 1
    prefix = data[start:byte_offset]
    # Allow indentation and a leading block comment on the same line.
    while True:
        stripped = prefix.lstrip(b" \t\r\f\v")
        if stripped.startswith(b"/*"):
            end = stripped.find(b"*/")
            if end < 0:
                return False
            prefix = stripped[end + 2:]
            continue
        if stripped.startswith(b"//"):
            return False
        return not stripped


def _container_of(node, containers):
    parent = node.parent
    while parent is not None:
        if parent.type in containers:
            return parent
        parent = parent.parent
    return None


def find_promotions(root, bad_sites, data, language):
    """Promote clean JS declarations swallowed into a broken expression.

    Only nodes that start at a line boundary and whose path up to the nearest
    statement container crosses an error-tainted node qualify.  A legitimate
    named function expression in a clean statement of an otherwise broken file
    is therefore left alone.
    """
    if language != "javascript" or not bad_sites:
        return [], {}
    ranges = [(n.start_byte, n.end_byte) for n in bad_sites]

    def dirty(node):
        start, end = node.start_byte, node.end_byte
        for lo, hi in ranges:
            if lo == hi:
                if start <= lo <= end:
                    return True
            elif lo < end and hi > start:
                return True
        return False

    promotions = []
    containers = {}

    def crosses_dirty(node, container):
        parent = node.parent
        while parent is not None and parent is not container:
            if parent.type == "ERROR" or dirty(parent):
                return True
            parent = parent.parent
        return False

    def walk(node):
        if node.type in _JS_CONTAINERS:
            # Do not recurse into a nested container while deciding whether this
            # node itself is a promotion candidate, but descend normally below.
            pass
        if (node.is_named and node.type in _JS_PROMOTE_TYPES
                and node.parent is not None):
            container = _container_of(node, _JS_CONTAINERS)
            if (container is not None and not dirty(node)
                    and _at_line_start(data, node.start_byte)
                    and crosses_dirty(node, container)):
                promotions.append(node)
                containers[node.id] = container
                return
        for child in node.children:
            walk(child)

    walk(root)
    return promotions, containers


# --------------------------------------------------------------------------
# Lexical fatal check: unbalanced delimiters and unclosed strings/comments.

def fatal_reason(text, language):
    """Return a reason string when the source has unrecoverable delimiters."""
    if language == "csharp":
        return _csharp_fatal(text)
    return _js_fatal(text)


# C# string prefixes: $@"..." @$"..." $"""...""" $$"""...""" etc.

def _csharp_skip_string(text, i):
    """Skip a C# string starting at ``i`` (prefix or quote). Return end or None."""
    n = len(text)
    j = i
    dollars = 0
    verbatim = False
    while j < n and text[j] == "$":
        dollars += 1
        j += 1
    if j < n and text[j] == "@":
        verbatim = True
        j += 1
    while j < n and text[j] == "$":
        dollars += 1
        j += 1
    if j >= n or text[j] != '"':
        return i + 1
    quotes = 0
    while j + quotes < n and text[j + quotes] == '"':
        quotes += 1
    if quotes >= 3:
        delim = '"' * quotes
        end = text.find(delim, j + quotes)
        return None if end < 0 else end + quotes
    # Regular or verbatim string (possibly interpolated).
    k = j + 1
    interpolated = dollars > 0
    while k < n:
        c = text[k]
        if verbatim:
            if c == '"':
                if k + 1 < n and text[k + 1] == '"':
                    k += 2
                    continue
                return k + 1
            if interpolated and c == "{":
                if k + 1 < n and text[k + 1] == "{":
                    k += 2
                    continue
                end = _csharp_skip_hole(text, k + 1)
                if end is None:
                    return None
                k = end
                continue
            k += 1
        else:
            if c == "\\":
                k += 2
                continue
            if c == '"':
                return k + 1
            if c == "\n" or c == "\r":
                return None
            if interpolated and c == "{":
                if k + 1 < n and text[k + 1] == "{":
                    k += 2
                    continue
                end = _csharp_skip_hole(text, k + 1)
                if end is None:
                    return None
                k = end
                continue
            k += 1
    return None


def _csharp_skip_hole(text, i):
    """Skip a C# interpolation expression after ``{``; return index after ``}``."""
    n = len(text)
    depth = 1
    k = i
    while k < n:
        c = text[k]
        if c == "/" and k + 1 < n and text[k + 1] == "/":
            nl = text.find("\n", k + 2)
            k = n if nl < 0 else nl + 1
            continue
        if c == "/" and k + 1 < n and text[k + 1] == "*":
            end = text.find("*/", k + 2)
            if end < 0:
                return None
            k = end + 2
            continue
        if c == "'":
            end = _csharp_skip_char(text, k)
            if end is None:
                return None
            k = end
            continue
        if c in '$@"':
            end = _csharp_skip_string(text, k)
            if end is None:
                return None
            k = end
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return k + 1
        k += 1
    return None


def _csharp_skip_char(text, i):
    n = len(text)
    k = i + 1
    while k < n:
        c = text[k]
        if c == "\\":
            k += 2
            continue
        if c == "'":
            return k + 1
        if c in "\r\n":
            return None
        k += 1
    return None


def _is_cs_directive(text, i):
    if text[i] != "#":
        return False
    line_start = text.rfind("\n", 0, i) + 1
    return text[line_start:i].strip(" \t\r") == ""


def _csharp_fatal(text):
    n = len(text)
    i = 0
    stack = []
    pairs = {")": "(", "]": "[", "}": "{"}
    while i < n:
        c = text[i]
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            nl = text.find("\n", i + 2)
            i = n if nl < 0 else nl + 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            if end < 0:
                return "未闭合的块注释"
            i = end + 2
            continue
        if c == "#" and _is_cs_directive(text, i):
            nl = text.find("\n", i + 1)
            i = n if nl < 0 else nl + 1
            continue
        if c == "'":
            end = _csharp_skip_char(text, i)
            if end is None:
                return "未闭合的字符字面量"
            i = end
            continue
        if c in '$@"':
            end = _csharp_skip_string(text, i)
            if end is None:
                return "未闭合的字符串或插值"
            if end > i + 1:
                i = end
                continue
            # Not actually a string prefix (e.g. identifier @name); step once.
            i += 1
            continue
        if c in "([{":
            stack.append(c)
        elif c in ")]}":
            if not stack or stack[-1] != pairs[c]:
                return "括号不匹配"
            stack.pop()
        i += 1
    if stack:
        return "括号未闭合"
    return None


# JavaScript string / template / regex scanning.

def _js_has_closing_quote(text, i, quote):
    n = len(text)
    k = i + 1
    while k < n:
        c = text[k]
        if c == "\\":
            if k + 1 < n and text[k + 1] == "\n":
                k += 2
                continue
            k += 2
            continue
        if c == quote:
            return True
        if c in "\r\n":
            return False
        k += 1
    return False


def _js_skip_regex(text, i):
    """Return index after regex literal or None when this is not a regex."""
    n = len(text)
    k = i + 1
    in_class = False
    while k < n:
        c = text[k]
        if c == "\\":
            k += 2
            continue
        if c in "\r\n":
            return None
        if c == "[":
            in_class = True
        elif c == "]":
            in_class = False
        elif c == "/" and not in_class:
            k += 1
            while k < n and (text[k].isalpha() or text[k] in "_$"):
                k += 1
            return k
        k += 1
    return None


def _js_fatal(text):
    n = len(text)
    i = 0
    stack = []          # delimiter stack; "${" marks a template interpolation
    modes = ["code"]    # code / template
    pairs = {")": "(", "]": "[", "}": "{"}
    prev_sig = ""
    prev_word = ""
    word = ""
    while i < n:
        mode = modes[-1]
        c = text[i]
        if mode == "template":
            if c == "\\":
                i += 2
                continue
            if c == "`":
                modes.pop()
                i += 1
                prev_sig = "`"
                prev_word = ""
                continue
            if c == "$" and i + 1 < n and text[i + 1] == "{":
                stack.append("${")
                modes.append("code")
                i += 2
                prev_sig = "{"
                prev_word = ""
                continue
            i += 1
            continue
        # code mode
        if c in " \t\r\n\f\v":
            i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            nl = text.find("\n", i + 2)
            i = n if nl < 0 else nl + 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            if end < 0:
                return "未闭合的块注释"
            i = end + 2
            continue
        if c in "'\"":
            prev = text[i - 1] if i else ""
            if c == "'" and prev in _JS_WORD and not _js_has_closing_quote(text, i, c):
                # Apostrophe inside JSX text, e.g. <p>don't</p>.
                i += 1
                continue
            k = i + 1
            closed = False
            while k < n:
                ch = text[k]
                if ch == "\\":
                    if k + 1 < n and text[k + 1] in "\r\n":
                        k += 2
                        continue
                    k += 2
                    continue
                if ch == c:
                    closed = True
                    k += 1
                    break
                if ch in "\r\n":
                    break
                k += 1
            if not closed:
                return "未闭合的字符串"
            i = k
            prev_sig = c
            prev_word = ""
            continue
        if c == "`":
            modes.append("template")
            i += 1
            prev_word = ""
            continue
        if c == "/":
            regex_ok = False
            if prev_sig == "" or prev_sig in _JS_REGEX_PUNCT or prev_word in _JS_REGEX_WORDS:
                regex_ok = True
            if prev_sig == "<" and i + 1 < n and (text[i + 1].isalpha() or text[i + 1] in "_$"):
                regex_ok = False  # JSX closing tag </name>
            if regex_ok:
                end = _js_skip_regex(text, i)
                if end is not None:
                    i = end
                    prev_sig = "/"
                    prev_word = ""
                    continue
            prev_sig = "/"
            prev_word = ""
            i += 1
            continue
        if c in "([{":
            stack.append(c)
            prev_sig = c
            prev_word = ""
            i += 1
            continue
        if c in ")]}":
            if c == "}" and stack and stack[-1] == "${":
                stack.pop()
                modes.pop()  # back to template mode
                i += 1
                prev_sig = "}"
                prev_word = ""
                continue
            if not stack or stack[-1] != pairs[c]:
                return "括号或模板插值不匹配"
            stack.pop()
            prev_sig = c
            prev_word = ""
            i += 1
            continue
        if c in _JS_WORD:
            j = i
            while j < n and text[j] in _JS_WORD:
                j += 1
            prev_word = text[i:j]
            prev_sig = text[j - 1]
            i = j
            continue
        prev_sig = c
        prev_word = ""
        i += 1
    if len(modes) > 1:
        return "未闭合的模板字符串"
    if stack:
        return "括号未闭合"
    return None


def _skip_ws_comments(data, pos, limit):
    while pos < limit:
        if data[pos] in b" \t\r\n\f\v":
            pos += 1
        elif data.startswith(b"//", pos):
            nl = data.find(b"\n", pos + 2)
            if nl < 0 or nl >= limit:
                return limit
            pos = nl + 1
        elif data.startswith(b"/*", pos):
            end = data.find(b"*/", pos + 2)
            if end < 0 or end + 2 > limit:
                return limit
            pos = end + 2
        else:
            break
    return pos


def _first_semicolon(node, offset):
    """First ``;`` token at/after ``offset`` in document order under ``node``."""
    stack = [node]
    while stack:
        current = stack.pop()
        if current.end_byte <= offset:
            continue
        if current.type == ";" and current.child_count == 0 and current.start_byte >= offset:
            return current
        for child in reversed(current.children):
            stack.append(child)
    return None


def _find_semicolon_types(root, data):
    """Recover C# 12 ``class C;`` / ``class C(...);`` declarations.

    tree-sitter 0.23.1 rejects these valid empty/primary-constructor types and
    sometimes folds them into a following member.  The declaration header is
    unambiguous, so the type is recovered at its exact span (including the
    semicolon) while the original error range stays a reported gap.  When a
    following member was merged into the bogus declaration node, its span is
    trimmed to the real member start.
    """
    errors = []

    def collect(node):
        if node.type == "ERROR":
            errors.append(node)
        for child in node.children:
            collect(child)

    collect(root)
    if not errors:
        return [], {}, {}, {}, set()
    line_starts = [0]
    for index, byte in enumerate(data):
        if byte == 10:
            line_starts.append(index + 1)

    def point(offset):
        index = bisect_right(line_starts, offset) - 1
        return index + 1, offset - line_starts[index] + 1

    specs = []
    by_scope = {}
    scope_nodes = {}
    seen = set()
    for error in errors:
        children = error.children
        for index, keyword in enumerate(children):
            if keyword.type not in _CS_TYPE_KEYWORDS:
                continue
            name_match = re.match(
                rb"\s+(@?[A-Za-z_][A-Za-z0-9_]*)",
                data[keyword.end_byte:])
            if name_match is None:
                continue
            scope = error
            allowed = True
            while scope.parent is not None and scope.parent.type not in _CS_CONTAINERS:
                parent = scope.parent
                if (parent.type == "ERROR" or parent.type in _CS_MEMBER_SCOPES
                        or parent.type in {"base_list", "parameter_list"}):
                    scope = parent
                else:
                    allowed = False
                    break
            if (not allowed or scope.parent is None
                    or scope.parent.type not in _CS_CONTAINERS):
                continue
            semi = _first_semicolon(scope, keyword.end_byte)
            if semi is not None:
                semi_start, semi_end = semi.start_byte, semi.end_byte
            elif (scope.end_byte < len(data)
                  and data[scope.end_byte:scope.end_byte + 1] == b";"):
                semi_start, semi_end = scope.end_byte, scope.end_byte + 1
            else:
                continue
            header = data[keyword.start_byte:semi_start].decode("utf8", "replace")
            header = _strip_cs_comments(header).strip()
            if not _CS_SEMICOLON_HEADER.match(header):
                continue
            cursor = keyword.start_byte - 1
            while cursor >= scope.start_byte and data[cursor] not in b";{}":
                cursor -= 1
            start = cursor + 1 if cursor >= scope.start_byte else scope.start_byte
            start = _skip_ws_comments(data, start, keyword.start_byte)
            if start > keyword.start_byte:
                start = keyword.start_byte
            name = name_match.group(1).decode("utf8", "replace")
            identity = (name, start, semi_end)
            if identity in seen:
                continue
            seen.add(identity)
            start_line, start_col = point(start)
            end_line, end_col = point(semi_end)
            spec = {
                "name": name,
                "start_byte": start,
                "end_byte": semi_end,
                "start_line": start_line,
                "start_col": start_col,
                "end_line": end_line,
                "end_col": end_col,
            }
            specs.append(spec)
            by_scope.setdefault(scope.id, []).append(spec)
            scope_nodes[scope.id] = scope
    trim_starts, trim_points = {}, {}
    empty_merged = set()
    for scope_id, scoped in by_scope.items():
        scoped.sort(key=lambda item: (item["start_byte"], item["end_byte"]))
        scope = scope_nodes[scope_id]
        if scope.type == "ERROR":
            continue
        last_end = max(spec["end_byte"] for spec in scoped)
        pos = _skip_ws_comments(data, last_end, scope.end_byte)
        if pos >= scope.end_byte:
            empty_merged.add(scope_id)
        else:
            trim_starts[scope_id] = pos
            trim_points[scope_id] = point(pos)
    specs.sort(key=lambda item: (item["start_byte"], item["end_byte"]))
    return specs, by_scope, trim_starts, trim_points, empty_merged


def analyze(root, text, path, language):
    """Build the Recovery description for a tree-sitter root node."""
    if not root.has_error:
        return Recovery(language)
    raw = collect_error_sites(root)
    data = text.encode("utf8")
    benign = []
    bad = []
    for node in raw:
        if language == "csharp" and is_collection_expression_artifact(node):
            benign.append(node)
        else:
            bad.append(node)
    type_specs, type_scopes, trim_starts, trim_points, empty_merged = (
        _find_semicolon_types(root, data) if language == "csharp" and bad
        else ([], {}, {}, {}, set()))
    return Recovery(language, raw_sites=raw, bad_sites=bad,
                    benign_ids=[n.id for n in benign],
                    type_specs=type_specs, type_scopes=type_scopes,
                    trim_starts=trim_starts, trim_points=trim_points,
                    empty_merged=empty_merged)


def with_promotions(recovery, root, text, language):
    """Attach JavaScript promotions that are needed by the declaration walk."""
    if not recovery.bad_sites:
        return recovery
    data = text.encode("utf8")
    promotions, containers = find_promotions(
        root, recovery.bad_sites, data, language)
    recovery.promotions = promotions
    recovery.containers = containers
    recovery.promoted_ids = {n.id for n in promotions}
    return recovery
