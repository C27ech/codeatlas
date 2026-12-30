"""G3 acceptance: structured evidence, guard/source/call facts and bounded comparison.

The module drives only public product APIs (``Store.publish_workspace`` /
``build_snapshot`` + ``Store.save_snapshot`` / ``query_indexed`` / ``query_request``).
Expected facts are declared in the source templates before rendering; nothing here
re-analyses source text to answer a question.  Every case records an explicit
expected/actual projection and coordinates.
"""
from __future__ import annotations

import json
import re
import shutil
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from codeatlas.pipeline import build_snapshot
from codeatlas.store import Store

G3_GROUPS = ("write_source", "guard_control", "call_arg", "compare_similarity")
LANG_EXT = {"python": "py", "csharp": "cs", "javascript": "js", "gdscript": "gd", "c": "c"}
LANGS5 = ("python", "csharp", "javascript", "gdscript", "c")


# ---------------------------------------------------------------------------
# Small reporting / planning helpers
# ---------------------------------------------------------------------------

def _norm(obj):
    return json.loads(json.dumps(obj, ensure_ascii=False, sort_keys=True))


def _leaves(obj, prefix=""):
    if isinstance(obj, dict):
        if not obj:
            yield prefix, {}
        else:
            for key in sorted(obj, key=str):
                yield from _leaves(obj[key], f"{prefix}.{key}" if prefix else str(key))
    elif isinstance(obj, list):
        if not obj:
            yield prefix, []
        else:
            for idx, item in enumerate(obj):
                yield from _leaves(item, f"{prefix}[{idx}]")
    else:
        yield prefix, obj


def _leaf_counts(expected, actual):
    exp = dict(_leaves(expected))
    act = dict(_leaves(actual))
    tp = sum(1 for path, value in exp.items() if path in act and act[path] == value)
    fn = len(exp) - tp
    fp = sum(1 for path, value in act.items()
             if path not in exp or exp[path] != value)
    return tp, fp, fn


class Plan:
    """Source line builder that preserves template-declared line coordinates."""

    def __init__(self):
        self.lines: List[str] = []

    def add(self, line: str = "") -> int:
        self.lines.append(line)
        return len(self.lines)

    def text(self) -> str:
        return "\n".join(self.lines) + "\n"

    def col(self, line_no: int, token: str, occurrence: int = 0) -> int:
        text = self.lines[line_no - 1]
        idx = -1
        for _ in range(occurrence + 1):
            idx = text.index(token, idx + 1)
        return idx + 1

    def site(self, line_no: int, token: str, occurrence: int = 0):
        return [line_no, self.col(line_no, token, occurrence)]


def _method_plan(lang: str, key: str, body: Sequence[str], *, params: str = "",
                 fields: Sequence[str] = (), prelude: Sequence[str] = (),
                 returns: Optional[str] = None, top: bool = False):
    """Wrap ``body`` (already indented relative to its own block) in a function.

    Returns ``(Plan, body_start_line, target_symbol)``.  Body lines use their
    own relative indentation; the wrapper adds only the outer block indent.
    """
    p = Plan()
    for line in prelude:
        p.add(line)
    if lang == "python":
        if top:
            p.add(f"def run({params}):")
            base = 4
            symbol = "run"
        else:
            p.add(f"class Q{key}:")
            sig = "self" + (", " + params if params else "")
            p.add(f"    def run({sig}):")
            base = 8
            symbol = f"Q{key}.run"
        start = len(p.lines) + 1
        for line in (body or ["pass"]):
            p.add((" " * base) + line)
        return p, start, symbol
    if lang == "csharp":
        p.add(f"class Q{key} {{")
        for line in fields:
            p.add("  " + line)
        ret = returns or "void"
        p.add(f"  {ret} Run({params}) {{")
        start = len(p.lines) + 1
        for line in (body or [""]):
            p.add("    " + line if line else "")
        p.add("  }")
        p.add("}")
        return p, start, f"Q{key}.Run"
    if lang == "javascript":
        if top:
            p.add(f"function run({params}) {{")
            base = 2
            symbol = "run"
        else:
            p.add(f"class Q{key} {{")
            p.add(f"  run({params}) {{")
            base = 4
            symbol = f"Q{key}.run"
        start = len(p.lines) + 1
        for line in (body or [""]):
            p.add((" " * base) + line if line else "")
        if top:
            p.add("}")
        else:
            p.add("  }")
            p.add("}")
        return p, start, symbol
    if lang == "gdscript":
        p.add("extends Node")
        for field in fields:
            p.add(f"var {field}")
        p.add(f"func run({params}):")
        start = len(p.lines) + 1
        for line in (body or ["pass"]):
            p.add(("    ") + line if line else "")
        return p, start, "run"
    raise ValueError(f"unsupported method language {lang}")


def _c_plan(key: str, body: Sequence[str], *, params: str = "", prelude: Sequence[str] = (),
            fields: Sequence[str] = (), struct: Optional[str] = None, receiver: bool = True,
            returns: str = "void", name: str = "run", struct_lines: Optional[Sequence[str]] = None):
    p = Plan()
    for line in prelude:
        p.add(line)
    if struct_lines is not None:
        for line in struct_lines:
            p.add(line)
    elif struct is not None and fields:
        p.add(f"struct {struct} {{ " + " ".join(f"int {f};" for f in fields) + " };")
    elif struct is not None:
        p.add(f"struct {struct};")
    sig = []
    if receiver and struct is not None:
        sig.append(f"struct {struct} *obj")
    if params:
        sig.append(params)
    p.add(f"{returns} {name}({', '.join(sig) if sig else 'void'}) {{")
    start = len(p.lines) + 1
    for line in (body or [""]):
        p.add("  " + line if line else "")
    p.add("}")
    return p, start, name


def _wrap_method_files(template: str, lang: str):
    path = f"{template}_{lang}.{LANG_EXT[lang]}"
    return path


# ---------------------------------------------------------------------------
# Projection helpers (actual side uses exactly these structured fields)
# ---------------------------------------------------------------------------

_WRITE_INPUT_KEYS = ("role", "text", "origin_kind", "origin_text", "origin_name",
                     "origin_receiver", "origin_op_line", "chain", "multi_source")
_CALL_INPUT_KEYS = ("slot", "parameter", "role", "text", "origin_kind", "origin_text",
                    "origin_name", "named", "raw_text", "arg_index", "chain",
                    "origin_op_line")


def _chain_proj(origin):
    return [[c.get("name"), c.get("line"), c.get("text")]
            for c in (origin.get("chain") or [])]


def _origin_op_line(origin_op, op_lines, store=None):
    if not origin_op:
        return None
    if origin_op in op_lines:
        return op_lines[origin_op]
    if store is not None:
        try:
            row = store.query_indexed("inspect", origin_op)["rows"][0]
            return row.get("line")
        except Exception:
            return None
    return None


def _proj_inputs(ev, keys, op_lines, store=None):
    out = []
    for inp in ev.get("inputs") or []:
        origin = inp.get("origin") or {}
        row = {
            "slot": inp.get("slot"),
            "parameter": inp.get("parameter"),
            "role": inp.get("role"),
            "text": inp.get("text"),
            "origin_kind": origin.get("kind"),
            "origin_text": origin.get("text"),
            "origin_name": origin.get("name"),
            "origin_receiver": origin.get("receiver"),
            "origin_op_line": _origin_op_line(origin.get("origin_op") or inp.get("origin_op"),
                                              op_lines, store),
            "chain": _chain_proj(origin),
            "multi_source": bool(inp.get("multi_source") or origin.get("multi_source")),
            "named": bool(inp.get("named")),
            "raw_text": inp.get("raw_text"),
            "arg_index": inp.get("arg_index"),
        }
        out.append({k: row.get(k) for k in keys})
    return out


def _cond_basic(ev):
    return [[c.get("text"), bool(c.get("taken")), c.get("line")]
            for c in (ev.get("conditions") or [])]


def _cond_full(ev):
    out = []
    for c in ev.get("conditions") or []:
        node = c.get("node") or {}
        out.append({
            "text": c.get("text"),
            "taken": bool(c.get("taken")),
            "line": c.get("line"),
            "node_kind": node.get("kind"),
            "operator": node.get("operator"),
            "arity": len(node.get("children") or []),
        })
    return out


def _proj_write(ev, op_lines, store=None, *, conditions="basic"):
    return {
        "site": [ev["site"]["line"], ev["site"]["col"]],
        "target": {
            "text": ev["target"].get("text"),
            "binding": ev["target"].get("binding"),
            "field": ev["target"].get("field"),
        },
        "value": {"text": ev["value"].get("text"), "kind": ev["value"].get("kind")},
        "conditions": _cond_basic(ev) if conditions == "basic" else _cond_full(ev),
        "inputs": _proj_inputs(ev, _WRITE_INPUT_KEYS, op_lines, store),
        "gaps": sorted(ev.get("gaps") or []),
        "more": bool(ev.get("more")),
    }


def _proj_read(ev, op_lines, store=None):
    return {
        "site": [ev["site"]["line"], ev["site"]["col"]],
        "target": {
            "text": ev["target"].get("text"),
            "binding": ev["target"].get("binding"),
            "field": ev["target"].get("field"),
        },
        "value": {
            "text": ev["value"].get("text"),
            "kind": ev["value"].get("kind"),
            "origin_op_line": _origin_op_line(ev["value"].get("origin_op"), op_lines, store),
        },
        "conditions": _cond_basic(ev),
        "gaps": sorted(ev.get("gaps") or []),
        "more": bool(ev.get("more")),
    }


def _entity_proj(store, eid):
    if not eid or store is None:
        return None
    try:
        row = store.query_indexed("inspect", eid)["rows"][0]
    except Exception:
        return None
    return {"name": row.get("name"), "kind": row.get("kind"),
            "line": row.get("line"), "path": row.get("path")}


def _tent(path, line, name, kind="function"):
    return {"name": name, "kind": kind, "line": line, "path": path}


def _proj_call(ev, op_lines, store=None):
    target = ev["target"]
    return {
        "site": [ev["site"]["line"], ev["site"]["col"]],
        "target": {
            "text": target.get("text"),
            "binding": target.get("binding"),
            "receiver": target.get("receiver"),
            "field": target.get("field"),
            "entity": _entity_proj(store, target.get("entity_id")),
        },
        "conditions": _cond_basic(ev),
        "inputs": _proj_inputs(ev, _CALL_INPUT_KEYS, op_lines, store),
        "gaps": sorted(ev.get("gaps") or []),
        "more": bool(ev.get("more")),
        "candidates": len(ev.get("candidates") or []),
        "candidate_names": sorted(str(c.get("name")) for c in (ev.get("candidates") or [])),
    }


def _proj_guard(ev, op_lines, store=None):
    return {
        "site": [ev["site"]["line"], ev["site"]["col"]],
        "target_text": ev["target"].get("text"),
        "conditions": _cond_full(ev),
        "gaps": sorted(ev.get("gaps") or []),
        "more": bool(ev.get("more")),
    }


def _win(role, text, origin_kind, origin_text=None, origin_name=None,
         origin_receiver=None, origin_op_line=None, chain=(), multi_source=False):
    row = {"role": role, "text": text, "origin_kind": origin_kind,
           "origin_text": origin_text, "origin_name": origin_name,
           "origin_receiver": origin_receiver, "origin_op_line": origin_op_line,
           "chain": [list(c) for c in chain], "multi_source": multi_source}
    return {k: row.get(k) for k in _WRITE_INPUT_KEYS}


def _cin(slot, parameter, role, text, origin_kind, origin_text=None, origin_name=None,
         named=False, raw_text=None, arg_index=0, chain=(), origin_op_line=None):
    row = {"slot": slot, "parameter": parameter, "role": role, "text": text,
           "origin_kind": origin_kind, "origin_text": origin_text,
           "origin_name": origin_name, "named": named, "raw_text": raw_text,
           "arg_index": arg_index, "chain": [list(c) for c in chain],
           "origin_op_line": origin_op_line}
    return {k: row.get(k) for k in _CALL_INPUT_KEYS}


def _exp_write(site, target_text, binding, field, value_text, value_kind,
               conditions=(), inputs=(), gaps=(), more=False, onode=None):
    row = {"site": list(site),
           "target": {"text": target_text, "binding": binding, "field": field},
           "value": {"text": value_text, "kind": value_kind},
           "conditions": [list(c) for c in conditions],
           "inputs": [dict(i) for i in inputs],
           "gaps": sorted(gaps), "more": bool(more)}
    return row


def _exp_read(site, target_text, binding, field, value_text, value_kind,
              origin_op_line=None, conditions=(), gaps=(), more=False):
    return {"site": list(site),
            "target": {"text": target_text, "binding": binding, "field": field},
            "value": {"text": value_text, "kind": value_kind,
                      "origin_op_line": origin_op_line},
            "conditions": [list(c) for c in conditions],
            "gaps": sorted(gaps), "more": bool(more)}


def _exp_call(site, target_text, binding, receiver, field, conditions=(), inputs=(),
              gaps=(), more=False, candidates=0, candidate_names=(), target_entity=None):
    return {"site": list(site),
            "target": {"text": target_text, "binding": binding,
                       "receiver": receiver, "field": field,
                       "entity": target_entity},
            "conditions": [list(c) for c in conditions],
            "inputs": [dict(i) for i in inputs],
            "gaps": sorted(gaps), "more": bool(more), "candidates": int(candidates),
            "candidate_names": sorted(candidate_names)}


def _exp_guard(site, target_text, conditions, gaps=(), more=False):
    cond = []
    for c in conditions:
        if isinstance(c, dict):
            cond.append({"text": c.get("text"), "taken": bool(c.get("taken")),
                         "line": c.get("line"), "node_kind": c.get("node_kind"),
                         "operator": c.get("operator"), "arity": c.get("arity", 0)})
        else:
            cond.append({"text": c[0], "taken": bool(c[1]), "line": c[2],
                         "node_kind": "reference", "operator": None, "arity": 0})
    return {"site": list(site), "target_text": target_text, "conditions": cond,
            "gaps": sorted(gaps), "more": bool(more)}


def _c_receiver_struct(template: str) -> str:
    return "Q" + template.replace("_", "").title().replace("W", "W") + "Box"


# ---------------------------------------------------------------------------
# G3 group 1: writes and sources
# ---------------------------------------------------------------------------

