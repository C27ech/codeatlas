"""Conservative local recovery for Python syntax errors.

The whole-file parse is attempted first.  When a syntax error is confined to a
single top-level/indentation block (typically one broken function body), that
block is blanked to a ``pass`` placeholder while preserving every line number
and all surviving source lines; the file is re-parsed.  Lexically untrustworthy
inputs (unclosed strings/brackets, null bytes, indentation corruption) are not
guessed at: the original error is returned.  A recovered file is explicitly
partial and never claims the removed block was understood.
"""
from __future__ import annotations

import ast
import re
from typing import Any, Dict, List, Optional, Tuple

_DEF_RE = re.compile(r"^(\s*)(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(")
_CLASS_RE = re.compile(r"^(\s*)class\s+([A-Za-z_]\w*)\b")
_TOP_RE = re.compile(r"^\s*(?:async\s+)?def\s+|^\s*class\s+|^\s*(?:if|for|while|with|try|match)\b")

_LEXICAL_MESSAGES = (
    "unterminated", "eol while scanning", "eof while scanning", "scanning string literal",
    "unexpected eof", "was never closed", "null byte", "source code string cannot contain null",
    "invalid non-printable", "line continuation character", "inconsistent use of tabs",
    "unindent does not match", "invalid character", "too many levels", "recursion",
)


def _is_blank_or_comment(line: str) -> bool:
    stripped = line.strip()
    return not stripped or stripped.startswith("#")


def _indent_width(line: str) -> int:
    width = 0
    for ch in line:
        if ch == " ":
            width += 1
        elif ch == "\t":
            width += 4
        else:
            break
    return width


def _lexical_failure(message: str) -> bool:
    low = (message or "").lower()
    return any(hint in low for hint in _LEXICAL_MESSAGES)


def _header(line: str):
    m = _DEF_RE.match(line)
    if m:
        return (_indent_width(line), "def", m.group(2))
    m = _CLASS_RE.match(line)
    if m:
        return (_indent_width(line), "class", m.group(2))
    return None


def _block_end(lines: List[str], start_idx: int, indent: int) -> int:
    """Exclusive 0-based end index of the suite/block beginning at start_idx."""
    i = start_idx + 1
    while i < len(lines):
        if not _is_blank_or_comment(lines[i]) and _indent_width(lines[i]) <= indent:
            return i
        i += 1
    return len(lines)


def _find_enclosing_block(lines: List[str], err_idx: int, err_indent: int):
    """Find nearest function/class block containing the error, else its top-level block."""
    # Header on the error line itself (e.g. malformed parameter list).
    if err_idx < len(lines):
        hdr = _header(lines[err_idx])
        if hdr is not None and hdr[0] == err_indent:
            return err_idx, _block_end(lines, err_idx, hdr[0]), hdr[0], hdr[1], hdr[2], "header"
    # Search upward for the nearest def/class whose block contains the error.
    for k in range(err_idx - 1, -1, -1):
        line = lines[k]
        if _is_blank_or_comment(line):
            continue
        ind = _indent_width(line)
        hdr = _header(line)
        if hdr is not None and ind < err_indent:
            # All lines between the header and the error must be more indented
            # (blank/comment lines allowed), otherwise this block already ended.
            ok = True
            for j in range(k + 1, err_idx + 1):
                if _is_blank_or_comment(lines[j]):
                    continue
                if _indent_width(lines[j]) <= ind:
                    ok = False
                    break
            if ok:
                return k, _block_end(lines, k, ind), ind, hdr[1], hdr[2], "enclosing"
        if ind == 0:
            break
    # Fallback: neutralize the top-level statement/block that contains the error.
    start = err_idx
    for k in range(err_idx, -1, -1):
        if not _is_blank_or_comment(lines[k]) and _indent_width(lines[k]) == 0:
            start = k
            break
        if k == 0:
            start = 0
    end = _block_end(lines, start, _indent_width(lines[start])) if start < len(lines) else len(lines)
    end = max(end, err_idx + 1)
    # Include a trailing malformed continuation line at the error line itself.
    line = lines[err_idx] if err_idx < len(lines) else ""
    hdr = _header(line)
    name = hdr[2] if hdr else None
    kind = hdr[1] if hdr else "statement"
    return start, end, _indent_width(lines[start]) if start < len(lines) else 0, kind, name, "top"


