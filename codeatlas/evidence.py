"""ca-evidence-1: bounded, source-grounded evidence for indexed operations.

Evidence is descriptive only.  It never upgrades static candidates to runtime
proofs, never folds constants across languages, and never invents values for
unknown receivers or dynamic dispatch.  Value provenance comes exclusively
from the frontend ``ca-flow-1`` facts attached to the function's first
operation; there is no source-text assignment regex fallback.
"""
from __future__ import annotations

import json
import re
import sqlite3
import zlib
from bisect import bisect_right
from collections import defaultdict
from itertools import chain
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .evidence_expr import MAX_EXPR_CHARS, classify, parse_expression

EVIDENCE_VERSION = "ca-evidence-1"
FLOW_VERSION = "ca-flow-1"
MAX_CONDITIONS = 8
MAX_INPUTS = 8
MAX_CANDIDATES = 8
MAX_SOURCES = 8
MAX_EXPR_BYTES = 128 * 1024
EVIDENCE_BUDGET = 131072
EVIDENCE_KEY_BYTES = len(',"evidence":')
_PY_NAMED_ARG = re.compile(r"^\s*([A-Za-z_]\w*)\s*=(?!=)\s*(.+)$", re.S)
_CS_NAMED_ARG = re.compile(r"^\s*([A-Za-z_]\w*)\s*:\s*(.+)$", re.S)
_STATIC_ROOTS = {
    "string", "String", "int", "Int32", "long", "Int64", "short", "Int16", "byte",
    "Byte", "sbyte", "SByte", "uint", "UInt32", "ulong", "UInt64", "ushort",
    "float", "Float", "double", "Double", "decimal", "Decimal", "bool", "Boolean",
    "char", "Char", "object", "Object", "void", "dynamic", "var", "null", "true",
    "false", "undefined", "number", "boolean", "symbol", "bigint",
}


def _clip(value: Any, limit: int = MAX_EXPR_CHARS) -> str:
    text = "" if value is None else str(value)
    return text if len(text) <= limit else text[:limit]


def _node_for(text: Any) -> Tuple[Dict[str, Any], bool]:
    return parse_expression(text, max_chars=MAX_EXPR_CHARS)