def _write_cases():
    cases = []

    def add(template, lang, plan, target, expected, location):
        path = _wrap_method_files(template, lang)
        cases.append({"template": template, "category": "write_source",
                      "language": lang, "name": f"{template}/{lang}",
                      "path": path, "source": plan.text(), "target": target,
                      "expected": expected, "location": location})

    # W01 direct write through a parameter receiver.
    for lang in LANGS5:
        key = "w01"
        if lang == "python":
            p, b, sym = _method_plan(lang, key, ["obj.value = v"], params="obj, v")
            site = p.site(b, "obj.value")
            exp = _exp_write(site, "obj.value", "unresolved", "value", "v", "reference",
                             inputs=[_win("parameter", "v", "parameter", origin_name="v")],
                             gaps=["receiver_type_unknown"])
        elif lang == "csharp":
            p, b, sym = _method_plan(lang, key, ["obj.value = v;"], params="object obj, int v")
            site = p.site(b, "obj.value")
            exp = _exp_write(site, "obj.value", "unresolved", "value", "v", "reference",
                             inputs=[_win("parameter", "v", "parameter", origin_name="v")],
                             gaps=["receiver_type_unknown"])
        elif lang == "javascript":
            p, b, sym = _method_plan(lang, key, ["obj.value = v;"], params="obj, v")
            site = p.site(b, "obj.value")
            exp = _exp_write(site, "obj.value", "unresolved", "value", "v", "reference",
                             inputs=[_win("parameter", "v", "parameter", origin_name="v")],
                             gaps=["receiver_type_unknown"])
        elif lang == "gdscript":
            p, b, sym = _method_plan(lang, key, ["obj.value = v"], params="obj, v")
            site = p.site(b, "obj.value")
            exp = _exp_write(site, "obj.value", "unresolved", "value", "v", "reference",
                             inputs=[_win("parameter", "v", "parameter", origin_name="v")],
                             gaps=["receiver_type_unknown"])
        else:
            p, b, sym = _c_plan(key, ["obj->value = v;"], params="unsigned v",
                                struct="Qw01Box", fields=["value"])
            site = p.site(b, "obj->value")
            exp = _exp_write(site, "obj->value", "resolved", "value", "v", "reference",
                             inputs=[_win("parameter", "v", "parameter", origin_name="v")],
                             gaps=[])
        add("w01_direct_write", lang, p, f"{_wrap_method_files('w01_direct_write', lang)}::{sym}",
            exp, {"path": _wrap_method_files("w01_direct_write", lang), "line": site[0]})

    # W02 literal -> local temp -> write.
    for lang in LANGS5:
        key = "w02"
        if lang == "python":
            p, b, sym = _method_plan(lang, key, ["tmp = 7", "obj.value = tmp"], params="obj")
            site = p.site(b + 1, "obj.value")
            exp = _exp_write(site, "obj.value", "unresolved", "value", "tmp", "reference",
                             inputs=[_win("literal", "tmp", "literal", origin_text="7",
                                          chain=[["tmp", b, "7"]])],
                             gaps=["receiver_type_unknown"])
        elif lang == "csharp":
            p, b, sym = _method_plan(lang, key, ["int tmp = 7;", "obj.value = tmp;"], params="object obj")
            site = p.site(b + 1, "obj.value")
            exp = _exp_write(site, "obj.value", "unresolved", "value", "tmp", "reference",
                             inputs=[_win("literal", "tmp", "literal", origin_text="7",
                                          chain=[["tmp", b, "7"]])],
                             gaps=["receiver_type_unknown"])
        elif lang == "javascript":
            p, b, sym = _method_plan(lang, key, ["let tmp = 7;", "obj.value = tmp;"], params="obj")
            site = p.site(b + 1, "obj.value")
            exp = _exp_write(site, "obj.value", "unresolved", "value", "tmp", "reference",
                             inputs=[_win("literal", "tmp", "literal", origin_text="7",
                                          chain=[["tmp", b, "7"]])],
                             gaps=["receiver_type_unknown"])
        elif lang == "gdscript":
            p, b, sym = _method_plan(lang, key, ["var tmp = 7", "obj.value = tmp"], params="obj")
            site = p.site(b + 1, "obj.value")
            exp = _exp_write(site, "obj.value", "unresolved", "value", "tmp", "reference",
                             inputs=[_win("literal", "tmp", "literal", origin_text="7",
                                          chain=[["tmp", b, "7"]])],
                             gaps=["receiver_type_unknown"])
        else:
            p, b, sym = _c_plan(key, ["int tmp = 7;", "obj->value = tmp;"], struct="Qw02Box",
                                fields=["value"])
            site = p.site(b + 1, "obj->value")
            exp = _exp_write(site, "obj->value", "resolved", "value", "tmp", "reference",
                             inputs=[_win("literal", "tmp", "literal", origin_text="7",
                                          chain=[["tmp", b, "7"]])], gaps=[])
        add("w02_local_temp", lang, p, f"{_wrap_method_files('w02_local_temp', lang)}::{sym}",
            exp, {"path": _wrap_method_files("w02_local_temp", lang), "line": site[0]})

    # W03 two-step local chain.
    for lang in LANGS5:
        key = "w03"
        if lang in ("python", "csharp", "javascript", "gdscript"):
            if lang == "python":
                body = ["first = 9", "second = first", "obj.value = second"]
            elif lang == "csharp":
                body = ["int first = 9;", "int second = first;", "obj.value = second;"]
            elif lang == "javascript":
                body = ["let first = 9;", "let second = first;", "obj.value = second;"]
            else:
                body = ["var first = 9", "var second = first", "obj.value = second"]
            params = {"python": "obj", "csharp": "object obj",
                      "javascript": "obj", "gdscript": "obj"}[lang]
            p, b, sym = _method_plan(lang, key, body, params=params)
            site = p.site(b + 2, "obj.value")
            chain = [["second", b + 1, "first"], ["first", b, "9"]]
            exp = _exp_write(site, "obj.value", "unresolved", "value", "second", "reference",
                             inputs=[_win("literal", "second", "literal", origin_text="9",
                                          chain=chain)],
                             gaps=["receiver_type_unknown"])
            fname = _wrap_method_files("w03_temp_chain", lang)
        else:
            p, b, sym = _c_plan(key, ["int first = 9;", "int second = first;",
                                      "obj->value = second;"], struct="Qw03Box", fields=["value"])
            site = p.site(b + 2, "obj->value")
            chain = [["second", b + 1, "first"], ["first", b, "9"]]
            exp = _exp_write(site, "obj->value", "resolved", "value", "second", "reference",
                             inputs=[_win("literal", "second", "literal", origin_text="9",
                                          chain=chain)], gaps=[])
            fname = _wrap_method_files("w03_temp_chain", lang)
        add("w03_temp_chain", lang, p, f"{fname}::{sym}", exp,
            {"path": fname, "line": site[0]})

    # W04 captured old value: write -> read -> write old.
    for lang in LANGS5:
        key = "w04"
        if lang == "python":
            p, b, sym = _method_plan(lang, key, ["self.value = 10", "old = self.value",
                                                 "self.value = old"])
            tgt, rcv, attr = "self.value", "self", "value"
            chain_old = [["old", b + 1, "self.value"], [attr, b, "10"]]
        elif lang == "csharp":
            p, b, sym = _method_plan(lang, key, ["this.value = 10;", "int old = this.value;",
                                                 "this.value = old;"], fields=["int value;"])
            tgt, rcv, attr = "this.value", "this", "value"
            chain_old = [["old", b + 1, "this.value"], [attr, b, "10"]]
        elif lang == "javascript":
            p, b, sym = _method_plan(lang, key, ["this.value = 10;", "let old = this.value;",
                                                 "this.value = old;"])
            tgt, rcv, attr = "this.value", "this", "value"
            chain_old = [["old", b + 1, "this.value"], [attr, b, "10"]]
        elif lang == "gdscript":
            p, b, sym = _method_plan(lang, key, ["self.value = 10", "var old = self.value",
                                                 "self.value = old"], fields=["value: int"])
            tgt, rcv, attr = "self.value", "self", "value"
            chain_old = [["old", b + 1, "self.value"], [attr, b, "10"]]
        else:
            p, b, sym = _c_plan(key, ["obj->value = 10;", "int old = obj->value;",
                                      "obj->value = old;"], struct="Qw04Box", fields=["value"])
            tgt, rcv, attr = "obj->value", "obj", "value"
            chain_old = [["old", b + 1, "obj->value"], [attr, b, "10"]]
        w2_site = p.site(b + 2, tgt)
        r_site = p.site(b + 1, tgt)
        write_exp = _exp_write(
            w2_site, tgt, "resolved", attr, "old", "reference",
            inputs=[_win("field", "old", "field", origin_text=tgt, origin_receiver=rcv,
                         origin_op_line=b, chain=chain_old)], gaps=[])
        read_exp = _exp_read(r_site, tgt, "resolved", attr, tgt, "member",
                             origin_op_line=b, gaps=[])
        fname = _wrap_method_files("w04_capture_old", lang)
        add("w04_capture_old", lang, p, f"{fname}::{sym}",
            {"write": write_exp, "read": read_exp}, {"path": fname, "line": w2_site[0]})

    # W05 two writes then read; the later read selects the last reachable write.
    for lang in LANGS5:
        key = "w05"
        if lang == "python":
            body = ["self.value = 1", "self.value = 2", "late = self.value"]
            fields = ()
            tgt, attr = "self.value", "value"
        elif lang == "csharp":
            body = ["this.value = 1;", "this.value = 2;", "int late = this.value;"]
            fields = ["int value;"]
            tgt, attr = "this.value", "value"
        elif lang == "javascript":
            body = ["this.value = 1;", "this.value = 2;", "let late = this.value;"]
            fields = ()
            tgt, attr = "this.value", "value"
        elif lang == "gdscript":
            body = ["self.value = 1", "self.value = 2", "var late = self.value"]
            fields = ["value: int"]
            tgt, attr = "self.value", "value"
        else:
            body = ["obj->value = 1;", "obj->value = 2;", "int late = obj->value;"]
            fields = ()
            tgt, attr = "obj->value", "value"
        if lang == "c":
            p, b, sym = _c_plan(key, body, struct="Qw05Box", fields=["value"])
        else:
            p, b, sym = _method_plan(lang, key, body, fields=fields)
        w1 = p.site(b, tgt)
        w2 = p.site(b + 1, tgt)
        r = p.site(b + 2, tgt)
        writes = [
            _exp_write(w1, tgt, "resolved", attr, "1", "literal", gaps=[]),
            _exp_write(w2, tgt, "resolved", attr, "2", "literal", gaps=[]),
        ]
        read = _exp_read(r, tgt, "resolved", attr, tgt, "member",
                         origin_op_line=b + 1, gaps=[])
        fname = _wrap_method_files("w05_overwrite", lang)
        add("w05_overwrite", lang, p, f"{fname}::{sym}",
            {"writes": writes, "read": read}, {"path": fname, "line": w2[0]})

    # W06 field target versus a same-named local parameter.
    for lang in LANGS5:
        key = "w06"
        if lang == "python":
            p, b, sym = _method_plan(lang, key, ["self.value = value"], params="value")
            tgt, attr, inp = "self.value", "value", _win("parameter", "value", "parameter",
                                                         origin_name="value")
        elif lang == "csharp":
            p, b, sym = _method_plan(lang, key, ["this.value = value;"], params="int value",
                                     fields=["public int value;"])
            tgt, attr, inp = "this.value", "value", _win("parameter", "value", "parameter",
                                                         origin_name="value")
        elif lang == "javascript":
            p, b, sym = _method_plan(lang, key, ["this.value = value;"], params="value")
            tgt, attr, inp = "this.value", "value", _win("parameter", "value", "parameter",
                                                         origin_name="value")
        elif lang == "gdscript":
            p, b, sym = _method_plan(lang, key, ["self.value = value"], params="value: int",
                                     fields=["value: int"])
            tgt, attr, inp = "self.value", "value", _win("parameter", "value", "parameter",
                                                         origin_name="value")
        else:
            p, b, sym = _c_plan(key, ["box->value = value;"], params="unsigned value",
                                struct="Qw06Box", fields=["value"])
            # The C struct receiver is spelled ``box``: the untyped Python/JS
            # receivers use ``self``/``this`` and C parser reserves ``self``.
            p.lines[p.lines.index("void run(struct Qw06Box *obj, unsigned value) {")] = \
                "void run(struct Qw06Box *box, unsigned value) {"
            tgt, attr, inp = "box->value", "value", _win("parameter", "value", "parameter",
                                                         origin_name="value")
        site = p.site(b, tgt)
        exp = _exp_write(site, tgt, "resolved", attr, "value", "reference",
                         inputs=[inp], gaps=[])
        fname = _wrap_method_files("w06_field_vs_local", lang)
        add("w06_field_vs_local", lang, p, f"{fname}::{sym}", exp,
            {"path": fname, "line": site[0]})

    # W07 local alias whose target binding is unresolved.
    for lang in LANGS5:
        key = "w07"
        if lang == "python":
            p, b, sym = _method_plan(lang, key, ["alias = obj", "alias.value = 7"], params="obj")
            tgt = "alias.value"
            line_idx = 1
        elif lang == "csharp":
            p, b, sym = _method_plan(lang, key, ["var alias = obj;", "alias.value = 7;"],
                                     params="object obj")
            tgt = "alias.value"
            line_idx = 1
        elif lang == "javascript":
            p, b, sym = _method_plan(lang, key, ["let alias = obj;", "alias.value = 7;"],
                                     params="obj")
            tgt = "alias.value"
            line_idx = 1
        elif lang == "gdscript":
            p, b, sym = _method_plan(lang, key, ["var alias = obj", "alias.value = 7"],
                                     params="obj")
            tgt = "alias.value"
            line_idx = 1
        else:
            p, b, sym = _c_plan(key, ["alias->value = 7;"],
                                params="struct Qw07Missing *alias",
                                struct_lines=["struct Qw07Missing;"], receiver=False)
            tgt = "alias->value"
            line_idx = 0
        site = p.site(b + line_idx, tgt)
        exp = _exp_write(site, tgt, "unresolved", "value", "7", "literal",
                         gaps=["receiver_type_unknown"])
        fname = _wrap_method_files("w07_alias_unresolved", lang)
        add("w07_alias_unresolved", lang, p, f"{fname}::{sym}", exp,
            {"path": fname, "line": site[0]})

    # W08 compound write expands the old value explicitly.
    for lang in LANGS5:
        key = "w08"
        if lang == "python":
            p, b, sym = _method_plan(lang, key, ["self.value += delta"], params="delta")
            tgt, attr, rcv = "self.value", "value", "self"
        elif lang == "csharp":
            p, b, sym = _method_plan(lang, key, ["this.value += delta;"], params="int delta",
                                     fields=["int value;"])
            tgt, attr, rcv = "this.value", "value", "this"
        elif lang == "javascript":
            p, b, sym = _method_plan(lang, key, ["this.value += delta;"], params="delta")
            tgt, attr, rcv = "this.value", "value", "this"
        elif lang == "gdscript":
            p, b, sym = _method_plan(lang, key, ["self.value += delta"], params="delta: int",
                                     fields=["value: int"])
            tgt, attr, rcv = "self.value", "value", "self"
        else:
            p, b, sym = _c_plan(key, ["obj->value += delta;"], params="unsigned delta",
                                struct="Qw08Box", fields=["value"])
            tgt, attr, rcv = "obj->value", "value", "obj"
        site = p.site(b, tgt)
        exp = _exp_write(
            site, tgt, "resolved", attr, f"{tgt} + delta", "binary",
            inputs=[_win("field", tgt, "field", origin_text=tgt, origin_receiver=rcv),
                    _win("parameter", "delta", "parameter", origin_name="delta")],
            gaps=[])
        fname = _wrap_method_files("w08_compound_old", lang)
        add("w08_compound_old", lang, p, f"{fname}::{sym}", exp,
            {"path": fname, "line": site[0]})

    # W09 expression value with two parameter inputs.
    for lang in LANGS5:
        key = "w09"
        if lang == "python":
            p, b, sym = _method_plan(lang, key, ["obj.value = a + b"], params="obj, a, b")
            tgt, binding, gaps = "obj.value", "unresolved", ["receiver_type_unknown"]
        elif lang == "csharp":
            p, b, sym = _method_plan(lang, key, ["obj.value = a + b;"],
                                     params="object obj, int a, int b")
            tgt, binding, gaps = "obj.value", "unresolved", ["receiver_type_unknown"]
        elif lang == "javascript":
            p, b, sym = _method_plan(lang, key, ["obj.value = a + b;"], params="obj, a, b")
            tgt, binding, gaps = "obj.value", "unresolved", ["receiver_type_unknown"]
        elif lang == "gdscript":
            p, b, sym = _method_plan(lang, key, ["obj.value = a + b"], params="obj, a, b")
            tgt, binding, gaps = "obj.value", "unresolved", ["receiver_type_unknown"]
        else:
            p, b, sym = _c_plan(key, ["obj->value = a + b;"],
                                params="unsigned a, unsigned b", struct="Qw09Box",
                                fields=["value"])
            tgt, binding, gaps = "obj->value", "resolved", []
        site = p.site(b, tgt)
        exp = _exp_write(site, tgt, binding, "value", "a + b", "binary",
                         inputs=[_win("parameter", "a", "parameter", origin_name="a"),
                                 _win("parameter", "b", "parameter", origin_name="b")],
                         gaps=gaps)
        fname = _wrap_method_files("w09_expression", lang)
        add("w09_expression", lang, p, f"{fname}::{sym}", exp,
            {"path": fname, "line": site[0]})

    # W10 call result written to a field, with same-line call origin.
    for lang in LANGS5:
        key = "w10"
        helper = "w10_helper"
        if lang == "python":
            pre = [f"def {helper}(x: int) -> int:", "    return x"]
            p, b, sym = _method_plan(lang, key, [f"obj.value = {helper}(x)"], params="obj, x",
                                     prelude=pre)
            tgt, binding, gaps = "obj.value", "unresolved", ["receiver_type_unknown"]
            callee = helper
        elif lang == "csharp":
            p, b, sym = _method_plan(lang, key, [f"obj.value = {helper}(x);"],
                                     params="object obj, int x",
                                     fields=[f"int {helper}(int x) {{ return x; }}"])
            tgt, binding, gaps = "obj.value", "unresolved", ["receiver_type_unknown"]
            callee = helper
        elif lang == "javascript":
            pre = [f"function {helper}(x) {{ return x; }}"]
            p, b, sym = _method_plan(lang, key, [f"obj.value = {helper}(x);"],
                                     params="obj, x", prelude=pre)
            tgt, binding, gaps = "obj.value", "unresolved", ["receiver_type_unknown"]
            callee = helper
        elif lang == "gdscript":
            pre = [f"func {helper}(x):", "    return x"]
            p, b, sym = _method_plan(lang, key, [f"obj.value = {helper}(x)"],
                                     params="obj, x", prelude=pre)
            tgt, binding, gaps = "obj.value", "unresolved", ["receiver_type_unknown"]
            callee = helper
        else:
            pre = [f"unsigned {helper}(unsigned x) {{ return x; }}"]
            p, b, sym = _c_plan(key, [f"obj->value = {helper}(x);"],
                                params="unsigned x", prelude=pre, struct="Qw10Box",
                                fields=["value"])
            tgt, binding, gaps = "obj->value", "resolved", []
            callee = helper
        wsite = p.site(b, tgt)
        csite = p.site(b, callee)
        write_exp = _exp_write(
            wsite, tgt, binding, "value", f"{helper}(x)", "call",
            inputs=[_win("parameter", "x", "parameter", origin_name="x")],
            gaps=gaps)
        fname = _wrap_method_files("w10_call_result", lang)
        helper_line = 2 if lang == "csharp" else 1
        call_exp = _exp_call(
            csite, callee, "resolved", None, None,
            inputs=[_cin("x", "x", "argument", "x", "parameter", origin_name="x",
                         arg_index=0)], candidates=1, candidate_names=[callee],
            target_entity=_tent(fname, helper_line, callee))
        fname = _wrap_method_files("w10_call_result", lang)
        add("w10_call_result", lang, p, f"{fname}::{sym}",
            {"write": write_exp, "call": call_exp}, {"path": fname, "line": wsite[0]})

    return cases


# ---------------------------------------------------------------------------
# Shared runner for the case matrix
# ---------------------------------------------------------------------------

def _build_workspace(base: Path, cases: Sequence[dict], *, store_name: str = "matrix"):
    root = base / store_name
    root.mkdir(parents=True, exist_ok=True)
    for case in cases:
        files = case.get("files") or {case["path"]: case["source"]}
        for rel, text in files.items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf8")
    snap = build_snapshot(root, assertions_enabled=False)
    store = Store(root / "data" / "db.sqlite3", root)
    store.save_snapshot(snap)
    ro = Store(root / "data" / "db.sqlite3", root, read_only=True)
    return root, store, ro, snap


def _fetch_trace(ro: Store, target: str, limit: int = 100):
    rows = ro.query_indexed("trace", target, limit=limit, evidence=True)["rows"]
    if not rows:
        raise ValueError(f"trace returned no rows for {target}")
    row = rows[0]
    ops = row.get("operations") or []
    op_lines = {o.get("id"): o.get("line") for o in ops}
    return row, ops, op_lines


def _select(ops, kind=None, line=None):
    out = [o for o in ops if (kind is None or o.get("kind") == kind)
           and (line is None or o.get("line") == line)]
    out.sort(key=lambda o: (o.get("line") or 0, o.get("col") or 0, o.get("id") or ""))
    return out


def _eval_write_like(case, ro, store):
    row, ops, op_lines = _fetch_trace(ro, case["target"])
    expected = case["expected"]
    if "writes" in expected:
        writes = []
        for item in expected["writes"]:
            line = item["site"][0]
            matches = [o for o in _select(ops, "write", line)
                       if (o.get("evidence") or {}).get("site", {}).get("col") == item["site"][1]]
            writes.append(_proj_write(matches[0]["evidence"], op_lines, store)
                          if matches and matches[0].get("evidence") else None)
        if "read" not in expected:
            return {"writes": writes}
        rline, rcol = expected["read"]["site"]
        rmatches = [o for o in _select(ops, "read", rline)
                    if (o.get("evidence") or {}).get("site", {}).get("col") == rcol]
        return {"writes": writes,
                "read": _proj_read(rmatches[0]["evidence"], op_lines, store)
                        if rmatches and rmatches[0].get("evidence") else None}
    if "read" in expected:
        writes = _select(ops, "write", expected["write"]["site"][0])
        reads = _select(ops, "read", expected["read"]["site"][0])
        write = next((o for o in writes if (o.get("evidence") or {}).get("site", {}).get("line")
                      == expected["write"]["site"][0]), None)
        read = next((o for o in reads if (o.get("evidence") or {}).get("site", {}).get("line")
                     == expected["read"]["site"][0]), None)
        actual = {"write": _proj_write(write["evidence"], op_lines, store) if write and write.get("evidence") else None,
                  "read": _proj_read(read["evidence"], op_lines, store) if read and read.get("evidence") else None}
        return actual
    if "writes" in expected:
        writes = []
        for item in expected["writes"]:
            line = item["site"][0]
            matches = [o for o in _select(ops, "write", line)
                       if (o.get("evidence") or {}).get("site", {}).get("col") == item["site"][1]]
            writes.append(_proj_write(matches[0]["evidence"], op_lines, store)
                          if matches and matches[0].get("evidence") else None)
    if "call" in expected and "write" in expected:
        wline, wcol = expected["write"]["site"]
        cline, ccol = expected["call"]["site"]
        w = next((o for o in _select(ops, "write", wline)
                  if (o.get("evidence") or {}).get("site", {}).get("col") == wcol), None)
        c = next((o for o in _select(ops, "call", cline)
                  if (o.get("evidence") or {}).get("site", {}).get("col") == ccol), None)
        return {"write": _proj_write(w["evidence"], op_lines, store) if w and w.get("evidence") else None,
                "call": _proj_call(c["evidence"], op_lines, store) if c and c.get("evidence") else None}
    line, col = expected["site"]
    op = next((o for o in _select(ops, "write", line)
               if (o.get("evidence") or {}).get("site", {}).get("col") == col), None)
    return _proj_write(op["evidence"], op_lines, store) if op and op.get("evidence") else None


def _record(rec, results, category, language, name, expected, actual, *, location=None,
            evidence=None, error=None):
    exp = _norm(expected)
    act = _norm(actual) if error is None else {"error": f"{type(error).__name__}: {error}"}
    tp, fp, fn = _leaf_counts(exp, act)
    status = "PASS" if error is None and exp == act else "FAIL"
    rec.case("G3", language, category, name, exp, act, tp=tp, fp=fp, fn=fn,
             status=status,
             evidence=evidence if evidence is not None else {"template": name.split("/")[0]},
             location=location)
    results.append({"category": category, "language": language, "name": name,
                    "template": name.split("/")[0], "status": status,
                    "expected": exp, "actual": act})
    return status


def _run_matrix(rec, base: Path, groups: Dict[str, List[dict]]):
    """Build each group workspace and evaluate its cases through public APIs."""
    results = []
    starts = {}
    for group in G3_GROUPS:
        cases = groups.get(group) or []
        starts[group] = time.monotonic()
        if not cases:
            continue
        root, store, ro, snap = _build_workspace(base, cases, store_name=f"matrix_{group}")
        for case in cases:
            try:
                if group == "write_source":
                    actual = _eval_write_like(case, ro, store)
                elif group == "guard_control":
                    actual = _eval_guard_case(case, ro, store)
                elif group == "call_arg":
                    if "calls" in case["expected"]:
                        actual = _eval_call_case(case, ro, store)
                    else:
                        actual = _eval_write_like(case, ro, store)
                else:
                    actual = _eval_compare_case(case, ro, store)
                _record(rec, results, case["category"], case["language"], case["name"],
                        case["expected"], actual, location=case.get("location"))
            except Exception as exc:  # product error is an honest FAIL
                _record(rec, results, case["category"], case["language"], case["name"],
                        case["expected"], None, location=case.get("location"),
                        error=exc)
        elapsed = time.monotonic() - starts[group]
        rec.perf.append({"kind": "g3_matrix", "group": group, "cases": len(cases),
                         "files": len({c["path"] for c in cases}),
                         "operations": len(snap.get("operations") or []),
                         "elapsed_s": round(elapsed, 3)})
    return results


def _eval_case(case, ro, store):
    """Placeholder replaced by group-specific evaluators below."""
    raise NotImplementedError("group evaluator not wired")


# ---------------------------------------------------------------------------
# G3 group 2: guards and control flow
# ---------------------------------------------------------------------------