def recover_tree(source: str, path: str = "<memory>", *, max_repairs: int = 12):
    """Try to parse ``source`` with per-block recovery.

    Returns ``(tree, gaps, removed)`` on success or ``(None, gaps, removed)``
    when the input is lexically unsafe or no trustworthy declarations survive.
    ``gaps`` use the shared syntax-gap schema (line/col are 1-based).
    """
    try:
        tree = ast.parse(source, filename=path or "<memory>")
        return tree, [], []
    except SyntaxError as first_error:
        original = first_error
    except (ValueError, TypeError, RecursionError) as exc:
        return None, [{"stage": "parse", "code": "syntax_error", "path": path,
                       "line": 1, "col": 1, "end_line": 1, "end_col": 1,
                       "message": str(exc)}], []

    if _lexical_failure(str(original.msg)):
        return None, [], []
    lines = source.splitlines(keepends=True)
    if not lines:
        return None, [], []
    gaps: List[Dict[str, Any]] = []
    removed: List[Dict[str, Any]] = []
    current = list(lines)
    err: SyntaxError = original
    for _attempt in range(max_repairs):
        if _lexical_failure(str(err.msg)):
            return None, [], []
        err_line = int(getattr(err, "lineno", None) or 1)
        err_col = int(getattr(err, "offset", None) or 1)
        err_idx = max(0, min(len(current) - 1, err_line - 1))
        err_indent = _indent_width(current[err_idx]) if current else 0
        start, end, indent, kind, name, where = _find_enclosing_block(current, err_idx, err_indent)
        gap = {
            "stage": "parse", "code": "syntax_error", "path": path,
            "line": err_line, "col": max(1, err_col),
            "end_line": max(err_line, end),
            "end_col": max(1, (len(current[end - 1].rstrip("\r\n")) + 1) if end > 0 and end <= len(current) else 1),
            "message": "Python 语法错误：%s（行 %d，列 %d）" % (err.msg, err_line, err_col),
            "kind": kind, "name": name,
        }
        gaps.append(gap)
        removed.append({"kind": kind, "name": name, "start_line": start + 1,
                        "end_line": end, "where": where})
        # Replace the broken block with a syntactically neutral pass statement
        # at the same indentation and keep the original line count.
        replacement = [" " * indent + "pass\n"] + ["\n"] * max(0, end - start - 1)
        current[start:end] = replacement
        try:
            tree = ast.parse("".join(current), filename=path or "<memory>")
            return tree, gaps, removed
        except SyntaxError as next_error:
            err = next_error
        except (ValueError, TypeError, RecursionError):
            return None, [], []
    return None, [], []


_VALID_DEF = re.compile(r"^(\s*)(async\s+)?def\s+([A-Za-z_]\w*)\s*\(([^)]*)\)\s*(?:->\s*[^:]+)?\s*:\s*(?:#.*)?$")


def _header_params(text: str) -> List[Dict[str, Any]]:
    params: List[Dict[str, Any]] = []
    if not text.strip():
        return params
    depth = 0
    quote = None
    start = 0
    parts: List[str] = []
    for i, ch in enumerate(text):
        if quote:
            if ch == quote and (i == 0 or text[i - 1] != "\\"):
                quote = None
            continue
        if ch in "'\"`":
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            parts.append(text[start:i]); start = i + 1
    parts.append(text[start:])
    for idx, raw in enumerate(parts):
        raw = raw.strip()
        if not raw or raw in ("/", "*"):
            continue
        name = raw.split(":", 1)[0].split("=", 1)[0].strip().lstrip("*")
        if not re.fullmatch(r"[A-Za-z_]\w*", name or ""):
            continue
        default = raw.split("=", 1)[1].strip() if "=" in raw else None
        kind = "vararg" if raw.startswith("*") and not raw.startswith("**") else (
            "kwarg" if raw.startswith("**") else "arg")
        annotation = raw.split(":", 1)[1].split("=", 1)[0].strip() if ":" in raw and not raw.lstrip("*").startswith(":") else None
        params.append({"name": name, "kind": kind, "annotation": annotation,
                       "default": default, "index": idx})
    return params