def _schema_size(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf8"))


def _meta_for(reader, part: int) -> Tuple[Optional[Dict[str, Dict[str, Any]]], bool]:
    cache = getattr(reader, "_evidence_meta_cache", None)
    if cache is None:
        cache = {}
        setattr(reader, "_evidence_meta_cache", cache)
    if part in cache:
        return cache[part]
    result = None
    present = False
    try:
        block = int(part) // 64
        row = reader.db.execute("SELECT payload FROM ca_op_meta_blocks WHERE block=?",
                                (block,)).fetchone()
        if row is not None and row[0] is not None:
            data = json.loads(zlib.decompress(row[0]).decode("utf8"))
            if isinstance(data, dict) and str(part) in data:
                result = data.get(str(part))
                present = True
    except (sqlite3.OperationalError, ValueError, TypeError, zlib.error):
        result = None
        present = False
    if result is None:
        try:
            row = reader.db.execute("SELECT payload FROM ca_op_meta WHERE part=?", (part,)).fetchone()
            if row is not None and row[0] is not None:
                result = json.loads(zlib.decompress(row[0]).decode("utf8"))
                present = True
        except (sqlite3.OperationalError, ValueError, TypeError, zlib.error):
            pass
    if len(cache) >= 16:
        cache.pop(next(iter(cache)))
    cache[part] = (result, present)
    return result, present


def _text(reader, key) -> str:
    if key is None:
        return ""
    try:
        return str(reader.text(key) or "")
    except Exception:
        return ""


def _node_row(reader, eid: str):
    try:
        return reader.node(reader.key(eid))
    except Exception:
        return None


def _function_lines(reader, caller_id: str, caller_part: int) -> Tuple[int, int, List[str], str]:
    node = _node_row(reader, caller_id)
    line, last = (int(node["line"]), int(node["line"])) if node is not None else (1, 1)
    try:
        intern = reader.key(caller_id)
        row = reader.db.execute(
            "SELECT line,last FROM ca_fn_span WHERE part=? AND id=? LIMIT 1",
            (caller_part, intern)).fetchone()
        if row is not None:
            line = int(row[0] or line)
            last = int(row[1] or last)
    except sqlite3.OperationalError:
        pass
    hi = min(last if last >= line else line + 30, line + 200)
    texts: Dict[int, str] = {}
    try:
        texts = reader._window(caller_part, line, min(hi, line + 40))
        if hasattr(reader, "_window") and last > line + 40:
            texts.update(reader._window(caller_part, line + 41, hi))
    except Exception:
        try:
            if hasattr(reader, "source"):
                full = reader.source(caller_part)
                texts = {n: full[n - 1] for n in range(line, min(len(full), hi) + 1)}
        except Exception:
            texts = {}
    ordered = [texts.get(n, "") for n in range(line, hi + 1)]
    return line, last, ordered, texts.get(line, "")


def _balanced(text: str, start: int, op: str = "(", cl: str = ")") -> int:
    depth = 0
    i = start
    quote = None
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in "'\"`":
            quote = ch
            i += 1
            continue
        if ch == op:
            depth += 1
        elif ch == cl:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _split_top(text: str, sep: str = ",") -> List[str]:
    parts: List[str] = []
    depth = 0
    quote = None
    start = 0
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in "'\"`":
            quote = ch
        elif ch in "([{<":
            depth += 1
        elif ch in ")]}>":
            depth = max(0, depth - 1)
        elif ch == sep and depth == 0:
            parts.append(text[start:i])
            start = i + 1
        i += 1
    parts.append(text[start:])
    return parts


def _strip_parens(text: str) -> str:
    text = text.strip()
    while len(text) >= 2 and text[0] == "(":
        close = _balanced(text, 0)
        if close != len(text) - 1:
            break
        text = text[1:-1].strip()
    return text


def _parse_params(header: str, language: str) -> List[str]:
    """Signature parameter names for mapping call argument slots (not values)."""
    open_i = -1
    depth_angle = 0
    for i, ch in enumerate(header):
        if ch == "<":
            depth_angle += 1
        elif ch == ">":
            depth_angle = max(0, depth_angle - 1)
        elif ch == "(" and depth_angle == 0:
            open_i = i
            break
    if open_i < 0:
        return []
    close_i = _balanced(header, open_i)
    if close_i < 0:
        return []
    inside = header[open_i + 1:close_i].strip()
    if not inside:
        return []
    names: List[str] = []
    for raw in _split_top(inside):
        part = raw.strip()
        if not part:
            continue
        if part in ("...", "void") and language == "c":
            continue
        part = re.sub(r"^\s*\[[^\]]+\]\s*", "", part)
        part = re.sub(r"^\s*@\w+(?:\([^)]*\))?\s*", "", part)
        part = _split_top(part, "=")[0].strip()
        if language in ("python", "gdscript"):
            part = _split_top(part, ":")[0].strip()
        if not part:
            continue
        cleaned = re.sub(r"[*&]+", " ", part)
        ids = re.findall(r"[A-Za-z_]\w*", cleaned)
        if not ids:
            continue
        name = ids[0] if language in ("python", "gdscript") else ids[-1]
        if name and name not in names:
            names.append(name)
    return names


def _parse_function_params(reader, caller_id: str, part: int, language: str
                           ) -> Tuple[int, int, List[str], Dict[int, str]]:
    start, last, lines, _first = _function_lines(reader, caller_id, part)
    header = ""
    for line in lines[:24]:
        header += line + "\n"
        if header.count("(") > 0 and _balanced(header, header.find("(")) >= 0:
            break
    return start, last, _parse_params(header, language), {}


def _edges(reader, op_row) -> List[Dict[str, Any]]:
    out = []
    op_id = op_row["id"]
    part = op_row["part"]
    try:
        intern = reader.key(op_id) if not isinstance(op_id, int) else op_id
        rows = reader.active("ca_edge", "t.src=? AND t.part=?", (intern, part)).fetchall()
    except Exception:
        rows = []
    for r in rows:
        kind = _text(reader, r["kind"])
        if kind not in ("CALLS", "MAY_CALL", "READS", "WRITES"):
            continue
        dst = _text(reader, r["dst"])
        node = _node_row(reader, dst) if dst else None
        if node is None:
            continue
        node_kind = _text(reader, node["kind"])
        if kind in ("CALLS", "MAY_CALL") and node_kind != "function":
            continue
        if kind in ("READS", "WRITES") and node_kind != "field":
            continue
        out.append({"kind": kind, "dst": dst, "certainty": _text(reader, r["certainty"]),
                    "name": _text(reader, node["name"]),
                    "qualified": _text(reader, node["qualified"])})
    return out


def _fn_ops(reader, part: int, caller_id: str) -> List[Dict[str, Any]]:
    cache = getattr(reader, "_evidence_fn_ops", None)
    if cache is None:
        cache = {}
        setattr(reader, "_evidence_fn_ops", cache)
    key = (part, caller_id)
    if key in cache:
        return cache[key]
    out = []
    try:
        caller_intern = reader.key(caller_id)
        rows = reader.db.execute(
            """SELECT id,kind,line,col,label FROM ca_operation
               WHERE part=? AND caller=? ORDER BY line,col,id""", (part, caller_intern)).fetchall()
        meta_map = None
        try:
            from .local_flow import fn_op_meta
            try:
                _path = reader.path(int(part)) or ""
            except Exception:
                _path = ""
            meta_map = fn_op_meta(reader, int(part), str(_path), caller_id)
        except Exception:
            meta_map = None
        if meta_map is None:
            meta_map, _present = _meta_for(reader, part)
        for row in rows:
            oid = _text(reader, row[0])
            rec = (meta_map or {}).get(oid) or {}
            out.append({"id": oid, "kind": _text(reader, row[1]), "line": row[2], "col": row[3],
                        "label": _text(reader, row[4]), "meta": rec})
    except sqlite3.OperationalError:
        out = []
    if len(cache) >= 32:
        cache.pop(next(iter(cache)))
    cache[key] = out
    return out


def _target_from_meta(rec: Dict[str, Any], site: Dict[str, Any]) -> str:
    display = str(rec.get("d") or "")
    if not display:
        source = str(rec.get("s") or "")
        if source:
            display = _lhs_of_assignment(source) or source
        else:
            label = str(site.get("label") or "")
            for prefix in ("写入 ", "读取 "):
                if label.startswith(prefix):
                    display = label[len(prefix):]
                    break
    return display.strip()


def _lhs_of_assignment(source: str) -> str:
    m = re.match(r"\s*([^=!<>]+?)\s*(?:[+\-*/%&|^]|\*\*|<<|>>|\?\?)?=(?!=)", source)
    return m.group(1).strip() if m else ""


def _split_assignment(source: str) -> Tuple[str, str, str]:
    depth = 0
    quote = None
    i = 0
    while i < len(source):
        ch = source[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in "'\"`":
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        elif ch == "=" and depth == 0:
            prev = source[i - 1] if i > 0 else ""
            nxt = source[i + 1] if i + 1 < len(source) else ""
            if prev in "=!<>" or nxt in "=:":
                pass
            else:
                j = i
                while j > 0 and source[j - 1] in "+-*/%&|^<>?":
                    j -= 1
                op = source[j:i + 1]
                if op not in ("=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=",
                              "<<=", ">>=", ">>>=", "**=", "??="):
                    if not re.fullmatch(r"(?:\*\*|<<|>>|>>>|\?\?|[+\-*/%&|^])?=", op):
                        op = "="
                        j = i
                return source[:j].strip(), op, source[i + 1:].strip()
        i += 1
    return "", "", ""


def _receiver_root(text: str) -> str:
    node, _ = _node_for(text)
    cur = node
    while isinstance(cur, dict) and cur.get("kind") in ("member", "index", "group"):
        ch = cur.get("children") or []
        if not ch:
            break
        cur = ch[0]
    return str(cur.get("name") or "") if isinstance(cur, dict) and cur.get("kind") == "reference" else ""


def _root_ref(node: Dict[str, Any]) -> str:
    cur = node
    while isinstance(cur, dict):
        if cur.get("kind") == "reference":
            return str(cur.get("name") or "")
        if cur.get("kind") in ("member", "index"):
            ch = cur.get("children") or []
            if not ch:
                return ""
            cur = ch[0]
        else:
            return ""
    return ""


def _condition_list(meta: Dict[str, Any], site: Dict[str, Any],
                    fn_ops: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], bool]:
    raw = meta.get("gd")
    details: List[Dict[str, Any]] = []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            raw_text = str(item.get("text", ""))
            text = _clip(raw_text)
            if not text:
                continue
            try:
                line = int(item.get("line") or site.get("line") or 1)
            except (TypeError, ValueError):
                line = int(site.get("line") or 1)
            node, truncated = _node_for(text)
            c = {"text": text, "taken": bool(item.get("taken", True)), "line": line, "node": node}
            if truncated or len(raw_text) > MAX_EXPR_CHARS:
                c["truncated"] = True
            details.append(c)
        if len(details) > MAX_CONDITIONS:
            return details[:MAX_CONDITIONS], True
        return details, False
    guards = site.get("guards") or []
    for g in guards if isinstance(guards, list) else []:
        text = str(g)
        taken = True
        if text.startswith("!(") and text.endswith(")") and _balanced(text[1:], 0) == len(text) - 2:
            text = text[2:-1]
            taken = False
        line = int(site.get("line") or 1)
        norm = _strip_parens(text).replace(" ", "")
        for o in fn_ops:
            if o["kind"] == "branch":
                test = str((o.get("meta") or {}).get("t") or "")
                if test and (_strip_parens(test).replace(" ", "") == norm or
                             _strip_parens(test).replace(" ", "") == _strip_parens("!" + text).replace(" ", "")):
                    if o["line"] <= int(site.get("line") or 1):
                        line = o["line"]
        raw_text = text
        node, truncated = _node_for(text)
        c = {"text": _clip(text), "taken": taken, "line": line, "node": node}
        if truncated or len(raw_text) > MAX_EXPR_CHARS:
            c["truncated"] = True
        details.append(c)
    if len(details) > MAX_CONDITIONS:
        return details[:MAX_CONDITIONS], True
    return details, False


def _binding(targets: List[Dict[str, Any]]) -> str:
    if not targets:
        return "unresolved"
    if len(targets) == 1:
        return "resolved"
    return "candidate"


# --------------------------------------------------------------------------
# Shared flow reachability resolver
# --------------------------------------------------------------------------

def _simple_predicate(text: str) -> Tuple[str, bool]:
    """Recognize only a bare binding, possibly parenthesized or negated."""
    t = text.strip()
    inverted = False
    while t:
        if t.startswith("(") and _balanced(t, 0) == len(t) - 1:
            t = t[1:-1].strip()
        elif t.startswith("!") or t.startswith("not "):
            inverted = not inverted
            t = t[1 if t[0] == "!" else 4:].strip()
        else:
            break
    return (t, inverted) if t.isidentifier() else ("", False)


def _version_guards(flow: Dict[str, Any]) -> None:
    """Index predicate identity once per query-local function.

    Opposite arms of one test are exclusive. Different tests can share a
    predicate only for one unambiguous, unescaped local value version.
    A straight-line self-negation flips polarity. Any other write separates
    the versions. Keep the original text and coordinates for display.
    """
    if flow.get("_guards_indexed"):
        return
    events = flow.get("events") or []
    sites = flow.get("sites") or {}
    names = defaultdict(list)
    for b in flow.get("bindings") or []:
        if b.get("kind") in ("param", "local"):
            names[b["name"]].append(b)
    unique = {n: bs[0]["id"] for n, bs in names.items()
              if len(bs) == 1 and not bs[0].get("escaped")}
    by_id = {bid: name for name, bid in unique.items()}
    branches = defaultdict(list)
    for site in sites.values():
        if site.get("category") == "branch":
            branches[site["line"]].append(site["col"])
    for cols in branches.values():
        cols.sort()

    # Within a function a write version is identified by its binding and
    # source position. Conditional writes cannot propagate a negation.
    positions = defaultdict(list)
    versions = defaultdict(list)
    writes = (ev for ev in events if ev.get("binding") in by_id and ev.get("kind") != "param")
    for ev in sorted(writes, key=lambda e: (e["line"], e["col"])):
        bid = ev.get("binding")
        pos = (ev["line"], ev["col"])
        positions[bid].append(pos)
        seq = versions[bid]
        name, flipped = _simple_predicate(ev.get("rhs_text") or "")
        if (ev.get("kind") == "assign" and ev.get("op") == "=" and
                not any(ev.get(k) for k in ("guards", "loop", "try", "unknown")) and
                name == by_id[bid] and flipped):
            previous, parity = seq[-1] if seq else (0, False)
            seq.append((previous, not parity))
        else:
            seq.append((len(seq) + 1, False))

    for item in chain(events, sites.values()):
        if not item.get("guards"):
            continue
        indexed = []
        for g in item["guards"]:
            line = g.get("line") or item["line"]
            cols = branches.get(line, ())
            last = item["col"] if line == item["line"] else float("inf")
            i = bisect_right(cols, last)
            col = g.get("col") or (cols[i-1] if i else 0)
            text = g.get("text") or ""
            taken = bool(g.get("taken", True))
            name, flipped = _simple_predicate(text)
            bid = unique.get(name)
            if bid is None:
                # Never strip whitespace inside string literals, or assume
                # that two calls to a predicate produce the same result.
                atom = (("site", line, col, text), taken)
            else:
                i = bisect_right(positions[bid], (line, col))
                version, parity = versions[bid][i-1] if i else (0, False)
                atom = (("binding", bid, version), taken ^ flipped ^ parity)
            indexed.append(dict(g, _atom=atom))
        item["guards"] = indexed
    flow["_guards_indexed"] = True


def _guard_atoms(guards: Any) -> list:
    return [g["_atom"] for g in guards or ()]


def _guards_conflict(event_guards: Any, context_guards: Any) -> bool:
    ekeys = defaultdict(set)
    for text, taken in _guard_atoms(event_guards):
        ekeys[text].add(taken)
    for text, taken in _guard_atoms(context_guards):
        if text in ekeys and taken not in ekeys[text]:
            return True
    return False


def _guards_dominate(event_guards: Any, context_guards: Any) -> bool:
    ctx = set(_guard_atoms(context_guards))
    return all(atom in ctx for atom in _guard_atoms(event_guards))


class _Ctx:
    __slots__ = ("guards", "loop", "try_", "query_offset", "query_pos",
                 "exclude_ids", "exclude_positions")

    def __init__(self, guards=(), loop=False, try_=False, query_offset=None,
                 query_pos=None, exclude_ids=(), exclude_positions=()):
        self.guards = list(guards or [])
        self.loop = bool(loop)
        self.try_ = bool(try_)
        self.query_offset = query_offset
        self.query_pos = query_pos
        self.exclude_ids = set(exclude_ids or ())
        self.exclude_positions = set(exclude_positions or ())


class _FlowResolver:
    def __init__(self, flow: Dict[str, Any], fn_ops: List[Dict[str, Any]],
                 language: str, site: Optional[Dict[str, Any]] = None):
        _version_guards(flow)
        self.flow = flow
        self.fn_ops = fn_ops
        self.language = language
        self.site = site or {}
        self.bindings = {b.get("id"): b for b in (flow.get("bindings") or [])
                         if isinstance(b, dict) and b.get("id")}
        self.events = [e for e in (flow.get("events") or []) if isinstance(e, dict)]
        self.events_by_binding = defaultdict(list)
        for ev in self.events:
            bid = ev.get("binding")
            if bid:
                self.events_by_binding[bid].append(ev)
        for evs in self.events_by_binding.values():
            evs.sort(key=lambda e: (e.get("offset") if e.get("offset") is not None else 0,
                                    e.get("line") or 0, e.get("col") or 0, e.get("id") or ""))
        self.flow_site = None
        key = f"{self.site.get('line')}:{self.site.get('col')}:{self.site.get('kind')}"
        sites = flow.get("sites") or {}
        if isinstance(sites, dict):
            candidate = sites.get(key)
            if isinstance(candidate, dict):
                self.flow_site = candidate
        self.gaps = set()
        self.more = False
        self.truncated_sources = False

    # ------------------------------------------------------------ matching
    def _op_for_event(self, event: Dict[str, Any], binding: Dict[str, Any]) -> Optional[str]:
        if not binding or binding.get("kind") != "field":
            return None
        matches = [o for o in self.fn_ops
                   if o.get("kind") == "write" and o.get("line") == event.get("line")
                   and o.get("col") == event.get("col")]
        if len(matches) == 1:
            return matches[0]["id"]
        if len(matches) > 1:
            field = binding.get("field") or binding.get("name")
            for op in matches:
                display = _target_from_meta(op.get("meta") or {}, {"label": op.get("label", "")})
                if display == event.get("target") or display.rsplit(".", 1)[-1] == field:
                    return op["id"]
        return None

    def _call_op_for_text(self, text: str, line: Optional[int]) -> Optional[str]:
        if not text:
            return None
        candidates = [o for o in self.fn_ops if o.get("kind") == "call"
                      and (line is None or o.get("line") == line)]
        matched = []
        for op in candidates:
            ce = str((op.get("meta") or {}).get("ce") or "")
            if ce and ce in text:
                matched.append(op)
        if len(matched) == 1:
            return matched[0]["id"]
        if matched:
            # Prefer the outermost call: the callee whose spelling starts
            # earliest in the RHS text (and, on ties, the longest spelling).
            def _score(op):
                ce = str((op.get("meta") or {}).get("ce") or "")
                at = text.find(ce)
                return (at if at >= 0 else 1 << 30, -len(ce), op.get("col") or 0)
            return sorted(matched, key=_score)[0]["id"]
        if len(candidates) == 1:
            return candidates[0]["id"]
        return None

    # ---------------------------------------------------------- reachability
    def _event_before(self, event: Dict[str, Any], ctx: _Ctx) -> bool:
        if ctx.query_offset is not None and event.get("offset") is not None:
            return int(event["offset"]) < int(ctx.query_offset)
        if ctx.query_pos is None:
            return True
        return (event.get("line") or 0, event.get("col") or 0) < ctx.query_pos

    def _reachable(self, binding_id: str, ctx: _Ctx) -> List[Dict[str, Any]]:
        out = []
        for ev in self.events_by_binding.get(binding_id, []):
            if ev.get("id") in ctx.exclude_ids:
                continue
            if (ev.get("line"), ev.get("col")) in ctx.exclude_positions:
                continue
            if not self._event_before(ev, ctx):
                continue
            if _guards_conflict(ev.get("guards") or [], ctx.guards):
                continue
            out.append(ev)
        return out

    @staticmethod
    def _definite(ev: Dict[str, Any], ctx: _Ctx) -> bool:
        if ev.get("try"):
            return False
        if ev.get("loop") and not ctx.loop:
            return False
        return _guards_dominate(ev.get("guards") or [], ctx.guards)

    @staticmethod
    def _test_polarities(events: Iterable[Dict[str, Any]], ctx: _Ctx) -> Dict[tuple, set]:
        groups: Dict[tuple, set] = defaultdict(set)
        context = set(_guard_atoms(ctx.guards))
        for ev in events:
            if ev.get("try"):
                continue
            if ev.get("loop") and not ctx.loop:
                continue
            keys = _guard_atoms(ev.get("guards"))
            if len(keys) == 1:
                groups[keys[0][0]].add(keys[0][1])
                continue
            for idx, (text, taken) in enumerate(keys):
                rest = [k for j, k in enumerate(keys) if j != idx]
                if all(atom in context for atom in rest):
                    groups[text].add(taken)
        return groups

    def _overridden(self, events: List[Dict[str, Any]], index: int, ctx: _Ctx) -> bool:
        for later in events[index + 1:]:
            if later.get("try"):
                continue
            if later.get("loop") and not ctx.loop:
                continue
            if _guards_dominate(later.get("guards") or [], ctx.guards):
                return True
        groups = self._test_polarities(events[index + 1:], ctx)
        return any(len(vals) >= 2 for vals in groups.values())

    def _covers(self, sources: List[Dict[str, Any]], ctx: _Ctx) -> bool:
        for ev in sources:
            if self._definite(ev, ctx):
                return True
        groups = self._test_polarities(sources, ctx)
        return any(len(vals) >= 2 for vals in groups.values())

    def _select(self, binding: Dict[str, Any], ctx: _Ctx) -> Optional[Dict[str, Any]]:
        bid = binding.get("id")
        reachable = self._reachable(bid, ctx)
        if not reachable:
            return None
        sources = [ev for idx, ev in enumerate(reachable)
                   if not self._overridden(reachable, idx, ctx)]
        if not sources:
            sources = reachable[-1:]
        entries = [self._source_entry(ev, binding) for ev in sources]
        covered = self._covers(sources, ctx)
        definite_any = any(self._definite(ev, ctx) for ev in sources)
        multi = bool(len(sources) > 1 or not definite_any)
        if not covered and entries:
            entries.append({"op": None, "event": None, "kind": "uninitialized",
                            "line": None, "col": None, "offset": None,
                            "conditions": [], "value": None})
        if len(entries) > MAX_SOURCES:
            entries = entries[-MAX_SOURCES:]
            self.more = True
            self.truncated_sources = True
            self.gaps.add("sources_truncated")
        if multi:
            self.gaps.add("multiple_sources")
        if any(ev.get("try") for ev in sources):
            self.gaps.add("exception_path_unknown")
        if any(ev.get("loop") and not ctx.loop for ev in sources):
            self.gaps.add("loop_may_not_execute")
        return {"sources": sources, "entries": entries, "multi": multi,
                "covered": covered, "primary": sources[-1]}

    def _source_entry(self, ev: Dict[str, Any], binding: Dict[str, Any]) -> Dict[str, Any]:
        value = ev.get("rhs_text")
        return {"op": self._op_for_event(ev, binding), "event": ev.get("id"),
                "kind": ev.get("kind"), "line": ev.get("line"), "col": ev.get("col"),
                "offset": ev.get("offset"),
                "conditions": [{"text": g.get("text", ""),
                                "taken": bool(g.get("taken", True)),
                                "line": g.get("line")}
                               for g in ev.get("guards") or [] if isinstance(g, dict)],
                "value": value if value not in (None, "") else None}

    # ------------------------------------------------------------ resolving
    def _event_ctx(self, event: Dict[str, Any]) -> _Ctx:
        return _Ctx(guards=event.get("guards") or [], loop=event.get("loop", False),
                    try_=event.get("try", False), exclude_ids={event.get("id")})

    def _ref_ctx(self, event: Dict[str, Any], ref: Dict[str, Any]) -> _Ctx:
        return _Ctx(guards=event.get("guards") or [], loop=event.get("loop", False),
                    try_=event.get("try", False),
                    query_offset=ref.get("offset"),
                    query_pos=(ref.get("line") or 0, ref.get("col") or 0),
                    exclude_ids={event.get("id")})

    def _match_ref(self, refs: List[Dict[str, Any]], display: str) -> Optional[Dict[str, Any]]:
        if not refs:
            return None
        norm = lambda s: re.sub(r"\s+", "", str(s or ""))
        target = norm(display)
        for ref in refs:
            if norm(ref.get("display")) == target:
                return ref
        if len(refs) == 1:
            return refs[0]
        for ref in refs:
            if norm(ref.get("name")) and norm(ref.get("name")) == target:
                return ref
        return None

    def _call_op_for_event(self, event: Dict[str, Any]) -> Optional[str]:
        return self._call_op_for_text(event.get("rhs_text") or "", event.get("line"))

    def _trace_rhs(self, binding: Dict[str, Any], event: Dict[str, Any],
                   chain: List[Dict[str, Any]]) -> Dict[str, Any]:
        rhs_text = str(event.get("rhs_text") or "")
        node, _trunc = _node_for(rhs_text)
        kind = node.get("kind")
        # Unwrap await/group/new-like unary wrappers for classification.
        while kind == "unary" and node.get("children"):
            inner = node["children"][0]
            if not isinstance(inner, dict):
                break
            node = inner
            kind = node.get("kind")
        value_refs = [r for r in event.get("refs") or []
                      if isinstance(r, dict) and r.get("role") not in ("target", "callee")]
        if kind == "literal":
            return {"kind": "literal", "text": rhs_text, "origin_op": None,
                    "multi_source": False, "chain": list(chain)}
        if kind == "reference":
            display = str(node.get("text") or "").strip()
            ref = self._match_ref(value_refs, display)
            if ref is not None:
                return self.resolve_ref(ref, self._ref_ctx(event, ref), chain=chain)
            self.gaps.add("flow_facts_unavailable")
            return {"kind": "unknown", "text": rhs_text, "reason": "rhs_ref_missing",
                    "origin_op": None, "multi_source": False, "chain": list(chain)}
        if kind == "member":
            display = str(node.get("text") or "").strip()
            ref = self._match_ref(value_refs, display)
            if ref is not None:
                return self.resolve_ref(ref, self._ref_ctx(event, ref), chain=chain)
            if _static_root(display):
                return {"kind": "literal", "text": rhs_text, "origin_op": None,
                        "multi_source": False, "chain": list(chain)}
            self.gaps.add("flow_facts_unavailable")
            return {"kind": "unknown", "text": rhs_text, "reason": "rhs_ref_missing",
                    "origin_op": None, "multi_source": False, "chain": list(chain)}
        if kind == "call":
            return {"kind": "call", "text": rhs_text,
                    "origin_op": self._call_op_for_event(event),
                    "multi_source": False, "chain": list(chain)}
        if kind in ("binary", "conditional", "index"):
            operands = []
            for ref in value_refs[:MAX_INPUTS]:
                origin = self.resolve_ref(ref, self._ref_ctx(event, ref), chain=())
                operands.append(origin)
            result = {"kind": "expression", "text": rhs_text, "origin_op": None,
                      "multi_source": any(o.get("multi_source") for o in operands),
                      "chain": list(chain), "operands": operands}
            for origin in operands:
                if origin.get("sources"):
                    result["sources"] = origin["sources"]
                    break
            return result
        # Unknown / unsupported RHS expression: keep text, do not guess.
        self.gaps.add("value_expression_unresolved")
        return {"kind": "unknown", "text": rhs_text, "reason": "unsupported_expression",
                "origin_op": None, "multi_source": False, "chain": list(chain)}

    def _entry_for(self, binding: Dict[str, Any], event: Dict[str, Any]) -> Dict[str, Any]:
        kind = "field_assignment" if binding.get("kind") == "field" else "local_assignment"
        return {"kind": kind, "name": binding.get("name") or event.get("name"),
                "line": event.get("line"), "col": event.get("col"),
                "text": event.get("rhs_text") or "", "event": event.get("id"),
                "offset": event.get("offset")}

    def _trace_event(self, binding: Dict[str, Any], event: Dict[str, Any],
                     chain: List[Dict[str, Any]]) -> Dict[str, Any]:
        kind = event.get("kind")
        if kind == "param":
            return {"kind": "parameter", "name": binding.get("name") or event.get("name"),
                    "line": event.get("line"), "col": event.get("col"),
                    "offset": event.get("offset"), "binding": binding.get("id"),
                    "origin_op": None, "multi_source": False, "chain": list(chain)}
        entry = self._entry_for(binding, event)
        chain2 = list(chain) + [entry]
        if kind == "capture" or event.get("unknown"):
            self.gaps.add("uninitialized_or_unknown")
            if kind == "capture":
                self.gaps.add("callback_or_capture_unknown")
            reason = "capture" if kind == "capture" else "unknown_event"
            return {"kind": "unknown", "text": event.get("rhs_text") or binding.get("name") or "",
                    "reason": reason, "binding": binding.get("id"),
                    "origin_op": None, "multi_source": False, "chain": chain2}
        op = str(event.get("op") or "=")
        if kind == "update" or op not in ("=", "for", "as"):
            old_ctx = _Ctx(guards=event.get("guards") or [], loop=event.get("loop", False),
                           try_=event.get("try", False), query_offset=event.get("offset"),
                           query_pos=(event.get("line") or 0, event.get("col") or 0),
                           exclude_ids={event.get("id")})
            old = self.resolve_ref({"binding": binding.get("id"), "display": binding.get("name")},
                                   old_ctx, chain=())
            if old.get("kind") == "unknown":
                self.gaps.add("uninitialized_or_unknown")
            if event.get("rhs_text"):
                rhs = self._trace_rhs(binding, event, [])
            else:
                rhs = None
            target = event.get("target") or binding.get("name") or ""
            text = target
            if op not in ("++", "--"):
                text = f"{target} {op}" + (f" {event.get('rhs_text')}" if event.get("rhs_text") else "")
            else:
                text = target + op
            origin = {"kind": "update", "operator": op, "name": binding.get("name"),
                      "text": text, "old_value": old, "rhs": rhs,
                      "binding": binding.get("id"),
                      "origin_op": self._op_for_event(event, binding),
                      "multi_source": bool(old.get("multi_source")),
                      "chain": chain2}
            if old.get("multi_source"):
                origin["sources"] = old.get("sources") or []
                self.gaps.add("multiple_sources")
            return origin
        rhs_origin = self._trace_rhs(binding, event, chain2)
        return rhs_origin

    def _field_origin(self, binding: Dict[str, Any], display: str,
                      primary: Dict[str, Any], selection: Dict[str, Any],
                      chain: List[Dict[str, Any]]) -> Dict[str, Any]:
        entry = self._entry_for(binding, primary)
        chain2 = list(chain) + [entry]
        kind = primary.get("kind")
        value: Dict[str, Any]
        if kind == "field_init":
            # The initializer describes construction, not necessarily the
            # value on entry to an instance method.
            value = {"kind": "unknown", "text": primary.get("rhs_text") or "",
                     "reason": "initializer_only", "origin_op": None,
                     "multi_source": False, "chain": []}
            self.gaps.add("field_entry_value_unknown")
        elif kind == "capture" or primary.get("unknown") or kind == "param":
            if kind == "capture":
                self.gaps.add("callback_or_capture_unknown")
            self.gaps.add("uninitialized_or_unknown")
            value = {"kind": "unknown", "text": primary.get("rhs_text") or binding.get("name") or "",
                     "reason": "capture" if kind == "capture" else "unknown_event",
                     "origin_op": None, "multi_source": False, "chain": []}
        else:
            op = str(primary.get("op") or "=")
            if kind == "update" or op not in ("=", "for", "as"):
                value = self._trace_event(binding, primary, [])
            else:
                value = self._trace_rhs(binding, primary, [])
        receiver = binding.get("receiver") or "this"
        origin = {
            "kind": "field", "text": display, "receiver": receiver,
            "receiver_kind": "self" if receiver in ("this", "self") else receiver,
            "origin_op": None if selection["multi"] else self._op_for_event(primary, binding),
            "multi_source": bool(selection["multi"] or value.get("multi_source")),
            "binding": binding.get("id"), "value": value,
            "chain": chain2 + list(value.get("chain") or []),
        }
        return origin

    def _binding_origin(self, binding: Dict[str, Any], display: str,
                        selection: Dict[str, Any], chain: List[Dict[str, Any]]) -> Dict[str, Any]:
        primary = selection["primary"]
        if binding.get("kind") == "field":
            origin = self._field_origin(binding, display, primary, selection, chain)
        else:
            origin = self._trace_event(binding, primary, chain)
        inner_multi = bool(origin.get("multi_source"))
        multi = bool(selection["multi"] or inner_multi)
        origin["multi_source"] = multi
        if selection["multi"]:
            origin["sources"] = selection["entries"]
            origin["origin_op"] = None
        elif inner_multi:
            if not origin.get("sources"):
                origin["sources"] = selection["entries"]
        return origin

    def resolve_ref(self, ref: Dict[str, Any], ctx: _Ctx,
                    chain: Sequence[Dict[str, Any]] = ()) -> Dict[str, Any]:
        chain_list = list(chain)
        display = str(ref.get("display") or ref.get("name") or "")
        bid = ref.get("binding")
        if not bid:
            self.gaps.add("uninitialized_or_unknown")
            return {"kind": "unknown", "text": display, "reason": "unresolved_binding",
                    "origin_op": None, "multi_source": False, "binding": None,
                    "chain": chain_list}
        binding = self.bindings.get(bid)
        if binding is None:
            self.gaps.add("flow_facts_unavailable")
            return {"kind": "unknown", "text": display, "reason": "binding_not_in_flow",
                    "origin_op": None, "multi_source": False, "binding": bid,
                    "chain": chain_list}
        selection = self._select(binding, ctx)
        if binding.get("escaped"):
            self.gaps.add("escaped_or_unknown")
            origin = {"kind": "unknown", "text": display, "reason": "escaped_or_unknown",
                      "origin_op": None, "multi_source": True, "binding": bid,
                      "chain": chain_list}
            if selection and selection["sources"]:
                origin["sources"] = selection["entries"]
                self.gaps.add("multiple_sources")
            return origin
        if not selection or not selection["sources"]:
            self.gaps.add("uninitialized_or_unknown")
            return {"kind": "unknown", "text": display, "reason": "uninitialized_or_unknown",
                    "origin_op": None, "multi_source": False, "binding": bid,
                    "chain": chain_list}
        origin = self._binding_origin(binding, display, selection, chain_list)
        if origin.get("kind") == "unknown":
            self.gaps.add("uninitialized_or_unknown")
        return origin

    def resolve_site_ref(self, ref: Dict[str, Any]) -> Dict[str, Any]:
        site = self.flow_site or {}
        guards = site.get("guards") or []
        ctx = _Ctx(guards=guards, loop=site.get("loop", False), try_=site.get("try", False),
                   query_offset=ref.get("offset"),
                   query_pos=(ref.get("line") or 0, ref.get("col") or 0),
                   exclude_positions={(self.site.get("line"), self.site.get("col"))})
        return self.resolve_ref(ref, ctx, chain=())


def _static_root(display: str) -> bool:
    text = str(display or "").strip()
    if not text:
        return False
    root = re.split(r"\.|->|\[|\?", text, 1)[0].strip()
    return root in _STATIC_ROOTS


def _iter_input_refs(site: Dict[str, Any]) -> List[Dict[str, Any]]:
    out = []
    for ref in site.get("refs") or []:
        if not isinstance(ref, dict):
            continue
        if ref.get("role") in ("target", "callee", "condition"):
            continue
        if _static_root(str(ref.get("display") or "")):
            continue
        out.append(ref)
    return out


def _arg_refs_for(site: Dict[str, Any], arg_index: int) -> List[Dict[str, Any]]:
    refs = [r for r in (site.get("refs") or []) if isinstance(r, dict)
            and r.get("role") not in ("target", "callee")]
    own = [r for r in refs if r.get("arg_index") == arg_index]
    if own:
        return own
    return [r for r in refs if r.get("arg_index") is None]


# --------------------------------------------------------------------------
# Evidence construction
# --------------------------------------------------------------------------

def _base_evidence(meta: Optional[Dict[str, Any]], meta_present: bool,
                   site: Dict[str, Any], fn_ops: List[Dict[str, Any]],
                   language: str, op_edges: List[Dict[str, Any]], reader,
                   op_row, flow: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    meta = meta or {}
    gaps: List[str] = []
    more = False
    truncated_fields: List[str] = []
    op_id = str(site.get("id") or "")
    kind = str(site.get("kind") or "")
    op_line = int(site.get("line") or 1)
    op_col = int(site.get("col") or 1)
    display = _target_from_meta(meta, site)
    source = str(meta.get("s") or "")
    callee_expr = str(meta.get("ce") or "")
    test_text = str(meta.get("t") or "")
    if not meta_present:
        gaps.append("evidence_metadata_unavailable")
        more = True
        truncated_fields.append("metadata")
    # ---------------- site span ----------------
    span_meta = meta.get("sp")
    end_line, end_col = op_line, op_col
    if isinstance(span_meta, list) and len(span_meta) >= 2:
        try:
            end_line, end_col = int(span_meta[0] or op_line), int(span_meta[1] or op_col)
        except (TypeError, ValueError):
            pass
    else:
        ref_text = display or callee_expr or test_text or str(site.get("source_line") or "")
        newlines = ref_text.count("\n")
        end_line = op_line + newlines
        if newlines == 0 and ref_text:
            end_col = op_col + len(ref_text.encode("utf8"))
    site_out = {"path": site.get("path"), "line": op_line, "col": op_col,
                "end_line": max(op_line, end_line), "end_col": max(1, end_col)}
    # ---------------- conditions ----------------
    conditions, cond_more = _condition_list(meta, site, fn_ops)
    cond_expr_trunc = any(c.get("truncated") for c in conditions)
    if cond_more:
        more = True
        gaps.append("conditions_truncated")
        truncated_fields.append("conditions")
    if cond_expr_trunc:
        more = True
        if "expression_truncated" not in gaps:
            gaps.append("expression_truncated")
        if "conditions" not in truncated_fields:
            truncated_fields.append("conditions")
    # ---------------- flow facts ----------------
    resolver: Optional[_FlowResolver] = None
    flow_site: Optional[Dict[str, Any]] = None
    if not meta_present:
        pass
    elif not isinstance(flow, dict) or flow.get("version") != FLOW_VERSION:
        gaps.append("flow_facts_unavailable")
    else:
        resolver = _FlowResolver(flow, fn_ops, language, site)
        flow_site = resolver.flow_site
        if flow_site is None:
            gaps.append("flow_facts_unavailable")
    # ---------------- field/call targets ----------------
    call_edges = [e for e in op_edges if e["kind"] in ("CALLS", "MAY_CALL")]
    field_edges = [e for e in op_edges if e["kind"] in ("READS", "WRITES")]
    candidates: List[Dict[str, Any]] = []
    target_obj: Dict[str, Any]
    if kind in ("read", "write"):
        field_id = None
        if len(field_edges) == 1:
            field_id = field_edges[0]["dst"]
        elif len(field_edges) > 1:
            candidates = [{"entity_id": e["dst"], "name": e["name"], "kind": e["kind"]}
                          for e in field_edges[:MAX_CANDIDATES]]
        text = display or str(site.get("source_line") or "")[:MAX_EXPR_CHARS]
        node, t_trunc = _node_for(text)
        if t_trunc:
            more = True
            gaps.append("expression_truncated")
        binding = "resolved" if field_id else "unresolved"
        receiver = _receiver_root(text) if node.get("kind") in ("member", "index") else ""
        target_obj = {"text": _clip(text), "entity_id": field_id, "binding": binding,
                      "node": node}
        if receiver and field_id is None and receiver not in ("self", "this"):
            gaps.append("receiver_type_unknown")
        elif receiver and field_id is None and receiver in ("self", "this"):
            gaps.append("field_not_resolved")
        elif field_id is None and kind in ("read", "write"):
            if receiver:
                gaps.append("receiver_type_unknown")
        if receiver:
            target_obj["receiver"] = _clip(receiver)
        if node.get("kind") == "member" and node.get("name"):
            target_obj["field"] = _clip(node.get("name"))
        if flow_site is not None:
            target_obj["flow_binding"] = (flow_site.get("target") or {}).get("binding")
    elif kind == "call":
        text = callee_expr or (display or "call")
        node, t_trunc = _node_for(text)
        if t_trunc:
            more = True
            gaps.append("expression_truncated")
        if len(call_edges) == 1:
            target_id = call_edges[0]["dst"]
            binding = "resolved"
        elif len(call_edges) > 1:
            target_id = None
            binding = "candidate"
        else:
            target_id = None
            binding = "unresolved"
            gaps.append("call_target_unresolved")
        candidates = [{"entity_id": e["dst"], "name": e["name"],
                       "kind": "call_target", "certainty": e.get("certainty")}
                      for e in call_edges[:MAX_CANDIDATES]]
        if len(call_edges) > MAX_CANDIDATES:
            more = True
            gaps.append("candidates_truncated")
            truncated_fields.append("candidates")
        target_obj = {"text": _clip(text), "entity_id": target_id, "binding": binding,
                      "node": node}
        receiver = ""
        if node.get("kind") == "member":
            ch = node.get("children") or []
            if ch:
                receiver = str(ch[0].get("text") or "")
                target_obj["receiver"] = _clip(receiver)
                target_obj["field"] = _clip(node.get("name") or "")
        if binding == "unresolved" and receiver and receiver not in ("self", "this", "super", "base"):
            gaps.append("receiver_type_unknown")
        if flow_site is not None:
            target_obj["flow_binding"] = (flow_site.get("target") or {}).get("binding")
    elif kind == "branch":
        text = test_text or str(site.get("value") or "")
        node, t_trunc = _node_for(text)
        if t_trunc:
            more = True
            gaps.append("expression_truncated")
        target_obj = {"text": _clip(text), "entity_id": None, "binding": "unresolved",
                      "node": node}
        if flow_site is not None:
            target_obj["flow_binding"] = (flow_site.get("target") or {}).get("binding")
    else:
        text = display or str(site.get("label") or "")
        node, _ = _node_for(text)
        target_obj = {"text": _clip(text), "entity_id": None, "binding": "unresolved", "node": node}
        gaps.append("operation_not_modelled")
    # ---------------- value & inputs ----------------
    inputs: List[Dict[str, Any]] = []
    value_obj: Dict[str, Any] = {"text": "", "kind": "unknown", "origin_op": None}
    res_gaps = set()

    def _resolve_site_ref(ref: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if resolver is None or flow_site is None:
            return None
        origin = resolver.resolve_site_ref(ref)
        res_gaps.update(resolver.gaps)
        return origin

    if kind == "write":
        lhs, op, rhs = _split_assignment(source)
        compound_write = bool(op and op != "=")
        if not compound_write and site.get("source_line"):
            _sl, source_op, _sr = _split_assignment(str(site.get("source_line")))
            if source_op and source_op != "=":
                compound_write = True
        value_text = ""
        if op:
            target_text = lhs.strip() or display
            if op == "=":
                value_text = rhs
            else:
                if target_text and target_text.strip() == (display or "").strip():
                    rhs_simple = rhs
                    if re.match(r"\s*" + re.escape(target_text.strip()) + r"\s*(?:[+\-*/%&|^]|\*\*|<<|>>)", rhs_simple):
                        value_text = rhs_simple
                    else:
                        value_text = f"{target_text} {op[:-1]} {rhs_simple}".strip()
                else:
                    value_text = rhs
        elif meta.get("s") or meta.get("nv") is not None:
            value_text = str(meta.get("nv") if meta.get("nv") is not None else meta.get("s") or "")
        elif display and source:
            value_text = source[len(display):].lstrip(" =")
        else:
            sec = _split_assignment(str(site.get("source_line") or ""))
            value_text = sec[2] if sec[1] else ""
        vnode, vtrunc = _node_for(value_text)
        if vtrunc:
            more = True
            gaps.append("expression_truncated")
        origin_op = None
        if vnode.get("kind") == "call":
            origin_op = resolver._call_op_for_text(value_text, op_line) if resolver else None
        if resolver is not None and flow_site is not None:
            if compound_write:
                target_refs = [r for r in flow_site.get("refs") or []
                               if isinstance(r, dict) and r.get("role") == "target"]
                if target_refs:
                    t_ref = target_refs[0]
                    target_ref_text = str(t_ref.get("display") or lhs or display)
                    saved_gaps = set(resolver.gaps)
                    saved_more = resolver.more
                    resolver.gaps = set()
                    old_origin = resolver.resolve_site_ref(t_ref)
                    old_gaps = resolver.gaps
                    old_more = resolver.more
                    resolver.gaps = saved_gaps
                    resolver.more = saved_more
                    if old_origin is not None and old_origin.get("kind") != "unknown":
                        resolver.gaps.update(old_gaps)
                        if old_more:
                            resolver.more = True
                    else:
                        receiver = str(target_obj.get("receiver") or "")
                        old_origin = {"kind": "field", "text": target_ref_text,
                                      "receiver": receiver, "origin_op": None,
                                      "multi_source": False, "chain": []}
                    inputs.append({
                        "slot": f"value[{len(inputs)}]", "role": "field",
                        "text": _clip(target_ref_text),
                        "origin_op": old_origin.get("origin_op"),
                        "multi_source": bool(old_origin.get("multi_source")),
                        "origin": old_origin,
                    })
            seen = set()
            refs = _iter_input_refs(flow_site)
            for ref in refs:
                text = str(ref.get("display") or "")
                if not text:
                    continue
                key = (text, len(inputs))
                if key in seen:
                    continue
                seen.add(key)
                origin = _resolve_site_ref(ref)
                if origin is None or origin.get("kind") == "receiver":
                    continue
                entry = {"slot": f"value[{len(inputs)}]", "role": origin.get("kind") or "reference",
                         "text": _clip(text), "origin_op": origin.get("origin_op"),
                         "multi_source": bool(origin.get("multi_source")), "origin": origin}
                inputs.append(entry)
                if len(inputs) >= MAX_INPUTS + 1:
                    break
            if len(inputs) > MAX_INPUTS:
                inputs = inputs[:MAX_INPUTS]
                more = True
                gaps.append("inputs_truncated")
                truncated_fields.append("inputs")
        else:
            if flow is None or not meta_present:
                gaps.append("flow_facts_unavailable")
        value_obj = {"text": _clip(value_text), "kind": str(vnode.get("kind") or "unknown"),
                     "node": vnode, "origin_op": origin_op}
    elif kind == "read":
        vnode, vtrunc = _node_for(display)
        if vtrunc:
            more = True
            gaps.append("expression_truncated")
        origin = None
        if resolver is not None and flow_site is not None:
            target_refs = [r for r in flow_site.get("refs") or []
                           if isinstance(r, dict) and r.get("role") == "target"]
            if target_refs:
                origin = _resolve_site_ref(target_refs[0])
        value_obj = {"text": _clip(display), "kind": str(vnode.get("kind") or "unknown"),
                     "node": vnode, "origin_op": (origin or {}).get("origin_op")}
        if origin is not None:
            value_obj["multi_source"] = bool(origin.get("multi_source"))
            value_obj["origin"] = origin
            if origin.get("multi_source"):
                value_obj["sources"] = origin.get("sources") or []
                if "multiple_write_origins" not in gaps:
                    gaps.append("multiple_write_origins")
    elif kind == "call":
        vnode, vtrunc = _node_for(callee_expr or display)
        if vtrunc:
            more = True
            gaps.append("expression_truncated")
        value_obj = {"text": _clip(callee_expr or display),
                     "kind": str(vnode.get("kind") or "unknown"),
                     "node": vnode, "origin_op": None}
        args = meta.get("a")
        if not isinstance(args, list):
            args = []
        target_params: List[str] = []
        if len(call_edges) == 1:
            target_node = _node_row(reader, call_edges[0]["dst"])
            if target_node is not None:
                try:
                    _s, _l, target_params, _ = _parse_function_params(
                        reader, call_edges[0]["dst"], target_node["part"], language)
                except Exception:
                    target_params = []
                qualified_target = _text(reader, target_node["qualified"]) if target_node["qualified"] is not None else ""
                if (language == "python" and "." in qualified_target
                        and target_params and target_params[0] in ("self", "cls")):
                    target_params = target_params[1:]
        named_re = _PY_NAMED_ARG if language == "python" else (
            _CS_NAMED_ARG if language == "csharp" else None)
        for idx, arg in enumerate(args):
            raw_arg = str(arg)
            arg_name = None
            arg_text = raw_arg
            if named_re is not None:
                m = named_re.match(raw_arg)
                if m:
                    arg_name, arg_text = m.group(1), m.group(2).strip()
            anode, atrunc = _node_for(arg_text)
            if atrunc:
                more = True
                gaps.append("expression_truncated")
            origin: Dict[str, Any]
            if resolver is not None and flow_site is not None:
                refs = _arg_refs_for(flow_site, idx)
                origin = _resolve_argument(anode, arg_text, refs, resolver,
                                           flow_site, res_gaps, idx)
            else:
                origin = {"kind": "unknown", "text": _clip(arg_text),
                          "reason": "flow_facts_unavailable", "origin_op": None,
                          "multi_source": False}
            if arg_name:
                slot = arg_name
            else:
                slot = target_params[idx] if idx < len(target_params) else f"arg{idx}"
            entry = {"slot": slot, "role": "argument", "arg_index": idx,
                     "text": _clip(arg_text), "origin_op": origin.get("origin_op"),
                     "multi_source": bool(origin.get("multi_source")),
                     "origin": origin, "node": anode, "named": bool(arg_name)}
            if arg_name:
                entry["arg_name"] = arg_name
                entry["raw_text"] = _clip(raw_arg)
                entry["parameter"] = arg_name
            elif idx < len(target_params):
                entry["parameter"] = target_params[idx]
            inputs.append(entry)
            if len(inputs) > MAX_INPUTS:
                break
        if len(args) > MAX_INPUTS:
            more = True
            gaps.append("inputs_truncated")
            truncated_fields.append("inputs")
        if len(call_edges) == 1 and not target_params and args:
            gaps.append("callee_parameters_unknown")
        if len(call_edges) > 1:
            gaps.append("multiple_call_targets")
    elif kind == "branch":
        vnode, vtrunc = _node_for(test_text)
        if vtrunc:
            more = True
            gaps.append("expression_truncated")
        value_obj = {"text": _clip(test_text), "kind": str(vnode.get("kind") or "unknown"),
                     "node": vnode, "origin_op": None}
        if resolver is not None and flow_site is not None:
            cond_refs = [r for r in flow_site.get("refs") or []
                         if isinstance(r, dict) and r.get("role") == "condition"]
            for idx, ref in enumerate(cond_refs[:MAX_INPUTS]):
                origin = _resolve_site_ref(ref)
                if origin is None:
                    continue
                inputs.append({"slot": f"condition[{idx}]", "role": "condition",
                               "text": _clip(str(ref.get("display") or ref.get("name") or "")),
                               "origin_op": origin.get("origin_op"),
                               "multi_source": bool(origin.get("multi_source")),
                               "origin": origin})
    else:
        vnode, _ = _node_for(source or display)
        value_obj = {"text": _clip(source or display), "kind": str(vnode.get("kind") or "unknown"),
                     "node": vnode, "origin_op": None}
    if len(inputs) > MAX_INPUTS:
        inputs = inputs[:MAX_INPUTS]
        more = True
        gaps.append("inputs_truncated")
        truncated_fields.append("inputs")
    if resolver is not None:
        gaps.extend(sorted(resolver.gaps))
        if resolver.more:
            more = True
    gaps = list(dict.fromkeys(gaps))
    evidence: Dict[str, Any] = {
        "version": EVIDENCE_VERSION,
        "site": site_out,
        "target": target_obj,
        "value": value_obj,
        "conditions": conditions,
        "inputs": inputs,
        "gaps": gaps,
        "more": bool(more),
    }
    if kind == "branch" and meta.get("ctl") is not None:
        evidence["control"] = meta["ctl"]
    if candidates:
        evidence["candidates"] = candidates[:MAX_CANDIDATES]
        if len(candidates) > MAX_CANDIDATES:
            evidence["more"] = True
            if "candidates_truncated" not in evidence["gaps"]:
                evidence["gaps"].append("candidates_truncated")
    if truncated_fields:
        evidence["truncated"] = sorted(set(truncated_fields))
    if evidence["more"]:
        evidence["continue"] = {"op": "inspect", "id": op_id}
    return evidence


def _resolve_argument(anode: Dict[str, Any], arg_text: str, refs: List[Dict[str, Any]],
                      resolver: _FlowResolver, flow_site: Dict[str, Any],
                      res_gaps: set, arg_index: int) -> Dict[str, Any]:
    """Resolve one call argument from the flow site refs bound to its slot."""
    node = anode
    kind = node.get("kind")
    while kind in ("unary", "group") and node.get("children"):
        inner = node["children"][0]
        if not isinstance(inner, dict):
            break
        node = inner
        kind = node.get("kind")
    display = str(node.get("text") or arg_text).strip()

    def _ref_for(text: str) -> Optional[Dict[str, Any]]:
        norm = lambda s: re.sub(r"\s+", "", str(s or ""))
        target = norm(text)
        own = [r for r in refs if norm(r.get("display")) == target]
        if own:
            return own[0]
        for r in (flow_site.get("refs") or []):
            if not isinstance(r, dict) or r.get("role") in ("target", "callee"):
                continue
            if norm(r.get("display")) == target and r.get("arg_index") in (arg_index, None):
                return r
        if len(refs) == 1 and kind in ("reference",):
            return refs[0]
        return None

    if kind == "literal":
        return {"kind": "literal", "text": arg_text, "origin_op": None,
                "multi_source": False, "chain": []}
    if kind in ("reference", "member"):
        ref = _ref_for(display)
        if ref is not None:
            origin = resolver.resolve_site_ref(ref)
            res_gaps.update(resolver.gaps)
            return origin
        if kind == "member" and _static_root(display):
            return {"kind": "unknown", "text": arg_text, "reason": "static_member",
                    "origin_op": None, "multi_source": False, "chain": []}
        res_gaps.add("uninitialized_or_unknown")
        return {"kind": "unknown", "text": arg_text, "reason": "argument_ref_missing",
                "origin_op": None, "multi_source": False, "chain": []}
    if kind == "call":
        origin = {"kind": "call", "text": arg_text,
                  "origin_op": resolver._call_op_for_text(arg_text, flow_site.get("line")),
                  "multi_source": False, "chain": []}
        return origin
    if kind in ("binary", "conditional", "index"):
        operands = []
        for ref in refs[:MAX_INPUTS]:
            origin = resolver.resolve_site_ref(ref)
            res_gaps.update(resolver.gaps)
            operands.append(origin)
        result = {"kind": "expression", "text": arg_text, "origin_op": None,
                  "multi_source": any(o.get("multi_source") for o in operands),
                  "operands": operands, "chain": []}
        return result
    if kind == "unknown":
        return {"kind": "unknown", "text": arg_text, "reason": "unsupported_expression",
                "origin_op": None, "multi_source": False, "chain": []}
    return {"kind": "unknown", "text": arg_text, "reason": "argument_unresolved",
            "origin_op": None, "multi_source": False, "chain": []}


def _infer_language(reader, site: Dict[str, Any], meta: Dict[str, Any], part: int) -> str:
    language = str(meta.get("lg") or "")
    if not language:
        try:
            language = str(site.get("language") or "")
        except Exception:
            language = ""
    if not language:
        try:
            path = str(site.get("path") or reader.path(part) or "")
            from .languages import source_language
            language = source_language(Path(path).suffix)
        except Exception:
            language = ""
    return language


def _flow_for_call(reader, part: int, path: str, language: str,
                   caller_id: str) -> Optional[Dict[str, Any]]:
    """Extract ca-flow-1 on demand from immutable source (never persisted).

    The default route first asks the additive function-local extractor
    (``local_flow``): for clean, independently attributable JS/C# functions it
    reads only the target declaration (plus its class field declarations) from
    immutable source blocks and rebuilds the identical ca-flow-1 record.  Any
    unsupported or ambiguous case falls back to the historical full-file
    extractor.  Parse failures degrade to an explicit
    ``flow_facts_unavailable`` gap at the caller.
    """
    local_key = (int(part), path, language, caller_id)
    local_cache = getattr(reader, "_evidence_local_flows", None)
    if local_cache is None:
        local_cache = {}
        setattr(reader, "_evidence_local_flows", local_cache)
    if local_key in local_cache:
        cached_local = local_cache[local_key]
        if isinstance(cached_local, dict):
            return cached_local
    elif language in ("javascript", "csharp"):
        try:
            from .local_flow import local_flows_for_call
            local = local_flows_for_call(reader, int(part), path, language, caller_id)
        except Exception:
            local = None
        local_cache[local_key] = local
        if isinstance(local, dict):
            return local
    cache = getattr(reader, "_evidence_flow_cache", None)
    if cache is None:
        cache = {}
        setattr(reader, "_evidence_flow_cache", cache)
    key = (int(part), path, language)
    if key not in cache:
        flows: Dict[str, Any] = {}
        try:
            from .source_blocks import reconstruct_source
            text = reconstruct_source(reader.db, int(part))
            if text:
                from .frontends.flow_facts import flows_for_source
                loaded = flows_for_source(text, path, language)
                if isinstance(loaded, dict):
                    flows = loaded
        except Exception:
            flows = {}
        if len(cache) >= 16:
            cache.pop(next(iter(cache)))
        cache[key] = flows
    flows = cache[key]
    if not flows or not caller_id:
        return None
    candidates = []
    prefix = f"fn:{path}:"
    if caller_id.startswith(prefix):
        candidates.append(caller_id[len(prefix):])
    candidates.append(caller_id)
    for name in candidates:
        flow = flows.get(name)
        if isinstance(flow, dict) and flow.get("version") == FLOW_VERSION:
            return flow
    return None


def build_evidence(reader, op_row, site: Dict[str, Any]) -> Dict[str, Any]:
    part = int(op_row["part"])
    op_id = str(site.get("id") or "")
    caller_id = str(site.get("caller") or "")
    path = str(site.get("path") or "")
    meta_map = None
    meta: Dict[str, Any] = {}
    meta_present = False
    if caller_id:
        try:
            from .local_flow import fn_op_meta
            if not path:
                try:
                    path = str(reader.path(part) or "")
                except Exception:
                    path = ""
            meta_map = fn_op_meta(reader, part, path, caller_id)
        except Exception:
            meta_map = None
    if meta_map is not None:
        meta = meta_map.get(op_id) or {}
        meta_present = True
    else:
        meta_map, meta_present = _meta_for(reader, part)
        meta = (meta_map or {}).get(op_id) or {}
    language = _infer_language(reader, site, meta, part)
    fn_ops = _fn_ops(reader, part, caller_id) if caller_id else []
    flow = None
    if meta_present and caller_id:
        path = str(site.get("path") or "")
        if not path:
            try:
                path = str(reader.path(part) or "")
            except Exception:
                path = ""
        flow = _flow_for_call(reader, part, path, language, caller_id)
    op_edges = _edges(reader, op_row)
    try:
        return _base_evidence(meta, meta_present, site, fn_ops, language, op_edges,
                              reader, op_row, flow)
    except Exception:
        return {
            "version": EVIDENCE_VERSION,
            "site": {"path": site.get("path"), "line": int(site.get("line") or 1),
                     "col": int(site.get("col") or 1),
                     "end_line": int(site.get("line") or 1),
                     "end_col": int(site.get("col") or 1)},
            "target": {"text": _clip(site.get("label") or ""), "entity_id": None,
                       "binding": "unresolved"},
            "value": {"text": "", "kind": "unknown", "origin_op": None},
            "conditions": [], "inputs": [], "gaps": ["evidence_build_failed"], "more": True,
        }


def _minimal_marker(obj: Dict[str, Any], site: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if site is None:
        site = {"path": obj.get("path"), "line": obj.get("line"), "col": obj.get("col"),
                "end_line": obj.get("line"), "end_col": obj.get("col")}
    return {"version": EVIDENCE_VERSION, "site": site, "omitted": True, "more": True,
            "reason": "evidence_budget", "gaps": ["evidence_budget"],
            "continue": {"op": "inspect", "id": obj.get("id")}}


def attach_evidence_pairs(reader, pairs: Sequence[Tuple[Any, Dict[str, Any]]],
                          *, budget: int = EVIDENCE_BUDGET) -> None:
    """Attach evidence to operation dicts within one request-wide UTF-8 budget.

    The budget is the compact-JSON byte difference between evidence=on and
    evidence=off for the entire response, i.e. every attached operation costs
    ``len(',\"evidence\":') + bytes(evidence_json)``.  Minimal markers for all
    future operations of the request are reserved before any full evidence is
    built; markers keep the inspect continuation and site coordinates.  Base
    rows, ids, order and pagination are never modified.
    """
    pairs = list(pairs)
    if not pairs:
        return
    markers = [_minimal_marker(obj) for _row, obj in pairs]
    marker_costs = [EVIDENCE_KEY_BYTES + _schema_size(m) for m in markers]
    total_min = sum(marker_costs)
    if total_min > budget:
        # Coordinates and the inspect ID are already on the operation itself.
        compact = {"omitted": True, "more": True, "reason": "evidence_budget",
                   "continue": {"op": "inspect"}}
        markers = [compact] * len(pairs)
        marker_costs = [EVIDENCE_KEY_BYTES + _schema_size(compact)] * len(pairs)
        total_min = sum(marker_costs)
    if total_min > budget:
        # A dense page can contain 10,000 operations. Their existing IDs and
        # coordinates already identify each continuation. Share the omission
        # notice once and spend the rest on a prefix of usable evidence.
        reader.evidence_default = {
            "version": EVIDENCE_VERSION, "omitted": True, "more": True,
            "reason": "evidence_budget", "gaps": ["evidence_budget"],
            "applies_to": "operations_without_evidence",
            "continue": {"op": "inspect", "id_from": "operation.id", "evidence": True},
        }
        remaining = budget - len(',"evidence_default":') - _schema_size(reader.evidence_default)
        for row, obj in pairs:
            ev = build_evidence(reader, row, obj)
            cost = EVIDENCE_KEY_BYTES + _schema_size(ev)
            if cost > remaining:
                break
            remaining -= cost
            obj["evidence"] = ev
        return
    remaining = budget
    future_min = total_min
    for (_row, obj), min_marker, min_cost in zip(pairs, markers, marker_costs):
        future_min -= min_cost
        ev = build_evidence(reader, _row, obj)
        ev_cost = EVIDENCE_KEY_BYTES + _schema_size(ev)
        if ev_cost <= remaining - future_min:
            obj["evidence"] = ev
            remaining -= ev_cost
            continue
        marker = _minimal_marker(obj, ev.get("site"))
        mcost = EVIDENCE_KEY_BYTES + _schema_size(marker)
        if mcost <= remaining - future_min:
            obj["evidence"] = marker
            remaining -= mcost
        else:
            obj["evidence"] = dict(min_marker)
            remaining -= min_cost