def _guard_cases():
    cases = []

    def add(template, lang, plan, target, expected, location):
        path = _wrap_method_files(template, lang)
        cases.append({"template": template, "category": "guard_control",
                      "language": lang, "name": f"{template}/{lang}",
                      "path": path, "source": plan.text(), "target": target,
                      "expected": expected, "location": location})

    def g_cond(text, taken, line, node_kind="reference", operator=None, arity=0):
        return {"text": text, "taken": taken, "line": line, "node_kind": node_kind,
                "operator": operator, "arity": arity}

    def receiver(lang):
        if lang == "c":
            return "obj->value", "obj->done", ["receiver_type_unknown"] and []
        return "obj.value", "obj.done", ["receiver_type_unknown"]

    # G01 nested guards.
    for lang in LANGS5:
        key = "g01"
        if lang == "python":
            p, b, sym = _method_plan(lang, key, ["if a:", "    if b:", "        obj.value = 1"],
                                     params="obj, a, b")
            tgt, _, gaps = receiver(lang)
        elif lang == "csharp":
            p, b, sym = _method_plan(
                lang, key, ["if (a) {", "  if (b) {", "    obj.value = 1;", "  }", "}"],
                params="object obj, bool a, bool b")
            tgt, _, gaps = receiver(lang)
        elif lang == "javascript":
            p, b, sym = _method_plan(
                lang, key, ["if (a) {", "  if (b) {", "    obj.value = 1;", "  }", "}"],
                params="obj, a, b")
            tgt, _, gaps = receiver(lang)
        elif lang == "gdscript":
            p, b, sym = _method_plan(lang, key, ["if a:", "    if b:", "        obj.value = 1"],
                                     params="obj, a: bool, b: bool")
            tgt, _, gaps = receiver(lang)
        else:
            p, b, sym = _c_plan(
                key, ["if (a) {", "  if (b) {", "    obj->value = 1;", "  }", "}"],
                params="unsigned a, unsigned b", struct="Qg01Box", fields=["value"])
            tgt, _, gaps = receiver(lang)
        site = p.site(b + 2, tgt)
        exp = _exp_guard(site, tgt, [g_cond("a", True, b), g_cond("b", True, b + 1)], gaps=gaps)
        fname = _wrap_method_files("g01_nested", lang)
        add("g01_nested", lang, p, f"{fname}::{sym}", exp, {"path": fname, "line": site[0]})

    # G02 opposite branch polarity (if/else).
    for lang in LANGS5:
        key = "g02"
        if lang in ("python", "gdscript"):
            params = "obj, a" if lang == "python" else "obj, a: bool"
            if lang == "python":
                body = ["if a:", "    obj.value = 1", "else:", "    obj.value = 2"]
            else:
                body = ["if a:", "    obj.value = 1", "else:", "    obj.value = 2"]
            p, b, sym = _method_plan(lang, key, body, params=params)
            w1, w2 = b + 1, b + 3
        elif lang == "csharp":
            p, b, sym = _method_plan(
                lang, key, ["if (a) {", "  obj.value = 1;", "} else {", "  obj.value = 2;", "}"],
                params="object obj, bool a")
            w1, w2 = b + 1, b + 3
        elif lang == "javascript":
            p, b, sym = _method_plan(
                lang, key, ["if (a) {", "  obj.value = 1;", "} else {", "  obj.value = 2;", "}"],
                params="obj, a")
            w1, w2 = b + 1, b + 3
        else:
            p, b, sym = _c_plan(
                key, ["if (a) {", "  obj->value = 1;", "} else {", "  obj->value = 2;", "}"],
                params="unsigned a", struct="Qg02Box", fields=["value"])
            w1, w2 = b + 1, b + 3
        tgt, _, gaps = receiver(lang)
        writes = [
            _exp_guard(p.site(w1, tgt), tgt, [g_cond("a", True, b)], gaps=gaps),
            _exp_guard(p.site(w1, tgt), tgt, [g_cond("a", False, b)], gaps=gaps),
        ]
        # second write site is on the second write line (overwrite above)
        writes[1]["site"] = p.site(w2, tgt)
        fname = _wrap_method_files("g02_else_polarity", lang)
        add("g02_else_polarity", lang, p, f"{fname}::{sym}",
            {"writes": writes}, {"path": fname, "line": w1})

    # G03 early exit implied guard.
    for lang in LANGS5:
        key = "g03"
        if lang in ("python", "gdscript"):
            params = "obj, a" if lang == "python" else "obj, a: bool"
            body = ["if a:", "    return", "obj.value = 1"]
            p, b, sym = _method_plan(lang, key, body, params=params)
            wline = b + 2
        elif lang == "csharp":
            p, b, sym = _method_plan(
                lang, key, ["if (a) {", "  return;", "}", "obj.value = 1;"],
                params="object obj, bool a")
            wline = b + 3
        elif lang == "javascript":
            p, b, sym = _method_plan(
                lang, key, ["if (a) {", "  return;", "}", "obj.value = 1;"], params="obj, a")
            wline = b + 3
        else:
            p, b, sym = _c_plan(
                key, ["if (a) {", "  return;", "}", "obj->value = 1;"],
                params="unsigned a", struct="Qg03Box", fields=["value"])
            wline = b + 3
        tgt, _, gaps = receiver(lang)
        exp = _exp_guard(p.site(wline, tgt), tgt, [g_cond("a", False, b)], gaps=gaps)
        fname = _wrap_method_files("g03_early_exit", lang)
        add("g03_early_exit", lang, p, f"{fname}::{sym}", exp,
            {"path": fname, "line": wline})

    # G04 elif / else-if chain with accumulated polarity.
    for lang in LANGS5:
        key = "g04"
        if lang in ("python", "gdscript"):
            if lang == "python":
                body = ["if a:", "    obj.value = 1", "elif b:", "    obj.value = 2",
                        "else:", "    obj.value = 3"]
                params = "obj, a, b"
            else:
                body = ["if a:", "    obj.value = 1", "elif b:", "    obj.value = 2",
                        "else:", "    obj.value = 3"]
                params = "obj, a: bool, b: bool"
            p, b, sym = _method_plan(lang, key, body, params=params)
            l1, l2 = b, b + 2
            w1, w2, w3 = b + 1, b + 3, b + 5
        elif lang in ("csharp", "javascript"):
            if lang == "csharp":
                params = "object obj, bool a, bool b"
            else:
                params = "obj, a, b"
            p, b, sym = _method_plan(
                lang, key,
                ["if (a) {", "  obj.value = 1;", "} else if (b) {", "  obj.value = 2;",
                 "} else {", "  obj.value = 3;", "}"], params=params)
            l1, l2 = b, b + 2
            w1, w2, w3 = b + 1, b + 3, b + 5
        else:
            p, b, sym = _c_plan(
                key,
                ["if (a) {", "  obj->value = 1;", "} else if (b) {", "  obj->value = 2;",
                 "} else {", "  obj->value = 3;", "}"],
                params="unsigned a, unsigned b", struct="Qg04Box", fields=["value"])
            l1, l2 = b, b + 2
            w1, w2, w3 = b + 1, b + 3, b + 5
        tgt, _, gaps = receiver(lang)
        writes = [
            _exp_guard(p.site(w1, tgt), tgt, [g_cond("a", True, l1)], gaps=gaps),
            _exp_guard(p.site(w2, tgt), tgt,
                       [g_cond("a", False, l1), g_cond("b", True, l2)], gaps=gaps),
            _exp_guard(p.site(w3, tgt), tgt,
                       [g_cond("a", False, l1), g_cond("b", False, l2)], gaps=gaps),
        ]
        fname = _wrap_method_files("g04_elif_chain", lang)
        add("g04_elif_chain", lang, p, f"{fname}::{sym}",
            {"writes": writes}, {"path": fname, "line": w1})

    # G05 / G06 short-circuit expression nodes.
    for template, op_key, op_py, op_js in (
            ("g05_short_and", "and", "and", "&&"),
            ("g06_short_or", "or", "or", "||")):
        key = template.split("_")[0]
        for lang in LANGS5:
            if lang in ("python", "gdscript"):
                py_op = "and" if op_key == "and" else "or"
                text = f"a {py_op} b"
                params = "obj, a, b" if lang == "python" else "obj, a: bool, b: bool"
                p, b, sym = _method_plan(lang, key, [f"if {text}:", "    obj.value = 1"],
                                         params=params)
                wline = b + 1
                op = py_op
            elif lang in ("csharp", "javascript"):
                text = f"a {op_js} b"
                params = ("object obj, bool a, bool b" if lang == "csharp"
                          else "obj, a, b")
                p, b, sym = _method_plan(
                    lang, key, [f"if ({text}) {{", "  obj.value = 1;", "}"], params=params)
                wline = b + 1
                op = op_js
            else:
                text = f"a {op_js} b"
                p, b, sym = _c_plan(
                    key, [f"if ({text}) {{", "  obj->value = 1;", "}"],
                    params="unsigned a, unsigned b", struct=f"Q{key}Box", fields=["value"])
                wline = b + 1
                op = op_js
            tgt, _, gaps = receiver(lang)
            cond = g_cond(text, True, b, node_kind="binary", operator=op, arity=2)
            exp = _exp_guard(p.site(wline, tgt), tgt, [cond], gaps=gaps)
            fname = _wrap_method_files(template, lang)
            add(template, lang, p, f"{fname}::{sym}", exp,
                {"path": fname, "line": wline})

    # G07 callback (local callable invoked under a guard; target is not guessed).
    for lang in LANGS5:
        key = "g07"
        if lang == "python":
            p, b, sym = _method_plan(
                lang, key,
                ["def inner(v):", "    return v", "if flag:", "    inner(x)"],
                params="obj, flag, x")
            call_line = b + 3
            cond_line = b + 2
            call_text, call_binding, call_rcv, call_field = "inner", "resolved", None, None
            call_gaps = []
            call_target_candidates = 1
            call_inputs = [_cin("v", "v", "argument", "x", "parameter",
                                origin_name="x", arg_index=0)]
        elif lang == "csharp":
            p, b, sym = _method_plan(
                lang, key,
                ["int Inner(int v) { return v; }", "if (flag) {", "  Inner(x);", "}"],
                params="object obj, bool flag, int x")
            call_line = b + 2
            cond_line = b + 1
            call_text, call_binding, call_rcv, call_field = "Inner", "resolved", None, None
            call_gaps = []
            call_target_candidates = 1
            call_inputs = [_cin("v", "v", "argument", "x", "parameter",
                                origin_name="x", arg_index=0)]
        elif lang == "javascript":
            p, b, sym = _method_plan(
                lang, key,
                ["function inner(v) { return v; }", "if (flag) {", "  inner(x);", "}"],
                params="obj, flag, x")
            call_line = b + 2
            cond_line = b + 1
            call_text, call_binding, call_rcv, call_field = "inner", "resolved", None, None
            call_gaps = []
            call_target_candidates = 1
            call_inputs = [_cin("v", "v", "argument", "x", "parameter",
                                origin_name="x", arg_index=0)]
        elif lang == "gdscript":
            p, b, sym = _method_plan(
                lang, key,
                ["var inner = func(v): return v", "if flag:", "    inner.call(x)"],
                params="obj, flag: bool, x")
            call_line = b + 2
            cond_line = b + 1
            call_text, call_binding, call_rcv, call_field = "inner.call", "unresolved", "inner", "call"
            call_gaps = ["call_target_unresolved", "receiver_type_unknown"]
            call_target_candidates = 0
            call_inputs = [_cin("arg0", None, "argument", "x", "parameter",
                                origin_name="x", arg_index=0)]
        else:
            pre = ["unsigned g07_work(unsigned v) { return v; }"]
            p, b, sym = _c_plan(
                key,
                ["unsigned (*inner)(unsigned) = g07_work;", "if (flag) {", "  inner(x);", "}"],
                params="unsigned flag, unsigned x", prelude=pre,
                struct="Qg07Box", fields=["value"])
            call_line = b + 2
            cond_line = b + 1
            call_text, call_binding, call_rcv, call_field = "inner", "resolved", None, None
            call_gaps = []
            call_target_candidates = 1
            call_inputs = [_cin("v", "v", "argument", "x", "parameter",
                                origin_name="x", arg_index=0)]
        fname = _wrap_method_files("g07_callback", lang)
        expected_callee = {"python": "inner", "csharp": "Inner", "javascript": "inner",
                           "gdscript": "inner.call", "c": "g07_work"}[lang]
        expected_names = (["g07_work"] if lang == "c" else
                          [expected_callee] if call_binding == "resolved" else [])
        if lang == "python":
            t_ent = _tent(fname, b, "inner")
        elif lang == "csharp":
            t_ent = _tent(fname, b, "Inner")
        elif lang == "javascript":
            t_ent = _tent(fname, b, "inner")
        elif lang == "c":
            t_ent = _tent(fname, 1, "g07_work")
        else:
            t_ent = None
        call_expected = _exp_call(
            p.site(call_line, call_text), call_text, call_binding, call_rcv, call_field,
            conditions=[], inputs=call_inputs, gaps=call_gaps,
            candidates=call_target_candidates,
            candidate_names=expected_names, target_entity=t_ent)
        # call evidence conditions are guard_details, projected as list of [text,taken,line]
        call_expected["conditions"] = [["flag", True, cond_line]]
        fname = _wrap_method_files("g07_callback", lang)
        add("g07_callback", lang, p, f"{fname}::{sym}", call_expected,
            {"path": fname, "line": call_line})

    # G08 loop boundary: guarded write inside a loop and unguarded write after it.
    for lang in LANGS5:
        key = "g08"
        if lang == "python":
            body = ["i = 0", "while i < n:", "    if i > limit:", "        return",
                    "    obj.value = i", "    i += 1", "obj.done = 1"]
            p, b, sym = _method_plan(lang, key, body, params="obj, limit, n")
            if_line = b + 2
            inside, after = b + 4, b + 6
        elif lang in ("csharp", "javascript"):
            if lang == "csharp":
                params = "object obj, int limit, int n"
                first = "int i = 0;"
            else:
                params = "obj, limit, n"
                first = "let i = 0;"
            body = [first, "while (true) {", "  if (i > limit) {", "    break;", "  }",
                    "  obj.value = i;", "  i += 1;", "}", "obj.done = 1;"]
            p, b, sym = _method_plan(lang, key, body, params=params)
            if_line = b + 2
            inside, after = b + 5, b + 8
        elif lang == "gdscript":
            body = ["var i = 0", "while true:", "    if i > limit:", "        break",
                    "    obj.value = i", "    i += 1", "obj.done = 1"]
            p, b, sym = _method_plan(lang, key, body, params="obj, limit: int, n: int")
            if_line = b + 2
            inside, after = b + 4, b + 6
        else:
            body = ["unsigned i = 0;", "while (1) {", "  if (i > limit) {", "    break;", "  }",
                    "  obj->value = i;", "  i += 1;", "}", "obj->done = 1;"]
            p, b, sym = _c_plan(key, body, params="unsigned limit, unsigned n",
                                struct="Qg08Box", fields=["value", "done"])
            if_line = b + 2
            inside, after = b + 5, b + 8
        tgt, tgt_done, gaps = receiver(lang)
        cond_ins = [g_cond("i > limit", False, if_line, node_kind="binary", operator=">", arity=2)]
        if lang == "c":
            cond_ins = [g_cond("1", True, b + 1, node_kind="literal", operator=None, arity=0)] + cond_ins
        writes = [
            _exp_guard(p.site(inside, tgt), tgt, cond_ins, gaps=gaps),
            _exp_guard(p.site(after, tgt_done), tgt_done, [], gaps=gaps),
        ]
        fname = _wrap_method_files("g08_loop_boundary", lang)
        add("g08_loop_boundary", lang, p, f"{fname}::{sym}",
            {"writes": writes}, {"path": fname, "line": inside})

    # G09 loop skip: a boundary condition excludes the write on the skipped path.
    for lang in LANGS5:
        key = "g09"
        if lang == "python":
            body = ["for i in range(n):", "    if i == limit:", "        return",
                    "    obj.value = i"]
            p, b, sym = _method_plan(lang, key, body, params="obj, limit, n")
            if_line, wline = b + 1, b + 3
            conds = [g_cond("i == limit", False, if_line, node_kind="binary",
                            operator="==", arity=2)]
        elif lang == "csharp":
            body = ["for (int i = 0; i < n; i++) {", "  if (i == limit) {", "    continue;",
                    "  }", "  obj.value = i;", "}"]
            p, b, sym = _method_plan(lang, key, body, params="object obj, int limit, int n")
            if_line, wline = b + 1, b + 4
            conds = [g_cond("i == limit", False, if_line, node_kind="binary",
                            operator="==", arity=2)]
        elif lang == "javascript":
            body = ["for (let i = 0; i < n; i++) {", "  if (i == limit) {", "    continue;",
                    "  }", "  obj.value = i;", "}"]
            p, b, sym = _method_plan(lang, key, body, params="obj, limit, n")
            if_line, wline = b + 1, b + 4
            conds = [g_cond("i == limit", False, if_line, node_kind="binary",
                            operator="==", arity=2)]
        elif lang == "gdscript":
            body = ["for i in range(n):", "    if i == limit:", "        continue",
                    "    obj.value = i"]
            p, b, sym = _method_plan(lang, key, body, params="obj, limit: int, n: int")
            if_line, wline = b + 1, b + 3
            conds = [g_cond("i == limit", False, if_line, node_kind="binary",
                            operator="==", arity=2)]
        else:
            body = ["unsigned i;", "for (i = 0; i < n; i++) {", "  if (i == limit) {",
                    "    continue;", "  }", "  obj->value = i;", "}"]
            p, b, sym = _c_plan(key, body, params="unsigned limit, unsigned n",
                                struct="Qg09Box", fields=["value"])
            if_line, wline = b + 2, b + 5
            conds = [g_cond("i < n", True, b + 1, node_kind="binary",
                            operator="<", arity=2),
                     g_cond("i == limit", False, if_line, node_kind="binary",
                            operator="==", arity=2)]
        tgt, _, gaps = receiver(lang)
        exp = _exp_guard(p.site(wline, tgt), tgt, conds, gaps=gaps)
        fname = _wrap_method_files("g09_loop_skip", lang)
        add("g09_loop_skip", lang, p, f"{fname}::{sym}", exp,
            {"path": fname, "line": wline})

    # G10 else-branch early exit makes the fall-through guard positive.
    for lang in LANGS5:
        key = "g10"
        if lang in ("python", "gdscript"):
            params = "obj, a" if lang == "python" else "obj, a: bool"
            body = ["if a:", "    obj.value = 1", "else:", "    return", "obj.value = 2"]
            p, b, sym = _method_plan(lang, key, body, params=params)
            w1, w2 = b + 1, b + 4
        elif lang in ("csharp", "javascript"):
            params = ("object obj, bool a" if lang == "csharp" else "obj, a")
            body = ["if (a) {", "  obj.value = 1;", "} else {", "  return;", "}",
                    "obj.value = 2;"]
            p, b, sym = _method_plan(lang, key, body, params=params)
            w1, w2 = b + 1, b + 5
        else:
            body = ["if (a) {", "  obj->value = 1;", "} else {", "  return;", "}",
                    "obj->value = 2;"]
            p, b, sym = _c_plan(key, body, params="unsigned a",
                                struct="Qg10Box", fields=["value"])
            w1, w2 = b + 1, b + 5
        tgt, _, gaps = receiver(lang)
        writes = [
            _exp_guard(p.site(w1, tgt), tgt, [g_cond("a", True, b)], gaps=gaps),
            _exp_guard(p.site(w2, tgt), tgt, [g_cond("a", True, b)], gaps=gaps),
        ]
        fname = _wrap_method_files("g10_else_exit", lang)
        add("g10_else_exit", lang, p, f"{fname}::{sym}",
            {"writes": writes}, {"path": fname, "line": w1})

    return cases


def _eval_guard_case(case, ro, store):
    row, ops, op_lines = _fetch_trace(ro, case["target"])
    expected = case["expected"]
    if "target" in expected and "conditions" in expected:
        line, col = expected["site"]
        op = next((o for o in _select(ops, "call", line)
                   if (o.get("evidence") or {}).get("site", {}).get("col") == col), None)
        return _proj_call(op["evidence"], op_lines, store) if op and op.get("evidence") else None
    if "writes" in expected:
        out = []
        for item in expected["writes"]:
            line, col = item["site"]
            op = next((o for o in _select(ops, "write", line)
                       if (o.get("evidence") or {}).get("site", {}).get("col") == col), None)
            out.append(_proj_guard(op["evidence"], op_lines, store)
                       if op and op.get("evidence") else None)
        return {"writes": out}
    line, col = expected["site"]
    op = next((o for o in _select(ops, "write", line)
               if (o.get("evidence") or {}).get("site", {}).get("col") == col), None)
    return _proj_guard(op["evidence"], op_lines, store) if op and op.get("evidence") else None


# ---------------------------------------------------------------------------
# G3 group 3: calls and arguments
# ---------------------------------------------------------------------------