def _enclosing_frames(lines: List[str], before_idx: int, target_indent: int):
    """Return stack of enclosing class/def name frames for a header at target_indent."""
    stack: List[Tuple[int, str, str]] = []
    for i in range(0, min(before_idx, len(lines))):
        line = lines[i]
        if _is_blank_or_comment(line):
            continue
        ind = _indent_width(line)
        while stack and ind <= stack[-1][0]:
            stack.pop()
        m = _DEF_RE.match(line)
        if m:
            stack.append((ind, "def", m.group(2)))
            continue
        m = _CLASS_RE.match(line)
        if m:
            stack.append((ind, "class", m.group(2)))
    while stack and target_indent <= stack[-1][0]:
        stack.pop()
    return stack


def valid_removed_stub(source: str, removed: Dict[str, Any], path: str,
                       existing_keys=None) -> Optional[Dict[str, Any]]:
    """Build a declaration-only stub for a removed block with a valid ``def`` header."""
    if removed.get("kind") != "def":
        return None
    lines = source.splitlines()
    idx = int(removed.get("start_line") or 0) - 1
    if idx < 0 or idx >= len(lines):
        return None
    header = lines[idx]
    m = _VALID_DEF.match(header)
    if not m:
        return None
    indent = len(m.group(1).expandtabs(4))
    name = m.group(3)
    frames = _enclosing_frames(lines, idx, indent)
    key = ".".join([frame[2] for frame in frames] + [name])
    existing = existing_keys or set()
    base = key
    n = 2
    while key in existing:
        key = "%s#%d" % (base, n)
        n += 1
    parent_idx = next((i for i in range(len(frames) - 1, -1, -1)
                       if frames[i][1] == "def"), None)
    parent = frames[parent_idx] if parent_idx is not None else None
    parent_key = ".".join(f[2] for f in frames[:parent_idx + 1]) if parent_idx is not None else None
    cls = next((f for f in reversed(frames) if f[1] == "class"), None)
    end_line = int(removed.get("end_line") or idx + 1)
    end_text = lines[end_line - 1] if 0 < end_line <= len(lines) else header
    start_col = indent + 1
    span = {"start_line": idx + 1, "start_col": start_col,
            "end_line": max(idx + 1, end_line), "end_col": len(end_text) + 1,
            "start_offset": 0, "end_offset": 0}
    params = _header_params(m.group(4) or "")
    annotations = [p.get("annotation") for p in params if p.get("annotation")]
    return {
        "key": key, "name": name,
        "qualname": ".".join([f[2] for f in frames] + [name]),
        "span": span,
        "parent_key": parent_key,
        "class_name": cls[2] if cls else None,
        "class_qualname": ".".join([f[2] for f in frames if f[1] == "class"]) or None,
        "class_key": ".".join([f[2] for f in frames if f[1] == "class"]) or None,
        "is_method": bool(frames and frames[-1][1] == "class"),
        "is_nested": bool(parent),
        "is_async": bool(m.group(2)),
        "decorators": [],
        "params": [{"name": p["name"], "annotation": p["annotation"], "kind": p["kind"]}
                   for p in params],
        "returns": (header.split("->", 1)[1].split(":", 1)[0].strip()
                    if "->" in header else None),
        "default_count": sum(1 for p in params if p.get("default") is not None),
        "line": idx + 1,
        "recovered": True, "declaration_only": True,
    }


def declaration_stub(lines: List[str], removed: Dict[str, Any], path: str) -> Optional[Dict[str, Any]]:
    """Optional header record for a removed def (for diagnostics only)."""
    if removed.get("kind") != "def" or not removed.get("name"):
        return None
    idx = int(removed.get("start_line") or 1) - 1
    if not (0 <= idx < len(lines)):
        return None
    line = lines[idx].rstrip("\r\n")
    return {"name": removed["name"], "line": idx + 1,
            "col": _indent_width(line) + 1, "header": line.strip(),
            "removed_end_line": removed.get("end_line")}