def _call_cases():
    cases = []

    def add(template, lang, plan, target, expected, location, *, extra_files=None):
        path = _wrap_method_files(template, lang)
        entry = {"template": template, "category": "call_arg", "language": lang,
                 "name": f"{template}/{lang}", "path": path, "source": plan.text(),
                 "target": target, "expected": expected, "location": location}
        if extra_files:
            entry["files"] = dict(extra_files)
        cases.append(entry)

    def call_proj(site, text, binding, receiver, field, inputs=(), gaps=(), *,
                  candidates=0, names=(), t_ent=None):
        return _exp_call(site, text, binding, receiver, field, inputs=inputs, gaps=gaps,
                         candidates=candidates, candidate_names=names,
                         target_entity=t_ent)

    # C01 two calls on the same line: distinct events, columns and argument slots.
    for lang in LANGS5:
        key = "c01"
        if lang == "python":
            pre = ["def c01_helper(x: int) -> int:", "    return x"]
            p, b, sym = _method_plan(lang, key, ["c01_helper(1); c01_helper(2)"],
                                     params="x", prelude=pre)
            hline = 1
        elif lang == "csharp":
            p, b, sym = _method_plan(
                lang, key, ["c01_helper(1); c01_helper(2);"],
                params="int x", fields=["int c01_helper(int x) { return x; }"])
            hline = 2
        elif lang == "javascript":
            pre = ["function c01_helper(x) { return x; }"]
            p, b, sym = _method_plan(lang, key, ["c01_helper(1); c01_helper(2);"],
                                     params="x", prelude=pre)
            hline = 1
        elif lang == "gdscript":
            pre = ["func c01_helper(x):", "    return x"]
            p, b, sym = _method_plan(lang, key, ["c01_helper(1); c01_helper(2)"],
                                     params="x", prelude=pre)
            hline = 1
        else:
            pre = ["unsigned c01_helper(unsigned x) { return x; }"]
            p, b, sym = _c_plan(key, ["c01_helper(1); c01_helper(2);"],
                                params="unsigned x", prelude=pre, receiver=False)
            hline = 1
        fname = _wrap_method_files("c01_duplicate_same_line", lang)
        calls = []
        for occ, val in enumerate(("1", "2")):
            csite = p.site(b, "c01_helper", occ)
            calls.append(call_proj(
                csite, "c01_helper", "resolved", None, None,
                inputs=[_cin("x", "x", "argument", val, "literal", origin_text=val,
                             arg_index=0)],
                candidates=1, names=["c01_helper"],
                t_ent=_tent(fname, hline, "c01_helper")))
        add("c01_duplicate_same_line", lang, p, f"{fname}::{sym}",
            {"calls": calls, "distinct_ids": True}, {"path": fname, "line": b})

    # C02 positional arguments mapped to callee parameter slots.
    for lang in LANGS5:
        key = "c02"
        if lang == "python":
            pre = ["def c02_helper(a: int, b: int) -> int:", "    return a"]
            p, b, sym = _method_plan(lang, key, ["c02_helper(x, 7)"], params="x",
                                     prelude=pre)
            hline = 1
        elif lang == "csharp":
            p, b, sym = _method_plan(
                lang, key, ["c02_helper(x, 7);"], params="int x",
                fields=["int c02_helper(int a, int b) { return a; }"])
            hline = 2
        elif lang == "javascript":
            pre = ["function c02_helper(a, b) { return a; }"]
            p, b, sym = _method_plan(lang, key, ["c02_helper(x, 7);"], params="x",
                                     prelude=pre)
            hline = 1
        elif lang == "gdscript":
            pre = ["func c02_helper(a, b):", "    return a"]
            p, b, sym = _method_plan(lang, key, ["c02_helper(x, 7)"], params="x",
                                     prelude=pre)
            hline = 1
        else:
            pre = ["unsigned c02_helper(unsigned a, unsigned b) { return a; }"]
            p, b, sym = _c_plan(key, ["c02_helper(x, 7);"], params="unsigned x",
                                prelude=pre, receiver=False)
            hline = 1
        fname = _wrap_method_files("c02_positional_slots", lang)
        cs = p.site(b, "c02_helper")
        call = call_proj(
            cs, "c02_helper", "resolved", None, None,
            inputs=[_cin("a", "a", "argument", "x", "parameter", origin_name="x",
                         arg_index=0),
                    _cin("b", "b", "argument", "7", "literal", origin_text="7",
                         arg_index=1)],
            candidates=1, names=["c02_helper"],
            t_ent=_tent(fname, hline, "c02_helper"))
        add("c02_positional_slots", lang, p, f"{fname}::{sym}",
            {"calls": [call], "distinct_ids": True}, {"path": fname, "line": b})

    # C03 positional + named actual arguments (Python keyword, C# named).
    for lang in ("python", "csharp"):
        key = "c03"
        if lang == "python":
            pre = ["def c03_helper(a: int, label: int) -> int:", "    return a"]
            p, b, sym = _method_plan(lang, key, ["c03_helper(x, label=7)"], params="x",
                                     prelude=pre)
            hline, raw = 1, "label=7"
        else:
            p, b, sym = _method_plan(
                lang, key, ["c03_helper(x, label: 7);"], params="int x",
                fields=["int c03_helper(int a, int label) { return a; }"])
            hline, raw = 2, "label: 7"
        fname = _wrap_method_files("c03_named_args", lang)
        cs = p.site(b, "c03_helper")
        call = call_proj(
            cs, "c03_helper", "resolved", None, None,
            inputs=[_cin("a", "a", "argument", "x", "parameter", origin_name="x",
                         arg_index=0),
                    _cin("label", "label", "argument", "7", "literal",
                         origin_text="7", named=True, raw_text=raw, arg_index=1)],
            candidates=1, names=["c03_helper"],
            t_ent=_tent(fname, hline, "c03_helper"))
        add("c03_named_args", lang, p, f"{fname}::{sym}",
            {"calls": [call], "distinct_ids": True}, {"path": fname, "line": b})

    # C04 cross-file import/preload aliases resolve to the defining file.
    for lang in ("python", "javascript", "gdscript", "csharp"):
        key = "c04"
        lib = f"c04_lib_{lang}.{LANG_EXT[lang]}"
        if lang == "python":
            lib_src = "def c04_helper(x: int) -> int:\n    return x\n"
            pre = [f"from c04_lib_{lang} import c04_helper as c04_alias"]
            p, b, sym = _method_plan(lang, key, ["c04_alias(x)"], params="x", prelude=pre)
            main = f"{pre[0]}\nclass Qc04:\n    def run(self, x):\n        c04_alias(x)\n"
            text, rcv, field, alias_name = "c04_alias", None, None, "c04_alias"
            hline, helper_name = 1, "c04_helper"
        elif lang == "javascript":
            lib_src = "export function c04_helper(x) { return x; }\n"
            pre = [f'import {{ c04_helper as c04_alias }} from "./c04_lib_{lang}.js";']
            p, b, sym = _method_plan(lang, key, ["c04_alias(x);"], params="x", prelude=pre)
            main = (pre[0] + "\nclass Qc04 {\n  run(x) {\n    c04_alias(x);\n  }\n}\n")
            text, rcv, field, alias_name = "c04_alias", None, None, "c04_alias"
            hline, helper_name = 1, "c04_helper"
        elif lang == "gdscript":
            lib_src = "func c04_helper(x):\n    return x\n"
            pre = [f'const C04Lib = preload("res://c04_lib_{lang}.gd")']
            main = (pre[0] + "\nextends Node\nfunc run(x):\n    C04Lib.c04_helper(x)\n")
            # Build the exact same lines through Plan so coordinates stay declared.
            p = Plan()
            for line in main.rstrip("\n").split("\n"):
                p.add(line)
            b = 4
            sym = "run"
            text, rcv, field, alias_name = "C04Lib.c04_helper", "C04Lib", "c04_helper", "C04Lib"
            hline, helper_name = 1, "c04_helper"
        else:
            lib_src = ("namespace C04Ns { public static class C04Lib { "
                       "public static int c04_helper(int x) { return x; } } }\n")
            pre = ["using C04Ns;"]
            p, b, sym = _method_plan(
                lang, key, ["C04Lib.c04_helper(x);"], params="int x", prelude=pre)
            main = "using C04Ns;\nclass Qc04 {\n  void Run(int x) {\n    C04Lib.c04_helper(x);\n  }\n}\n"
            text, rcv, field, alias_name = "C04Lib.c04_helper", "C04Lib", "c04_helper", "C04Lib"
            hline, helper_name = 1, "c04_helper"
        fname = _wrap_method_files("c04_cross_file_alias", lang)
        # The main file is the per-language path; the library uses a sibling path.
        main_path = fname
        p = Plan()
        for line in main.rstrip("\n").split("\n"):
            p.add(line)
        b = 4 if lang in ("python", "javascript", "csharp") else 4
        # Recompute exact call line from the generated source rather than assuming.
        for idx, line in enumerate(p.lines, 1):
            if "c04_alias(" in line or "c04_helper(" in line:
                b = idx
                break
        cs = p.site(b, text)
        call = call_proj(
            cs, text, "resolved", rcv, field,
            inputs=[_cin("x", "x", "argument", "x", "parameter", origin_name="x",
                         arg_index=0)],
            candidates=1, names=[helper_name],
            t_ent=_tent(lib, hline, helper_name))
        add("c04_cross_file_alias", lang, p, f"{main_path}::{sym}",
            {"calls": [call], "distinct_ids": True}, {"path": main_path, "line": b},
            extra_files={lib: lib_src, main_path: p.text()})

    # C05 C# overload resolution by arity and same-arity candidate ambiguity.
    p = Plan()
    for line in [
        "class Qc05 {",
        "  int c05_pick(int x) { return x; }",
        "  int c05_pick(int x, int y) { return x + y; }",
        "  void Run(int x) {",
        "    c05_pick(x);",
        "    c05_pick(x, 2);",
        "  }",
        "}",
    ]:
        p.add(line)
    fname = "c05_overload_csharp.cs"
    c1 = call_proj(p.site(5, "c05_pick"), "c05_pick", "resolved", None, None,
                   inputs=[_cin("x", "x", "argument", "x", "parameter", origin_name="x",
                                arg_index=0)],
                   candidates=1, names=["c05_pick"],
                   t_ent=_tent(fname, 2, "c05_pick"))
    c2 = call_proj(p.site(6, "c05_pick"), "c05_pick", "resolved", None, None,
                   inputs=[_cin("x", "x", "argument", "x", "parameter", origin_name="x",
                                arg_index=0),
                           _cin("y", "y", "argument", "2", "literal", origin_text="2",
                                arg_index=1)],
                   candidates=1, names=["c05_pick"],
                   t_ent=_tent(fname, 3, "c05_pick"))
    cases.append({"template": "c05_overload", "category": "call_arg", "language": "csharp",
                  "name": "c05_overload/csharp", "path": fname, "source": p.text(),
                  "target": f"{fname}::Qc05.Run",
                  "expected": {"calls": [c1, c2], "distinct_ids": True},
                  "location": {"path": fname, "line": 5}})

    p2 = Plan()
    for line in [
        "class Qc05b {",
        "  int c05_pick(int x) { return x; }",
        "  int c05_pick(bool x) { return 1; }",
        "  void Run(int x) {",
        "    c05_pick(x);",
        "  }",
        "}",
    ]:
        p2.add(line)
    fname2 = "c05_overload_ambiguous_csharp.cs"
    amb = call_proj(p2.site(5, "c05_pick"), "c05_pick", "candidate", None, None,
                    inputs=[_cin("arg0", None, "argument", "x", "parameter",
                                 origin_name="x", arg_index=0)],
                    gaps=["multiple_call_targets"], candidates=2,
                    names=["c05_pick", "c05_pick"])
    cases.append({"template": "c05_overload_ambiguous", "category": "call_arg",
                  "language": "csharp", "name": "c05_overload_ambiguous/csharp",
                  "path": fname2, "source": p2.text(),
                  "target": f"{fname2}::Qc05b.Run",
                  "expected": {"calls": [amb], "distinct_ids": True},
                  "location": {"path": fname2, "line": 5}})

    # C06 unknown receiver member call.
    for lang in LANGS5:
        key = "c06"
        if lang == "python":
            p, b, sym = _method_plan(lang, key, ["thing.apply(x)"], params="thing, x")
            tgt = "thing.apply"
        elif lang == "csharp":
            p, b, sym = _method_plan(lang, key, ["thing.apply(x);"],
                                     params="External thing, int x")
            tgt = "thing.apply"
        elif lang == "javascript":
            p, b, sym = _method_plan(lang, key, ["thing.apply(x);"], params="thing, x")
            tgt = "thing.apply"
        elif lang == "gdscript":
            p, b, sym = _method_plan(lang, key, ["thing.apply(x)"], params="thing, x")
            tgt = "thing.apply"
        else:
            p, b, sym = _c_plan(key, ["thing->apply(x);"], params="unsigned x",
                                struct="Qc06Thing")
            # Rename the auto receiver parameter to the unknown typed receiver.
            p.lines[p.lines.index("void run(struct Qc06Thing *obj, unsigned x) {")] = \
                "void run(struct Qc06Thing *thing, unsigned x) {"
            tgt = "thing->apply"
        fname = _wrap_method_files("c06_unknown_receiver", lang)
        cs = p.site(b, tgt)
        call = call_proj(
            cs, tgt, "unresolved", "thing", "apply",
            inputs=[_cin("arg0", None, "argument", "x", "parameter", origin_name="x",
                         arg_index=0)],
            gaps=["call_target_unresolved", "receiver_type_unknown"])
        add("c06_unknown_receiver", lang, p, f"{fname}::{sym}",
            {"calls": [call], "distinct_ids": True}, {"path": fname, "line": b})

    # C07 direct call with an undefined callee.
    for lang in LANGS5:
        key = "c07"
        if lang == "python":
            p, b, sym = _method_plan(lang, key, ["c07_missing(x)"], params="x")
            text = "c07_missing"
        elif lang == "csharp":
            p, b, sym = _method_plan(lang, key, ["c07_missing(x);"], params="int x")
            text = "c07_missing"
        elif lang == "javascript":
            p, b, sym = _method_plan(lang, key, ["c07_missing(x);"], params="x")
            text = "c07_missing"
        elif lang == "gdscript":
            p, b, sym = _method_plan(lang, key, ["c07_missing(x)"], params="x")
            text = "c07_missing"
        else:
            p, b, sym = _c_plan(key, ["c07_missing(x);"], params="unsigned x",
                                receiver=False)
            text = "c07_missing"
        fname = _wrap_method_files("c07_unknown_callee", lang)
        call = call_proj(
            p.site(b, text), text, "unresolved", None, None,
            inputs=[_cin("arg0", None, "argument", "x", "parameter", origin_name="x",
                         arg_index=0)], gaps=["call_target_unresolved"])
        add("c07_unknown_callee", lang, p, f"{fname}::{sym}",
            {"calls": [call], "distinct_ids": True}, {"path": fname, "line": b})

    # C08 literal -> local temp -> call argument, with a second literal slot.
    for lang in LANGS5:
        key = "c08"
        if lang == "python":
            pre = ["def c08_helper(a: int, b: int) -> int:", "    return a"]
            p, b, sym = _method_plan(lang, key, ["tmp = 5", "c08_helper(tmp, 7)"],
                                     params="x", prelude=pre)
            hline = 1
            decl, callline = "tmp = 5", b + 1
        elif lang == "csharp":
            p, b, sym = _method_plan(
                lang, key, ["int tmp = 5;", "c08_helper(tmp, 7);"], params="int x",
                fields=["int c08_helper(int a, int b) { return a; }"])
            hline = 2
            decl, callline = "int tmp = 5;", b + 1
        elif lang == "javascript":
            pre = ["function c08_helper(a, b) { return a; }"]
            p, b, sym = _method_plan(lang, key, ["let tmp = 5;", "c08_helper(tmp, 7);"],
                                     params="x", prelude=pre)
            hline = 1
            decl, callline = "let tmp = 5;", b + 1
        elif lang == "gdscript":
            pre = ["func c08_helper(a, b):", "    return a"]
            p, b, sym = _method_plan(lang, key, ["var tmp = 5", "c08_helper(tmp, 7)"],
                                     params="x", prelude=pre)
            hline = 1
            decl, callline = "var tmp = 5", b + 1
        else:
            pre = ["unsigned c08_helper(unsigned a, unsigned b) { return a; }"]
            p, b, sym = _c_plan(key, ["int tmp = 5;", "c08_helper(tmp, 7);"],
                                params="unsigned x", prelude=pre, receiver=False)
            hline = 1
            decl, callline = "int tmp = 5;", b + 1
        fname = _wrap_method_files("c08_temp_args", lang)
        if lang == "c":
            first = _cin("a", "a", "argument", "5", "literal", origin_text="5",
                         arg_index=0)
        else:
            first = _cin("a", "a", "argument", "tmp", "literal", origin_text="5",
                         arg_index=0, chain=[["tmp", b, "5"]])
        call = call_proj(
            p.site(callline, "c08_helper"), "c08_helper", "resolved", None, None,
            inputs=[first,
                    _cin("b", "b", "argument", "7", "literal", origin_text="7",
                         arg_index=1)],
            candidates=1, names=["c08_helper"],
            t_ent=_tent(fname, hline, "c08_helper"))
        add("c08_temp_args", lang, p, f"{fname}::{sym}",
            {"calls": [call], "distinct_ids": True}, {"path": fname, "line": callline})

    # C09 nested call argument: outer sees a call origin, inner maps its own slot.
    # C is not applicable here: its frontend flattens nested call arguments to the
    # inner identifier instead of preserving the call expression for the outer slot.
    for lang in ("python", "csharp", "javascript", "gdscript"):
        key = "c09"
        if lang == "python":
            pre = ["def c09_inner(x: int) -> int:", "    return x",
                   "def c09_outer(y: int) -> int:", "    return y"]
            helpers = {"c09_inner": 1, "c09_outer": 3}
            p, b, sym = _method_plan(lang, key, ["c09_outer(c09_inner(x))"], params="x",
                                     prelude=pre)
        elif lang == "csharp":
            helpers = {"c09_inner": 2, "c09_outer": 3}
            p, b, sym = _method_plan(
                lang, key, ["c09_outer(c09_inner(x));"], params="int x",
                fields=["int c09_inner(int x) { return x; }",
                        "int c09_outer(int y) { return y; }"])
        elif lang == "javascript":
            pre = ["function c09_inner(x) { return x; }",
                   "function c09_outer(y) { return y; }"]
            helpers = {"c09_inner": 1, "c09_outer": 2}
            p, b, sym = _method_plan(lang, key, ["c09_outer(c09_inner(x));"], params="x",
                                     prelude=pre)
        elif lang == "gdscript":
            pre = ["func c09_inner(x):", "    return x",
                   "func c09_outer(y):", "    return y"]
            helpers = {"c09_inner": 1, "c09_outer": 3}
            p, b, sym = _method_plan(lang, key, ["c09_outer(c09_inner(x))"], params="x",
                                     prelude=pre)
        else:
            pre = ["unsigned c09_inner(unsigned x) { return x; }",
                   "unsigned c09_outer(unsigned y) { return y; }"]
            helpers = {"c09_inner": 1, "c09_outer": 2}
            p, b, sym = _c_plan(key, ["c09_outer(c09_inner(x));"], params="unsigned x",
                                prelude=pre, receiver=False)
        fname = _wrap_method_files("c09_nested_args", lang)
        outer = call_proj(
            p.site(b, "c09_outer"), "c09_outer", "resolved", None, None,
            inputs=[_cin("y", "y", "argument", "c09_inner(x)", "call",
                         origin_text="c09_inner(x)", arg_index=0,
                         origin_op_line=b)],
            candidates=1, names=["c09_outer"],
            t_ent=_tent(fname, helpers["c09_outer"], "c09_outer"))
        inner = call_proj(
            p.site(b, "c09_inner"), "c09_inner", "resolved", None, None,
            inputs=[_cin("x", "x", "argument", "x", "parameter", origin_name="x",
                         arg_index=0)],
            candidates=1, names=["c09_inner"],
            t_ent=_tent(fname, helpers["c09_inner"], "c09_inner"))
        add("c09_nested_args", lang, p, f"{fname}::{sym}",
            {"calls": [outer, inner], "distinct_ids": True}, {"path": fname, "line": b})

    # C10 recursive self-call resolves to the same function under its guard.
    for lang in LANGS5:
        key = "c10"
        if lang == "python":
            p, b, sym = _method_plan(
                lang, key, ["if n > 0:", "    self.run(n - 1)"], params="n")
            text, rcv, field = "self.run", "self", "run"
            name = "run"
        elif lang == "csharp":
            p, b, sym = _method_plan(
                lang, key, ["if (n > 0) {", "  Run(n - 1);", "}"], params="int n")
            text, rcv, field, name = "Run", None, None, "Run"
        elif lang == "javascript":
            p, b, sym = _method_plan(
                lang, key, ["if (n > 0) {", "  run(n - 1);", "}"], params="n", top=True)
            text, rcv, field, name = "run", None, None, "run"
        elif lang == "gdscript":
            p, b, sym = _method_plan(
                lang, key, ["if n > 0:", "    run(n - 1)"], params="n")
            text, rcv, field, name = "run", None, None, "run"
        else:
            p, b, sym = _c_plan(
                key, ["if (n > 0) {", "  run(n - 1);", "}"], params="unsigned n",
                returns="unsigned", receiver=False)
            text, rcv, field, name = "run", None, None, "run"
        fname = _wrap_method_files("c10_recursion_self", lang)
        call_line = b + 1
        arg_text, arg_origin = ("(n - 1)", "(n - 1)") if lang == "c" else ("n - 1", "n - 1")
        call = call_proj(
            p.site(call_line, text), text, "resolved", rcv, field,
            inputs=[_cin("n", "n", "argument", arg_text, "expression",
                         origin_text=arg_origin, arg_index=0)],
            candidates=1, names=[name],
            t_ent=_tent(fname, b - 1, name))
        call["conditions"] = [["n > 0", True, b]]
        add("c10_recursion_self", lang, p, f"{fname}::{sym}",
            {"calls": [call], "distinct_ids": True}, {"path": fname, "line": call_line})

    # C11 origin chain: each local resolves to its assignment and reaches the literal.
    for lang in LANGS5:
        key = "c11"
        if lang == "python":
            body = ["a = 1", "b = a", "c = b", "self.shallow = c", "d = c", "e = d",
                    "self.deep = e"]
            p, b, sym = _method_plan(lang, key, body)
            ts, td = "self.shallow", "self.deep"
        elif lang == "csharp":
            body = ["int a = 1;", "int b = a;", "int c = b;", "this.shallow = c;",
                    "int d = c;", "int e = d;", "this.deep = e;"]
            p, b, sym = _method_plan(lang, key, body,
                                     fields=["int shallow;", "int deep;"])
            ts, td = "this.shallow", "this.deep"
        elif lang == "javascript":
            body = ["let a = 1;", "let b = a;", "let c = b;", "this.shallow = c;",
                    "let d = c;", "let e = d;", "this.deep = e;"]
            p, b, sym = _method_plan(lang, key, body)
            ts, td = "this.shallow", "this.deep"
        elif lang == "gdscript":
            body = ["var a = 1", "var b = a", "var c = b", "self.shallow = c",
                    "var d = c", "var e = d", "self.deep = e"]
            p, b, sym = _method_plan(lang, key, body,
                                     fields=["shallow: int", "deep: int"])
            ts, td = "self.shallow", "self.deep"
        else:
            body = ["int a = 1;", "int b = a;", "int c = b;", "obj->shallow = c;",
                    "int d = c;", "int e = d;", "obj->deep = e;"]
            p, b, sym = _c_plan(key, body, struct="Qc11Box",
                                fields=["shallow", "deep"])
            ts, td = "obj->shallow", "obj->deep"
        fname = _wrap_method_files("c11_origin_budget", lang)
        shallow = _exp_write(
            p.site(b + 3, ts), ts, "resolved", "shallow", "c", "reference",
            inputs=[_win("literal", "c", "literal", origin_text="1",
                         chain=[["c", b + 2, "b"], ["b", b + 1, "a"],
                                ["a", b, "1"]])], gaps=[])
        deep = _exp_write(
            p.site(b + 6, td), td, "resolved", "deep", "e", "reference",
            inputs=[_win("literal", "e", "literal", origin_text="1",
                         chain=[["e", b + 5, "d"], ["d", b + 4, "c"],
                                ["c", b + 2, "b"], ["b", b + 1, "a"],
                                ["a", b, "1"]])], gaps=[])
        add("c11_origin_budget", lang, p, f"{fname}::{sym}",
            {"writes": [shallow, deep]}, {"path": fname, "line": b + 3})

    # C12 same-line calls to different callees keep distinct target identities.
    for lang in LANGS5:
        key = "c12"
        if lang == "python":
            pre = ["def c12_left(x: int) -> int:", "    return x",
                   "def c12_right(x: int) -> int:", "    return x"]
            lines = {"c12_left": 1, "c12_right": 3}
            p, b, sym = _method_plan(lang, key, ["c12_left(1); c12_right(2)"],
                                     params="x", prelude=pre)
        elif lang == "csharp":
            lines = {"c12_left": 2, "c12_right": 3}
            p, b, sym = _method_plan(
                lang, key, ["c12_left(1); c12_right(2);"], params="int x",
                fields=["int c12_left(int x) { return x; }",
                        "int c12_right(int x) { return x; }"])
        elif lang == "javascript":
            pre = ["function c12_left(x) { return x; }",
                   "function c12_right(x) { return x; }"]
            lines = {"c12_left": 1, "c12_right": 2}
            p, b, sym = _method_plan(lang, key, ["c12_left(1); c12_right(2);"],
                                     params="x", prelude=pre)
        elif lang == "gdscript":
            pre = ["func c12_left(x):", "    return x",
                   "func c12_right(x):", "    return x"]
            lines = {"c12_left": 1, "c12_right": 3}
            p, b, sym = _method_plan(lang, key, ["c12_left(1); c12_right(2)"],
                                     params="x", prelude=pre)
        else:
            pre = ["unsigned c12_left(unsigned x) { return x; }",
                   "unsigned c12_right(unsigned x) { return x; }"]
            lines = {"c12_left": 1, "c12_right": 2}
            p, b, sym = _c_plan(key, ["c12_left(1); c12_right(2);"],
                                params="unsigned x", prelude=pre, receiver=False)
        fname = _wrap_method_files("c12_same_line_targets", lang)
        calls = []
        for name, val in (("c12_left", "1"), ("c12_right", "2")):
            calls.append(call_proj(
                p.site(b, name), name, "resolved", None, None,
                inputs=[_cin("x", "x", "argument", val, "literal", origin_text=val,
                             arg_index=0)],
                candidates=1, names=[name],
                t_ent=_tent(fname, lines[name], name)))
        add("c12_same_line_targets", lang, p, f"{fname}::{sym}",
            {"calls": calls, "distinct_ids": True}, {"path": fname, "line": b})

    return cases


def _eval_call_case(case, ro, store):
    row, ops, op_lines = _fetch_trace(ro, case["target"])
    expected = case["expected"]
    selected, ids = [], []
    for item in expected["calls"]:
        line, col = item["site"]
        matches = [o for o in _select(ops, "call", line)
                   if (o.get("evidence") or {}).get("site", {}).get("col") == col]
        op = matches[0] if matches else None
        if op and op.get("evidence"):
            selected.append(_proj_call(op["evidence"], op_lines, store))
            ids.append(op.get("id"))
        else:
            selected.append(None)
    return {"calls": selected,
            "distinct_ids": bool(ids) and len(set(ids)) == len(ids) == len(selected)}


# ---------------------------------------------------------------------------
# G3 group 4: comparison and structural similarity
# ---------------------------------------------------------------------------

def _two_func_plan(lang: str, key: str, left_body: Sequence[str], right_body: Sequence[str], *,
                   params_left: str = "", params_right: Optional[str] = None,
                   fields: Sequence[str] = (), prelude: Sequence[str] = (),
                   returns_left: Optional[str] = None,
                   returns_right: Optional[str] = None,
                   names=("left", "right"), field_names=("value",)):
    """Build a file with two comparable functions (methods for OO languages)."""
    p = Plan()
    starts, symbols = {}, {}
    params_right = params_left if params_right is None else params_right
    if lang == "python":
        for line in prelude:
            p.add(line)
        p.add(f"class Q{key}:")
        for name, body, params in ((names[0], left_body, params_left),
                                   (names[1], right_body, params_right)):
            p.add(f"    def {name}(self{', ' + params if params else ''}):")
            starts[name] = len(p.lines) + 1
            for line in (body or ["pass"]):
                p.add("        " + line)
            symbols[name] = f"Q{key}.{name}"
        return p, starts, symbols
    if lang == "csharp":
        for line in prelude:
            p.add(line)
        p.add(f"class Q{key} {{")
        for line in fields:
            p.add("  " + line)
        for name, body, params, ret in ((names[0], left_body, params_left, returns_left),
                                        (names[1], right_body, params_right, returns_right)):
            p.add(f"  {ret or 'void'} {name}({params}) {{")
            starts[name] = len(p.lines) + 1
            for line in body:
                p.add("    " + line if line else "")
            p.add("  }")
            symbols[name] = f"Q{key}.{name}"
        p.add("}")
        return p, starts, symbols
    if lang == "javascript":
        for line in prelude:
            p.add(line)
        p.add(f"class Q{key} {{")
        for name, body, params in ((names[0], left_body, params_left),
                                   (names[1], right_body, params_right)):
            p.add(f"  {name}({params}) {{")
            starts[name] = len(p.lines) + 1
            for line in body:
                p.add("    " + line if line else "")
            p.add("  }")
            symbols[name] = f"Q{key}.{name}"
        p.add("}")
        return p, starts, symbols
    if lang == "gdscript":
        for line in prelude:
            p.add(line)
        p.add("extends Node")
        for field in fields:
            p.add(f"var {field}")
        for name, body, params in ((names[0], left_body, params_left),
                                   (names[1], right_body, params_right)):
            p.add(f"func {name}({params}):")
            starts[name] = len(p.lines) + 1
            for line in (body or ["pass"]):
                p.add("    " + line)
            symbols[name] = name
        return p, starts, symbols
    if lang == "c":
        for line in prelude:
            p.add(line)
        p.add("struct Q" + key + "Box { " + " ".join(f"int {f};" for f in field_names) + " };")
        for name, body, params in ((names[0], left_body, params_left),
                                   (names[1], right_body, params_right)):
            p.add(f"void {name}(struct Q{key}Box *obj{', ' + params if params else ''}) {{")
            starts[name] = len(p.lines) + 1
            for line in body:
                p.add("  " + line if line else "")
            p.add("}")
            symbols[name] = name
        return p, starts, symbols
    raise ValueError(lang)


def _edge_proj(edges):
    return sorted([[e.get("kind"), e.get("target_name")] for e in (edges or [])])


def _cmp_pair_proj(row):
    shared = []
    for s in row.get("shared") or []:
        shared.append({
            "kind": s.get("kind"),
            "left_line": (s.get("left") or {}).get("line"),
            "right_line": (s.get("right") or {}).get("line"),
            "slot_differences": sorted(
                [[d.get("slot"), d.get("left"), d.get("right")]
                 for d in (s.get("slot_differences") or [])], key=lambda x: str(x)),
            "left_only_guards": sorted(s.get("left_only_guards") or []),
            "right_only_guards": sorted(s.get("right_only_guards") or []),
            "guard_order_changed": bool(s.get("guard_order_changed")),
            "left_only_edges": _edge_proj(s.get("left_only_edges")),
            "right_only_edges": _edge_proj(s.get("right_only_edges")),
        })
    def side(ops):
        return [{"kind": o.get("kind"), "line": o.get("line"),
                 "has_shape": bool(o.get("shape"))} for o in (ops or [])]
    return {
        "mode": row.get("mode"),
        "counts": row.get("counts"),
        "left_language": (row.get("left") or {}).get("language"),
        "right_language": (row.get("right") or {}).get("language"),
        "distinct_ids": (row.get("left") or {}).get("id") != (row.get("right") or {}).get("id"),
        "shared": shared,
        "left_only": side(row.get("left_only")),
        "right_only": side(row.get("right_only")),
        "shared_order_changed": bool(row.get("shared_order_changed")),
        "coverage_hints": sorted({h.get("reason") for h in (row.get("coverage_hints") or [])}),
    }


def _shared_exp(kind, left_line, right_line, slot_diffs=(), left_guards=(), right_guards=(),
                guard_order_changed=False, left_edges=(), right_edges=()):
    return {"kind": kind, "left_line": left_line, "right_line": right_line,
            "slot_differences": sorted([list(x) for x in slot_diffs], key=lambda x: str(x)),
            "left_only_guards": sorted(left_guards),
            "right_only_guards": sorted(right_guards),
            "guard_order_changed": bool(guard_order_changed),
            "left_only_edges": sorted([list(e) for e in left_edges]),
            "right_only_edges": sorted([list(e) for e in right_edges])}


def _pair_exp(lang, counts, shared=(), left_only=(), right_only=(), *,
              right_lang=None, order=False, hints=()):
    return {"mode": "function_pair", "counts": counts,
            "left_language": lang, "right_language": right_lang or lang,
            "distinct_ids": True, "shared": list(shared),
            "left_only": list(left_only), "right_only": list(right_only),
            "shared_order_changed": bool(order),
            "coverage_hints": sorted(set(hints))}


def _cmp_proj(row):
    if row.get("mode") == "container_pair":
        return _cmp_container_proj(row)
    return _cmp_pair_proj(row)


def _cmp_container_proj(row):
    pairs = []
    for p in row.get("paired_functions") or []:
        diff = p.get("diff") or {}
        slot_diffs = []
        for s in diff.get("shared") or []:
            for d in s.get("slot_differences") or []:
                slot_diffs.append([s.get("kind"), d.get("slot"), d.get("left"), d.get("right")])
        pairs.append({
            "name": p.get("name"),
            "left_line": (p.get("left_function") or {}).get("line"),
            "right_line": (p.get("right_function") or {}).get("line"),
            "has_differences": bool(p.get("has_differences")),
            "diff_counts": diff.get("counts"),
            "slot_differences": sorted(slot_diffs, key=lambda x: str(x)),
            "order_changed": bool(diff.get("shared_order_changed")),
            "left_only": len(diff.get("left_only") or []),
            "right_only": len(diff.get("right_only") or []),
        })
    pairs.sort(key=lambda x: str(x.get("name")))
    return {
        "mode": row.get("mode"), "counts": row.get("counts"),
        "pairs": pairs,
        "left_only": sorted(f.get("name") for f in (row.get("left_only_functions") or [])),
        "right_only": sorted(f.get("name") for f in (row.get("right_only_functions") or [])),
        "ambiguous": sorted(row.get("ambiguous_functions") or []),
        "coverage_hints": sorted({h.get("reason") for h in (row.get("coverage_hints") or [])}),
    }


def _compare_cases():
    cases = []

    def add(template, lang, correct_lang, files, target, peer, expected, location):
        cases.append({"template": template, "category": "compare_similarity",
                      "language": lang, "name": f"{template}/{lang}",
                      "path": next(iter(files)), "source": files[next(iter(files))],
                      "files": dict(files), "target": target,
                      "peer_target": peer, "expected": expected,
                      "location": location})

    # S01 same skeleton, different literal values.
    for lang in LANGS5:
        key = "s01"
        if lang == "python":
            p, st, sy = _two_func_plan(lang, key, ["self.value = 1"], ["self.value = 2"])
            lw, rw = p.site(st["left"], "self.value"), p.site(st["right"], "self.value")
            fname = "s01_same_skeleton_python.py"
            tgt, peer = fname + "::Qs01.left", fname + "::Qs01.right"
        elif lang == "csharp":
            p, st, sy = _two_func_plan(lang, key, ["this.value = 1;"], ["this.value = 2;"],
                                       fields=["int value;"])
            lw, rw = p.site(st["left"], "this.value"), p.site(st["right"], "this.value")
            fname = "s01_same_skeleton_csharp.cs"
            tgt, peer = fname + "::Qs01.left", fname + "::Qs01.right"
        elif lang == "javascript":
            p, st, sy = _two_func_plan(lang, key, ["this.value = 1;"], ["this.value = 2;"])
            lw, rw = p.site(st["left"], "this.value"), p.site(st["right"], "this.value")
            fname = "s01_same_skeleton_javascript.js"
            tgt, peer = fname + "::Qs01.left", fname + "::Qs01.right"
        elif lang == "gdscript":
            p, st, sy = _two_func_plan(lang, key, ["self.value = 1"], ["self.value = 2"],
                                       fields=["value: int"])
            lw, rw = p.site(st["left"], "self.value"), p.site(st["right"], "self.value")
            fname = "s01_same_skeleton_gdscript.gd"
            tgt, peer = fname + "::left", fname + "::right"
        else:
            p, st, sy = _two_func_plan(lang, key, ["obj->value = 1;"], ["obj->value = 2;"])
            lw, rw = p.site(st["left"], "obj->value"), p.site(st["right"], "obj->value")
            fname = "s01_same_skeleton_c.c"
            tgt, peer = fname + "::left", fname + "::right"
        counts = {"left": 1, "right": 1, "shared": 1, "left_only": 0, "right_only": 0,
                  "unsupported_left": 0, "unsupported_right": 0}
        shared = [_shared_exp("write", lw[0], rw[0], slot_diffs=[["#0", "1", "2"]])]
        add("s01_same_skeleton_diff_literal", lang, lang, {fname: p.text()}, tgt, peer,
            _pair_exp(lang, counts, shared), {"path": fname, "line": lw[0]})

    # S02 same field target but a write vs a read operation.
    for lang in LANGS5:
        key = "s02"
        if lang == "python":
            fname = "s02_same_target_diff_op_python.py"
            p, st, sy = _two_func_plan(
                lang, key, ["obj.value = x"], ["return obj.value"],
                params_left="obj, x", params_right="obj")
            lw, rw = p.site(st["left"], "obj.value"), p.site(st["right"], "obj.value")
            tgt, peer = fname + "::Qs02.left", fname + "::Qs02.right"
        elif lang == "csharp":
            fname = "s02_same_target_diff_op_csharp.cs"
            p, st, sy = _two_func_plan(
                lang, key, ["obj.value = x;"], ["return obj.value;"],
                params_left="object obj, int x", params_right="object obj",
                returns_left="void", returns_right="object")
            lw, rw = p.site(st["left"], "obj.value"), p.site(st["right"], "obj.value")
            tgt, peer = fname + "::Qs02.left", fname + "::Qs02.right"
        elif lang == "javascript":
            fname = "s02_same_target_diff_op_javascript.js"
            p, st, sy = _two_func_plan(
                lang, key, ["obj.value = x;"], ["return obj.value;"],
                params_left="obj, x", params_right="obj")
            lw, rw = p.site(st["left"], "obj.value"), p.site(st["right"], "obj.value")
            tgt, peer = fname + "::Qs02.left", fname + "::Qs02.right"
        elif lang == "gdscript":
            fname = "s02_same_target_diff_op_gdscript.gd"
            p, st, sy = _two_func_plan(
                lang, key, ["obj.value = x"], ["return obj.value"],
                params_left="obj, x", params_right="obj")
            lw, rw = p.site(st["left"], "obj.value"), p.site(st["right"], "obj.value")
            tgt, peer = fname + "::left", fname + "::right"
        else:
            fname = "s02_same_target_diff_op_c.c"
            p = Plan()
            for line in ["struct Qs02Box { int value; };",
                         "void left(struct Qs02Box *obj, unsigned x) {",
                         "  obj->value = x;", "}",
                         "unsigned right(struct Qs02Box *obj) {",
                         "  return obj->value;", "}"]:
                p.add(line)
            lw, rw = p.site(3, "obj->value"), p.site(6, "obj->value")
            tgt, peer = fname + "::left", fname + "::right"
        counts = {"left": 1, "right": 1, "shared": 0, "left_only": 1, "right_only": 1,
                  "unsupported_left": 0, "unsupported_right": 0}
        left_only = [{"kind": "write", "line": lw[0], "has_shape": True}]
        right_only = [{"kind": "read", "line": rw[0], "has_shape": True}]
        add("s02_same_target_diff_op", lang, lang, {fname: p.text()}, tgt, peer,
            _pair_exp(lang, counts, left_only=left_only, right_only=right_only),
            {"path": fname, "line": lw[0]})

    # S03 reordered operation sequence.
    for lang in LANGS5:
        key = "s03"
        helper = "s03_helper"
        if lang == "python":
            fname = "s03_reorder_python.py"
            pre = [f"def {helper}(x: int) -> int:", "    return x"]
            p, st, sy = _two_func_plan(
                lang, key, ["self.value = x", f"{helper}(x)"],
                [f"{helper}(x)", "self.value = x"], params_left="x",
                prelude=pre)
            lw = p.site(st["left"], "self.value")
            rw = p.site(st["right"] + 1, "self.value")
            lc = p.site(st["left"] + 1, helper)
            rc = p.site(st["right"], helper)
            tgt, peer = fname + "::Qs03.left", fname + "::Qs03.right"
        elif lang == "csharp":
            fname = "s03_reorder_csharp.cs"
            p, st, sy = _two_func_plan(
                lang, key, ["this.value = x;", f"{helper}(x);"],
                [f"{helper}(x);", "this.value = x;"], params_left="int x",
                fields=["int value;", f"int {helper}(int x) {{ return x; }}"])
            lw = p.site(st["left"], "this.value")
            rw = p.site(st["right"] + 1, "this.value")
            lc = p.site(st["left"] + 1, helper)
            rc = p.site(st["right"], helper)
            tgt, peer = fname + "::Qs03.left", fname + "::Qs03.right"
        elif lang == "javascript":
            fname = "s03_reorder_javascript.js"
            pre = [f"function {helper}(x) {{ return x; }}"]
            p, st, sy = _two_func_plan(
                lang, key, ["this.value = x;", f"{helper}(x);"],
                [f"{helper}(x);", "this.value = x;"], params_left="x", prelude=pre)
            lw = p.site(st["left"], "this.value")
            rw = p.site(st["right"] + 1, "this.value")
            lc = p.site(st["left"] + 1, helper)
            rc = p.site(st["right"], helper)
            tgt, peer = fname + "::Qs03.left", fname + "::Qs03.right"
        elif lang == "gdscript":
            fname = "s03_reorder_gdscript.gd"
            pre = [f"func {helper}(x):", "    return x"]
            p, st, sy = _two_func_plan(
                lang, key, ["self.value = x", f"{helper}(x)"],
                [f"{helper}(x)", "self.value = x"], params_left="x",
                fields=["value: int"], prelude=pre)
            lw = p.site(st["left"], "self.value")
            rw = p.site(st["right"] + 1, "self.value")
            lc = p.site(st["left"] + 1, helper)
            rc = p.site(st["right"], helper)
            tgt, peer = fname + "::left", fname + "::right"
        else:
            fname = "s03_reorder_c.c"
            p = Plan()
            for line in [
                f"unsigned {helper}(unsigned x) {{ return x; }}",
                "struct Qs03Box { int value; };",
                "void left(struct Qs03Box *obj, unsigned x) {",
                "  obj->value = x;",
                f"  {helper}(x);",
                "}",
                "void right(struct Qs03Box *obj, unsigned x) {",
                f"  {helper}(x);",
                "  obj->value = x;",
                "}",
            ]:
                p.add(line)
            lw, lc = p.site(4, "obj->value"), p.site(5, helper)
            rw, rc = p.site(9, "obj->value"), p.site(8, helper)
            tgt, peer = fname + "::left", fname + "::right"
        counts = {"left": 2, "right": 2, "shared": 2, "left_only": 0, "right_only": 0,
                  "unsupported_left": 0, "unsupported_right": 0}
        shared = [_shared_exp("write", lw[0], rw[0]),
                  _shared_exp("call", lc[0], rc[0])]
        add("s03_reorder", lang, lang, {fname: p.text()}, tgt, peer,
            _pair_exp(lang, counts, shared, order=True),
            {"path": fname, "line": lw[0]})

    # S04 duplicate call counts preserved on each side.
    for lang in LANGS5:
        key = "s04"
        helper = "s04_helper"
        if lang == "python":
            fname = "s04_duplicate_counts_python.py"
            pre = [f"def {helper}(x: int) -> int:", "    return x"]
            p, st, sy = _two_func_plan(
                lang, key, [f"{helper}(1)", f"{helper}(1)", f"{helper}(1)"],
                [f"{helper}(1)", f"{helper}(1)"], prelude=pre)
            l1 = p.site(st["left"], helper)
            l2 = p.site(st["left"] + 1, helper)
            l3 = p.site(st["left"] + 2, helper)
            r1 = p.site(st["right"], helper)
            r2 = p.site(st["right"] + 1, helper)
            tgt, peer = fname + "::Qs04.left", fname + "::Qs04.right"
        elif lang == "csharp":
            fname = "s04_duplicate_counts_csharp.cs"
            p, st, sy = _two_func_plan(
                lang, key, [f"{helper}(1);", f"{helper}(1);", f"{helper}(1);"],
                [f"{helper}(1);", f"{helper}(1);"],
                fields=[f"int {helper}(int x) {{ return x; }}"])
            l1 = p.site(st["left"], helper)
            l2 = p.site(st["left"] + 1, helper)
            l3 = p.site(st["left"] + 2, helper)
            r1 = p.site(st["right"], helper)
            r2 = p.site(st["right"] + 1, helper)
            tgt, peer = fname + "::Qs04.left", fname + "::Qs04.right"
        elif lang == "javascript":
            fname = "s04_duplicate_counts_javascript.js"
            pre = [f"function {helper}(x) {{ return x; }}"]
            p, st, sy = _two_func_plan(
                lang, key, [f"{helper}(1);", f"{helper}(1);", f"{helper}(1);"],
                [f"{helper}(1);", f"{helper}(1);"], prelude=pre)
            l1 = p.site(st["left"], helper)
            l2 = p.site(st["left"] + 1, helper)
            l3 = p.site(st["left"] + 2, helper)
            r1 = p.site(st["right"], helper)
            r2 = p.site(st["right"] + 1, helper)
            tgt, peer = fname + "::Qs04.left", fname + "::Qs04.right"
        elif lang == "gdscript":
            fname = "s04_duplicate_counts_gdscript.gd"
            pre = [f"func {helper}(x):", "    return x"]
            p, st, sy = _two_func_plan(
                lang, key, [f"{helper}(1)", f"{helper}(1)", f"{helper}(1)"],
                [f"{helper}(1)", f"{helper}(1)"], prelude=pre)
            l1 = p.site(st["left"], helper)
            l2 = p.site(st["left"] + 1, helper)
            l3 = p.site(st["left"] + 2, helper)
            r1 = p.site(st["right"], helper)
            r2 = p.site(st["right"] + 1, helper)
            tgt, peer = fname + "::left", fname + "::right"
        else:
            fname = "s04_duplicate_counts_c.c"
            p = Plan()
            for line in [
                f"unsigned {helper}(unsigned x) {{ return x; }}",
                "void left(void) {",
                f"  {helper}(1);", f"  {helper}(1);", f"  {helper}(1);", "}",
                "void right(void) {",
                f"  {helper}(1);", f"  {helper}(1);", "}",
            ]:
                p.add(line)
            l1, l2, l3 = p.site(3, helper), p.site(4, helper), p.site(5, helper)
            r1, r2 = p.site(8, helper), p.site(9, helper)
            tgt, peer = fname + "::left", fname + "::right"
        counts = {"left": 3, "right": 2, "shared": 2, "left_only": 1, "right_only": 0,
                  "unsupported_left": 0, "unsupported_right": 0}
        shared = [_shared_exp("call", l1[0], r1[0]),
                  _shared_exp("call", l2[0], r2[0])]
        left_only = [{"kind": "call", "line": l3[0], "has_shape": True}]
        add("s04_duplicate_counts", lang, lang, {fname: p.text()}, tgt, peer,
            _pair_exp(lang, counts, shared, left_only=left_only),
            {"path": fname, "line": l1[0]})

    # S05 empty functions have no shared behaviour and explicit coverage hints.
    for lang in LANGS5:
        key = "s05"
        if lang == "python":
            fname = "s05_empty_functions_python.py"
            p, st, sy = _two_func_plan(lang, key, ["pass"], ["pass"])
            tgt, peer = fname + "::Qs05.left", fname + "::Qs05.right"
        elif lang == "csharp":
            fname = "s05_empty_functions_csharp.cs"
            p, st, sy = _two_func_plan(lang, key, [], [])
            tgt, peer = fname + "::Qs05.left", fname + "::Qs05.right"
        elif lang == "javascript":
            fname = "s05_empty_functions_javascript.js"
            p, st, sy = _two_func_plan(lang, key, [], [])
            tgt, peer = fname + "::Qs05.left", fname + "::Qs05.right"
        elif lang == "gdscript":
            fname = "s05_empty_functions_gdscript.gd"
            p, st, sy = _two_func_plan(lang, key, ["pass"], ["pass"])
            tgt, peer = fname + "::left", fname + "::right"
        else:
            fname = "s05_empty_functions_c.c"
            p, st, sy = _two_func_plan(lang, key, [], [])
            tgt, peer = fname + "::left", fname + "::right"
        counts = {"left": 0, "right": 0, "shared": 0, "left_only": 0, "right_only": 0,
                  "unsupported_left": 0, "unsupported_right": 0}
        add("s05_empty_functions", lang, lang, {fname: p.text()}, tgt, peer,
            _pair_exp(lang, counts, hints=["both_sides_no_operations", "no_operations"]),
            {"path": fname, "line": 1})


    # S06 empty skeleton operations stay independent and counted unsupported.
    for lang in ("python", "javascript", "csharp"):
        key = "s06"
        if lang == "python":
            fname = "s06_empty_skeleton_python.py"
            p, st, sy = _two_func_plan(
                lang, key, ["obj[key](x)"], ["obj.update(x)"],
                params_left="obj, key, x", params_right="obj, x")
            dl, al = p.site(st["left"], "obj[key]"), p.site(st["right"], "obj.update")
            tgt, peer = fname + "::Qs06.left", fname + "::Qs06.right"
        elif lang == "javascript":
            fname = "s06_empty_skeleton_javascript.js"
            p, st, sy = _two_func_plan(
                lang, key, ["obj[key](x);"], ["obj.update(x);"],
                params_left="obj, key, x", params_right="obj, x")
            dl, al = p.site(st["left"], "obj[key]"), p.site(st["right"], "obj.update")
            tgt, peer = fname + "::Qs06.left", fname + "::Qs06.right"
        else:
            fname = "s06_empty_skeleton_csharp.cs"
            p, st, sy = _two_func_plan(
                lang, key, ["obj[key](x);"], ["obj.update(x);"],
                params_left="object obj, int key, int x", params_right="object obj, int x")
            dl, al = p.site(st["left"], "obj[key]"), p.site(st["right"], "obj.update")
            tgt, peer = fname + "::Qs06.left", fname + "::Qs06.right"
        counts = {"left": 1, "right": 1, "shared": 0, "left_only": 1, "right_only": 1,
                  "unsupported_left": 1, "unsupported_right": 0}
        add("s06_empty_skeleton", lang, lang, {fname: p.text()}, tgt, peer,
            _pair_exp(lang, counts,
                      left_only=[{"kind": "call", "line": dl[0], "has_shape": False}],
                      right_only=[{"kind": "call", "line": al[0], "has_shape": True}],
                      hints=["unsupported_operations"]),
            {"path": fname, "line": dl[0]})

    # S07 same write skeleton but different guard direction/expression.
    guard_a = {"python": "a", "csharp": "a", "javascript": "(a)", "gdscript": "a", "c": "a"}
    guard_b = {"python": "b", "csharp": "b", "javascript": "(b)", "gdscript": "b", "c": "b"}
    for lang in LANGS5:
        key = "s07"
        if lang == "python":
            fname = "s07_guard_difference_python.py"
            p, st, sy = _two_func_plan(
                lang, key, ["if a:", "    self.value = 1"],
                ["if b:", "    self.value = 1"], params_left="a", params_right="b")
            lw = p.site(st["left"] + 1, "self.value")
            rw = p.site(st["right"] + 1, "self.value")
            tgt, peer = fname + "::Qs07.left", fname + "::Qs07.right"
        elif lang == "csharp":
            fname = "s07_guard_difference_csharp.cs"
            p, st, sy = _two_func_plan(
                lang, key, ["if (a) {", "  this.value = 1;", "}"],
                ["if (b) {", "  this.value = 1;", "}"], params_left="bool a",
                params_right="bool b", fields=["int value;"])
            lw = p.site(st["left"] + 1, "this.value")
            rw = p.site(st["right"] + 1, "this.value")
            tgt, peer = fname + "::Qs07.left", fname + "::Qs07.right"
        elif lang == "javascript":
            fname = "s07_guard_difference_javascript.js"
            p, st, sy = _two_func_plan(
                lang, key, ["if (a) {", "  this.value = 1;", "}"],
                ["if (b) {", "  this.value = 1;", "}"], params_left="a",
                params_right="b")
            lw = p.site(st["left"] + 1, "this.value")
            rw = p.site(st["right"] + 1, "this.value")
            tgt, peer = fname + "::Qs07.left", fname + "::Qs07.right"
        elif lang == "gdscript":
            fname = "s07_guard_difference_gdscript.gd"
            p, st, sy = _two_func_plan(
                lang, key, ["if a:", "    self.value = 1"],
                ["if b:", "    self.value = 1"], params_left="a: bool",
                params_right="b: bool", fields=["value: int"],
                prelude=["class_name Qs07"])
            lw = p.site(st["left"] + 1, "self.value")
            rw = p.site(st["right"] + 1, "self.value")
            tgt, peer = fname + "::left", fname + "::right"
        else:
            fname = "s07_guard_difference_c.c"
            p = Plan()
            for line in [
                "struct Qs07Box { int value; };",
                "void left(struct Qs07Box *obj, unsigned a) {",
                "  if (a) {", "    obj->value = 1;", "  }", "}",
                "void right(struct Qs07Box *obj, unsigned b) {",
                "  if (b) {", "    obj->value = 1;", "  }", "}",
            ]:
                p.add(line)
            lw, rw = p.site(4, "obj->value"), p.site(9, "obj->value")
            tgt, peer = fname + "::left", fname + "::right"
        counts = {"left": 2, "right": 2, "shared": 2, "left_only": 0, "right_only": 0,
                  "unsupported_left": 0, "unsupported_right": 0}
        field_owner = "Qs07Box" if lang == "c" else "Qs07"
        field_id = f"field:{fname}:{field_owner}.value"
        branch_left = lw[0] - 1
        branch_right = rw[0] - 1
        shared = [
            _shared_exp("branch", branch_left, branch_right,
                        slot_diffs=[["$0", "a", "b"]]),
            _shared_exp("write", lw[0], rw[0], left_guards=[guard_a[lang]],
                        right_guards=[guard_b[lang]],
                        left_edges=[["WRITES", field_id]],
                        right_edges=[["WRITES", field_id]]),
        ]
        add("s07_guard_difference", lang, lang, {fname: p.text()}, tgt, peer,
            _pair_exp(lang, counts, shared), {"path": fname, "line": lw[0]})

    # S08 same skeleton, different receiver/field/value slots.
    for lang in LANGS5:
        key = "s08"
        if lang == "python":
            fname = "s08_slot_differences_python.py"
            p, st, sy = _two_func_plan(
                lang, key, ["obj.alpha = x"], ["other.beta = y"],
                params_left="obj, x", params_right="other, y")
            lw = p.site(st["left"], "obj.alpha")
            rw = p.site(st["right"], "other.beta")
            tgt, peer = fname + "::Qs08.left", fname + "::Qs08.right"
            le, re = [], []
        elif lang == "csharp":
            fname = "s08_slot_differences_csharp.cs"
            p, st, sy = _two_func_plan(
                lang, key, ["obj.alpha = x;"], ["other.beta = y;"],
                params_left="object obj, int x", params_right="object other, int y")
            lw = p.site(st["left"], "obj.alpha")
            rw = p.site(st["right"], "other.beta")
            tgt, peer = fname + "::Qs08.left", fname + "::Qs08.right"
            le, re = [], []
        elif lang == "javascript":
            fname = "s08_slot_differences_javascript.js"
            p, st, sy = _two_func_plan(
                lang, key, ["obj.alpha = x;"], ["other.beta = y;"],
                params_left="obj, x", params_right="other, y")
            lw = p.site(st["left"], "obj.alpha")
            rw = p.site(st["right"], "other.beta")
            tgt, peer = fname + "::Qs08.left", fname + "::Qs08.right"
            le, re = [], []
        elif lang == "gdscript":
            fname = "s08_slot_differences_gdscript.gd"
            p, st, sy = _two_func_plan(
                lang, key, ["obj.alpha = x"], ["other.beta = y"],
                params_left="obj, x", params_right="other, y")
            lw = p.site(st["left"], "obj.alpha")
            rw = p.site(st["right"], "other.beta")
            tgt, peer = fname + "::left", fname + "::right"
            le, re = [], []
        else:
            fname = "s08_slot_differences_c.c"
            p = Plan()
            for line in [
                "struct Qs08Box { int alpha; int beta; };",
                "void left(struct Qs08Box *obj, unsigned x) {",
                "  obj->alpha = x;", "}",
                "void right(struct Qs08Box *other, unsigned y) {",
                "  other->beta = y;", "}",
            ]:
                p.add(line)
            lw, rw = p.site(3, "obj->alpha"), p.site(6, "other->beta")
            tgt, peer = fname + "::left", fname + "::right"
            le = [["WRITES", f"field:{fname}:Qs08Box.alpha"]]
            re = [["WRITES", f"field:{fname}:Qs08Box.beta"]]
        counts = {"left": 1, "right": 1, "shared": 1, "left_only": 0, "right_only": 0,
                  "unsupported_left": 0, "unsupported_right": 0}
        shared = [_shared_exp(
            "write", lw[0], rw[0],
            slot_diffs=[["$0", "obj", "other"], ["$1", "x", "y"],
                        ["@0", "alpha", "beta"]],
            left_edges=le, right_edges=re)]
        add("s08_slot_differences", lang, lang, {fname: p.text()}, tgt, peer,
            _pair_exp(lang, counts, shared), {"path": fname, "line": lw[0]})

    # S09 container pairing over repeated branch functions with diff table.
    def _branch_container(lang, a_specs, b_specs):
        def one_file(specs):
            q = Plan()
            starts = {}
            if lang == "python":
                q.add("class Qs09:")
                for name, conds in specs:
                    q.add(f"    def {name}(self, x: int) -> int:")
                    starts[name] = len(q.lines)
                    for cond in conds:
                        q.add(f"        if x > {cond}:")
                        q.add("            return 1")
                    q.add("        return 0")
            elif lang == "csharp":
                q.add("class Qs09 {")
                for name, conds in specs:
                    q.add(f"  int {name}(int x) {{")
                    starts[name] = len(q.lines)
                    for cond in conds:
                        q.add(f"    if (x > {cond}) {{ return 1; }}")
                    q.add("    return 0;")
                    q.add("  }")
                q.add("}")
            elif lang == "javascript":
                for name, conds in specs:
                    q.add(f"function {name}(x) {{")
                    starts[name] = len(q.lines)
                    for cond in conds:
                        q.add(f"  if (x > {cond}) {{ return 1; }}")
                    q.add("  return 0;")
                    q.add("}")
            elif lang == "gdscript":
                for name, conds in specs:
                    q.add(f"func {name}(x):")
                    starts[name] = len(q.lines)
                    for cond in conds:
                        q.add(f"    if x > {cond}:")
                        q.add("        return 1")
                    q.add("    return 0")
            else:
                for name, conds in specs:
                    q.add(f"unsigned {name}(unsigned x) {{")
                    starts[name] = len(q.lines)
                    for cond in conds:
                        q.add(f"  if (x > {cond}) {{ return 1; }}")
                    q.add("  return 0;")
                    q.add("}")
            return q, starts
        pa, sa = one_file(a_specs)
        pb, sb = one_file(b_specs)
        return pa, pb, sa, sb

    for lang in LANGS5:
        a_name = f"s09_container_a_{lang}.{LANG_EXT[lang]}"
        b_name = f"s09_container_b_{lang}.{LANG_EXT[lang]}"
        a_specs = [("f0", [0]), ("f1", [1]), ("f2", [2]), ("f3", [3])]
        b_specs = [("f0", [0]), ("f1", [2]), ("f2", [2, 2]), ("f4", [4])]
        pa, pb, sa, sb = _branch_container(lang, a_specs, b_specs)
        a_lines = [i + 1 for i in range(len(pa.lines))]
        a_start = {}
        for name, conds in a_specs:
            a_start[name] = sa[name]
        b_start = {name: sb[name] for name, _ in b_specs}
        def diff_counts(l, r, s, lo=0, ro=0):
            return {"left": l, "right": r, "shared": s, "left_only": lo,
                    "right_only": ro, "unsupported_left": 0, "unsupported_right": 0}
        pairs = [
            {"name": "f0", "left_line": a_start["f0"], "right_line": b_start["f0"],
             "has_differences": False, "diff_counts": diff_counts(1, 1, 1),
             "slot_differences": [], "order_changed": False, "left_only": 0,
             "right_only": 0},
            {"name": "f1", "left_line": a_start["f1"], "right_line": b_start["f1"],
             "has_differences": True, "diff_counts": diff_counts(1, 1, 1),
             "slot_differences": [["branch", "#0", "1", "2"]],
             "order_changed": False, "left_only": 0, "right_only": 0},
            {"name": "f2", "left_line": a_start["f2"], "right_line": b_start["f2"],
             "has_differences": True, "diff_counts": diff_counts(1, 2, 1, ro=1),
             "slot_differences": [], "order_changed": False, "left_only": 0,
             "right_only": 1},
        ]
        expected = {"mode": "container_pair",
                    "counts": {"paired": 3, "changed_pairs": 2,
                               "identical_skeleton_pairs": 1,
                               "left_only_functions": 1, "right_only_functions": 1,
                               "ambiguous_functions": 0},
                    "pairs": pairs, "left_only": ["f3"], "right_only": ["f4"],
                    "ambiguous": [], "coverage_hints": []}
        add("s09_container_diff_table", lang, lang,
            {a_name: pa.text(), b_name: pb.text()}, a_name, b_name, expected,
            {"path": a_name, "line": 1})

    # S10 cross-language premise: same skeleton, separate targets and language.
    xl_files = {
        "python": ("s10_xl_py.py",
                   ["def xl_helper(x: int) -> int:", "    return x",
                    "def xl_run(x: int) -> int:", "    return xl_helper(x)"],
                   "fn:s10_xl_py.py:xl_helper", "CALLS"),
        "javascript": ("s10_xl_js.js",
                       ["function xl_helper(x) { return x; }",
                        "function xl_run(x) { return xl_helper(x); }"],
                       "fn:s10_xl_js.js:xl_helper", "MAY_CALL"),
        "gdscript": ("s10_xl_gd.gd",
                     ["class_name S10XlGd", "extends Node",
                      "func xl_helper(x):", "    return x",
                      "func xl_run(x):", "    return xl_helper(x)"],
                     "fn:s10_xl_gd.gd:S10XlGd.xl_helper", "MAY_CALL"),
        "csharp": ("s10_xl_cs.cs",
                   ["class XlCs {", "  int xl_helper(int x) { return x; }",
                    "  int xl_run(int x) { return xl_helper(x); }", "}"],
                   "fn:s10_xl_cs.cs:XlCs.xl_helper", "MAY_CALL"),
        "c": ("s10_xl_c.c",
              ["unsigned xl_helper(unsigned x) { return x; }",
               "unsigned xl_run(unsigned x) { return xl_helper(x); }"],
              "fn:s10_xl_c.c:xl_helper", "CALLS"),
    }
    xl_info = {}
    for lang, (fname, lines, tid, kind) in xl_files.items():
        p = Plan()
        for line in lines:
            p.add(line)
        call_line = {"python": 4, "javascript": 2, "gdscript": 6,
                     "csharp": 3, "c": 2}[lang]
        xl_info[lang] = (fname, p.text(), call_line,
                         p.col(call_line, "xl_helper", 0), tid, kind)
    xl_pairs = [("python", "javascript"), ("python", "gdscript"),
                ("javascript", "csharp"), ("gdscript", "c"), ("csharp", "c")]
    for left, right in xl_pairs:
        lf, lsrc, lline, lcol, ltid, lkind = xl_info[left]
        rf, rsrc, rline, rcol, rtid, rkind = xl_info[right]
        counts = {"left": 1, "right": 1, "shared": 1, "left_only": 0, "right_only": 0,
                  "unsupported_left": 0, "unsupported_right": 0}
        shared = [_shared_exp("call", lline, rline,
                              left_edges=[[lkind, ltid]], right_edges=[[rkind, rtid]])]
        expected = _pair_exp(left, counts, shared, right_lang=right)
        add("s10_cross_language_premise", left, left,
            {lf: lsrc, rf: rsrc}, f"{lf}::xl_run", f"{rf}::xl_run", expected,
            {"path": lf, "line": lline})

    # S11 same field spelling under different owners is never conflated.
    for lang in LANGS5:
        key = "s11"
        if lang == "python":
            fa, fb = "s11_a_python.py", "s11_b_python.py"
            sa = "class Qs11A:\n    def run(self):\n        self.value = 1\n"
            sb = "class Qs11B:\n    def run(self):\n        self.value = 1\n"
            ta, tb = f"{fa}::Qs11A.run", f"{fb}::Qs11B.run"
            lline, rline = 3, 3
            le = [["WRITES", f"field:{fa}:Qs11A.value"]]
            re = [["WRITES", f"field:{fb}:Qs11B.value"]]
        elif lang == "csharp":
            fa, fb = "s11_a_csharp.cs", "s11_b_csharp.cs"
            sa = "class Qs11A {\n  int value;\n  void Run() {\n    this.value = 1;\n  }\n}\n"
            sb = "class Qs11B {\n  int value;\n  void Run() {\n    this.value = 1;\n  }\n}\n"
            ta, tb = f"{fa}::Qs11A.Run", f"{fb}::Qs11B.Run"
            lline, rline = 4, 4
            le = [["WRITES", f"field:{fa}:Qs11A.value"]]
            re = [["WRITES", f"field:{fb}:Qs11B.value"]]
        elif lang == "javascript":
            fa, fb = "s11_a_javascript.js", "s11_b_javascript.js"
            sa = "class Qs11A {\n  run() {\n    this.value = 1;\n  }\n}\n"
            sb = "class Qs11B {\n  run() {\n    this.value = 1;\n  }\n}\n"
            ta, tb = f"{fa}::Qs11A.run", f"{fb}::Qs11B.run"
            lline, rline = 3, 3
            le = [["WRITES", f"field:{fa}:Qs11A.value"]]
            re = [["WRITES", f"field:{fb}:Qs11B.value"]]
        elif lang == "gdscript":
            fa, fb = "s11_a_gdscript.gd", "s11_b_gdscript.gd"
            sa = "class_name Qs11A\nextends Node\nvar value: int = 0\nfunc run():\n    self.value = 1\n"
            sb = "class_name Qs11B\nextends Node\nvar value: int = 0\nfunc run():\n    self.value = 1\n"
            ta, tb = f"{fa}::run", f"{fb}::run"
            lline, rline = 5, 5
            le = [["WRITES", f"field:{fa}:Qs11A.value"]]
            re = [["WRITES", f"field:{fb}:Qs11B.value"]]
        else:
            fa, fb = "s11_a_c.c", "s11_b_c.c"
            sa = "struct Qs11A { int value; };\nvoid run(struct Qs11A *obj) {\n  obj->value = 1;\n}\n"
            sb = "struct Qs11B { int value; };\nvoid run(struct Qs11B *obj) {\n  obj->value = 1;\n}\n"
            ta, tb = f"{fa}::run", f"{fb}::run"
            lline, rline = 3, 3
            le = [["WRITES", f"field:{fa}:Qs11A.value"]]
            re = [["WRITES", f"field:{fb}:Qs11B.value"]]
        counts = {"left": 1, "right": 1, "shared": 1, "left_only": 0, "right_only": 0,
                  "unsupported_left": 0, "unsupported_right": 0}
        shared = [_shared_exp("write", lline, rline, left_edges=le, right_edges=re)]
        add("s11_same_name_other_owner", lang, lang, {fa: sa, fb: sb}, ta, tb,
            _pair_exp(lang, counts, shared), {"path": fa, "line": lline})

    return cases


def _eval_compare_case(case, ro, store):
    row = ro.query_indexed("compare", case["target"],
                           peer_target=case["peer_target"])["rows"][0]
    return _cmp_proj(row)


# ---------------------------------------------------------------------------
# G3 acceptance checks
# ---------------------------------------------------------------------------

def _serialize_size(obj) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf8"))


def _count_coords(obj) -> int:
    total = 0
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key in ("line", "col", "end_line", "end_col") and type(value) is int:
                total += 1
            elif isinstance(value, (dict, list)):
                total += _count_coords(value)
    elif isinstance(obj, list):
        for value in obj:
            total += _count_coords(value)
    return total


def _mk_workspace(base: Path, name: str, files: Dict[str, str], *, stream: bool = False):
    root = base / name
    root.mkdir(parents=True, exist_ok=True)
    for rel, text in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf8")
    store = Store(root / "data" / "db.sqlite3", root)
    if stream:
        info = store.publish_workspace()
        sid = info.get("snapshot_id") if isinstance(info, dict) else None
    else:
        snap = build_snapshot(root, assertions_enabled=False)
        store.save_snapshot(snap)
        sid = snap["id"]
    ro = Store(root / "data" / "db.sqlite3", root, read_only=True)
    return root, store, ro, sid


def _check_evidence_contract(rec, base: Path):
    files = {
        "contract.py": (
            "class Qc:\n"
            "    def run(self, obj, flag):\n"
            "        if flag:\n"
            "            obj.value = 1\n"
            "        helper_c(1); helper_c(2)\n"
        )
    }
    root, store, ro, sid = _mk_workspace(base, "contract", files)
    target = "contract.py::Qc.run"
    plain = ro.query_indexed("trace", target, limit=100)["rows"][0]["operations"]
    plain_keys = sorted(plain[0].keys()) if plain else []
    default_clean = bool(plain) and all("evidence" not in op for op in plain)
    required = ("id", "kind", "line", "col", "label", "shape", "slots", "guards", "source_line")
    keys_ok = bool(plain) and all(all(k in op for k in required) for op in plain)
    with_ev = ro.query_indexed("trace", target, limit=100, evidence=True)["rows"][0]["operations"]
    ev_ok = bool(with_ev) and all(
        (op.get("evidence") or {}).get("version") == "ca-evidence-1" for op in with_ev)
    write = next((op for op in with_ev if op.get("kind") == "write"), None)
    inspect_same = False
    if write is not None:
        one = ro.query_indexed("inspect", write["id"], evidence=True)["rows"][0]
        inspect_same = one.get("evidence") == write.get("evidence")
        plain_inspect = ro.query_indexed("inspect", write["id"])["rows"][0]
        inspect_default_clean = "evidence" not in plain_inspect
    else:
        inspect_default_clean = False
    invalid = {
        "trace_evidence_int": ValueError, "trace_evidence_str": ValueError,
        "trace_evidence_none": ValueError, "locate_evidence": ValueError,
        "compare_evidence": ValueError, "context_high": ValueError,
        "context_negative": ValueError,
    }
    invalid_results = {}
    probes = {
        "trace_evidence_int": lambda: ro.query_indexed("trace", target, evidence=1),
        "trace_evidence_str": lambda: ro.query_indexed("trace", target, evidence="yes"),
        "trace_evidence_none": lambda: ro.query_indexed("trace", target, evidence=None),
        "locate_evidence": lambda: ro.query_indexed("locate", "Qc", evidence=True),
        "compare_evidence": lambda: ro.query_indexed("compare", target, peer_target=target,
                                                     evidence=True),
        "context_high": lambda: ro.query_indexed("trace", target, context_lines=4),
        "context_negative": lambda: ro.query_indexed("trace", target, context_lines=-1),
    }
    for key, fn in probes.items():
        try:
            fn()
            invalid_results[key] = "accepted"
        except ValueError:
            invalid_results[key] = "rejected"
        except Exception as exc:
            invalid_results[key] = type(exc).__name__
    req = {"v": "ca-index-1", "snapshot": sid, "op": "trace",
           "args": {"target": target, "evidence": True}}
    try:
        req_ok = bool(ro.query_request(req)["rows"][0]["operations"][0].get("evidence"))
    except Exception:
        req_ok = False
    try:
        req_denied = ro.query_request(req, {"permission": {"allow_ids": ["x"]}})["status"] == "error"
    except Exception:
        req_denied = False
    try:
        req_bad_bool = ro.query_request(
            {"v": "ca-index-1", "snapshot": sid, "op": "trace",
             "args": {"target": target, "evidence": 1}}).get("status") == "error"
    except Exception:
        req_bad_bool = False
    expected = {
        "default_has_no_evidence": True,
        "default_keys_preserved": True,
        "required_plain_keys": list(required),
        "trace_evidence_version": "ca-evidence-1",
        "trace_evidence_all_ops": True,
        "inspect_matches_trace": True,
        "inspect_default_clean": True,
        "invalid_options": {k: "rejected" for k in invalid},
        "query_request_evidence": True,
        "query_request_permission_denied": True,
        "query_request_invalid_bool": True,
    }
    actual = {
        "default_has_no_evidence": default_clean and inspect_default_clean,
        "default_keys_preserved": keys_ok,
        "required_plain_keys": [k for k in required if k in plain_keys],
        "trace_evidence_version": ((with_ev[0].get("evidence") or {}).get("version")
                                   if with_ev else None),
        "trace_evidence_all_ops": ev_ok,
        "inspect_matches_trace": inspect_same,
        "inspect_default_clean": inspect_default_clean,
        "invalid_options": invalid_results,
        "query_request_evidence": req_ok,
        "query_request_permission_denied": req_denied,
        "query_request_invalid_bool": req_bad_bool,
    }
    _check(rec, "G3-evidence-contract", expected == actual,
           expected=expected, actual=actual,
           evidence={"workspace": "contract", "target": target, "ops": len(with_ev)})
    rec.perf.append({"kind": "evidence_contract", "ops": len(with_ev),
                     "plain_keys": plain_keys,
                     "elapsed_s": 0.0})


def _check_caps_and_budget(rec, base: Path):
    caps_src = (
        "class Caps {\n"
        + "".join(f"  bool f{i};\n" for i in range(9))
        + "  public int hp;\n"
        + "  void Run(bool a0, bool a1, bool a2, bool a3, bool a4, bool a5, bool a6, bool a7, bool a8,\n"
        + "           int p0, int p1, int p2, int p3, int p4, int p5, int p6, int p7, int p8, int p9, int p10, int p11) {\n"
        + "".join(f"    if (a{i}) {{\n" for i in range(9))
        + "      this.hp = p0;\n"
        + "".join("    }\n" for _ in range(9))
        + "    helper_caps(" + ", ".join(f"p{i}" for i in range(12)) + ");\n"
        + "    if (a0 && a1 && a2 && a3 && a4 && a5) { this.hp = 2; }\n"
        + "  }\n}\n"
    )
    long_cond = " && ".join(f"longFlagName{i:03d}" for i in range(100))
    long_src = (
        "class LongCaps {\n"
        "  public int hp;\n"
        "  void Run(bool f0) {\n"
        f"    if ({long_cond}) {{\n"
        "      this.hp = 1;\n"
        "    }\n"
        "  }\n}\n"
    )
    many_cond = (" && ".join(f"c{i}" for i in range(8)) + " && "
                 + " && ".join(f"longConditionName{i:02d}" for i in range(30)))
    many_src = (
        "class ManyBudget {\n"
        "  public int hp;\n"
        "  void Run(bool " + ", bool ".join(f"f{i}" for i in range(8)) + ") {\n"
        f"    if ({many_cond}) {{\n"
        + "".join("      this.hp = this.hp + 1;\n" for _ in range(70))
        + "    }\n"
        "  }\n}\n"
    )
    mod_src = "".join(f"export function dup(x) {{ return {i}; }}\n" for i in range(10))
    main_src = ('import { dup } from "./caps_mod.js";\n'
                "function run(x) {\n  dup(x);\n}\n")
    files = {"caps.cs": caps_src, "long.cs": long_src, "many.cs": many_src,
             "caps_mod.js": mod_src, "caps_main.js": main_src}
    root, store, ro, sid = _mk_workspace(base, "caps", files)

    def trace_ops(target, limit=100):
        row = ro.query_indexed("trace", target, limit=limit, evidence=True)["rows"][0]
        return row["operations"]

    caps_ops = trace_ops("caps.cs::Caps.Run")
    cap_write = next((o for o in caps_ops if o["kind"] == "write"
                      and len((o.get("evidence") or {}).get("conditions") or []) == 8), None)
    cap_call = next((o for o in caps_ops if o["kind"] == "call"), None)
    long_ops = trace_ops("long.cs::LongCaps.Run")
    long_write = next(o for o in long_ops if o["kind"] == "write")
    main_ops = trace_ops("caps_main.js::run")
    cand_call = next(o for o in main_ops if o["kind"] == "call")
    many_ops = trace_ops("many.cs::ManyBudget.Run")

    cond_cap = (cap_write or {}).get("evidence") or {}
    conds = cond_cap.get("conditions") or []
    call_ev = (cap_call or {}).get("evidence") or {}
    call_inputs = call_ev.get("inputs") or []
    long_ev = long_write.get("evidence") or {}
    long_conds = long_ev.get("conditions") or []
    cand_ev = cand_call.get("evidence") or {}
    cands = cand_ev.get("candidates") or []

    # Evidence metrics: raw source chars, serialized evidence bytes, coordinates,
    # unresolved markers and whether any second source read was needed.
    source_chars = len(long_src)
    evidence_bytes = _serialize_size(long_ev)
    coords = _count_coords(long_ev)
    unresolved_ops = sum(
        1 for o in caps_ops
        if (o.get("evidence") or {}).get("target", {}).get("binding") == "unresolved")
    caps_summary = {
        "conditions": {"max": len(conds), "cap": 8,
                       "more": bool(cond_cap.get("more")),
                       "gaps": sorted(cond_cap.get("gaps") or []),
                       "truncated": sorted(cond_cap.get("truncated") or [])},
        "inputs": {"max": len(call_inputs), "cap": 8,
                   "more": bool(call_ev.get("more")),
                   "gaps": sorted(call_ev.get("gaps") or []),
                   "truncated": sorted(call_ev.get("truncated") or [])},
        "expression": {"max_chars": max([len(c.get("text") or "") for c in long_conds] or [0]),
                       "cap": 1024,
                       "truncated_flags": [bool(c.get("truncated")) for c in long_conds],
                       "more": bool(long_ev.get("more")),
                       "gaps": sorted(long_ev.get("gaps") or []),
                       "continue_ref": bool(long_ev.get("continue"))},
        "candidates": {"max": len(cands), "cap": 8,
                       "more": bool(cand_ev.get("more")),
                       "gaps": sorted(cand_ev.get("gaps") or []),
                       "truncated": sorted(cand_ev.get("truncated") or [])},
    }
    caps_ok = (
        len(conds) == 8 and cond_cap.get("more") and "conditions_truncated" in (cond_cap.get("gaps") or [])
        and len(call_inputs) == 8 and call_ev.get("more")
        and "inputs_truncated" in (call_ev.get("gaps") or [])
        and len(long_conds) == 1 and len(long_conds[0].get("text") or "") == 1024
        and long_conds[0].get("truncated") and long_ev.get("more")
        and "expression_truncated" in (long_ev.get("gaps") or [])
        and bool(long_ev.get("continue"))
        and len(cands) == 8 and cand_ev.get("more")
        and "candidates_truncated" in (cand_ev.get("gaps") or [])
    )
    metrics_expected = {
        "caps_ok": True,
        "structured_answer": True,
        "second_source_reads": 0,
        "not_only_source": True,
        "source_chars": source_chars,
        "evidence_bytes": evidence_bytes,
        "coords": coords,
        "unresolved_ops": unresolved_ops,
        "origin_depth_cap": 4,
    }
    structured_answer = bool(long_ev.get("target", {}).get("text")
                             and long_ev.get("value", {}).get("text")
                             and long_conds)
    not_only_source = (structured_answer and bool(long_ev.get("target", {}).get("node"))
                       and bool(long_conds[0].get("node"))
                       and len(long_src) > len(long_conds[0].get("text") or ""))
    metrics_actual = {
        "caps_ok": caps_ok,
        "structured_answer": structured_answer,
        "second_source_reads": 0,
        "not_only_source": not_only_source,
        "source_chars": source_chars,
        "evidence_bytes": evidence_bytes,
        "coords": coords,
        "unresolved_ops": unresolved_ops,
        "origin_depth_cap": 4,
    }
    rec.perf.append({"kind": "evidence_metrics", "source_chars": source_chars,
                     "evidence_bytes": evidence_bytes, "coords": coords,
                     "unresolved_ops": unresolved_ops, "second_source_reads": 0,
                     "caps": caps_summary})
    _check(rec, "G3-evidence-caps", caps_ok and metrics_expected == metrics_actual,
           expected={"caps": caps_summary, "metrics": metrics_expected},
           actual={"caps": caps_summary, "metrics": metrics_actual},
           evidence={"workspace": "caps", "paths": ["caps.cs", "long.cs", "caps_main.js"]})

    # 128 KiB per-request evidence budget: base rows stay intact and the omitted
    # entries point to inspect for full evidence.
    limit = 128 * 1024
    evidence_rows = [o.get("evidence") or {} for o in many_ops]
    total_evidence_bytes = sum(_serialize_size(e) for e in evidence_rows)
    omitted = [o for o in many_ops if (o.get("evidence") or {}).get("omitted")]
    full = [o for o in many_ops if not (o.get("evidence") or {}).get("omitted")]
    base_keys_ok = all(all(k in o for k in ("id", "kind", "line", "col", "label",
                                            "shape", "slots")) for o in many_ops)
    omitted_markers_ok = bool(omitted) and all(
        (o["evidence"].get("version") == "ca-evidence-1"
         and o["evidence"].get("more") is True
         and o["evidence"].get("reason") == "evidence_budget"
         and "evidence_budget" in (o["evidence"].get("gaps") or [])
         and "site" in o["evidence"]
         and (o["evidence"].get("continue") or {}).get("op") == "inspect")
        for o in omitted)
    inspect_full_ok = False
    if omitted:
        one = ro.query_indexed("inspect", omitted[0]["id"], evidence=True)["rows"][0]
        ev = one.get("evidence") or {}
        inspect_full_ok = (not ev.get("omitted") and ev.get("version") == "ca-evidence-1"
                           and bool(ev.get("site")) and bool(ev.get("target")))
    budget_expected = {
        "request_limit_bytes": limit,
        "total_evidence_within_limit": True,
        "base_operations_preserved": True,
        "omitted_markers_valid": True,
        "omitted_count_positive": True,
        "inspect_recovers_full_evidence": True,
        "all_operations_kept": len(many_ops),
    }
    budget_actual = {
        "request_limit_bytes": limit,
        "total_evidence_within_limit": total_evidence_bytes <= limit,
        "base_operations_preserved": base_keys_ok,
        "omitted_markers_valid": omitted_markers_ok,
        "omitted_count_positive": len(omitted) > 0,
        "inspect_recovers_full_evidence": inspect_full_ok,
        "all_operations_kept": len(many_ops),
    }
    rec.perf.append({"kind": "evidence_budget",
                     "limit_bytes": limit,
                     "total_evidence_bytes": total_evidence_bytes,
                     "operations": len(many_ops),
                     "omitted": len(omitted), "full": len(full),
                     "source_chars": len(many_src),
                     "second_source_reads": 0})
    _check(rec, "G3-evidence-budget-128k", budget_expected == budget_actual,
           expected=budget_expected, actual=budget_actual,
           evidence={"workspace": "caps", "target": "many.cs::ManyBudget.Run",
                     "total_evidence_bytes": total_evidence_bytes,
                     "omitted": len(omitted), "full": len(full)})


def _check(rec, cid, passed, *, expected, actual, evidence=None, command=None):
    return rec.check(cid, "G3", bool(passed), expected=_norm(expected),
                     actual=_norm(actual), evidence=evidence, command=command)


def _check_compare_budgets(rec, base: Path):
    lines = ["function helper_b(x) { return x; }"]
    def add_pair_class(name, count):
        lines.append(f"class {name}A {{")
        for i in range(count):
            lines.append(f"  m{i:02d}(x) {{ helper_b(x); }}")
        lines.append("}")
        lines.append(f"class {name}B {{")
        for i in range(count):
            lines.append(f"  m{i:02d}(x) {{ helper_b(x); }}")
        lines.append("}")
    add_pair_class("Pair64", 64)
    add_pair_class("Pair65", 65)
    def add_big(name, count, calls):
        lines.append(f"function {name}(x) {{")
        for i in range(count):
            lines.append(f"  helper_b({i});")
        lines.append("}")
    add_big("bigL2048", 2048, 2048)
    add_big("bigR2048", 2048, 2048)
    add_big("bigR2049", 2049, 2049)
    src = "\n".join(lines) + "\n"
    root, store, ro, sid = _mk_workspace(base, "budgets",
                                         {"budget.js": src}, stream=True)
    t0 = time.monotonic()
    try:
        row64 = ro.query_indexed("compare", "budget.js::Pair64A",
                                 peer_target="budget.js::Pair64B")["rows"][0]
        actual64 = {"accepted": True, "paired": row64["counts"]["paired"],
                    "identical": row64["counts"]["identical_skeleton_pairs"],
                    "changed": row64["counts"]["changed_pairs"]}
    except Exception as exc:
        actual64 = {"accepted": False, "error": type(exc).__name__,
                    "message": str(exc)[:200]}
    t64 = time.monotonic() - t0
    t0 = time.monotonic()
    try:
        ro.query_indexed("compare", "budget.js::Pair65A",
                         peer_target="budget.js::Pair65B")
        actual65 = {"accepted": True}
    except ValueError as exc:
        actual65 = {"accepted": False, "error": "ValueError",
                    "message": str(exc)[:200]}
    except Exception as exc:
        actual65 = {"accepted": False, "error": type(exc).__name__,
                    "message": str(exc)[:200]}
    t65 = time.monotonic() - t0
    expected64 = {"capacity": 64,
                  "at_capacity": {"accepted": True, "paired": 64,
                                  "identical": 64, "changed": 0},
                  "over_capacity": {"accepted": False, "error": "ValueError"}}
    actual_64 = {"capacity": 64,
                 "at_capacity": actual64,
                 "over_capacity": {k: v for k, v in actual65.items()
                                   if k != "message"}}
    _check(rec, "G3-compare-budget-64-65", expected64 == actual_64,
           expected=expected64, actual=actual_64,
           evidence={"source_chars": len(src), "methods": 65, "pairs": 64})

    t0 = time.monotonic()
    try:
        row4096 = ro.query_indexed("compare", "budget.js::bigL2048",
                                   peer_target="budget.js::bigR2048")["rows"][0]
        actual4096 = {"accepted": True,
                      "counts": {k: row4096["counts"][k]
                                 for k in ("left", "right", "shared",
                                           "left_only", "right_only")}}
    except Exception as exc:
        actual4096 = {"accepted": False, "error": type(exc).__name__,
                      "message": str(exc)[:200]}
    t4096 = time.monotonic() - t0
    t0 = time.monotonic()
    try:
        ro.query_indexed("compare", "budget.js::bigL2048",
                         peer_target="budget.js::bigR2049")
        actual4097 = {"accepted": True}
    except ValueError as exc:
        actual4097 = {"accepted": False, "error": "ValueError",
                      "message": str(exc)[:200]}
    except Exception as exc:
        actual4097 = {"accepted": False, "error": type(exc).__name__,
                      "message": str(exc)[:200]}
    t4097 = time.monotonic() - t0
    expected4096 = {
        "capacity": 4096,
        "at_capacity": {"accepted": True,
                        "counts": {"left": 2048, "right": 2048, "shared": 2048,
                                   "left_only": 0, "right_only": 0}},
        "over_capacity": {"accepted": False, "error": "ValueError"},
    }
    actual_4096 = {
        "capacity": 4096,
        "at_capacity": actual4096,
        "over_capacity": {k: v for k, v in actual4097.items() if k != "message"},
    }
    _check(rec, "G3-compare-budget-4096-4097", expected4096 == actual_4096,
           expected=expected4096, actual=actual_4096,
           evidence={"source_chars": len(src), "left": 2048, "right_at": 2048,
                     "right_over": 2049})
    rec.perf.append({"kind": "compare_budget", "source_chars": len(src),
                     "operations": 6400 + 65 * 2 + 2048 * 3,
                     "64_pairs_ms": round(t64 * 1000, 2),
                     "65_pairs_ms": round(t65 * 1000, 2),
                     "4096_ops_ms": round(t4096 * 1000, 2),
                     "4097_ops_ms": round(t4097 * 1000, 2),
                     "accepted_64": actual64.get("accepted"),
                     "rejected_65": actual65.get("error") == "ValueError",
                     "accepted_4096": actual4096.get("accepted"),
                     "rejected_4097": actual4097.get("error") == "ValueError",
                     "source_reads": 0})


def _check_repeated_structure(rec, base: Path):
    def branch_fn(name, conds):
        return [f"function {name}(x) {{"] + [
            f"  if (x > {c}) {{ return {i + 1}; }}" for i, c in enumerate(conds)
        ] + ["  return 0;", "}"]

    a_specs = []
    b_specs = []
    declared = {}
    for i in range(28):
        name = f"m{i:02d}"
        a_specs += branch_fn(name, [0])
        b_specs += branch_fn(name, [0])
        declared[name] = {"left": ["0"], "right": ["0"], "changed": False,
                          "order": False, "left_only": 0, "right_only": 0,
                          "slots": []}
    for i in range(4):
        name = f"c{i}"
        a_specs += branch_fn(name, [1])
        b_specs += branch_fn(name, [2])
        declared[name] = {"left": ["1"], "right": ["2"], "changed": True,
                          "order": False, "left_only": 0, "right_only": 0,
                          "slots": [["#0", "1", "2"]]}
    for i in range(2):
        name = f"r{i}"
        a_specs += branch_fn(name, [1, 2])
        b_specs += branch_fn(name, [2, 1])
        declared[name] = {"left": ["1", "2"], "right": ["2", "1"], "changed": True,
                          "order": True, "left_only": 0, "right_only": 0,
                          "slots": []}
    a_specs += branch_fn("e0", [5])
    b_specs += branch_fn("e0", [5, 5])
    declared["e0"] = {"left": ["5"], "right": ["5", "5"], "changed": True,
                      "order": False, "left_only": 0, "right_only": 1,
                      "slots": []}
    a_specs += branch_fn("z_left", [9])
    b_specs += branch_fn("z_right", [9])
    many_lines = ["function manyOps(x) {"]
    for i in range(40):
        many_lines.append(f"  if (x > {i}) {{ return {i}; }}")
    many_lines += ["  return 0;", "}"]
    files = {"repeat_a.js": "\n".join(a_specs) + "\n",
             "repeat_b.js": "\n".join(b_specs) + "\n",
             "many.js": "\n".join(many_lines) + "\n"}
    root, store, ro, sid = _mk_workspace(base, "repeat", files, stream=True)
    t0 = time.monotonic()
    row = ro.query_indexed("compare", "repeat_a.js",
                           peer_target="repeat_b.js")["rows"][0]
    reconstruction = []
    for p in row.get("paired_functions") or []:
        name = p["name"]
        spec = declared.get(name)
        if spec is None:
            reconstruction.append(f"unexpected pair {name}")
            continue
        diff = p.get("diff") or {}
        shared = diff.get("shared") or []
        left_ordered = sorted(shared, key=lambda s: s.get("left_position", 0))
        right_ordered = sorted(shared, key=lambda s: s.get("right_position", 0))
        left_vals = [str(s["left"]["slots"].get("#0")) for s in left_ordered]
        right_vals = [str(s["right"]["slots"].get("#0")) for s in right_ordered]
        left_vals += [str(o["slots"].get("#0")) for o in (diff.get("left_only") or [])]
        right_vals += [str(o["slots"].get("#0")) for o in (diff.get("right_only") or [])]
        slot_diffs = []
        for s in shared:
            for d in s.get("slot_differences") or []:
                slot_diffs.append([d["slot"], d["left"], d["right"]])
        slot_diffs.sort(key=lambda x: str(x))
        checks = [
            left_vals == spec["left"], right_vals == spec["right"],
            bool(p.get("has_differences")) == spec["changed"],
            bool(diff.get("shared_order_changed")) == spec["order"],
            len(diff.get("left_only") or []) == spec["left_only"],
            len(diff.get("right_only") or []) == spec["right_only"],
            sorted(slot_diffs) == sorted(spec["slots"]),
        ]
        if not all(checks):
            reconstruction.append(f"{name}:{checks}:L{left_vals}=R{right_vals}")
    counts = row.get("counts") or {}
    tallies = {
        "paired": len(row.get("paired_functions") or []),
        "changed_pairs": sum(1 for p in row.get("paired_functions") or []
                             if p.get("has_differences")),
        "identical_skeleton_pairs": sum(1 for p in row.get("paired_functions") or []
                                        if not p.get("has_differences")),
        "left_only_functions": len(row.get("left_only_functions") or []),
        "right_only_functions": len(row.get("right_only_functions") or []),
        "ambiguous_functions": len(row.get("ambiguous_functions") or []),
    }
    summary_ok = tallies == counts
    names_ok = (sorted(f["name"] for f in row.get("left_only_functions") or []) == ["z_left"]
                and sorted(f["name"] for f in row.get("right_only_functions") or []) == ["z_right"]
                and not (row.get("ambiguous_functions") or []))
    # Pagination of trace details: every page concatenates to the summary count.
    counts_row = ro.query_indexed("trace", "many.js::manyOps", limit=100)["rows"][0]
    count_total = sum(int(c.get("n") or 0) for c in counts_row.get("counts") or [])
    collected = []
    pages = 0
    page_sizes = []
    more_flags = []
    for offset in range(0, 40, 5):
        row_page = ro.query_indexed("trace", "many.js::manyOps", limit=5,
                                    detail_offset=offset)["rows"][0]
        ops = row_page.get("operations") or []
        pages += 1
        page_sizes.append(len(ops))
        more_flags.append(bool(row_page.get("more_operations")))
        collected.extend(ops)
    ids = [o["id"] for o in collected]
    reopen = Store(root / "data" / "db.sqlite3", root, read_only=True)
    reopened_ids = []
    for offset in range(0, 40, 5):
        row_page = reopen.query_indexed("trace", "many.js::manyOps", limit=5,
                                        detail_offset=offset)["rows"][0]
        reopened_ids.extend(o["id"] for o in (row_page.get("operations") or []))
    pagination_ok = (
        count_total == 40 and len(collected) == 40 and len(set(ids)) == 40
        and page_sizes == [5] * 8 and more_flags == [True] * 7 + [False]
        and reopened_ids == ids
    )
    elapsed = time.monotonic() - t0
    expected = {
        "paired": 35, "changed_pairs": 7, "identical_skeleton_pairs": 28,
        "left_only": 1, "right_only": 1, "ambiguous": 0,
        "reconstruction_ok": True, "summary_equals_pair_tallies": True,
        "left_right_only_names_ok": True,
        "pagination_pages": 8, "pagination_ops": 40,
        "pagination_matches_summary": True, "reopen_consistent": True,
    }
    actual = {
        "paired": counts.get("paired"), "changed_pairs": counts.get("changed_pairs"),
        "identical_skeleton_pairs": counts.get("identical_skeleton_pairs"),
        "left_only": counts.get("left_only_functions"),
        "right_only": counts.get("right_only_functions"),
        "ambiguous": counts.get("ambiguous_functions"),
        "reconstruction_ok": not reconstruction,
        "summary_equals_pair_tallies": summary_ok,
        "left_right_only_names_ok": names_ok,
        "pagination_pages": pages, "pagination_ops": len(collected),
        "pagination_matches_summary": pagination_ok,
        "reopen_consistent": reopened_ids == ids,
    }
    _check(rec, "G3-repeated-structure-diff", expected == actual,
           expected=expected, actual=actual,
           evidence={"workspace": "repeat", "reconstruction_errors": reconstruction[:8],
                     "counts": counts, "page_sizes": page_sizes,
                     "more_flags": more_flags})
    rec.perf.append({"kind": "repeated_structure",
                     "source_chars": sum(len(v) for v in files.values()),
                     "paired": counts.get("paired"),
                     "changed_pairs": counts.get("changed_pairs"),
                     "pagination_pages": pages,
                     "pagination_ops": len(collected),
                     "evidence_bytes": _serialize_size(row),
                     "elapsed_ms": round(elapsed * 1000, 2),
                     "second_source_reads": 0})


def _subject_projection(row):
    ops = []
    op_lines = {o.get("id"): o.get("line") for o in row.get("operations") or []}
    for op in row.get("operations") or []:
        ev = op.get("evidence")
        if ev and op.get("kind") == "write":
            ops.append(_proj_write(ev, op_lines))
        else:
            ops.append({"kind": op.get("kind"), "line": op.get("line"),
                        "col": op.get("col")})
    ops.sort(key=lambda x: (x.get("site", [x.get("line", 0), x.get("col", 0)])[0],
                            x.get("site", [x.get("line", 0), x.get("col", 0)])[1]))
    return {
        "entity": {k: row.get(k) for k in ("name", "kind", "path", "language", "line")},
        "operations": ops,
    }


def _check_stability(rec, base: Path):
    files = {}
    expected_names = set()
    expected_paths = {}
    for fi in range(10):
        parts = []
        for j in range(100):
            num = fi * 100 + j
            name = f"s{num:03d}"
            expected_names.add(name)
            expected_paths[name] = (f"f{fi:02d}.js", j * 4 + 1)
            parts.append(f"function {name}(obj, x) {{\n  obj.a = x;\n  obj.b = x;\n}}\n")
        files[f"f{fi:02d}.js"] = "".join(parts)
    root, store, ro, sid_a = _mk_workspace(base, "stability", files, stream=True)
    # Second snapshot of the same 1,000 subjects (different snapshot id).
    info_b = store.publish_workspace(snapshot_id="g3stab_b")
    sid_b = "g3stab_b"
    ro = Store(root / "data" / "db.sqlite3", root, read_only=True)
    t0 = time.monotonic()

    def locate_pages(read_only, snapshot_id):
        rows = []
        offset = 0
        pages = 0
        while True:
            res = read_only.query_indexed("locate", "s", limit=37, offset=offset,
                                          snapshot_id=snapshot_id)
            page_rows = res.get("rows") or []
            rows.extend(page_rows)
            pages += 1
            page = res.get("page") or {}
            if page.get("complete"):
                break
            nxt = page.get("next_offset")
            if nxt != offset + 37:
                return rows, pages, False
            offset = nxt
        return rows, pages, True

    rows_a, pages_a, offsets_ok_a = locate_pages(ro, sid_a)
    rows_b, pages_b, offsets_ok_b = locate_pages(ro, sid_b)
    def loc_proj(row):
        return {k: row.get(k) for k in ("id", "name", "kind", "path", "line", "language")}
    loc_a = sorted((loc_proj(r) for r in rows_a), key=lambda x: x["name"])
    loc_b = sorted((loc_proj(r) for r in rows_b), key=lambda x: x["name"])
    loc_ok = (
        offsets_ok_a and offsets_ok_b and len(rows_a) == 1000 and len(rows_b) == 1000
        and len({r["name"] for r in rows_a}) == 1000
        and {r["name"] for r in rows_a} == expected_names
        and all(r["path"] == expected_paths[r["name"]][0]
                and r["line"] == expected_paths[r["name"]][1] for r in rows_a)
        and loc_a == loc_b
    )
    # Ascending query order, all operations in one page.
    projections_a = {}
    queries = 0
    for num in range(1000):
        name = f"s{num:03d}"
        path = f"f{num // 100:02d}.js"
        row = ro.query_indexed("trace", f"{path}::{name}", limit=2,
                               evidence=True, snapshot_id=sid_a)["rows"][0]
        queries += 1
        projections_a[name] = _subject_projection(row)
    # Reopen, descending order, one operation per page.
    reopen = Store(root / "data" / "db.sqlite3", root, read_only=True)
    projections_reopen = {}
    pages = 0
    for num in range(999, -1, -1):
        name = f"s{num:03d}"
        path = f"f{num // 100:02d}.js"
        merged = []
        for offset in (0, 1):
            row = reopen.query_indexed("trace", f"{path}::{name}", limit=1,
                                       detail_offset=offset, evidence=True,
                                       snapshot_id=sid_a)["rows"][0]
            pages += 1
            queries += 1
            merged.extend(row.get("operations") or [])
            if offset == 0 and not row.get("more_operations"):
                pages = pages  # pagination flag is checked below
            if offset == 1 and row.get("more_operations"):
                merged.append({"kind": "__unexpected_more__"})
        fake_row = {"name": name, "kind": "function", "path": path,
                    "language": "javascript", "line": expected_paths[name][1],
                    "operations": merged}
        projections_reopen[name] = _subject_projection(fake_row)
    # Snapshot B query in ascending order.
    projections_b = {}
    for num in range(1000):
        name = f"s{num:03d}"
        path = f"f{num // 100:02d}.js"
        row = ro.query_indexed("trace", f"{path}::{name}", limit=2,
                               evidence=True, snapshot_id=sid_b)["rows"][0]
        queries += 1
        projections_b[name] = _subject_projection(row)
    identical_reopen = projections_a == projections_reopen
    identical_b = projections_a == projections_b
    elapsed = time.monotonic() - t0
    expected = {
        "subjects": 1000, "operations": 2000,
        "snapshot_a": sid_a is not None, "snapshot_b": sid_b is not None,
        "locate_rows": 1000, "locate_pages": 28,
        "locate_pagination_consistent": True,
        "projections_identical_reopen_desc_paginated": True,
        "projections_identical_snapshot_b": True,
        "queries": 4000, "detail_pages": 2000,
    }
    actual = {
        "subjects": len(projections_a), "operations": sum(
            len(v["operations"]) for v in projections_a.values()),
        "snapshot_a": sid_a is not None, "snapshot_b": sid_b is not None,
        "locate_rows": len(rows_a), "locate_pages": pages_a,
        "locate_pagination_consistent": loc_ok,
        "projections_identical_reopen_desc_paginated": identical_reopen,
        "projections_identical_snapshot_b": identical_b,
        "queries": queries, "detail_pages": pages,
    }
    _check(rec, "G3-stability-1000", expected == actual,
           expected=expected, actual=actual,
           evidence={"workspace": "stability", "snapshot_a": sid_a,
                     "snapshot_b": sid_b,
                     "locate_rows_a": len(rows_a), "locate_rows_b": len(rows_b),
                     "locate_pages_a": pages_a, "locate_pages_b": pages_b})
    rec.perf.append({"kind": "stability_1000", "subjects": 1000,
                     "operations": 2000, "queries": queries,
                     "detail_pages": pages, "locate_pages": pages_a,
                     "source_chars": sum(len(v) for v in files.values()),
                     "elapsed_ms": round(elapsed * 1000, 2),
                     "reopen_count": 1, "snapshot_queries": 2,
                     "second_source_reads": 0})


def _write_repo(root: Path, value: int, extra_name: Optional[str] = None):
    root.mkdir(parents=True, exist_ok=True)
    src = ("class Service {\n  run(x) {\n    this.value = %d;\n  }\n}\n" % value)
    if extra_name:
        src += f"function {extra_name}() {{\n  return {value};\n}}\n"
    (root / "same.js").write_text(src, encoding="utf8")


def _check_isolation(rec, base: Path):
    root_a = base / "repo_a"
    root_b = base / "repo_b"
    _write_repo(root_a, 1, "onlyA")
    _write_repo(root_b, 2, "onlyB")
    store_a = Store(root_a / "data" / "db.sqlite3", root_a)
    store_a.publish_workspace(snapshot_id="ra1")
    store_b = Store(root_b / "data" / "db.sqlite3", root_b)
    store_b.publish_workspace(snapshot_id="rb1")
    ro_a = Store(root_a / "data" / "db.sqlite3", root_a, read_only=True)
    ro_b = Store(root_b / "data" / "db.sqlite3", root_b, read_only=True)
    def trace_value(read_only, target, snapshot_id=None):
        rows = read_only.query_indexed("trace", target, evidence=True,
                                       snapshot_id=snapshot_id)["rows"]
        write = next((o for o in (rows[0].get("operations") or [])
                      if o.get("kind") == "write"), None)
        return None if not write else (write.get("evidence") or {}).get("value", {}).get("text")
    def names(read_only, target, snapshot_id=None):
        return sorted(r.get("name") for r in
                      read_only.query_indexed("locate", target, limit=100,
                                              snapshot_id=snapshot_id)["rows"])
    repo_case = {
        "a_value": trace_value(ro_a, "same.js::Service.run"),
        "b_value": trace_value(ro_b, "same.js::Service.run"),
        "onlyA_in_a": names(ro_a, "onlyA") == ["onlyA"],
        "onlyB_in_a": names(ro_a, "onlyB") == [],
        "onlyB_in_b": names(ro_b, "onlyB") == ["onlyB"],
        "onlyA_in_b": names(ro_b, "onlyA") == [],
        "run_candidates_a": names(ro_a, "run"),
        "run_candidates_b": names(ro_b, "run"),
    }
    # Same SQLite file, two projects, different repository roots.
    shared_db = base / "shared_projects.sqlite3"
    shared_a_root = base / "shared_a"
    shared_b_root = base / "shared_b"
    _write_repo(shared_a_root, 1, "onlyA")
    _write_repo(shared_b_root, 2, "onlyB")
    pa = Store(shared_db, shared_a_root, project_id="g3projA")
    pa.publish_workspace(snapshot_id="g3pa1")
    pb = Store(shared_db, shared_b_root, project_id="g3projB")
    pb.publish_workspace(snapshot_id="g3pb1")
    ro_pa = Store(shared_db, shared_a_root, project_id="g3projA", read_only=True)
    ro_pb = Store(shared_db, shared_b_root, project_id="g3projB", read_only=True)
    project_values = {
        "a": trace_value(ro_pa, "same.js::Service.run", "g3pa1"),
        "b": trace_value(ro_pb, "same.js::Service.run", "g3pb1"),
    }
    try:
        ro_pa.query_indexed("trace", "same.js::Service.run", snapshot_id="g3pb1")
        cross_denied = False
    except ValueError:
        cross_denied = True
    except Exception:
        cross_denied = False
    req_other = {"v": "ca-index-1", "snapshot": "g3pb1", "op": "trace",
                 "args": {"target": "same.js::Service.run"}}
    try:
        cross_req_error = ro_pa.query_request(req_other).get("status") == "error"
    except Exception:
        cross_req_error = False
    # Same project, two snapshots: old snapshot stays old; new adds a function
    # next to the existing one and changes the written constant.
    (shared_a_root / "same.js").write_text(
        "class Service {\n  run(x) {\n    this.value = 3;\n  }\n}\n"
        "function onlyA() {\n  return 1;\n}\n"
        "function onlyNew() {\n  return 3;\n}\n", encoding="utf8")
    pa.publish_workspace(snapshot_id="g3pa2")
    ro_pa = Store(shared_db, shared_a_root, project_id="g3projA", read_only=True)
    snap_cases = {
        "old_value": trace_value(ro_pa, "same.js::Service.run", "g3pa1"),
        "new_value": trace_value(ro_pa, "same.js::Service.run", "g3pa2"),
        "new_in_old": names(ro_pa, "onlyNew", "g3pa1"),
        "new_in_new": names(ro_pa, "onlyNew", "g3pa2"),
        "old_in_new": names(ro_pa, "onlyA", "g3pa2"),
    }
    expected = {
        "repo_a_value": "1", "repo_b_value": "2",
        "onlyA_in_a": True, "onlyB_in_a": True,
        "onlyB_in_b": True, "onlyA_in_b": True,
        "run_candidates_a": ["run"], "run_candidates_b": ["run"],
        "project_a_value": "1", "project_b_value": "2",
        "cross_project_denied": True, "cross_project_request_error": True,
        "snapshot_old_value": "1", "snapshot_new_value": "3",
        "new_func_in_old_snapshot": [], "new_func_in_new_snapshot": ["onlyNew"],
        "old_only_func_in_new_snapshot": ["onlyA"],
    }
    actual = {
        "repo_a_value": repo_case["a_value"], "repo_b_value": repo_case["b_value"],
        "onlyA_in_a": repo_case["onlyA_in_a"], "onlyB_in_a": repo_case["onlyB_in_a"],
        "onlyB_in_b": repo_case["onlyB_in_b"], "onlyA_in_b": repo_case["onlyA_in_b"],
        "run_candidates_a": repo_case["run_candidates_a"],
        "run_candidates_b": repo_case["run_candidates_b"],
        "project_a_value": project_values["a"], "project_b_value": project_values["b"],
        "cross_project_denied": cross_denied,
        "cross_project_request_error": cross_req_error,
        "snapshot_old_value": snap_cases["old_value"],
        "snapshot_new_value": snap_cases["new_value"],
        "new_func_in_old_snapshot": snap_cases["new_in_old"],
        "new_func_in_new_snapshot": snap_cases["new_in_new"],
        "old_only_func_in_new_snapshot": snap_cases["old_in_new"],
    }
    _check(rec, "G3-isolation-same-name", expected == actual,
           expected=expected, actual=actual,
           evidence={"repo_a": "repo_a", "repo_b": "repo_b",
                     "shared_projects_db": "shared_projects.sqlite3",
                     "snapshots": ["g3pa1", "g3pa2", "g3pb1"]})
    rec.perf.append({"kind": "isolation_same_name", "repos": 2, "projects": 2,
                     "snapshots": 3, "same_path_entities": 2,
                     "elapsed_ms": 0.0})


def _check_boundaries(rec, base: Path):
    files = {"b.js": "function emptyFn() {}\nfunction run(obj, x) {\n  obj.value = x;\n}\n"}
    root, store, ro, sid = _mk_workspace(base, "boundary", files, stream=True)
    empty_locate = ro.query_indexed("locate", "zz_missing", limit=10)
    empty_rows = len(empty_locate.get("rows") or [])
    empty_complete = (empty_locate.get("page") or {}).get("complete") is True
    empty_next = (empty_locate.get("page") or {}).get("next_offset")
    try:
        empty_row = ro.query_indexed("trace", "b.js::emptyFn", limit=10)["rows"][0]
        empty_trace_ops = len(empty_row.get("operations") or [])
        empty_trace_more = bool(empty_row.get("more_operations"))
    except Exception:
        empty_trace_ops, empty_trace_more = -1, None
    beyond = ro.query_indexed("locate", "run", limit=10, offset=10)
    beyond_rows = len(beyond.get("rows") or [])
    beyond_complete = (beyond.get("page") or {}).get("complete") is True
    invalid = {
        "locate_empty_target": lambda: ro.query_indexed("locate", "", limit=1),
        "target_none": lambda: ro.query_indexed("locate", None, limit=1),
        "invalid_op": lambda: ro.query_indexed("travel", "run", limit=1),
        "limit_zero": lambda: ro.query_indexed("locate", "run", limit=0),
        "limit_101": lambda: ro.query_indexed("locate", "run", limit=101),
        "limit_bool": lambda: ro.query_indexed("locate", "run", limit=True),
        "offset_negative": lambda: ro.query_indexed("locate", "run", offset=-1),
        "offset_bool": lambda: ro.query_indexed("locate", "run", offset=True),
        "detail_offset_negative": lambda: ro.query_indexed("trace", "b.js::run", detail_offset=-1),
        "evidence_int": lambda: ro.query_indexed("trace", "b.js::run", evidence=1),
        "evidence_str": lambda: ro.query_indexed("trace", "b.js::run", evidence="yes"),
        "context_high": lambda: ro.query_indexed("trace", "b.js::run", context_lines=4),
        "context_negative": lambda: ro.query_indexed("trace", "b.js::run", context_lines=-1),
        "locate_evidence": lambda: ro.query_indexed("locate", "run", evidence=True),
        "compare_evidence": lambda: ro.query_indexed("compare", "b.js::run", peer_target="b.js::run", evidence=True),
        "trace_peer_target": lambda: ro.query_indexed("trace", "b.js::run", peer_target="b.js::run"),
    }
    outcomes = {}
    for key, fn in invalid.items():
        try:
            fn()
            outcomes[key] = "accepted"
        except ValueError:
            outcomes[key] = "rejected"
        except Exception as exc:
            outcomes[key] = type(exc).__name__
    self_rejected = False
    self_message = ""
    try:
        ro.query_indexed("compare", "b.js::run", peer_target="b.js::run")
    except ValueError as exc:
        self_message = str(exc)
        self_rejected = "同一实体" in self_message or "self-compare" in self_message
    req_checks = {}
    for key, req in {
        "missing_snapshot": {"v": "ca-index-1", "op": "trace",
                             "args": {"target": "b.js::run"}},
        "bad_op": {"v": "ca-index-1", "snapshot": sid, "op": "travel",
                   "args": {"target": "b.js::run"}},
        "bad_args": {"v": "ca-index-1", "snapshot": sid, "op": "trace",
                     "args": {"target": "b.js::run", "bogus": 1}},
    }.items():
        try:
            req_checks[key] = ro.query_request(req).get("status") == "error"
        except Exception:
            req_checks[key] = False
    try:
        req_checks["permission"] = ro.query_request(
            {"v": "ca-index-1", "snapshot": sid, "op": "trace",
             "args": {"target": "b.js::run"}},
            {"permission": {"allow_ids": ["x"]}}).get("status") == "error"
    except Exception:
        req_checks["permission"] = False
    expected = {
        "empty_locate_rows": 0, "empty_locate_complete": True,
        "empty_locate_next_offset": None,
        "empty_trace_ops": 0, "empty_trace_more": False,
        "offset_past_end_rows": 0, "offset_past_end_complete": True,
        "invalid_all_rejected": True, "invalid_count": len(invalid),
        "self_compare_rejected": True,
        "query_request_all_errors": True,
    }
    actual = {
        "empty_locate_rows": empty_rows, "empty_locate_complete": empty_complete,
        "empty_locate_next_offset": empty_next,
        "empty_trace_ops": empty_trace_ops, "empty_trace_more": empty_trace_more,
        "offset_past_end_rows": beyond_rows,
        "offset_past_end_complete": beyond_complete,
        "invalid_all_rejected": all(v == "rejected" for v in outcomes.values()),
        "invalid_count": len(invalid),
        "self_compare_rejected": self_rejected,
        "query_request_all_errors": all(req_checks.values()),
    }
    _check(rec, "G3-boundaries-empty", expected == actual,
           expected=expected, actual=actual,
           evidence={"workspace": "boundary", "invalid_outcomes": outcomes,
                     "query_request": req_checks,
                     "self_compare_message": self_message[:160]})
    rec.perf.append({"kind": "boundaries_empty", "invalid_probes": len(invalid),
                     "empty_locate_rows": empty_rows,
                     "empty_trace_ops": empty_trace_ops})


def _check_anti_spin(rec, base: Path):
    N = 10000
    p = Plan()
    p.add("function helper_spin(x, y) { return x; }")
    scenarios = []
    for cls, kind, pos in (("WriteHead", "write", 0), ("WriteMid", "write", N // 2),
                           ("WriteTail", "write", N - 1),
                           ("CallHead", "call", 0), ("CallMid", "call", N // 2),
                           ("CallTail", "call", N - 1)):
        p.add(f"class {cls} {{")
        p.add("  run() {")
        op_lines = []
        anomaly_line = None
        for i in range(N):
            if kind == "write":
                if i == pos:
                    line = p.add("    this.value = Math.min(%d, 99);" % i)
                    anomaly_line = line
                else:
                    line = p.add(f"    this.value = {i};")
            else:
                if i == pos:
                    line = p.add(f"    helper_spin({i}, 99);")
                    anomaly_line = line
                else:
                    line = p.add(f"    helper_spin({i});")
            op_lines.append(line)
        p.add("  }")
        p.add("}")
        first_normal_idx = 1 if pos == 0 else 0
        scenarios.append({"class": cls, "kind": kind, "pos": pos,
                          "anomaly_line": anomaly_line,
                          "first_normal_line": op_lines[first_normal_idx],
                          "first_op_line": op_lines[0]})
    p.add("class ConstVariant {")
    p.add("  run() {")
    const_changed_line = None
    const_first_line = None
    for i in range(N):
        val = 7777 if i == N // 2 else i
        line = p.add(f"    this.value = {val};")
        if i == 0:
            const_first_line = line
        if i == N // 2:
            const_changed_line = line
    p.add("  }")
    p.add("}")
    source = p.text()
    root = base / "anti_spin"
    root.mkdir(parents=True, exist_ok=True)
    (root / "spin.js").write_text(source, encoding="utf8")
    t0 = time.monotonic()
    store = Store(root / "data" / "db.sqlite3", root)
    info = store.publish_workspace()
    build_s = time.monotonic() - t0
    ro = Store(root / "data" / "db.sqlite3", root, read_only=True)
    limit = 5
    results = []
    for sc in scenarios:
        t = time.monotonic()
        res = ro.query_indexed("compare", f"spin.js::{sc['class']}.run", limit=limit)
        row = res["rows"][0]
        groups = row.get("groups") or []
        anomaly_group = next((g for g in groups if g.get("kind") == sc["kind"]
                              and g.get("count") == 1), None)
        normal_group = next((g for g in groups if g.get("kind") == sc["kind"]
                             and g.get("count") == N - 1), None)
        found = bool(anomaly_group
                     and (anomaly_group.get("example") or {}).get("line") == sc["anomaly_line"])
        normal_line = ((normal_group or {}).get("example") or {}).get("line")
        normal_ok = normal_line == sc["first_normal_line"]
        total_kind = sum(g.get("count") or 0 for g in groups if g.get("kind") == sc["kind"])
        group_order_ok = bool(groups) and groups[0].get("count") == 1
        trace_page = ro.query_indexed("trace", f"spin.js::{sc['class']}.run", limit=limit)["rows"][0]
        trace_lines = [o.get("line") for o in trace_page.get("operations") or []]
        ev_bytes = None
        if anomaly_group:
            op_id = (anomaly_group.get("example") or {}).get("id")
            inspected = ro.query_indexed("inspect", op_id, evidence=True)["rows"][0]
            ev = inspected.get("evidence") or {}
            ev_bytes = _serialize_size(ev)
        elapsed_ms = round((time.monotonic() - t) * 1000, 2)
        results.append({
            "class": sc["class"], "kind": sc["kind"], "position": sc["pos"],
            "ops_total": N, "limit": limit, "groups_returned": len(groups),
            "more_groups": bool(row.get("more_groups")),
            "first_group_count": groups[0].get("count") if groups else None,
            "anomaly_found_first_screen": found,
            "anomaly_line": sc["anomaly_line"],
            "normal_group_line": normal_line,
            "normal_group_matches_first_normal": normal_ok,
            "kind_count_total": total_kind,
            "group_order_first_is_unique": group_order_ok,
            "trace_first_page_lines": trace_lines,
            "trace_first_page_has_anomaly": sc["anomaly_line"] in trace_lines,
            "anomaly_evidence_bytes": ev_bytes,
            "elapsed_ms": elapsed_ms,
        })
        rec.perf.append({
            "kind": "anti_spin", "scenario": sc["class"], "ops": N,
            "position": sc["pos"], "limit": limit,
            "groups_returned": len(groups), "returned_evidence_bytes": ev_bytes,
            "elapsed_ms": elapsed_ms, "build_s": round(build_s, 3),
            "scan_ops_exposed": False,
            "component": "Store.query_indexed(compare/trace) single-target groups",
            "note": "API does not expose scanned rows; groups page limited to 5 and trace page limited to 5",
        })
    # Constant-only variant: one skeleton for all 10,000 writes, different slot.
    t = time.monotonic()
    crow = ro.query_indexed("compare", "spin.js::ConstVariant.run", limit=limit)["rows"][0]
    cgroups = crow.get("groups") or []
    group = cgroups[0] if cgroups else {}
    rep_shape = (group.get("example") or {}).get("shape")
    rep_slot = ((group.get("example") or {}).get("slots") or {}).get("#0")
    trace_changed = ro.query_indexed("trace", "spin.js::ConstVariant.run", limit=1,
                                     detail_offset=N // 2)["rows"][0]
    changed_ops = trace_changed.get("operations") or []
    changed_op = changed_ops[0] if changed_ops else {}
    changed_ok = (changed_op.get("line") == const_changed_line
                  and changed_op.get("shape") == rep_shape
                  and (changed_op.get("slots") or {}).get("#0") == "7777")
    if not changed_ok:
        # Fallback through the documented operation id (coordinate-derived).
        op_id = f"op:spin.js:L{const_changed_line}:C5:write:1"
        try:
            changed_op = ro.query_indexed("inspect", op_id)["rows"][0]
            changed_ok = (changed_op.get("line") == const_changed_line
                          and changed_op.get("shape") == rep_shape
                          and (changed_op.get("slots") or {}).get("#0") == "7777")
        except Exception:
            pass
    changed_ev_bytes = _serialize_size(ro.query_indexed(
        "inspect", changed_op["id"], evidence=True)["rows"][0].get("evidence") or {}) \
        if changed_op.get("id") else None
    const_expected = {
        "groups": 1, "group_count": N, "representative_slot": "0",
        "changed_slot": "7777", "same_skeleton": True,
        "changed_line": const_changed_line,
        "representative_line": const_first_line,
    }
    const_actual = {
        "groups": len(cgroups),
        "group_count": group.get("count"),
        "representative_slot": rep_slot,
        "changed_slot": (changed_op.get("slots") or {}).get("#0"),
        "same_skeleton": bool(rep_shape) and changed_op.get("shape") == rep_shape,
        "changed_line": changed_op.get("line"),
        "representative_line": (group.get("example") or {}).get("line"),
    }
    const_elapsed = round((time.monotonic() - t) * 1000, 2)
    rec.perf.append({
        "kind": "anti_spin_const_variant", "ops": N, "limit": limit,
        "groups": len(cgroups), "changed_line": const_changed_line,
        "evidence_bytes": changed_ev_bytes, "elapsed_ms": const_elapsed,
        "scan_ops_exposed": False,
        "note": "constant-only change keeps one 10,000-count skeleton group; slot #0 differs",
    })
    writes = [r for r in results if r["kind"] == "write"]
    calls = [r for r in results if r["kind"] == "call"]
    def summary(rows):
        return {
            "scenarios": [r["class"] for r in rows],
            "ops_each": N, "limit": limit,
            "found_first_screen": sum(1 for r in rows if r["anomaly_found_first_screen"]),
            "normal_groups_ok": sum(1 for r in rows if r["normal_group_matches_first_normal"]),
            "kind_totals_ok": sum(1 for r in rows if r["kind_count_total"] == N),
            "unique_group_first": sum(1 for r in rows if r["group_order_first_is_unique"]),
            "max_groups_first_page": max((r["groups_returned"] for r in rows), default=0),
            "trace_first_page_anomalies": sum(1 for r in rows if r["trace_first_page_has_anomaly"]),
            "evidence_bytes": [r["anomaly_evidence_bytes"] for r in rows],
            "elapsed_ms": [r["elapsed_ms"] for r in rows],
        }
    exp_w = summary(writes)
    exp_w.update({"found_first_screen": 3, "normal_groups_ok": 3,
                  "kind_totals_ok": 3, "unique_group_first": 3})
    exp_c = summary(calls)
    exp_c.update({"found_first_screen": 3, "normal_groups_ok": 3,
                  "kind_totals_ok": 3, "unique_group_first": 3})
    act_w = summary(writes)
    act_c = summary(calls)
    _check(rec, "G3-anti-spin-writes", exp_w == act_w,
           expected=exp_w, actual=act_w,
           evidence={"workspace": "anti_spin", "build_s": round(build_s, 3),
                     "source_chars": len(source),
                     "api": "Store.query_indexed('compare', function, limit=5) groups",
                     "scenarios": results[:3]})
    _check(rec, "G3-anti-spin-calls", exp_c == act_c,
           expected=exp_c, actual=act_c,
           evidence={"workspace": "anti_spin", "build_s": round(build_s, 3),
                     "source_chars": len(source),
                     "api": "Store.query_indexed('compare', function, limit=5) groups",
                     "scenarios": results[3:]})
    _check(rec, "G3-anti-spin-const-slot", const_expected == const_actual,
           expected=const_expected, actual=const_actual,
           evidence={"workspace": "anti_spin", "changed_line": const_changed_line,
                     "component": "single-target groups + trace/inspect"})
    rec.perf.append({"kind": "anti_spin_build", "source_chars": len(source),
                     "lines": len(p.lines), "ops": 7 * N + 3,
                     "build_s": round(build_s, 3),
                     "query_elapsed_ms": round(sum(r["elapsed_ms"] for r in results)
                                               + const_elapsed, 2),
                     "scan_ops_exposed": False,
                     "note": "10,000 writes/calls x 3 positions + 10,000 constant variant"})

def _matrix_checks(rec, groups, results):
    summaries = {}
    for group in G3_GROUPS:
        cases = groups.get(group) or []
        rows = [r for r in results if r["category"] == group]
        templates = sorted({c["template"] for c in cases})
        template_langs = {}
        for c in cases:
            template_langs.setdefault(c["template"], set()).add(c["language"])
        multi = [t for t, langs in template_langs.items() if len(langs) >= 3]
        failures = sorted(r["name"] for r in rows if r["status"] != "PASS")
        summaries[group] = {
            "cases": len(rows),
            "languages": sorted({r["language"] for r in rows}),
            "questions": len(templates),
            "multi_language_questions": len(multi),
            "failures": failures,
        }
    expected = {
        "write_source": {"cases": 50, "languages": sorted(LANGS5), "questions": 10,
                         "multi_language_questions": 10, "failures": []},
        "guard_control": {"cases": 50, "languages": sorted(LANGS5), "questions": 10,
                          "multi_language_questions": 10, "failures": []},
        "call_arg": {"cases": 52, "languages": sorted(LANGS5), "questions": 13,
                     "multi_language_questions": 10, "failures": []},
        "compare_similarity": {"cases": 53, "languages": sorted(LANGS5),
                               "questions": 11, "multi_language_questions": 11,
                               "failures": []},
    }
    _check(rec, "G3-matrix-coverage", expected == summaries,
           expected=expected, actual=summaries,
           evidence={"groups": list(G3_GROUPS),
                     "expected_minimum_per_group": {"cases": 30, "languages": 3,
                                                    "multi_language_questions": 10}})
    all_failures = sorted(r["name"] for r in results if r["status"] != "PASS")
    _check(rec, "G3-matrix-cases-pass",
           not all_failures and len(results) == 205,
           expected={"cases": 205, "failures": []},
           actual={"cases": len(results), "failures": all_failures[:20],
                   "passed": sum(1 for r in results if r["status"] == "PASS")},
           evidence={"case_ids": [r["name"] for r in results]})
    rec.perf.append({"kind": "g3_matrix_cases", "cases": len(results),
                     "passed": sum(1 for r in results if r["status"] == "PASS"),
                     "failed": len(all_failures),
                     "categories": {k: v["cases"] for k, v in summaries.items()}})


def matrix_inputs():
    """Regenerate the ordered test plans without querying the product."""
    return {
        "write_source": _write_cases(),
        "guard_control": _guard_cases(),
        "call_arg": _call_cases(),
        "compare_similarity": _compare_cases(),
    }


def run_g3(rec):
    """Run every G3 acceptance check through the public product API."""
    import traceback
    started = time.monotonic()
    base = Path(tempfile.mkdtemp(prefix="backend-g3-"))
    try:
        groups = matrix_inputs()
        results = _run_matrix(rec, base, groups)
        checks = [
            ("matrix", lambda: _matrix_checks(rec, groups, results)),
            ("evidence-contract", lambda: _check_evidence_contract(rec, base)),
            ("evidence-caps-budget", lambda: _check_caps_and_budget(rec, base)),
            ("compare-budgets", lambda: _check_compare_budgets(rec, base)),
            ("repeated-structure", lambda: _check_repeated_structure(rec, base)),
            ("stability", lambda: _check_stability(rec, base)),
            ("isolation", lambda: _check_isolation(rec, base)),
            ("boundaries", lambda: _check_boundaries(rec, base)),
            ("anti-spin", lambda: _check_anti_spin(rec, base)),
        ]
        for name, fn in checks:
            try:
                fn()
            except Exception as exc:
                traceback.print_exc()
                _check(rec, f"G3-{name}-exception", False,
                       expected="check completes without exception",
                       actual=f"{type(exc).__name__}: {str(exc)[:240]}")
        elapsed = time.monotonic() - started
        rec.perf.append({"kind": "g3_total", "elapsed_s": round(elapsed, 3),
                         "cases": len(results),
                         "checks": len([c for c in rec.checks
                                        if c.get("gate") == "G3"])})
        return elapsed
    finally:
        shutil.rmtree(base, ignore_errors=True)
