"""Independent B-gate fixtures for CodeAtlas backend R3.

This module is the *case and specification provider* for the B gate.  It never
derives an expectation from the product under test:

* annotated programs are generated from explicit templates; every expected
  origin, source event, condition and declaration span is computed from the
  template parameters and the rendered source layout;
* the flow-file list is derived from the frozen work order rule
  (``flow-equality.py``);
* API samples are enumerated by an independent tree-sitter walk over the
  frozen real corpus files, then chosen with stable SHA-256 hashing;
* performance workspaces and negative cases are generated from fixed
  templates and fixed coordinates.

Public entry points
-------------------
``freeze_b(frozen_out, work_dir, seeds) -> dict``
    Writes ``frozen_out/b/{annotations.jsonl,flow-files.jsonl,
    api-samples.json,perf-spec.json,negative-spec.json}`` and returns a
    serialisable summary (counts and rules only; no machine absolute paths).

``generate_annotations(seeds) -> list[dict]`` / ``split_annotations(rows)``
``make_annotation_workspace(rows, root, *, corrupt=None) -> dict``
``evaluate_annotation(case, row) -> (bool, list[str])``
    Optional convenience comparator used by the B gate.  The expected side is
    always the frozen template truth; the observed side is a public
    ``inspect`` or ``trace`` row (with ``evidence=True``).

``make_flow_file_list(work_dir) -> list[dict]``
``make_api_samples(work_dir, seeds) -> dict``

``make_target_js(index, size_mib, target_pos, low_density=False) -> str``
``make_target_cs(index, size_mib, target_pos, low_density=False) -> str``
``plan_target_file(lang, size_mib, target_pos, low_density=False) -> dict``
``generate_target_workspace(dest, lang, size_mib, target_pos, index=0,
                            low_density=False) -> dict``
``make_70k_source() -> str`` / ``make_70k_workspace(dest) -> dict``
``make_70k_cs_source() -> str`` / ``make_70k_cs_workspace(dest) -> dict``

Negative-case generators (consumed by the negative spec):
``make_closure_case``, ``make_same_line_lambda_case``,
``make_conditional_case``, ``make_samename_workspace``,
``make_budget_workspace``, ``make_query_state_source``.

Annotation schema (``rb-annotation-1``)
---------------------------------------
Each row contains ``id, lang, language, group, path, source, source_sha256,
entry, query, op_line, op_col, kind, op_id, target_text, mode,
must_not_unique, partial_allowed, seed, split, bindings, expected``.

``expected`` is a self-contained expectation:
``mode`` is one of ``exact | multi | not_unique | partial``;
``target`` checks the operation target (text, resolved/unresolved, gaps);
``inputs`` is a list of input expectations selected by ``slot`` or
``arg_index`` (each carries origin kind, name/text/binding/line/col/operator/
old value, source list with values+conditions, required chain events, gaps,
and forbidden unique values);
``bindings`` carries the declaration span of every expected binding
(1-based line, 1-based UTF-8 byte col, inclusive end column) plus the full
declaration line; ``forbidden_unique_values`` lists values that must not be
reported as the sole origin (multi-source or an explicit
unknown/escaped/capture/entry gap is required instead).
"""
from __future__ import annotations

import collections
import hashlib
import json
import re
import shutil
import statistics
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[1]
R3_DIR = ROOT / "research" / "DS_BACKEND_R3_388f870"
OLD_DIR = ROOT / "research" / "DS_BACKEND_388f870"
ORCHARD_FAILURES = OLD_DIR / "orchard_failures.json"

SCHEMA_ANNOTATION = "rb-annotation-1"
SCHEMA_FLOW_FILES = "rb-flow-files-1"
SCHEMA_API_SAMPLES = "rb-api-samples-1"
SCHEMA_PERF_SPEC = "rb-perf-spec-1"
SCHEMA_NEGATIVE_SPEC = "rb-negative-spec-1"
SCHEMA_FROZEN_VERSION = 1
DEFAULT_SEEDS = (621301, 621302, 621303)

LANG_NAMES = {"js": "javascript", "cs": "csharp"}
EXTENSIONS = {"js": "js", "cs": "cs"}

ANNOTATION_GROUPS = (
    "params_defaults",
    "shadow_same_name",
    "fields_multi_source",
    "short_circuit_loops",
    "closures_local_functions",
    "external_exception_broken",
)
GROUP_LABELS = {
    "params_defaults": "参数及默认值",
    "shadow_same_name": "遮蔽及同名",
    "fields_multi_source": "字段与多来源",
    "short_circuit_loops": "短路及循环",
    "closures_local_functions": "闭包或局部函数",
    "external_exception_broken": "外部调用/异常/损坏语法",
}
GROUP_COUNTS = {group: 10 for group in ANNOTATION_GROUPS}
ANNOTATION_COUNTS = {"js": 60, "cs": 60, "total": 120}
ANNOTATIONS_PER_GROUP = 10

# B4.1 fixed target method (identical text for every size/position/language
# role).  The operation count below is computed from the rendered template by
# an independent site walk, not by running the product.
TARGET_SIZE_MIB = (1, 8, 32)
TARGET_POSITIONS = ("head", "middle", "tail")
TARGET_OP_RANGE = (16, 32)
TARGET_OP_EXPECTED = 21
TARGET_METHOD_MAX_BYTES = 4096
TARGET_PATH_TEMPLATE = "perf/{lang}-{size}mib-{pos}.{ext}"
TARGET_LOW_DENSITY_PATH_TEMPLATE = "perf/{lang}-{size}mib-lowdensity.{ext}"
TARGET_ENTRY_JS = "Case.runTarget"
TARGET_ENTRY_CS = "Case.RunTarget"
TARGET_OP_REL_LINE = 15          # 0-based line offset from method signature
TARGET_OP_COL = 5
TARGET_OP_KIND = "write"
TARGET_OP_TEXT = "this.outVal"
# Fill bytes per unit; actual file bytes are the sum of all rendered lines.
TARGET_SIZE_TOLERANCE_RATIO = 0.02
TARGET_SIZE_TOLERANCE_MIN = 4096

ANTI_SPIN_N = 10000
ANTI_SPIN_CLASSES = (
    ("WriteHead", "write", 0),
    ("WriteMid", "write", ANTI_SPIN_N // 2),
    ("WriteTail", "write", ANTI_SPIN_N - 1),
    ("CallHead", "call", 0),
    ("CallMid", "call", ANTI_SPIN_N // 2),
    ("CallTail", "call", ANTI_SPIN_N - 1),
)
ANTI_SPIN_CONST_CLASS = "ConstVariant"
ANTI_SPIN_CONST_VALUE = 7777
ANTI_SPIN_PATH = "spin.js"
API_SAMPLE_TARGET = 1200
API_SAMPLE_HASH_RULE = (
    "sha256(selection_seed|corpus|path|line|col|kind) ascending; "
    "per-file minimum uses seeds[0], stratified fill uses seeds[1], "
    "global remainder uses seeds[2]"
)

# ---------------------------------------------------------------------------
# small deterministic helpers
# ---------------------------------------------------------------------------


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf8")).hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_json(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf8"))


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                    encoding="utf8")


def _write_jsonl(path: Path, rows: Iterable[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True,
                                separators=(",", ":")) + "\n")


def _load_jsonl(path: Path) -> List[dict]:
    if not Path(path).is_file():
        return []
    return [json.loads(line) for line in
            Path(path).read_text(encoding="utf8").splitlines() if line.strip()]


def _stable_hash(*parts: Any) -> str:
    raw = "|".join(str(part) for part in parts)
    return hashlib.sha256(raw.encode("utf8")).hexdigest()


def _seed_list(seeds: Any) -> List[int]:
    if seeds is None:
        return list(DEFAULT_SEEDS)
    vals = [int(s) for s in seeds]
    return vals or list(DEFAULT_SEEDS)


def _relative_to_root(path: Path) -> str:
    try:
        return Path(path).resolve().relative_to(ROOT.resolve()).as_posix()
    except Exception:
        return Path(path).name


# ---------------------------------------------------------------------------
# source positions (1-based line, 1-based UTF-8 byte column)
# ---------------------------------------------------------------------------

_IDENT_RE = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")


def _byte_col(raw_line: str, char_index: int) -> int:
    return len(raw_line[:char_index].encode("utf8")) + 1


def _find_line(lines: Sequence[str], needle: str, occurrence: int = 0) -> int:
    matches = [idx + 1 for idx, line in enumerate(lines) if needle in line]
    if occurrence >= len(matches):
        raise ValueError("line needle not found: %r #%d" % (needle, occurrence))
    return matches[occurrence]


def _find_token_index(raw_line: str, token: str, occurrence: int = 0) -> int:
    if _IDENT_RE.fullmatch(token or ""):
        pattern = re.compile(r"(?<![A-Za-z0-9_$])" + re.escape(token) +
                             r"(?![A-Za-z0-9_$])")
        hits = [m.start() for m in pattern.finditer(raw_line)]
    else:
        hits = []
        start = 0
        while True:
            idx = raw_line.find(token, start)
            if idx < 0:
                break
            hits.append(idx)
            start = idx + max(1, len(token))
    if occurrence >= len(hits):
        raise ValueError("token %r #%d not found in %r" % (token, occurrence, raw_line))
    return hits[occurrence]


def _span(source: str, line_needle: str, token: str, *,
          line_occurrence: int = 0, token_occurrence: int = 0,
          offset: int = 0) -> Dict[str, Any]:
    lines = source.splitlines()
    line_no = _find_line(lines, line_needle, line_occurrence)
    raw = lines[line_no - 1]
    idx = _find_token_index(raw, token, token_occurrence) + int(offset)
    col = _byte_col(raw, idx)
    end_col = col + len(token.encode("utf8")) - (0 if offset == 0 else 0)
    if offset:
        # offset moves the reported start inside token; end stays token end.
        end_col = _byte_col(raw, idx) + len(token.encode("utf8")) - int(offset)
    return {"line": line_no, "col": col, "end_line": line_no, "end_col": end_col,
            "token": token, "line_text": raw, "text": raw[idx:idx + len(token) + abs(offset)]}


def _binding(source: str, name: str, kind: str, line_needle: str, token: Optional[str] = None,
             *, line_occurrence: int = 0, token_occurrence: int = 0) -> Dict[str, Any]:
    token = token or name
    sp = _span(source, line_needle, token, line_occurrence=line_occurrence,
               token_occurrence=token_occurrence)
    lines = source.splitlines()
    out = {
        "name": name, "kind": kind,
        "line": sp["line"], "col": sp["col"],
        "end_line": sp["end_line"], "end_col": sp["end_col"],
        "token": token, "declaration": lines[sp["line"] - 1].strip(),
    }
    return out


def _make_event(source: str, name: str, kind: str, line_needle: str,
                token: Optional[str] = None, value: Optional[str] = None,
                conditions: Sequence[Tuple[str, bool]] = (), *,
                line_occurrence: int = 0, token_occurrence: int = 0) -> Dict[str, Any]:
    token = token or name
    sp = _span(source, line_needle, token, line_occurrence=line_occurrence,
               token_occurrence=token_occurrence)
    conds = [{"text": str(text), "taken": bool(taken), "line": sp["line"]}
             for text, taken in conditions]
    return {"name": name, "kind": kind, "value": value, "line": sp["line"],
            "col": sp["col"], "conditions": conds}


def _event_source_entry(ev: Dict[str, Any]) -> Dict[str, Any]:
    kind = ev["kind"]
    if kind == "field_assign":
        kind = "assign"
    return {"value": ev.get("value"), "kind": kind, "line": ev["line"], "col": ev["col"],
            "conditions": ev.get("conditions") or []}


def _sources(events: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [_event_source_entry(ev) for ev in events]


def _chain_entry(ev: Dict[str, Any]) -> Dict[str, Any]:
    chain_kind = "field_assignment" if ev["kind"] == "field_assign" else "local_assignment"
    text = "" if ev["kind"] == "update" else (ev.get("value") or "")
    return {"name": ev["name"], "kind": chain_kind, "line": ev["line"], "col": ev["col"],
            "text": text}


def _chain(events: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [_chain_entry(ev) for ev in events]


def _params_sig(lang: str, params: Sequence[Dict[str, Any]]) -> str:
    out = []
    for p in params:
        if lang == "js":
            if p.get("rest"):
                out.append("..." + p["name"])
            elif p.get("default") is not None:
                out.append("%s = %s" % (p["name"], p["default"]))
            else:
                out.append(p["name"])
        else:
            typ = p.get("type", "int")
            modifier = "params " if p.get("rest") else ""
            if p.get("default") is not None:
                out.append("%s%s %s = %s" % (modifier, typ, p["name"], p["default"]))
            else:
                out.append("%s%s %s" % (modifier, typ, p["name"]))
    return ", ".join(out)


def _field_lines(lang: str, fields: Sequence[Dict[str, Any]]) -> List[str]:
    out = []
    for f in fields:
        if lang == "js":
            out.append("  %s = %s;" % (f["name"], f["init"]))
        else:
            out.append("  public %s %s = %s;" % (f.get("type", "int"), f["name"], f["init"]))
    return out


def _wrap(lang: str, body: str, *, fields: Sequence[Dict[str, Any]] = (),
          params: Sequence[Dict[str, Any]] = (), method: Optional[str] = None,
          class_name: str = "Case", extra_top: str = "") -> str:
    """Render one class with one method; body is relative-indented source."""
    method = method or ("run" if lang == "js" else "Run")
    explicit = list(fields)
    all_fields = explicit if any(f.get("name") == "outVal" for f in explicit) \
        else [{"name": "outVal", "init": "0"}] + explicit
    lines: List[str] = []
    if extra_top:
        lines.extend(extra_top.rstrip("\n").splitlines())
    if lang == "js":
        lines.append("class %s {" % class_name)
    else:
        lines.append("public class %s {" % class_name)
    lines.extend(_field_lines(lang, all_fields))
    sig = _params_sig(lang, params)
    if lang == "js":
        lines.append("  %s(%s) {" % (method, sig))
    else:
        lines.append("  public void %s(%s) {" % (method, sig))
    for raw in body.strip("\n").splitlines():
        lines.append(("    " + raw) if raw.strip() else "")
    lines.append("  }")
    lines.append("}")
    return "\n".join(lines) + "\n"


def _wrap_methods(lang: str, methods: Sequence[Tuple[str, Sequence[Dict[str, Any]], str]], *,
                  fields: Sequence[Dict[str, Any]] = (),
                  classes: Optional[Sequence[Tuple[str, Sequence[Dict[str, Any]], Sequence[Tuple[str, Sequence[Dict[str, Any]], str]]]]] = None,
                  extra_top: str = "") -> str:
    """Render a class (or classes) with multiple methods.

    ``methods`` entries are ``(method_name, params, body)``.  ``classes`` can
    provide explicit ``(class_name, fields, methods)`` entries instead; when
    given, ``methods``/``fields`` are ignored.
    """
    lines: List[str] = []
    if extra_top:
        lines.extend(extra_top.rstrip("\n").splitlines())
    if classes is not None:
        blocks = list(classes)
    else:
        explicit = list(fields)
        base_fields = explicit if any(f.get("name") == "outVal" for f in explicit) \
            else [{"name": "outVal", "init": "0"}] + explicit
        blocks = [("Case", base_fields, list(methods))]
    for class_name, class_fields, class_methods in blocks:
        if lang == "js":
            lines.append("class %s {" % class_name)
        else:
            lines.append("public class %s {" % class_name)
        lines.extend(_field_lines(lang, class_fields))
        for method_name, params, body in class_methods:
            sig = _params_sig(lang, params)
            if lang == "js":
                lines.append("  %s(%s) {" % (method_name, sig))
            else:
                lines.append("  public void %s(%s) {" % (method_name, sig))
            for raw in body.strip("\n").splitlines():
                lines.append(("    " + raw) if raw.strip() else "")
            lines.append("  }")
        lines.append("}")
    return "\n".join(lines) + "\n"


def _op(source: str, path: str, kind: str, line_needle: str, token: str,
        *, line_occurrence: int = 0, token_occurrence: int = 0) -> Dict[str, Any]:
    sp = _span(source, line_needle, token, line_occurrence=line_occurrence,
               token_occurrence=token_occurrence)
    op_id = "op:%s:L%d:C%d:%s:1" % (path, sp["line"], sp["col"], kind)
    return {"line": sp["line"], "col": sp["col"], "kind": kind, "op_id": op_id,
            "target_text": token}


def _input_expectation(*, text: str, selector: Dict[str, Any],
                       origin_kinds: Sequence[str] = (),
                       origin_name: Optional[str] = None,
                       origin_text: Optional[str] = None,
                       origin_binding: Optional[str] = None,
                       origin_binding_prefix: Optional[str] = None,
                       origin_line: Optional[int] = None,
                       origin_col: Optional[int] = None,
                       origin_value_kind: Optional[str] = None,
                       origin_value_text: Optional[str] = None,
                       origin_operator: Optional[str] = None,
                       old_value_kind: Optional[str] = None,
                       old_value_text: Optional[str] = None,
                       multi_source: Optional[bool] = None,
                       values: Optional[Sequence[str]] = None,
                       sources: Optional[Sequence[Dict[str, Any]]] = None,
                       sources_exact: bool = False,
                       chain_events: Sequence[Dict[str, Any]] = (),
                       gaps_required: Sequence[str] = (),
                       gaps_any: Sequence[str] = (),
                       forbidden_unique_values: Sequence[str] = (),
                       allowed_unknown_gaps: Sequence[str] = (),
                       allowed_unknown_kinds: Sequence[str] = (),
                       allow_multi: bool = False) -> Dict[str, Any]:
    exp: Dict[str, Any] = {
        "select": dict(selector), "text": text,
        "origin_kinds": list(origin_kinds),
        "origin_name": origin_name, "origin_text": origin_text,
        "origin_binding": origin_binding,
        "origin_binding_prefix": origin_binding_prefix,
        "origin_line": origin_line, "origin_col": origin_col,
        "origin_value_kind": origin_value_kind,
        "origin_value_text": origin_value_text,
        "origin_operator": origin_operator,
        "old_value_kind": old_value_kind, "old_value_text": old_value_text,
        "multi_source": multi_source,
        "values": list(values) if values is not None else None,
        "sources": list(sources) if sources is not None else None,
        "sources_exact": bool(sources_exact),
        "chain_events": _chain(list(chain_events)),
        "gaps_required": list(gaps_required),
        "gaps_any": list(gaps_any),
        "forbidden_unique_values": list(forbidden_unique_values),
        "allowed_unknown_gaps": list(allowed_unknown_gaps),
        "allowed_unknown_kinds": list(allowed_unknown_kinds),
        "allow_multi": bool(allow_multi),
    }
    return exp


def _select_write() -> Dict[str, Any]:
    return {"slot": "value[0]"}


def _select_arg(index: int) -> Dict[str, Any]:
    return {"arg_index": int(index)}


def _target_expectation(text: str, *, binding: Optional[str] = None,
                        gaps_required: Sequence[str] = (),
                        gaps_any: Sequence[str] = ()) -> Dict[str, Any]:
    return {"text": text, "binding": binding, "gaps_required": list(gaps_required),
            "gaps_any": list(gaps_any)}


_PARTIAL_UNKNOWN_GAPS = {
    "flow_facts_unavailable", "uninitialized_or_unknown",
    "flow_metadata_unavailable", "field_not_resolved",
    "escaped_or_unknown", "callback_or_capture_unknown",
}


def _annotate(lang: str, cid: str, group: str, source: str, path: str, entry: str,
              op: Dict[str, Any], mode: str, inputs: Sequence[Dict[str, Any]],
              *, bindings: Sequence[Dict[str, Any]] = (),
              target: Optional[Dict[str, Any]] = None,
              must_not_unique: bool = False, partial_allowed: bool = False,
              forbidden_unique_values: Sequence[str] = (),
              notes: Sequence[str] = (), seeds: Sequence[int] = DEFAULT_SEEDS,
              index_in_group: int = 0) -> Dict[str, Any]:
    family = "%s:%s" % (lang, group)
    family_hash = _stable_hash("family|" + family)
    split = "holdout" if (int(family_hash[:8], 16) % 5) == 0 else "dev"
    seed = list(seeds)[(index_in_group + ANNOTATION_GROUPS.index(group)) % len(seeds)]
    target = target or _target_expectation(op.get("target_text") or "this.outVal")
    bindings = list(bindings)
    forbidden = list(forbidden_unique_values)
    if not forbidden:
        for inp in inputs:
            forbidden.extend(inp.get("forbidden_unique_values") or [])
    expected = {
        "mode": mode,
        "must_not_unique": bool(must_not_unique),
        "partial_allowed": bool(partial_allowed),
        "forbidden_unique_values": forbidden,
        "allowed_unknown_gaps": sorted(_PARTIAL_UNKNOWN_GAPS) if mode == "partial" else [],
        "target": target,
        "inputs": list(inputs),
        "bindings": bindings,
        "notes": list(notes),
    }
    language = LANG_NAMES[lang]
    return {
        "schema": SCHEMA_ANNOTATION,
        "version": 1,
        "id": cid,
        "lang": lang,
        "language": language,
        "group": group,
        "group_label": GROUP_LABELS[group],
        "family": family,
        "path": path,
        "source": source,
        "source_sha256": _sha256_text(source),
        "entry": entry,
        "query": {"api": "query_indexed", "op": "trace", "target": entry,
                  "evidence": True, "limit": 64},
        "op_line": op["line"],
        "op_col": op["col"],
        "kind": op["kind"],
        "op_id": op["op_id"],
        "target_text": op.get("target_text"),
        "mode": mode,
        "must_not_unique": bool(must_not_unique),
        "partial_allowed": bool(partial_allowed),
        "seed": int(seed),
        "split": split,
        "bindings": bindings,
        "expected": expected,
    }


# ---------------------------------------------------------------------------
# Annotation group 1: parameters and defaults
# ---------------------------------------------------------------------------


def _group_params(lang: str, seeds: Sequence[int]) -> List[Dict[str, Any]]:
    js = lang == "js"
    ext = EXTENSIONS[lang]
    sig = (lambda params: "run(%s)" % params) if js else (
        lambda params: "public void Run(%s)" % params)
    out: List[Dict[str, Any]] = []

    def add(i: int, source: str, op_line: str, op_token: str, mode: str,
            inputs: Sequence[Dict[str, Any]], bindings: Sequence[Dict[str, Any]], *,
            target: Optional[Dict[str, Any]] = None, must_not_unique: bool = False,
            forbidden: Sequence[str] = (), notes: Sequence[str] = ()) -> None:
        path = "annotations/%s-p-%02d.%s" % (lang, i, ext)
        entry = "%s::Case.%s" % (path, "run" if js else "Run")
        op = _op(source, path, "write", op_line, op_token)
        out.append(_annotate(lang, "%s-p-%02d" % (lang, i), "params_defaults",
                             source, path, entry, op, mode, inputs,
                             bindings=bindings, target=target,
                             must_not_unique=must_not_unique,
                             forbidden_unique_values=forbidden, notes=notes,
                             seeds=seeds, index_in_group=i - 1))

    # 01: direct parameter
    src = _wrap(lang, "this.outVal = a;", params=[{"name": "a"}])
    b_a = _binding(src, "a", "parameter", sig("a" if js else "int a"), "a")
    add(1, src, "this.outVal = a;", "this.outVal", "exact",
        [_input_expectation(text="a", selector=_select_write(),
                            origin_kinds=["parameter"], origin_name="a",
                            origin_line=b_a["line"], origin_col=b_a["col"],
                            origin_binding_prefix="b:param:", multi_source=False)],
        [b_a])

    # 02: local copy of a parameter
    src = _wrap(lang, "let z = a;\nthis.outVal = z;" if js else "int z = a;\nthis.outVal = z;",
                params=[{"name": "a"}])
    b_a = _binding(src, "a", "parameter", sig("a" if js else "int a"), "a")
    b_z = _binding(src, "z", "local", "z = a;", "z")
    ev_z = _make_event(src, "z", "init", ("let z = a;" if js else "int z = a;"), "z", value="a")
    add(2, src, "this.outVal = z;", "this.outVal", "exact",
        [_input_expectation(text="z", selector=_select_write(),
                            origin_kinds=["parameter"], origin_name="a",
                            origin_line=b_a["line"], origin_col=b_a["col"],
                            origin_binding_prefix="b:param:", multi_source=False,
                            chain_events=[ev_z])],
        [b_z, b_a])

    # 03: a single defaulted parameter must not be folded to its default
    src = _wrap(lang, "this.outVal = a;",
                params=[{"name": "a", "default": "13"}])
    b_a = _binding(src, "a", "parameter",
                   sig("a = 13" if js else "int a = 13"), "a")
    add(3, src, "this.outVal = a;", "this.outVal", "exact",
        [_input_expectation(text="a", selector=_select_write(),
                            origin_kinds=["parameter"], origin_name="a",
                            origin_line=b_a["line"], origin_col=b_a["col"],
                            origin_binding_prefix="b:param:", multi_source=False,
                            forbidden_unique_values=["13"])],
        [b_a], forbidden=["13"],
        notes=["默认参数是调用方可覆盖的 parameter 来源，不得折叠为默认字面量 13"])

    # 04: two defaulted parameters; read the second one
    src = _wrap(lang, "this.outVal = b;",
                params=[{"name": "a", "default": "13"}, {"name": "b", "default": "92"}])
    sig_text = "a = 13, b = 92" if js else "int a = 13, int b = 92"
    b_a = _binding(src, "a", "parameter", sig(sig_text), "a")
    b_b = _binding(src, "b", "parameter", sig(sig_text), "b")
    add(4, src, "this.outVal = b;", "this.outVal", "exact",
        [_input_expectation(text="b", selector=_select_write(),
                            origin_kinds=["parameter"], origin_name="b",
                            origin_line=b_b["line"], origin_col=b_b["col"],
                            origin_binding_prefix="b:param:", multi_source=False,
                            forbidden_unique_values=["13", "92"])],
        [b_a, b_b], forbidden=["13", "92"],
        notes=["绑定必须是参数 b；不得用同名/相邻默认值 13、92 作为唯一来源"])

    # 05: rest / params parameter
    if js:
        src = _wrap(lang, "this.outVal = items;",
                    params=[{"name": "items", "rest": True}])
        b_items = _binding(src, "items", "parameter", sig("...items"), "items")
    else:
        src = _wrap(lang, "this.outVal = items;",
                    fields=[{"name": "outVal", "init": "null", "type": "object"}],
                    params=[{"name": "items", "type": "int[]", "rest": True}])
        b_items = _binding(src, "items", "parameter", sig("params int[] items"), "items")
    add(5, src, "this.outVal = items;", "this.outVal", "exact",
        [_input_expectation(text="items", selector=_select_write(),
                            origin_kinds=["parameter"], origin_name="items",
                            origin_line=b_items["line"], origin_col=b_items["col"],
                            origin_binding_prefix="b:param:", multi_source=False)],
        [b_items])

    # 06: a nested local function with a default parameter must not affect the
    # outer parameter read.
    if js:
        body = "function inner(b = 92) { return b; }\ninner();\nthis.outVal = a;"
    else:
        body = "int Inner(int b = 92) { return b; }\nInner();\nthis.outVal = a;"
    src = _wrap(lang, body, params=[{"name": "a"}])
    b_a = _binding(src, "a", "parameter", sig("a" if js else "int a"), "a")
    add(6, src, "this.outVal = a;", "this.outVal", "exact",
        [_input_expectation(text="a", selector=_select_write(),
                            origin_kinds=["parameter"], origin_name="a",
                            origin_line=b_a["line"], origin_col=b_a["col"],
                            origin_binding_prefix="b:param:", multi_source=False)],
        [b_a], notes=["嵌套局部函数及其默认参数属于另一函数，外层的参数绑定不变"])

    # 07: parameter reassigned unconditionally
    src = _wrap(lang, "a = 92;\nthis.outVal = a;", params=[{"name": "a"}])
    b_a = _binding(src, "a", "parameter", sig("a" if js else "int a"), "a")
    ev = _make_event(src, "a", "assign", "a = 92;", "a", value="92")
    add(7, src, "this.outVal = a;", "this.outVal", "exact",
        [_input_expectation(text="a", selector=_select_write(),
                            origin_kinds=["literal"], origin_text="92",
                            multi_source=False, chain_events=[ev])],
        [b_a], forbidden=["13"],
        notes=["形参被重新赋值后，最后一次写入覆盖入口参数值"])

    # 08: two parameters selected by branches
    src = _wrap(lang, "let z = 13;\nif (flag) {\n    z = a;\n} else {\n    z = b;\n}\nthis.outVal = z;"
                if js else
                "int z = 13;\nif (flag) {\n    z = a;\n} else {\n    z = b;\n}\nthis.outVal = z;",
                params=[{"name": "a"}, {"name": "b"}, {"name": "flag", "type": "bool"}])
    sig_text = "a, b, flag" if js else "int a, int b, bool flag"
    b_a = _binding(src, "a", "parameter", sig(sig_text), "a")
    b_b = _binding(src, "b", "parameter", sig(sig_text), "b")
    b_flag = _binding(src, "flag", "parameter", sig(sig_text), "flag")
    b_z = _binding(src, "z", "local", ("let z = 13;" if js else "int z = 13;"), "z")
    ev_a = _make_event(src, "z", "assign", "z = a;", "z", value="a", conditions=[("flag", True)])
    ev_b = _make_event(src, "z", "assign", "z = b;", "z", value="b", conditions=[("flag", False)])
    add(8, src, "this.outVal = z;", "this.outVal", "multi",
        [_input_expectation(text="z", selector=_select_write(),
                            origin_kinds=["parameter"], origin_binding_prefix="b:param:",
                            multi_source=True, values=["a", "b"],
                            sources=_sources([ev_a, ev_b]), sources_exact=True,
                            chain_events=[ev_b], gaps_required=["multiple_sources"],
                            forbidden_unique_values=["a", "b", "13"])],
        [b_z, b_a, b_b, b_flag], must_not_unique=True,
        forbidden=["a", "b", "13"],
        notes=["两个分支都覆盖赋值；来源为参数 a/b，条件分别为 flag=true/false"])

    # 09: conditional overwrite of a literal with a defaulted parameter
    src = _wrap(lang, "let z = 92;\nif (flag) { z = a; }\nthis.outVal = z;"
                if js else
                "int z = 92;\nif (flag) { z = a; }\nthis.outVal = z;",
                params=[{"name": "flag", "type": "bool"}, {"name": "a", "default": "13"}])
    sig_text = "flag, a = 13" if js else "bool flag, int a = 13"
    b_flag = _binding(src, "flag", "parameter", sig(sig_text), "flag")
    b_a = _binding(src, "a", "parameter", sig(sig_text), "a")
    b_z = _binding(src, "z", "local", ("let z = 92;" if js else "int z = 92;"), "z")
    ev_init = _make_event(src, "z", "init", ("let z = 92;" if js else "int z = 92;"), "z", value="92")
    ev_a = _make_event(src, "z", "assign", "z = a;", "z", value="a", conditions=[("flag", True)])
    add(9, src, "this.outVal = z;", "this.outVal", "multi",
        [_input_expectation(text="z", selector=_select_write(),
                            origin_kinds=["parameter"], origin_binding_prefix="b:param:",
                            multi_source=True, values=["92", "a"],
                            sources=_sources([ev_init, ev_a]), sources_exact=True,
                            chain_events=[ev_a], gaps_required=["multiple_sources"],
                            forbidden_unique_values=["13", "92", "a"])],
        [b_z, b_flag, b_a], must_not_unique=True,
        forbidden=["13", "92", "a"],
        notes=["默认值 13 不可折叠；来源为字面量 92 与参数 a 两条路径"])

    # 10: conditional overwrite of a literal with a defaulted parameter
    src = _wrap(lang, "let z = 13;\nif (flag) { z = a; }\nthis.outVal = z;"
                if js else
                "int z = 13;\nif (flag) { z = a; }\nthis.outVal = z;",
                params=[{"name": "flag", "type": "bool"}, {"name": "a", "default": "13"}])
    sig_text = "flag, a = 13" if js else "bool flag, int a = 13"
    b_flag = _binding(src, "flag", "parameter", sig(sig_text), "flag")
    b_a = _binding(src, "a", "parameter", sig(sig_text), "a")
    b_z = _binding(src, "z", "local", ("let z = 13;" if js else "int z = 13;"), "z")
    ev_init = _make_event(src, "z", "init", ("let z = 13;" if js else "int z = 13;"), "z", value="13")
    ev_a = _make_event(src, "z", "assign", "z = a;", "z", value="a", conditions=[("flag", True)])
    add(10, src, "this.outVal = z;", "this.outVal", "multi",
        [_input_expectation(text="z", selector=_select_write(),
                            origin_kinds=["parameter"], origin_binding_prefix="b:param:",
                            multi_source=True, values=["13", "a"],
                            sources=_sources([ev_init, ev_a]), sources_exact=True,
                            chain_events=[ev_a], gaps_required=["multiple_sources"],
                            forbidden_unique_values=["13", "a"])],
        [b_z, b_flag, b_a], must_not_unique=True,
        forbidden=["13", "a"],
        notes=["初始 13 与条件写入的参数 a 均须保留，不得只报 13"])

    return out


# ---------------------------------------------------------------------------
# Annotation group 2: shadowing and same-name bindings
# ---------------------------------------------------------------------------


def _group_shadow(lang: str, seeds: Sequence[int]) -> List[Dict[str, Any]]:
    js = lang == "js"
    ext = EXTENSIONS[lang]
    out: List[Dict[str, Any]] = []

    def add(i: int, source: str, entry: str, op_line: str, op_token: str, kind: str,
            mode: str, inputs: Sequence[Dict[str, Any]],
            bindings: Sequence[Dict[str, Any]], *, target: Optional[Dict[str, Any]] = None,
            must_not_unique: bool = False, forbidden: Sequence[str] = (),
            notes: Sequence[str] = ()) -> None:
        path = "annotations/%s-s-%02d.%s" % (lang, i, ext)
        if "::" not in entry:
            entry = "%s::%s" % (path, entry)
        op = _op(source, path, kind, op_line, op_token)
        out.append(_annotate(lang, "%s-s-%02d" % (lang, i), "shadow_same_name",
                             source, path, entry, op, mode, inputs,
                             bindings=bindings, target=target,
                             must_not_unique=must_not_unique,
                             forbidden_unique_values=forbidden, notes=notes,
                             seeds=seeds, index_in_group=i - 1))

    if js:
        # 01: block-scoped shadow read inside the block
        src = _wrap(lang, "let x = 13;\n{\n    let x = 92;\n    this.outVal = x;\n}")
        b_inner = _binding(src, "x", "local", "let x = 92;", "x")
        ev = _make_event(src, "x", "init", "let x = 92;", "x", value="92")
        add(1, src, "Case.run", "this.outVal = x;", "this.outVal", "write", "exact",
            [_input_expectation(text="x", selector=_select_write(),
                                origin_kinds=["literal"], origin_text="92",
                                multi_source=False, chain_events=[ev],
                                forbidden_unique_values=["13"])],
            [b_inner], forbidden=["13"],
            notes=["块内 let x 遮蔽外层 x；目标操作必须绑定内层 92"])

        # 02: outer binding after the block ends
        src = _wrap(lang, "let x = 13;\n{\n    let x = 92;\n}\nthis.outVal = x;")
        b_outer = _binding(src, "x", "local", "let x = 13;", "x")
        ev = _make_event(src, "x", "init", "let x = 13;", "x", value="13")
        add(2, src, "Case.run", "this.outVal = x;", "this.outVal", "write", "exact",
            [_input_expectation(text="x", selector=_select_write(),
                                origin_kinds=["literal"], origin_text="13",
                                multi_source=False, chain_events=[ev],
                                forbidden_unique_values=["92"])],
            [b_outer], forbidden=["92"],
            notes=["块结束后内层 x 不可见；外层 x=13 才是唯一来源"])

        # 03: local shadows class field
        src = _wrap(lang, "let x = 92;\nthis.outVal = x;", fields=[{"name": "x", "init": "13"}])
        b_field = _binding(src, "x", "field", "x = 13;", "x")
        b_local = _binding(src, "x", "local", "let x = 92;", "x")
        ev = _make_event(src, "x", "init", "let x = 92;", "x", value="92")
        add(3, src, "Case.run", "this.outVal = x;", "this.outVal", "write", "exact",
            [_input_expectation(text="x", selector=_select_write(),
                                origin_kinds=["literal"], origin_text="92",
                                multi_source=False, chain_events=[ev],
                                forbidden_unique_values=["13"])],
            [b_local, b_field], forbidden=["13"],
            notes=["局部 x 遮蔽同名字段 x=13"])

        # 04: parameter shadows class field
        src = _wrap(lang, "this.outVal = x;", fields=[{"name": "x", "init": "13"}],
                    params=[{"name": "x"}])
        b_field = _binding(src, "x", "field", "x = 13;", "x")
        b_param = _binding(src, "x", "parameter", "run(x)", "x")
        add(4, src, "Case.run", "this.outVal = x;", "this.outVal", "write", "exact",
            [_input_expectation(text="x", selector=_select_write(),
                                origin_kinds=["parameter"], origin_name="x",
                                origin_line=b_param["line"], origin_col=b_param["col"],
                                origin_binding_prefix="b:param:", multi_source=False,
                                forbidden_unique_values=["13"])],
            [b_param, b_field], forbidden=["13"],
            notes=["形参 x 遮蔽字段 x=13；来源必须是 parameter 而非字段初值"])

        # 05: same local name in two methods; only the target method's binding may win
        src = _wrap_methods(lang, [
            ("other", [], "let x = 13;\nthis.otherVal = x;"),
            ("run", [], "let x = 92;\nthis.outVal = x;"),
        ], fields=[{"name": "otherVal", "init": "0"}])
        b_local = _binding(src, "x", "local", "let x = 92;", "x")
        ev = _make_event(src, "x", "init", "let x = 92;", "x", value="92")
        add(5, src, "Case.run", "this.outVal = x;", "this.outVal", "write", "exact",
            [_input_expectation(text="x", selector=_select_write(),
                                origin_kinds=["literal"], origin_text="92",
                                multi_source=False, chain_events=[ev],
                                forbidden_unique_values=["13"])],
            [b_local], forbidden=["13"],
            notes=["同名局部变量出现在两个方法；不得把 other() 的 13 混入 run()"])

        # 06: same field name in two classes; only class B's field may win
        src = _wrap_methods(lang, [], classes=[
            ("A", [{"name": "x", "init": "13"}, {"name": "outVal", "init": "0"},
                   {"name": "otherVal", "init": "0"}],
             [("run", [], "this.x = 13;\nthis.otherVal = this.x;")]),
            ("B", [{"name": "x", "init": "92"}, {"name": "outVal", "init": "0"}],
             [("run", [], "this.x = 92;\nthis.outVal = this.x;")]),
        ])
        b_field = _binding(src, "x", "field", "x = 92;", "x")
        ev = _make_event(src, "x", "field_assign", "this.x = 92;", "this.x", value="92")
        add(6, src, "B.run", "this.outVal = this.x;", "this.outVal", "write", "exact",
            [_input_expectation(text="this.x", selector=_select_write(),
                                origin_kinds=["field"], origin_binding="b:field:this:x",
                                origin_text="this.x", origin_value_kind="literal",
                                origin_value_text="92", multi_source=False,
                                chain_events=[ev], forbidden_unique_values=["13"])],
            [b_field], forbidden=["13"],
            notes=["两个类都有字段 x；目标属主是 B.run，来源只能是 B.x"])

        # 07: unknown receiver with two same-named fields
        src = _wrap_methods(lang, [], classes=[
            ("A", [{"name": "x", "init": "13"}, {"name": "outVal", "init": "0"}], []),
            ("B", [{"name": "x", "init": "92"}, {"name": "outVal", "init": "0"}], []),
            ("Case", [{"name": "outVal", "init": "0"}],
             [("run", [{"name": "obj"}], "this.outVal = obj.x;")]),
        ])
        b_obj = _binding(src, "obj", "parameter", "run(obj)", "obj")
        add(7, src, "Case.run", "this.outVal = obj.x;", "this.outVal", "write", "not_unique",
            [_input_expectation(text="obj.x", selector=_select_write(),
                                origin_kinds=["unknown", "field"],
                                multi_source=None, values=["13", "92"],
                                gaps_any=["uninitialized_or_unknown", "multiple_sources",
                                          "receiver_type_unknown"],
                                forbidden_unique_values=["13", "92"],
                                allowed_unknown_gaps=["uninitialized_or_unknown",
                                                      "multiple_sources"],
                                allowed_unknown_kinds=["unknown", "field"])],
            [b_obj], must_not_unique=True, forbidden=["13", "92"],
            notes=["接收者类型未知且存在两个同名 x 字段；不得报出唯一 13 或 92"])

        # 08: unknown receiver calling two same-named methods
        src = _wrap_methods(lang, [], classes=[
            ("A", [{"name": "outVal", "init": "0"}],
             [("get", [], "return 13;")]),
            ("B", [{"name": "outVal", "init": "0"}],
             [("get", [], "return 92;")]),
            ("Case", [{"name": "outVal", "init": "0"}],
             [("run", [{"name": "obj"}], "obj.get();\nthis.outVal = 1;")]),
        ])
        b_obj = _binding(src, "obj", "parameter", "run(obj)", "obj")
        add(8, src, "Case.run", "obj.get();", "obj.get", "call", "exact", [],
            [b_obj], target=_target_expectation(
                "obj.get", binding="unresolved",
                gaps_required=["call_target_unresolved"]),
            must_not_unique=True, forbidden=["A.get", "B.get"],
            notes=["同名方法 A.get/B.get 在未知接收者上不得解析成唯一候选"])

        # 09: parameter and field share a name; this.x is not the parameter
        src = _wrap(lang, "this.outVal = this.x;", fields=[{"name": "x", "init": "13"}],
                    params=[{"name": "x"}])
        b_field = _binding(src, "x", "field", "x = 13;", "x")
        b_param = _binding(src, "x", "parameter", "run(x)", "x")
        add(9, src, "Case.run", "this.outVal = this.x;", "this.outVal", "write", "not_unique",
            [_input_expectation(text="this.x", selector=_select_write(),
                                origin_kinds=["field", "unknown"], multi_source=None,
                                values=["13"],
                                gaps_any=["field_entry_value_unknown", "escaped_or_unknown",
                                          "multiple_sources", "uninitialized_or_unknown"],
                                forbidden_unique_values=["13", "x"],
                                allowed_unknown_gaps=["field_entry_value_unknown",
                                                      "escaped_or_unknown",
                                                      "uninitialized_or_unknown"],
                                allowed_unknown_kinds=["field", "unknown"])],
            [b_param, b_field], must_not_unique=True, forbidden=["13", "x"],
            notes=["this.x 是字段入口值，不能把形参 x 或字段初值 13 当作确定值"])

        # 10: sibling method writes the same-named field
        src = _wrap_methods(lang, [
            ("other", [], "this.x = 92;"),
            ("run", [], "this.outVal = this.x;"),
        ], fields=[{"name": "x", "init": "13"}])
        b_field = _binding(src, "x", "field", "x = 13;", "x")
        add(10, src, "Case.run", "this.outVal = this.x;", "this.outVal", "write", "not_unique",
            [_input_expectation(text="this.x", selector=_select_write(),
                                origin_kinds=["field", "unknown"], multi_source=None,
                                values=["13", "92"],
                                gaps_any=["field_entry_value_unknown", "escaped_or_unknown",
                                          "multiple_sources", "uninitialized_or_unknown"],
                                forbidden_unique_values=["13", "92"],
                                allowed_unknown_gaps=["field_entry_value_unknown",
                                                      "escaped_or_unknown",
                                                      "uninitialized_or_unknown"],
                                allowed_unknown_kinds=["field", "unknown"])],
            [b_field], must_not_unique=True, forbidden=["13", "92"],
            notes=["兄弟方法改写字段不代表当前方法入口的值；不得报唯一 13 或 92"])

    else:
        # 01: local shadows class field
        src = _wrap(lang, "int x = 92;\nthis.outVal = x;", fields=[{"name": "x", "init": "13"}])
        b_field = _binding(src, "x", "field", "x = 13;", "x")
        b_local = _binding(src, "x", "local", "int x = 92;", "x")
        ev = _make_event(src, "x", "init", "int x = 92;", "x", value="92")
        add(1, src, "Case.Run", "this.outVal = x;", "this.outVal", "write", "exact",
            [_input_expectation(text="x", selector=_select_write(),
                                origin_kinds=["literal"], origin_text="92",
                                multi_source=False, chain_events=[ev],
                                forbidden_unique_values=["13"])],
            [b_local, b_field], forbidden=["13"],
            notes=["C# 局部 x 遮蔽同名字段 x=13"])

        # 02: sibling blocks each declare x; target is the second block
        src = _wrap(lang,
                    "{\n    int x = 13;\n    this.otherVal = x;\n}\n"
                    "{\n    int x = 92;\n    this.outVal = x;\n}",
                    fields=[{"name": "otherVal", "init": "0"}])
        b_local = _binding(src, "x", "local", "int x = 92;", "x")
        ev = _make_event(src, "x", "init", "int x = 92;", "x", value="92")
        add(2, src, "Case.Run", "this.outVal = x;", "this.outVal", "write", "exact",
            [_input_expectation(text="x", selector=_select_write(),
                                origin_kinds=["literal"], origin_text="92",
                                multi_source=False, chain_events=[ev],
                                forbidden_unique_values=["13"])],
            [b_local], forbidden=["13"],
            notes=["两个兄弟块各自声明 x；第二个块中的 x=92 才是目标绑定"])

        # 03: parameter shadows class field
        src = _wrap(lang, "this.outVal = x;", fields=[{"name": "x", "init": "13"}],
                    params=[{"name": "x", "type": "int"}])
        b_field = _binding(src, "x", "field", "x = 13;", "x")
        b_param = _binding(src, "x", "parameter", "public void Run(int x)", "x")
        add(3, src, "Case.Run", "this.outVal = x;", "this.outVal", "write", "exact",
            [_input_expectation(text="x", selector=_select_write(),
                                origin_kinds=["parameter"], origin_name="x",
                                origin_line=b_param["line"], origin_col=b_param["col"],
                                origin_binding_prefix="b:param:", multi_source=False,
                                forbidden_unique_values=["13"])],
            [b_param, b_field], forbidden=["13"],
            notes=["形参 x 遮蔽字段 x=13；来源必须是 parameter"])

        # 04: same local name in two methods
        src = _wrap_methods(lang, [
            ("Other", [], "int x = 13;\nthis.otherVal = x;"),
            ("Run", [], "int x = 92;\nthis.outVal = x;"),
        ], fields=[{"name": "otherVal", "init": "0"}])
        b_local = _binding(src, "x", "local", "int x = 92;", "x")
        ev = _make_event(src, "x", "init", "int x = 92;", "x", value="92")
        add(4, src, "Case.Run", "this.outVal = x;", "this.outVal", "write", "exact",
            [_input_expectation(text="x", selector=_select_write(),
                                origin_kinds=["literal"], origin_text="92",
                                multi_source=False, chain_events=[ev],
                                forbidden_unique_values=["13"])],
            [b_local], forbidden=["13"],
            notes=["同名局部变量在两个方法；不得混入 Other() 的 13"])

        # 05: same field name in two classes
        src = _wrap_methods(lang, [], classes=[
            ("A", [{"name": "x", "init": "13"}, {"name": "outVal", "init": "0"},
                   {"name": "otherVal", "init": "0"}],
             [("Run", [], "this.x = 13;\nthis.otherVal = this.x;")]),
            ("B", [{"name": "x", "init": "92"}, {"name": "outVal", "init": "0"}],
             [("Run", [], "this.x = 92;\nthis.outVal = this.x;")]),
        ])
        b_field = _binding(src, "x", "field", "x = 92;", "x")
        ev = _make_event(src, "x", "field_assign", "this.x = 92;", "this.x", value="92")
        add(5, src, "B.Run", "this.outVal = this.x;", "this.outVal", "write", "exact",
            [_input_expectation(text="this.x", selector=_select_write(),
                                origin_kinds=["field"], origin_binding="b:field:this:x",
                                origin_text="this.x", origin_value_kind="literal",
                                origin_value_text="92", multi_source=False,
                                chain_events=[ev], forbidden_unique_values=["13"])],
            [b_field], forbidden=["13"],
            notes=["两个类都有字段 x；目标属主 B.Run 只能读取 B.x"])

        # 06: nested block local shadows field
        src = _wrap(lang,
                    "{\n    int x = 92;\n    this.otherVal = x;\n}\n"
                    "this.outVal = this.otherVal;",
                    fields=[{"name": "x", "init": "13"}, {"name": "otherVal", "init": "0"}])
        b_field = _binding(src, "x", "field", "x = 13;", "x")
        b_local = _binding(src, "x", "local", "int x = 92;", "x")
        ev = _make_event(src, "x", "init", "int x = 92;", "x", value="92")
        add(6, src, "Case.Run", "this.otherVal = x;", "this.otherVal", "write", "exact",
            [_input_expectation(text="x", selector=_select_write(),
                                origin_kinds=["literal"], origin_text="92",
                                multi_source=False, chain_events=[ev],
                                forbidden_unique_values=["13"])],
            [b_local, b_field], forbidden=["13"],
            notes=["嵌套块中的局部 x 遮蔽字段 x=13；目标写 otherVal"])

        # 07: unknown receiver with two same-named fields
        src = _wrap_methods(lang, [], classes=[
            ("A", [{"name": "x", "init": "13"}, {"name": "outVal", "init": "0"}], []),
            ("B", [{"name": "x", "init": "92"}, {"name": "outVal", "init": "0"}], []),
            ("Case", [{"name": "outVal", "init": "0"}],
             [("Run", [{"name": "obj", "type": "object"}], "this.outVal = obj.x;")]),
        ])
        b_obj = _binding(src, "obj", "parameter", "public void Run(object obj)", "obj")
        add(7, src, "Case.Run", "this.outVal = obj.x;", "this.outVal", "write", "not_unique",
            [_input_expectation(text="obj.x", selector=_select_write(),
                                origin_kinds=["unknown", "field"], multi_source=None,
                                values=["13", "92"],
                                gaps_any=["uninitialized_or_unknown", "multiple_sources",
                                          "receiver_type_unknown"],
                                forbidden_unique_values=["13", "92"],
                                allowed_unknown_gaps=["uninitialized_or_unknown",
                                                      "multiple_sources"],
                                allowed_unknown_kinds=["unknown", "field"])],
            [b_obj], must_not_unique=True, forbidden=["13", "92"],
            notes=["object 接收者类型不足；同名 x 字段不得给出唯一来源"])

        # 08: unknown receiver calling two same-named methods
        src = _wrap_methods(lang, [], classes=[
            ("A", [{"name": "outVal", "init": "0"}],
             [("Get", [], "return 13;")]),
            ("B", [{"name": "outVal", "init": "0"}],
             [("Get", [], "return 92;")]),
            ("Case", [{"name": "outVal", "init": "0"}],
             [("Run", [{"name": "obj", "type": "object"}],
               "obj.Get();\nthis.outVal = 1;")]),
        ])
        b_obj = _binding(src, "obj", "parameter", "public void Run(object obj)", "obj")
        add(8, src, "Case.Run", "obj.Get();", "obj.Get", "call", "exact", [],
            [b_obj], target=_target_expectation(
                "obj.Get", binding="unresolved",
                gaps_required=["call_target_unresolved"]),
            must_not_unique=True, forbidden=["A.Get", "B.Get"],
            notes=["object 接收者上的同名方法 A.Get/B.Get 必须保持未解析"])

        # 09: parameter and field share a name; this.x is not the parameter
        src = _wrap(lang, "this.outVal = this.x;", fields=[{"name": "x", "init": "13"}],
                    params=[{"name": "x", "type": "int"}])
        b_field = _binding(src, "x", "field", "x = 13;", "x")
        b_param = _binding(src, "x", "parameter", "public void Run(int x)", "x")
        add(9, src, "Case.Run", "this.outVal = this.x;", "this.outVal", "write", "not_unique",
            [_input_expectation(text="this.x", selector=_select_write(),
                                origin_kinds=["field", "unknown"], multi_source=None,
                                values=["13"],
                                gaps_any=["field_entry_value_unknown", "escaped_or_unknown",
                                          "multiple_sources", "uninitialized_or_unknown"],
                                forbidden_unique_values=["13", "x"],
                                allowed_unknown_gaps=["field_entry_value_unknown",
                                                      "escaped_or_unknown",
                                                      "uninitialized_or_unknown"],
                                allowed_unknown_kinds=["field", "unknown"])],
            [b_param, b_field], must_not_unique=True, forbidden=["13", "x"],
            notes=["this.x 是字段入口值，不得混用形参 x 或初值 13"])

        # 10: sibling method writes the same-named field
        src = _wrap_methods(lang, [
            ("Other", [], "this.x = 92;"),
            ("Run", [], "this.outVal = this.x;"),
        ], fields=[{"name": "x", "init": "13"}])
        b_field = _binding(src, "x", "field", "x = 13;", "x")
        add(10, src, "Case.Run", "this.outVal = this.x;", "this.outVal", "write", "not_unique",
            [_input_expectation(text="this.x", selector=_select_write(),
                                origin_kinds=["field", "unknown"], multi_source=None,
                                values=["13", "92"],
                                gaps_any=["field_entry_value_unknown", "escaped_or_unknown",
                                          "multiple_sources", "uninitialized_or_unknown"],
                                forbidden_unique_values=["13", "92"],
                                allowed_unknown_gaps=["field_entry_value_unknown",
                                                      "escaped_or_unknown",
                                                      "uninitialized_or_unknown"],
                                allowed_unknown_kinds=["field", "unknown"])],
            [b_field], must_not_unique=True, forbidden=["13", "92"],
            notes=["兄弟方法写字段不改变当前方法入口未知的事实"])

    return out


# ---------------------------------------------------------------------------
# Annotation group 3: fields and multiple sources
# ---------------------------------------------------------------------------


def _group_fields(lang: str, seeds: Sequence[int]) -> List[Dict[str, Any]]:
    js = lang == "js"
    ext = EXTENSIONS[lang]
    out: List[Dict[str, Any]] = []

    def add(i: int, source: str, entry: str, op_line: str, op_token: str,
            mode: str, inputs: Sequence[Dict[str, Any]],
            bindings: Sequence[Dict[str, Any]], *, target: Optional[Dict[str, Any]] = None,
            must_not_unique: bool = False, forbidden: Sequence[str] = (),
            notes: Sequence[str] = ()) -> None:
        path = "annotations/%s-f-%02d.%s" % (lang, i, ext)
        if "::" not in entry:
            entry = "%s::%s" % (path, entry)
        op = _op(source, path, "write", op_line, op_token)
        out.append(_annotate(lang, "%s-f-%02d" % (lang, i), "fields_multi_source",
                             source, path, entry, op, mode, inputs,
                             bindings=bindings, target=target,
                             must_not_unique=must_not_unique,
                             forbidden_unique_values=forbidden, notes=notes,
                             seeds=seeds, index_in_group=i - 1))

    # 01: field assigned and read in the same method
    src = _wrap(lang, "this.state = 92;\nthis.outVal = this.state;",
                fields=[{"name": "state", "init": "17"}])
    b_field = _binding(src, "state", "field", "state = 17;", "state")
    ev = _make_event(src, "state", "field_assign", "this.state = 92;", "this.state", value="92")
    add(1, src, "Case.%s" % ("run" if js else "Run"), "this.outVal = this.state;",
        "this.outVal", "exact",
        [_input_expectation(text="this.state", selector=_select_write(),
                            origin_kinds=["field"], origin_binding="b:field:this:state",
                            origin_text="this.state", origin_value_kind="literal",
                            origin_value_text="92", multi_source=False,
                            chain_events=[ev], forbidden_unique_values=["17"])],
        [b_field], forbidden=["17"],
        notes=["同方法内字段写入 92 覆盖初始化 17；唯一来源应为字段赋值事件"])

    # 02: field initializer only; method-entry value is not the initializer
    src = _wrap(lang, "this.outVal = this.state;", fields=[{"name": "state", "init": "17"}])
    b_field = _binding(src, "state", "field", "state = 17;", "state")
    add(2, src, "Case.%s" % ("run" if js else "Run"), "this.outVal = this.state;",
        "this.outVal", "not_unique",
        [_input_expectation(text="this.state", selector=_select_write(),
                            origin_kinds=["field", "unknown"], multi_source=None,
                            values=["17"],
                            gaps_any=["field_entry_value_unknown", "escaped_or_unknown",
                                      "multiple_sources", "uninitialized_or_unknown"],
                            forbidden_unique_values=["17"],
                            allowed_unknown_gaps=["field_entry_value_unknown",
                                                  "escaped_or_unknown",
                                                  "uninitialized_or_unknown"],
                            allowed_unknown_kinds=["field", "unknown"])],
        [b_field], must_not_unique=True, forbidden=["17"],
        notes=["字段初值 17 不是方法入口值；必须带 field_entry_value_unknown 或等价缺口"])

    # 03: sibling method writes the field
    src = _wrap_methods(lang, [
        ("other" if js else "Other", [], "this.state = 92;"),
        ("run" if js else "Run", [], "this.outVal = this.state;"),
    ], fields=[{"name": "state", "init": "17"}])
    b_field = _binding(src, "state", "field", "state = 17;", "state")
    add(3, src, "Case.%s" % ("run" if js else "Run"), "this.outVal = this.state;",
        "this.outVal", "not_unique",
        [_input_expectation(text="this.state", selector=_select_write(),
                            origin_kinds=["field", "unknown"], multi_source=None,
                            values=["17", "92"],
                            gaps_any=["field_entry_value_unknown", "escaped_or_unknown",
                                      "multiple_sources", "uninitialized_or_unknown"],
                            forbidden_unique_values=["17", "92"],
                            allowed_unknown_gaps=["field_entry_value_unknown",
                                                  "escaped_or_unknown",
                                                  "uninitialized_or_unknown"],
                            allowed_unknown_kinds=["field", "unknown"])],
        [b_field], must_not_unique=True, forbidden=["17", "92"],
        notes=["兄弟方法写字段 92 不代表 run 入口就是 92；入口仍是未知/多来源"])

    # 04: explicit field write plus guarded field write
    src = _wrap(lang,
                "this.state = 17;\nif (flag) { this.state = 92; }\nthis.outVal = this.state;",
                fields=[{"name": "state", "init": "17"}],
                params=[{"name": "flag", "type": "bool"}])
    b_field = _binding(src, "state", "field", "state = 17;", "state")
    b_flag = _binding(src, "flag", "parameter",
                      "run(flag)" if js else "public void Run(bool flag)", "flag")
    ev1 = _make_event(src, "state", "field_assign", "this.state = 17;", "this.state", value="17")
    ev2 = _make_event(src, "state", "field_assign", "this.state = 92;", "this.state",
                      value="92", conditions=[("flag", True)])
    add(4, src, "Case.%s" % ("run" if js else "Run"), "this.outVal = this.state;",
        "this.outVal", "multi",
        [_input_expectation(text="this.state", selector=_select_write(),
                            origin_kinds=["field"], origin_binding="b:field:this:state",
                            origin_text="this.state", multi_source=True,
                            values=["17", "92"], sources=_sources([ev1, ev2]),
                            sources_exact=True, chain_events=[ev2],
                            gaps_required=["multiple_sources"],
                            forbidden_unique_values=["17", "92"])],
        [b_field, b_flag], must_not_unique=True, forbidden=["17", "92"],
        notes=["字段两条写入：无条件 17 与 flag=true 时的 92；须保留条件化多来源"])

    # 05: field provenance across an alias (JS) / if-else field branches (C#)
    if js:
        body = ("this.state = 17;\nlet alias = this;\nalias.state = 92;\n"
                "this.outVal = this.state;")
        src = _wrap(lang, body, fields=[{"name": "state", "init": "17"}])
        b_field = _binding(src, "state", "field", "state = 17;", "state")
        add(5, src, "Case.run", "this.outVal = this.state;", "this.outVal", "not_unique",
            [_input_expectation(text="this.state", selector=_select_write(),
                                origin_kinds=["unknown", "field"], multi_source=None,
                                values=["17", "92"],
                                gaps_any=["escaped_or_unknown", "multiple_sources",
                                          "uninitialized_or_unknown"],
                                forbidden_unique_values=["17", "92"],
                                allowed_unknown_gaps=["escaped_or_unknown",
                                                      "uninitialized_or_unknown"],
                                allowed_unknown_kinds=["unknown", "field"])],
            [b_field], must_not_unique=True, forbidden=["17", "92"],
            notes=["this 别名写入会逃逸字段归属；不得报唯一 17 或 92"])
    else:
        src = _wrap(lang,
                    "if (flag) {\n    this.state = 92;\n} else {\n    this.state = 88;\n}\n"
                    "this.outVal = this.state;",
                    fields=[{"name": "state", "init": "17"}],
                    params=[{"name": "flag", "type": "bool"}])
        b_field = _binding(src, "state", "field", "state = 17;", "state")
        b_flag = _binding(src, "flag", "parameter", "public void Run(bool flag)", "flag")
        ev_92 = _make_event(src, "state", "field_assign", "this.state = 92;", "this.state",
                            value="92", conditions=[("flag", True)])
        ev_88 = _make_event(src, "state", "field_assign", "this.state = 88;", "this.state",
                            value="88", conditions=[("flag", False)])
        add(5, src, "Case.Run", "this.outVal = this.state;", "this.outVal", "multi",
            [_input_expectation(text="this.state", selector=_select_write(),
                                origin_kinds=["field"], origin_binding="b:field:this:state",
                                origin_text="this.state", multi_source=True,
                                values=["92", "88"], sources=_sources([ev_92, ev_88]),
                                sources_exact=True, chain_events=[ev_88],
                                gaps_required=["multiple_sources"],
                                forbidden_unique_values=["17", "88", "92"])],
            [b_field, b_flag], must_not_unique=True, forbidden=["17", "88", "92"],
            notes=["if/else 两个分支覆盖字段写入；来源为 92 与 88 两条带条件事件"])

    # 06: unknown external method call escapes all fields
    src = _wrap(lang,
                "this.state = 17;\nthis.state = 92;\n%s\nthis.outVal = this.state;"
                % ("this.foreign();" if js else "this.Foreign();"),
                fields=[{"name": "state", "init": "17"}])
    b_field = _binding(src, "state", "field", "state = 17;", "state")
    add(6, src, "Case.%s" % ("run" if js else "Run"), "this.outVal = this.state;",
        "this.outVal", "not_unique",
        [_input_expectation(text="this.state", selector=_select_write(),
                            origin_kinds=["unknown", "field"], multi_source=None,
                            values=["17", "92"],
                            gaps_any=["escaped_or_unknown", "multiple_sources",
                                      "uninitialized_or_unknown"],
                            forbidden_unique_values=["92", "17"],
                            allowed_unknown_gaps=["escaped_or_unknown",
                                                  "uninitialized_or_unknown"],
                            allowed_unknown_kinds=["unknown", "field"])],
        [b_field], must_not_unique=True, forbidden=["17", "92"],
        notes=["未知外部方法调用可使字段变化；不能假定 92 仍是确定值"])

    # 07: two fields; the RHS names the left one
    src = _wrap(lang,
                "this.left = 13;\nthis.right = 92;\nthis.outVal = this.left;",
                fields=[{"name": "left", "init": "13"}, {"name": "right", "init": "92"}])
    b_left = _binding(src, "left", "field", "left = 13;", "left")
    b_right = _binding(src, "right", "field", "right = 92;", "right")
    ev = _make_event(src, "left", "field_assign", "this.left = 13;", "this.left", value="13")
    add(7, src, "Case.%s" % ("run" if js else "Run"), "this.outVal = this.left;",
        "this.outVal", "exact",
        [_input_expectation(text="this.left", selector=_select_write(),
                            origin_kinds=["field"], origin_binding="b:field:this:left",
                            origin_text="this.left", origin_value_kind="literal",
                            origin_value_text="13", multi_source=False,
                            chain_events=[ev], forbidden_unique_values=["92"])],
        [b_left, b_right], forbidden=["92"],
        notes=["同值但不同名字段 right=92 不得混入 left=13 的来源"])

    # 08: if/else covers both branches with 92 and 88
    src = _wrap(lang,
                "let z = 13;\nif (ok) {\n    z = 92;\n} else {\n    z = 88;\n}\nthis.outVal = z;"
                if js else
                "int z = 13;\nif (ok) {\n    z = 92;\n} else {\n    z = 88;\n}\nthis.outVal = z;",
                params=[{"name": "ok", "type": "bool"}])
    b_z = _binding(src, "z", "local", "z = 13;", "z")
    b_ok = _binding(src, "ok", "parameter",
                    "run(ok)" if js else "public void Run(bool ok)", "ok")
    ev_92 = _make_event(src, "z", "assign", "z = 92;", "z", value="92",
                        conditions=[("ok", True)])
    ev_88 = _make_event(src, "z", "assign", "z = 88;", "z", value="88",
                        conditions=[("ok", False)])
    add(8, src, "Case.%s" % ("run" if js else "Run"), "this.outVal = z;", "this.outVal",
        "multi",
        [_input_expectation(text="z", selector=_select_write(), origin_kinds=["literal"],
                            multi_source=True, values=["92", "88"],
                            sources=_sources([ev_92, ev_88]), sources_exact=True,
                            chain_events=[ev_88], gaps_required=["multiple_sources"],
                            forbidden_unique_values=["13", "88", "92"])],
        [b_z, b_ok], must_not_unique=True, forbidden=["13", "88", "92"],
        notes=["if/else 两分支覆盖初始化；来源必须是 92 与 88 两条带条件事件"])

    # 09: conditional overwrite keeps initializer as second source
    src = _wrap(lang,
                "let z = 13;\nif (ok) { z = 92; }\nthis.outVal = z;"
                if js else
                "int z = 13;\nif (ok) { z = 92; }\nthis.outVal = z;",
                params=[{"name": "ok", "type": "bool"}])
    b_z = _binding(src, "z", "local", "z = 13;", "z")
    b_ok = _binding(src, "ok", "parameter",
                    "run(ok)" if js else "public void Run(bool ok)", "ok")
    ev_init = _make_event(src, "z", "init", "z = 13;", "z", value="13")
    ev_92 = _make_event(src, "z", "assign", "z = 92;", "z", value="92",
                        conditions=[("ok", True)])
    add(9, src, "Case.%s" % ("run" if js else "Run"), "this.outVal = z;", "this.outVal",
        "multi",
        [_input_expectation(text="z", selector=_select_write(), origin_kinds=["literal"],
                            multi_source=True, values=["13", "92"],
                            sources=_sources([ev_init, ev_92]), sources_exact=True,
                            chain_events=[ev_92], gaps_required=["multiple_sources"],
                            forbidden_unique_values=["13", "92"])],
        [b_z, b_ok], must_not_unique=True, forbidden=["13", "92"],
        notes=["初始化 13 与条件写入 92 都要保留；单报 92 错误"])

    # 10: update operator (z++ -> update origin with old value 13)
    src = _wrap(lang, "let z = 13;\nz++;\nthis.outVal = z;" if js else
                "int z = 13;\nz++;\nthis.outVal = z;")
    b_z = _binding(src, "z", "local", "z = 13;", "z")
    ev_up = _make_event(src, "z", "update", "z++;", "z", value="")
    add(10, src, "Case.%s" % ("run" if js else "Run"), "this.outVal = z;", "this.outVal",
        "exact",
        [_input_expectation(text="z", selector=_select_write(),
                            origin_kinds=["update"], origin_text="z++",
                            origin_operator="++", old_value_kind="literal",
                            old_value_text="13", multi_source=False,
                            chain_events=[ev_up], forbidden_unique_values=["13"])],
        [b_z], forbidden=["13"],
        notes=["z++ 的来源是 update(old=13, ++)，最终值不得仍报成 13"])

    return out


# ---------------------------------------------------------------------------
# Annotation group 4: short-circuit and loops
# ---------------------------------------------------------------------------


def _group_short_loops(lang: str, seeds: Sequence[int]) -> List[Dict[str, Any]]:
    js = lang == "js"
    ext = EXTENSIONS[lang]
    out: List[Dict[str, Any]] = []

    def add(i: int, source: str, op_line: str, op_token: str, mode: str,
            inputs: Sequence[Dict[str, Any]], bindings: Sequence[Dict[str, Any]], *,
            target: Optional[Dict[str, Any]] = None,
            must_not_unique: bool = False, forbidden: Sequence[str] = (),
            notes: Sequence[str] = ()) -> None:
        path = "annotations/%s-l-%02d.%s" % (lang, i, ext)
        entry = "%s::Case.%s" % (path, "run" if js else "Run")
        op = _op(source, path, "write", op_line, op_token)
        out.append(_annotate(lang, "%s-l-%02d" % (lang, i), "short_circuit_loops",
                             source, path, entry, op, mode, inputs,
                             bindings=bindings, target=target,
                             must_not_unique=must_not_unique,
                             forbidden_unique_values=forbidden, notes=notes,
                             seeds=seeds, index_in_group=i - 1))

    # 01: same guard implies the conditional write
    src = _wrap(lang,
                "let z = 13;\nif (ok) { z = 92; }\nif (ok) { this.outVal = z; }"
                if js else
                "int z = 13;\nif (ok) { z = 92; }\nif (ok) { this.outVal = z; }",
                params=[{"name": "ok", "type": "bool"}])
    b_z = _binding(src, "z", "local", "z = 13;", "z")
    b_ok = _binding(src, "ok", "parameter",
                    "run(ok)" if js else "public void Run(bool ok)", "ok")
    ev = _make_event(src, "z", "assign", "z = 92;", "z", value="92",
                     conditions=[("ok", True)])
    add(1, src, "if (ok) { this.outVal = z; }", "this.outVal", "exact",
        [_input_expectation(text="z", selector=_select_write(),
                            origin_kinds=["literal"], origin_text="92",
                            multi_source=False, chain_events=[ev],
                            forbidden_unique_values=["13"])],
        [b_z, b_ok], forbidden=["13"],
        notes=["读操作位于相同条件 ok 下，条件写入 92 支配该读；唯一来源 92"])

    # 02: incompatible polarity leaves only the initializer
    src = _wrap(lang,
                "let z = 13;\nif (!ok) { z = 92; }\nif (ok) { this.outVal = z; }"
                if js else
                "int z = 13;\nif (!ok) { z = 92; }\nif (ok) { this.outVal = z; }",
                params=[{"name": "ok", "type": "bool"}])
    b_z = _binding(src, "z", "local", "z = 13;", "z")
    b_ok = _binding(src, "ok", "parameter",
                    "run(ok)" if js else "public void Run(bool ok)", "ok")
    ev_init = _make_event(src, "z", "init", "z = 13;", "z", value="13")
    add(2, src, "if (ok) { this.outVal = z; }", "this.outVal", "exact",
        [_input_expectation(text="z", selector=_select_write(),
                            origin_kinds=["literal"], origin_text="13",
                            multi_source=False, chain_events=[ev_init],
                            forbidden_unique_values=["92"])],
        [b_z, b_ok], forbidden=["92"],
        notes=["!ok 写入与 ok 读取冲突；唯一来源只能是初始 13"])

    # 03: early return makes the conditional write unreachable afterwards
    src = _wrap(lang,
                "let z = 13;\nif (ok) { z = 92; return; }\nthis.outVal = z;"
                if js else
                "int z = 13;\nif (ok) { z = 92; return; }\nthis.outVal = z;",
                params=[{"name": "ok", "type": "bool"}])
    b_z = _binding(src, "z", "local", "z = 13;", "z")
    b_ok = _binding(src, "ok", "parameter",
                    "run(ok)" if js else "public void Run(bool ok)", "ok")
    ev_init = _make_event(src, "z", "init", "z = 13;", "z", value="13")
    add(3, src, "this.outVal = z;", "this.outVal", "exact",
        [_input_expectation(text="z", selector=_select_write(),
                            origin_kinds=["literal"], origin_text="13",
                            multi_source=False, chain_events=[ev_init],
                            forbidden_unique_values=["92"])],
        [b_z, b_ok], forbidden=["92"],
        notes=["ok 分支提前 return；随后读取只能得到 13"])

    # 04: same conjunction implies the conditional write
    src = _wrap(lang,
                "let z = 13;\nif (ok) {\n    if (ready) {\n        z = 92;\n    }\n}\n"
                "if (ok) {\n    if (ready) {\n        this.outVal = z;\n    }\n}"
                if js else
                "int z = 13;\nif (ok) {\n    if (ready) {\n        z = 92;\n    }\n}\n"
                "if (ok) {\n    if (ready) {\n        this.outVal = z;\n    }\n}",
                params=[{"name": "ok", "type": "bool"}, {"name": "ready", "type": "bool"}])
    b_z = _binding(src, "z", "local", "z = 13;", "z")
    b_ok = _binding(src, "ok", "parameter",
                    "run(ok, ready)" if js else "public void Run(bool ok, bool ready)", "ok")
    b_ready = _binding(src, "ready", "parameter",
                       "run(ok, ready)" if js else "public void Run(bool ok, bool ready)", "ready")
    ev = _make_event(src, "z", "assign", "z = 92;", "z", value="92",
                     conditions=[("ok", True), ("ready", True)])
    add(4, src, "this.outVal = z;", "this.outVal", "exact",
        [_input_expectation(text="z", selector=_select_write(),
                            origin_kinds=["literal"], origin_text="92",
                            multi_source=False, chain_events=[ev],
                            forbidden_unique_values=["13"])],
        [b_z, b_ok, b_ready], forbidden=["13"],
        notes=["同构嵌套条件支配读操作；来源为 92"])

    # 05: && RHS conditional write is only a maybe-source
    src = _wrap(lang,
                "let z = 13;\nlet changed = ok && ((z = 92) > 0);\nthis.outVal = z;"
                if js else
                "int z = 13;\nbool changed = ok && ((z = 92) > 0);\nthis.outVal = z;",
                params=[{"name": "ok", "type": "bool"}])
    b_z = _binding(src, "z", "local", "z = 13;", "z")
    b_ok = _binding(src, "ok", "parameter",
                    "run(ok)" if js else "public void Run(bool ok)", "ok")
    b_changed = _binding(src, "changed", "local",
                         "let changed = ok && ((z = 92) > 0);" if js
                         else "bool changed = ok && ((z = 92) > 0);", "changed")
    ev_init = _make_event(src, "z", "init", "z = 13;", "z", value="13")
    ev_and = _make_event(src, "z", "assign", "ok && ((z = 92) > 0);", "z", value="92",
                         conditions=[("ok", True)])
    add(5, src, "this.outVal = z;", "this.outVal", "multi",
        [_input_expectation(text="z", selector=_select_write(), origin_kinds=["literal"],
                            multi_source=True, values=["13", "92"],
                            sources=_sources([ev_init, ev_and]), sources_exact=True,
                            chain_events=[ev_and], gaps_required=["multiple_sources"],
                            forbidden_unique_values=["13", "92"])],
        [b_z, b_ok, b_changed], must_not_unique=True, forbidden=["13", "92"],
        notes=["&& 右侧写入只在 ok 为真时发生；必须保留 13 与 92 两来源"])

    # 06: || RHS conditional write is only a maybe-source
    src = _wrap(lang,
                "let z = 13;\nlet changed = ok || ((z = 92) > 0);\nthis.outVal = z;"
                if js else
                "int z = 13;\nbool changed = ok || ((z = 92) > 0);\nthis.outVal = z;",
                params=[{"name": "ok", "type": "bool"}])
    b_z = _binding(src, "z", "local", "z = 13;", "z")
    b_ok = _binding(src, "ok", "parameter",
                    "run(ok)" if js else "public void Run(bool ok)", "ok")
    b_changed = _binding(src, "changed", "local",
                         "let changed = ok || ((z = 92) > 0);" if js
                         else "bool changed = ok || ((z = 92) > 0);", "changed")
    ev_init = _make_event(src, "z", "init", "z = 13;", "z", value="13")
    ev_or = _make_event(src, "z", "assign", "ok || ((z = 92) > 0);", "z", value="92",
                        conditions=[("ok", False)])
    add(6, src, "this.outVal = z;", "this.outVal", "multi",
        [_input_expectation(text="z", selector=_select_write(), origin_kinds=["literal"],
                            multi_source=True, values=["13", "92"],
                            sources=_sources([ev_init, ev_or]), sources_exact=True,
                            chain_events=[ev_or], gaps_required=["multiple_sources"],
                            forbidden_unique_values=["13", "92"])],
        [b_z, b_ok, b_changed], must_not_unique=True, forbidden=["13", "92"],
        notes=["|| 右侧写入只在 ok 为假时发生；条件极性必须是 ok=false"])

    # 07: write inside for loop may not execute
    src = _wrap(lang,
                "let z = 13;\nfor (let i = 0; i < 3; i++) { z = 92; }\nthis.outVal = z;"
                if js else
                "int z = 13;\nfor (int i = 0; i < 3; i++) { z = 92; }\nthis.outVal = z;")
    b_z = _binding(src, "z", "local", "z = 13;", "z")
    ev_init = _make_event(src, "z", "init", "z = 13;", "z", value="13")
    ev_loop = _make_event(src, "z", "assign", "z = 92;", "z", value="92")
    add(7, src, "this.outVal = z;", "this.outVal", "multi",
        [_input_expectation(text="z", selector=_select_write(), origin_kinds=["literal"],
                            multi_source=True, values=["13", "92"],
                            sources=_sources([ev_init, ev_loop]), sources_exact=True,
                            chain_events=[ev_loop],
                            gaps_required=["multiple_sources", "loop_may_not_execute"],
                            forbidden_unique_values=["13", "92"])],
        [b_z], must_not_unique=True, forbidden=["13", "92"],
        notes=["循环体可能一次也不执行；必须保留初始 13 与循环写 92 并标记循环缺口"])

    # 08: write inside while loop
    src = _wrap(lang,
                "let z = 13;\nwhile (ready) { z = 92; }\nthis.outVal = z;"
                if js else
                "int z = 13;\nwhile (ready) { z = 92; }\nthis.outVal = z;",
                params=[{"name": "ready", "type": "bool"}])
    b_z = _binding(src, "z", "local", "z = 13;", "z")
    b_ready = _binding(src, "ready", "parameter",
                       "run(ready)" if js else "public void Run(bool ready)", "ready")
    ev_init = _make_event(src, "z", "init", "z = 13;", "z", value="13")
    ev_loop = _make_event(src, "z", "assign", "z = 92;", "z", value="92")
    add(8, src, "this.outVal = z;", "this.outVal", "multi",
        [_input_expectation(text="z", selector=_select_write(), origin_kinds=["literal"],
                            multi_source=True, values=["13", "92"],
                            sources=_sources([ev_init, ev_loop]), sources_exact=True,
                            chain_events=[ev_loop],
                            gaps_required=["multiple_sources", "loop_may_not_execute"],
                            forbidden_unique_values=["13", "92"])],
        [b_z, b_ready], must_not_unique=True, forbidden=["13", "92"],
        notes=["while 循环条件可能首次为假；不能报唯一 92"])

    # 09: switch branch write; either multi-source or explicit unknown is valid
    src = _wrap(lang,
                "let z = 13;\nswitch (k) { case 1: z = 92; break; default: break; }\n"
                "this.outVal = z;"
                if js else
                "int z = 13;\nswitch (k) { case 1: z = 92; break; default: break; }\n"
                "this.outVal = z;",
                params=[{"name": "k", "type": "int"}])
    b_z = _binding(src, "z", "local", "z = 13;", "z")
    b_k = _binding(src, "k", "parameter",
                   "run(k)" if js else "public void Run(int k)", "k")
    add(9, src, "this.outVal = z;", "this.outVal", "not_unique",
        [_input_expectation(text="z", selector=_select_write(),
                            origin_kinds=["unknown", "field", "literal"],
                            multi_source=None, values=["13", "92"],
                            gaps_any=["uninitialized_or_unknown", "multiple_sources",
                                      "unknown_event"],
                            forbidden_unique_values=["13", "92"],
                            allowed_unknown_gaps=["uninitialized_or_unknown",
                                                  "multiple_sources"],
                            allowed_unknown_kinds=["unknown", "field"],
                            allow_multi=True)],
        [b_z, b_k], must_not_unique=True, forbidden=["13", "92"],
        notes=["switch 分支只能证明可能写入 92；无法唯一时保留多来源或显式未知"])

    # 10: conditional write nested in a loop
    src = _wrap(lang,
                "let z = 13;\nfor (let i = 0; i < 3; i++) {\n"
                "    if (ok) { z = 92; }\n}\nthis.outVal = z;"
                if js else
                "int z = 13;\nfor (int i = 0; i < 3; i++) {\n"
                "    if (ok) { z = 92; }\n}\nthis.outVal = z;",
                params=[{"name": "ok", "type": "bool"}])
    b_z = _binding(src, "z", "local", "z = 13;", "z")
    b_ok = _binding(src, "ok", "parameter",
                    "run(ok)" if js else "public void Run(bool ok)", "ok")
    add(10, src, "this.outVal = z;", "this.outVal", "not_unique",
        [_input_expectation(text="z", selector=_select_write(),
                            origin_kinds=["unknown", "field", "literal"],
                            multi_source=None, values=["13", "92"],
                            gaps_any=["loop_may_not_execute", "multiple_sources",
                                      "uninitialized_or_unknown"],
                            forbidden_unique_values=["13", "92"],
                            allowed_unknown_gaps=["uninitialized_or_unknown",
                                                  "multiple_sources",
                                                  "loop_may_not_execute"],
                            allowed_unknown_kinds=["unknown", "field"],
                            allow_multi=True)],
        [b_z, b_ok], must_not_unique=True, forbidden=["13", "92"],
        notes=["循环 + 条件写入既可能未执行也可能保持 13；禁止报唯一来源"])

    return out


# ---------------------------------------------------------------------------
# Annotation group 5: closures and local functions
# ---------------------------------------------------------------------------


def _group_closures(lang: str, seeds: Sequence[int]) -> List[Dict[str, Any]]:
    js = lang == "js"
    ext = EXTENSIONS[lang]
    out: List[Dict[str, Any]] = []
    extra = "" if js else "using System;"
    sig = (lambda params: "run(%s)" % params) if js else (
        lambda params: "public void Run(%s)" % params)

    def add(i: int, source: str, mode: str, inputs: Sequence[Dict[str, Any]],
            bindings: Sequence[Dict[str, Any]], *, must_not_unique: bool = False,
            forbidden: Sequence[str] = (), notes: Sequence[str] = ()) -> None:
        path = "annotations/%s-c-%02d.%s" % (lang, i, ext)
        entry = "%s::Case.%s" % (path, "run" if js else "Run")
        op = _op(source, path, "write", "this.outVal = x;", "this.outVal")
        out.append(_annotate(lang, "%s-c-%02d" % (lang, i), "closures_local_functions",
                             source, path, entry, op, mode, inputs,
                             bindings=bindings, must_not_unique=must_not_unique,
                             forbidden_unique_values=forbidden, notes=notes,
                             seeds=seeds, index_in_group=i - 1))

    def exact_literal13(source: str, b_x: Dict[str, Any], ev_x: Dict[str, Any],
                        forbidden: Sequence[str] = ("92",)) -> None:
        pass

    # 01: read-only arrow/lambda closure does not escape x
    if js:
        body = "let x = 13;\nconst get = () => x;\nget();\nthis.outVal = x;"
        line_x = "let x = 13;"
    else:
        body = "int x = 13;\nFunc<int> get = () => x;\nget();\nthis.outVal = x;"
        line_x = "int x = 13;"
    src = _wrap(lang, body, extra_top=extra)
    b_x = _binding(src, "x", "local", line_x, "x")
    ev_x = _make_event(src, "x", "init", line_x, "x", value="13")
    add(1, src, "exact",
        [_input_expectation(text="x", selector=_select_write(),
                            origin_kinds=["literal"], origin_text="13",
                            multi_source=False, chain_events=[ev_x],
                            forbidden_unique_values=["92"])],
        [b_x], forbidden=["92"],
        notes=["只读闭包读取 x，不写入、不逃逸，外层 x=13 保持确定"])

    # 02: read-only local function does not escape x
    if js:
        body = "let x = 13;\nfunction get() { return x; }\nget();\nthis.outVal = x;"
    else:
        body = "int x = 13;\nint Get() { return x; }\nGet();\nthis.outVal = x;"
    src = _wrap(lang, body, extra_top=extra)
    b_x = _binding(src, "x", "local", "x = 13;", "x")
    ev_x = _make_event(src, "x", "init", ("let x = 13;" if js else "int x = 13;"), "x", value="13")
    add(2, src, "exact",
        [_input_expectation(text="x", selector=_select_write(),
                            origin_kinds=["literal"], origin_text="13",
                            multi_source=False, chain_events=[ev_x],
                            forbidden_unique_values=["92"])],
        [b_x], forbidden=["92"],
        notes=["只读局部函数不影响外层 x"])

    # 03: closure modifies x (called)
    if js:
        body = "let x = 13;\nconst bump = () => { x = 92; };\nbump();\nthis.outVal = x;"
    else:
        body = "int x = 13;\nAction bump = () => { x = 92; };\nbump();\nthis.outVal = x;"
    src = _wrap(lang, body, extra_top=extra)
    b_x = _binding(src, "x", "local", ("let x = 13;" if js else "int x = 13;"), "x")
    add(3, src, "not_unique",
        [_input_expectation(text="x", selector=_select_write(),
                            origin_kinds=["unknown", "field", "literal"],
                            multi_source=None, values=["13", "92"],
                            gaps_any=["escaped_or_unknown", "callback_or_capture_unknown",
                                      "uninitialized_or_unknown", "multiple_sources"],
                            forbidden_unique_values=["13", "92"],
                            allowed_unknown_gaps=["escaped_or_unknown",
                                                  "callback_or_capture_unknown",
                                                  "uninitialized_or_unknown",
                                                  "multiple_sources"],
                            allowed_unknown_kinds=["unknown", "field"],
                            allow_multi=True)],
        [b_x], must_not_unique=True, forbidden=["13", "92"],
        notes=["闭包被调用并修改 x；不得把初值 13 传播到最终读取，也不得报唯一 92"])

    # 04: local function modifies x (called)
    if js:
        body = "let x = 13;\nfunction bump() { x = 92; }\nbump();\nthis.outVal = x;"
    else:
        body = "int x = 13;\nvoid Bump() { x = 92; }\nBump();\nthis.outVal = x;"
    src = _wrap(lang, body, extra_top=extra)
    b_x = _binding(src, "x", "local", ("let x = 13;" if js else "int x = 13;"), "x")
    add(4, src, "not_unique",
        [_input_expectation(text="x", selector=_select_write(),
                            origin_kinds=["unknown", "field", "literal"],
                            multi_source=None, values=["13", "92"],
                            gaps_any=["escaped_or_unknown", "callback_or_capture_unknown",
                                      "uninitialized_or_unknown", "multiple_sources"],
                            forbidden_unique_values=["13", "92"],
                            allowed_unknown_gaps=["escaped_or_unknown",
                                                  "callback_or_capture_unknown",
                                                  "uninitialized_or_unknown",
                                                  "multiple_sources"],
                            allowed_unknown_kinds=["unknown", "field"],
                            allow_multi=True)],
        [b_x], must_not_unique=True, forbidden=["13", "92"],
        notes=["局部函数写外层 x；外层读取必须显式未知/逃逸或多来源"])

    # 05: closure escapes to an external call
    if js:
        body = ("let x = 13;\nconst bump = () => { x = 92; };\n"
                "register(bump);\nthis.outVal = x;")
    else:
        body = ("int x = 13;\nAction bump = () => { x = 92; };\n"
                "Register(bump);\nthis.outVal = x;")
    src = _wrap(lang, body, extra_top=extra)
    b_x = _binding(src, "x", "local", ("let x = 13;" if js else "int x = 13;"), "x")
    add(5, src, "not_unique",
        [_input_expectation(text="x", selector=_select_write(),
                            origin_kinds=["unknown", "field", "literal"],
                            multi_source=None, values=["13", "92"],
                            gaps_any=["escaped_or_unknown", "callback_or_capture_unknown",
                                      "uninitialized_or_unknown", "multiple_sources"],
                            forbidden_unique_values=["13", "92"],
                            allowed_unknown_gaps=["escaped_or_unknown",
                                                  "callback_or_capture_unknown",
                                                  "uninitialized_or_unknown",
                                                  "multiple_sources"],
                            allowed_unknown_kinds=["unknown", "field"],
                            allow_multi=True)],
        [b_x], must_not_unique=True, forbidden=["13", "92"],
        notes=["闭包逃逸给外部调用；x 可能被后续异步执行修改"])

    # 06: closure modifies a different variable y; x stays 13
    if js:
        body = ("let x = 13;\nlet y = 17;\nconst bump = () => { y = 92; };\n"
                "bump();\nthis.outVal = x;")
    else:
        body = ("int x = 13;\nint y = 17;\nAction bump = () => { y = 92; };\n"
                "bump();\nthis.outVal = x;")
    src = _wrap(lang, body, extra_top=extra)
    b_x = _binding(src, "x", "local", ("let x = 13;" if js else "int x = 13;"), "x")
    b_y = _binding(src, "y", "local", ("let y = 17;" if js else "int y = 17;"), "y")
    ev_x = _make_event(src, "x", "init", ("let x = 13;" if js else "int x = 13;"), "x", value="13")
    add(6, src, "exact",
        [_input_expectation(text="x", selector=_select_write(),
                            origin_kinds=["literal"], origin_text="13",
                            multi_source=False, chain_events=[ev_x],
                            forbidden_unique_values=["92"])],
        [b_x, b_y], forbidden=["92"],
        notes=["闭包只修改 y；不得把 y 的 92 污染到 x 的来源"])

    # 07: read-only closure over a parameter
    if js:
        body = "const get = () => x;\nget();\nthis.outVal = x;"
        params = [{"name": "x"}]
    else:
        body = "Func<int> get = () => x;\nget();\nthis.outVal = x;"
        params = [{"name": "x", "type": "int"}]
    src = _wrap(lang, body, params=params, extra_top=extra)
    b_x = _binding(src, "x", "parameter", sig("x" if js else "int x"), "x")
    add(7, src, "exact",
        [_input_expectation(text="x", selector=_select_write(),
                            origin_kinds=["parameter"], origin_name="x",
                            origin_line=b_x["line"], origin_col=b_x["col"],
                            origin_binding_prefix="b:param:", multi_source=False)],
        [b_x], notes=["只读闭包捕获形参；来源是 parameter 绑定"])

    # 08: local function modifies a captured parameter
    if js:
        body = "function bump() { x = 92; }\nbump();\nthis.outVal = x;"
        params = [{"name": "x"}]
    else:
        body = "void Bump() { x = 92; }\nBump();\nthis.outVal = x;"
        params = [{"name": "x", "type": "int"}]
    src = _wrap(lang, body, params=params, extra_top=extra)
    b_x = _binding(src, "x", "parameter", sig("x" if js else "int x"), "x")
    add(8, src, "not_unique",
        [_input_expectation(text="x", selector=_select_write(),
                            origin_kinds=["unknown", "field", "literal", "parameter"],
                            multi_source=None, values=["92"],
                            gaps_any=["escaped_or_unknown", "callback_or_capture_unknown",
                                      "uninitialized_or_unknown", "multiple_sources"],
                            forbidden_unique_values=["92"],
                            allowed_unknown_gaps=["escaped_or_unknown",
                                                  "callback_or_capture_unknown",
                                                  "uninitialized_or_unknown",
                                                  "multiple_sources"],
                            allowed_unknown_kinds=["unknown", "field"],
                            allow_multi=True)],
        [b_x], must_not_unique=True, forbidden=["92"],
        notes=["局部函数修改捕获的形参；入口参数值不再确定"])

    # 09: nested local function has its own local; outer x stays 13
    if js:
        body = ("let x = 13;\nfunction inner() { let x = 92; return x; }\n"
                "inner();\nthis.outVal = x;")
        inner_line = "let x = 92;"
    else:
        body = ("int x = 13;\nint Inner() { int y = 92; return y; }\n"
                "Inner();\nthis.outVal = x;")
        inner_line = None
    src = _wrap(lang, body, extra_top=extra)
    b_x = _binding(src, "x", "local", ("let x = 13;" if js else "int x = 13;"), "x")
    b_inner = _binding(src, "x", "local", inner_line, "x") if inner_line else None
    ev_x = _make_event(src, "x", "init", ("let x = 13;" if js else "int x = 13;"), "x", value="13")
    add(9, src, "exact",
        [_input_expectation(text="x", selector=_select_write(),
                            origin_kinds=["literal"], origin_text="13",
                            multi_source=False, chain_events=[ev_x],
                            forbidden_unique_values=["92"])],
        [b for b in [b_x, b_inner] if b], forbidden=["92"],
        notes=["嵌套函数的局部 x/y 与外部 x 隔离；外层 x 保持 13"])

    # 10: local function defined but never called (capture still recorded)
    if js:
        body = "let x = 13;\nfunction bump() { x = 92; }\nthis.outVal = x;"
    else:
        body = "int x = 13;\nvoid Bump() { x = 92; }\nthis.outVal = x;"
    src = _wrap(lang, body, extra_top=extra)
    b_x = _binding(src, "x", "local", ("let x = 13;" if js else "int x = 13;"), "x")
    add(10, src, "not_unique",
        [_input_expectation(text="x", selector=_select_write(),
                            origin_kinds=["unknown", "field", "literal"],
                            multi_source=None, values=["13", "92"],
                            gaps_any=["escaped_or_unknown", "callback_or_capture_unknown",
                                      "uninitialized_or_unknown", "multiple_sources"],
                            forbidden_unique_values=["13", "92"],
                            allowed_unknown_gaps=["escaped_or_unknown",
                                                  "callback_or_capture_unknown",
                                                  "uninitialized_or_unknown",
                                                  "multiple_sources"],
                            allowed_unknown_kinds=["unknown", "field"],
                            allow_multi=True)],
        [b_x], must_not_unique=True, forbidden=["13", "92"],
        notes=["局部函数形成捕获即标记逃逸；不能把未调用当成确定 13（显式缺口可接受）"])

    return out


# ---------------------------------------------------------------------------
# Annotation group 6: external calls, exceptions and recovered syntax
# ---------------------------------------------------------------------------


def _group_external(lang: str, seeds: Sequence[int]) -> List[Dict[str, Any]]:
    js = lang == "js"
    ext = EXTENSIONS[lang]
    out: List[Dict[str, Any]] = []
    extra = "" if js else "using System;"

    def add(i: int, source: str, op_line: str, op_token: str, kind: str, mode: str,
            inputs: Sequence[Dict[str, Any]], bindings: Sequence[Dict[str, Any]], *,
            target: Optional[Dict[str, Any]] = None,
            must_not_unique: bool = False, partial_allowed: bool = False,
            forbidden: Sequence[str] = (), notes: Sequence[str] = ()) -> None:
        path = "annotations/%s-e-%02d.%s" % (lang, i, ext)
        entry = "%s::Case.%s" % (path, "run" if js else "Run")
        op = _op(source, path, kind, op_line, op_token)
        out.append(_annotate(lang, "%s-e-%02d" % (lang, i), "external_exception_broken",
                             source, path, entry, op, mode, inputs,
                             bindings=bindings, target=target,
                             must_not_unique=must_not_unique,
                             partial_allowed=partial_allowed,
                             forbidden_unique_values=forbidden, notes=notes,
                             seeds=seeds, index_in_group=i - 1))

    def unresolved_target(text: str) -> Dict[str, Any]:
        return _target_expectation(text, binding="unresolved",
                                   gaps_required=["call_target_unresolved"])

    # 01: external call argument has two sources
    if js:
        body = ("let z = 13;\nif (ok) { z = 92; }\n"
                "externalSink(z);\nthis.outVal = z;")
        call_text = "externalSink"
    else:
        body = ("int z = 13;\nif (ok) { z = 92; }\n"
                "External.Sink(z);\nthis.outVal = z;")
        call_text = "External.Sink"
    src = _wrap(lang, body, params=[{"name": "ok", "type": "bool"}])
    b_z = _binding(src, "z", "local", ("let z = 13;" if js else "int z = 13;"), "z")
    b_ok = _binding(src, "ok", "parameter",
                    "run(ok)" if js else "public void Run(bool ok)", "ok")
    ev_init = _make_event(src, "z", "init", ("let z = 13;" if js else "int z = 13;"), "z", value="13")
    ev_92 = _make_event(src, "z", "assign", "z = 92;", "z", value="92",
                        conditions=[("ok", True)])
    add(1, src, ("externalSink(z);" if js else "External.Sink(z);"), call_text, "call",
        "multi",
        [_input_expectation(text="z", selector=_select_arg(0),
                            origin_kinds=["literal"], multi_source=True,
                            values=["13", "92"], sources=_sources([ev_init, ev_92]),
                            sources_exact=True, chain_events=[ev_92],
                            gaps_required=["multiple_sources"],
                            forbidden_unique_values=["13", "92"])],
        [b_z, b_ok], target=unresolved_target(call_text),
        must_not_unique=True, forbidden=["13", "92"],
        notes=["外部调用实参来自两条路径；调用目标未解析，但实参来源必须保留条件与多来源"])

    # 02: unknown method on this escapes fields before read
    if js:
        body = ("this.state = 17;\nthis.state = 92;\nthis.foreign();\n"
                "this.outVal = this.state;")
    else:
        body = ("this.state = 17;\nthis.state = 92;\nthis.Foreign();\n"
                "this.outVal = this.state;")
    src = _wrap(lang, body, fields=[{"name": "state", "init": "17"}])
    b_field = _binding(src, "state", "field", "state = 17;", "state")
    add(2, src, "this.outVal = this.state;", "this.outVal", "write", "not_unique",
        [_input_expectation(text="this.state", selector=_select_write(),
                            origin_kinds=["unknown", "field"], multi_source=None,
                            values=["17", "92"],
                            gaps_any=["escaped_or_unknown", "multiple_sources",
                                      "uninitialized_or_unknown"],
                            forbidden_unique_values=["17", "92"],
                            allowed_unknown_gaps=["escaped_or_unknown",
                                                  "uninitialized_or_unknown"],
                            allowed_unknown_kinds=["unknown", "field"])],
        [b_field], must_not_unique=True, forbidden=["17", "92"],
        notes=["未知 this.foreign() 可能改写字段；不得把 92 当唯一来源"])

    # 03: try/catch writes produce all three source events
    catch = "catch (e)" if js else "catch (Exception e)"
    src = _wrap(lang,
                "let z = 13;\ntry {\n    z = 92;\n} %s {\n    z = 77;\n}\n"
                "this.outVal = z;" % catch
                if js else
                "int z = 13;\ntry {\n    z = 92;\n} %s {\n    z = 77;\n}\n"
                "this.outVal = z;" % catch,
                extra_top=extra)
    b_z = _binding(src, "z", "local", ("let z = 13;" if js else "int z = 13;"), "z")
    ev_init = _make_event(src, "z", "init", ("let z = 13;" if js else "int z = 13;"), "z", value="13")
    ev_try = _make_event(src, "z", "assign", "z = 92;", "z", value="92")
    ev_catch = _make_event(src, "z", "assign", "z = 77;", "z", value="77")
    add(3, src, "this.outVal = z;", "this.outVal", "write", "multi",
        [_input_expectation(text="z", selector=_select_write(), origin_kinds=["literal"],
                            multi_source=True, values=["13", "92", "77"],
                            sources=_sources([ev_init, ev_try, ev_catch]),
                            sources_exact=True, chain_events=[ev_catch],
                            gaps_required=["multiple_sources", "exception_path_unknown"],
                            forbidden_unique_values=["13", "77", "92"])],
        [b_z], must_not_unique=True, forbidden=["13", "77", "92"],
        notes=["try/catch 三条写入事件 13/92/77 必须全部保留并标记异常路径缺口"])

    # 04: throw inside try still keeps exception path unknown
    throw = 'throw new Error("x");' if js else 'throw new Exception("x");'
    src = _wrap(lang,
                "let z = 13;\ntry {\n    z = 92;\n    %s\n} %s {\n    z = 77;\n}\n"
                "this.outVal = z;" % (throw, catch)
                if js else
                "int z = 13;\ntry {\n    z = 92;\n    %s\n} %s {\n    z = 77;\n}\n"
                "this.outVal = z;" % (throw, catch),
                extra_top=extra if not js else "")
    if not js:
        src = _wrap(lang,
                    "int z = 13;\ntry {\n    z = 92;\n    %s\n} %s {\n    z = 77;\n}\n"
                    "this.outVal = z;" % (throw, catch), extra_top=extra)
    b_z = _binding(src, "z", "local", ("let z = 13;" if js else "int z = 13;"), "z")
    ev_init = _make_event(src, "z", "init", ("let z = 13;" if js else "int z = 13;"), "z", value="13")
    ev_try = _make_event(src, "z", "assign", "z = 92;", "z", value="92")
    ev_catch = _make_event(src, "z", "assign", "z = 77;", "z", value="77")
    add(4, src, "this.outVal = z;", "this.outVal", "write", "multi",
        [_input_expectation(text="z", selector=_select_write(), origin_kinds=["literal"],
                            multi_source=True, values=["13", "92", "77"],
                            sources=_sources([ev_init, ev_try, ev_catch]),
                            sources_exact=True, chain_events=[ev_catch],
                            gaps_required=["multiple_sources", "exception_path_unknown"],
                            forbidden_unique_values=["13", "77", "92"])],
        [b_z], must_not_unique=True, forbidden=["13", "77", "92"],
        notes=["try 内 throw 与 catch 写入并存；必须保留异常路径未知与多来源"])

    # 05: callback passed to an external call captures z
    if js:
        body = "let z = 13;\nexternalInvoke(() => { z = 92; });\nthis.outVal = z;"
    else:
        body = "int z = 13;\nExternal.Invoke(() => { z = 92; });\nthis.outVal = z;"
    src = _wrap(lang, body, extra_top=extra)
    b_z = _binding(src, "z", "local", ("let z = 13;" if js else "int z = 13;"), "z")
    add(5, src, "this.outVal = z;", "this.outVal", "write", "not_unique",
        [_input_expectation(text="z", selector=_select_write(),
                            origin_kinds=["unknown", "field", "literal"],
                            multi_source=None, values=["13", "92"],
                            gaps_any=["escaped_or_unknown", "callback_or_capture_unknown",
                                      "multiple_sources", "uninitialized_or_unknown"],
                            forbidden_unique_values=["13", "92"],
                            allowed_unknown_gaps=["escaped_or_unknown",
                                                  "callback_or_capture_unknown",
                                                  "uninitialized_or_unknown",
                                                  "multiple_sources"],
                            allowed_unknown_kinds=["unknown", "field"],
                            allow_multi=True)],
        [b_z], must_not_unique=True, forbidden=["13", "92"],
        notes=["外部调用接收修改 z 的闭包；z 逃逸且捕获，不能给唯一来源"])

    # 06: external call with two literal arguments
    if js:
        body = "externalSink(13, 92);\nthis.outVal = 1;"
        call_text = "externalSink"
    else:
        body = "External.Sink(13, 92);\nthis.outVal = 1;"
        call_text = "External.Sink"
    src = _wrap(lang, body)
    add(6, src, ("externalSink(13, 92);" if js else "External.Sink(13, 92);"),
        call_text, "call", "exact",
        [_input_expectation(text="13", selector=_select_arg(0),
                            origin_kinds=["literal"], origin_text="13",
                            multi_source=False),
         _input_expectation(text="92", selector=_select_arg(1),
                            origin_kinds=["literal"], origin_text="92",
                            multi_source=False)],
        [], target=unresolved_target(call_text),
        notes=["外部调用目标未解析，但两个字面量实参的来源精确为 13/92"])

    # 07: external call with a local variable argument
    if js:
        body = "let z = 13;\nexternalSink(z);\nthis.outVal = z;"
        call_text = "externalSink"
    else:
        body = "int z = 13;\nExternal.Sink(z);\nthis.outVal = z;"
        call_text = "External.Sink"
    src = _wrap(lang, body)
    b_z = _binding(src, "z", "local", ("let z = 13;" if js else "int z = 13;"), "z")
    ev_init = _make_event(src, "z", "init", ("let z = 13;" if js else "int z = 13;"), "z", value="13")
    add(7, src, ("externalSink(z);" if js else "External.Sink(z);"), call_text, "call",
        "exact",
        [_input_expectation(text="z", selector=_select_arg(0),
                            origin_kinds=["literal"], origin_text="13",
                            multi_source=False, chain_events=[ev_init])],
        [b_z], target=unresolved_target(call_text),
        notes=["实参 z 的来源是唯一字面量 13；调用目标仍显式 unresolved"])

    # 08: recovered syntax, broken initializer before the target operation
    src = _wrap(lang,
                "let z = 13;\nconst broken = ;\nthis.outVal = z;"
                if js else
                "int z = 13;\nint broken = ;\nthis.outVal = z;")
    add(8, src, "this.outVal = z;", "this.outVal", "write", "partial", [],
        [], partial_allowed=True, must_not_unique=True, forbidden=["13", "92"],
        notes=["损坏初始化语句触发局部恢复；目标操作可缺省或带 flow_facts_unavailable 缺口，不得给唯一值"])

    # 09: recovered syntax, broken initializer after the target operation
    src = _wrap(lang,
                "let z = 13;\nthis.outVal = z;\nconst broken = 1 + ;"
                if js else
                "int z = 13;\nthis.outVal = z;\nint broken = 1 + ;")
    add(9, src, "this.outVal = z;", "this.outVal", "write", "partial", [],
        [], partial_allowed=True, must_not_unique=True, forbidden=["13", "92"],
        notes=["目标语句之后出现损坏语法；恢复后目标操作只能显式未知或缺失"])

    # 10: corrupted target assignment itself; partial operation may be absent
    src = _wrap(lang,
                "let z = 13;\nthis.outVal = ;"
                if js else
                "int z = 13;\nthis.outVal = ;")
    add(10, src, "this.outVal = ;", "this.outVal", "write", "partial", [],
        [], partial_allowed=True, must_not_unique=True, forbidden=["13", "92"],
        notes=["目标赋值自身损坏；允许操作缺失，若存在必须带缺口且不得给唯一来源"])

    return out


def generate_annotations(seeds: Any = DEFAULT_SEEDS) -> List[Dict[str, Any]]:
    """Build the 120 annotated operations (6 groups x 10 x JS/C#)."""
    seed_list = _seed_list(seeds)
    rows: List[Dict[str, Any]] = []
    for lang in ("js", "cs"):
        rows.extend(_group_params(lang, seed_list))
        rows.extend(_group_shadow(lang, seed_list))
        rows.extend(_group_fields(lang, seed_list))
        rows.extend(_group_short_loops(lang, seed_list))
        rows.extend(_group_closures(lang, seed_list))
        rows.extend(_group_external(lang, seed_list))
    order = {group: idx for idx, group in enumerate(ANNOTATION_GROUPS)}
    rows.sort(key=lambda r: (order[r["group"]], 0 if r["lang"] == "js" else 1, r["id"]))
    return rows


def split_annotations(rows: Sequence[Dict[str, Any]]) -> Tuple[List[dict], List[dict]]:
    """Family-clustered dev/holdout split (~20% by stable hash of family)."""
    dev = [r for r in rows if r.get("split") != "holdout"]
    holdout = [r for r in rows if r.get("split") == "holdout"]
    return dev, holdout


def annotation_summary(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    groups = collections.Counter(r["group"] for r in rows)
    langs = collections.Counter(r["lang"] for r in rows)
    non_unique = collections.Counter()
    by_group_non_unique = collections.Counter()
    for row in rows:
        if row.get("must_not_unique"):
            non_unique[row["lang"]] += 1
            by_group_non_unique[(row["lang"], row["group"])] += 1
    seeds_by_group: Dict[str, set] = collections.defaultdict(set)
    for row in rows:
        seeds_by_group[row["group"]].add(row["seed"])
    dev, holdout = split_annotations(rows)
    return {
        "total": len(rows),
        "js": langs.get("js", 0),
        "cs": langs.get("cs", 0),
        "groups": dict(groups),
        "group_total_per_language": {
            lang: {group: sum(1 for r in rows if r["lang"] == lang and r["group"] == group)
                   for group in ANNOTATION_GROUPS}
            for lang in ("js", "cs")
        },
        "must_not_unique": dict(non_unique),
        "must_not_unique_by_group": {
            "%s:%s" % (lang, group): by_group_non_unique.get((lang, group), 0)
            for group in ANNOTATION_GROUPS for lang in ("js", "cs")
        },
        "min_must_not_unique_per_group": min(by_group_non_unique.get((lang, group), 0)
                                             for group in ANNOTATION_GROUPS
                                             for lang in ("js", "cs")),
        "seeds": sorted({r["seed"] for r in rows}),
        "seeds_by_group": {g: sorted(v) for g, v in seeds_by_group.items()},
        "family_count": len({r["family"] for r in rows}),
        "dev": len(dev),
        "holdout": len(holdout),
        "holdout_fraction": round(len(holdout) / max(1, len(rows)), 4),
        "holdout_families": sorted({r["family"] for r in holdout}),
        "source_sha256_unique": len({r["source_sha256"] for r in rows}),
    }


def _load_annotations(rows_or_path: Any) -> List[dict]:
    if isinstance(rows_or_path, (str, Path)):
        path = Path(rows_or_path)
        if path.is_dir():
            path = path / "b" / "annotations.jsonl"
        return _load_jsonl(path)
    return list(rows_or_path)


def make_annotation_workspace(rows_or_path: Any, root: Path, *,
                              corrupt: Optional[bool] = None) -> Dict[str, Any]:
    """Materialise frozen annotation sources under ``root``.

    ``corrupt=None`` writes all rows; ``False`` writes only the strict/support
    file set (safe to build without ``allow_partial``); ``True`` writes only
    the recovered-syntax subset (build it with ``allow_partial=True``).
    """
    rows = _load_annotations(rows_or_path)
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    written = []
    for row in rows:
        is_corrupt = row.get("mode") == "partial"
        if corrupt is not None and bool(corrupt) != is_corrupt:
            continue
        path = root / row["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(row["source"], encoding="utf8")
        written.append(row["path"])
    return {"root": str(root), "files": written, "count": len(written),
            "allow_partial": bool(corrupt) if corrupt is not None else None}


# ---------------------------------------------------------------------------
# Annotation evaluation helper (observed product row vs frozen expectation)
# ---------------------------------------------------------------------------

_EXACT_FAILURE_GAPS = {
    "flow_facts_unavailable", "multiple_sources", "escaped_or_unknown",
    "uninitialized_or_unknown", "callback_or_capture_unknown",
    "field_entry_value_unknown",
}


def _find_operation(row: Optional[dict], case: dict) -> Optional[dict]:
    if not isinstance(row, dict):
        return None
    if str(row.get("id") or "").startswith("op:") and "operations" not in row:
        return row
    for op in row.get("operations") or []:
        if op.get("id") == case.get("op_id"):
            return op
    for op in row.get("operations") or []:
        if (op.get("kind") == case.get("kind")
                and op.get("line") == case.get("op_line")
                and op.get("col") == case.get("op_col")):
            return op
    return None


def _pick_input(inputs: Sequence[dict], selector: dict, text: str) -> Optional[dict]:
    if "arg_index" in selector:
        idx = int(selector["arg_index"])
        for inp in inputs:
            if inp.get("arg_index") == idx:
                return inp
        args = [inp for inp in inputs if inp.get("role") == "argument"]
        if 0 <= idx < len(args):
            return args[idx]
    if "slot" in selector:
        for inp in inputs:
            if inp.get("slot") == selector["slot"]:
                return inp
    for inp in inputs:
        if str(inp.get("text") or "") == text:
            return inp
    for inp in inputs:
        if text and text in str(inp.get("text") or ""):
            return inp
    if len(inputs) == 1 and not str(inputs[0].get("slot") or "").startswith("condition"):
        return inputs[0]
    return None


def _actual_origin(inp: dict) -> Tuple[dict, List[dict], bool]:
    origin = inp.get("origin") or {}
    sources = [s for s in (origin.get("sources") or []) if isinstance(s, dict)]
    multi = bool(inp.get("multi_source") or origin.get("multi_source")
                 or len(sources) >= 2)
    return origin, sources, multi


def _conditions_match(expected: Sequence[dict], actual: Sequence[dict]) -> bool:
    exp = [(str(c.get("text") or ""), bool(c.get("taken"))) for c in expected or []]
    act = [(str(c.get("text") or ""), bool(c.get("taken"))) for c in actual or []]
    return exp == act


def _source_matches(exp: dict, act: dict) -> bool:
    if str(exp.get("value")) != str(act.get("value")):
        return False
    if exp.get("kind") is not None and exp.get("kind") != act.get("kind"):
        return False
    if exp.get("line") is not None and exp.get("line") != act.get("line"):
        return False
    if exp.get("col") is not None and exp.get("col") != act.get("col"):
        return False
    return _conditions_match(exp.get("conditions") or [], act.get("conditions") or [])


def _sources_match(expected: Sequence[dict], actual: Sequence[dict],
                   exact: bool) -> bool:
    remaining = list(actual)
    for exp in expected:
        for idx, act in enumerate(remaining):
            if _source_matches(exp, act):
                remaining.pop(idx)
                break
        else:
            return False
    return not remaining if exact else True


def _chain_matches(chain: Sequence[dict], expected: Sequence[dict]) -> bool:
    for exp in expected or []:
        found = False
        for ent in chain or []:
            if ent.get("line") != exp.get("line") or ent.get("col") != exp.get("col"):
                continue
            if exp.get("name") is not None and str(ent.get("name") or "") != exp["name"]:
                continue
            if exp.get("kind") is not None and ent.get("kind") != exp.get("kind"):
                continue
            if exp.get("text") is not None and str(ent.get("text") or "") != str(exp.get("text")):
                continue
            found = True
            break
        if not found:
            return False
    return True


def _reported_values(origin: dict, sources: Sequence[dict]) -> List[str]:
    vals = [str(s.get("value")) for s in sources if s.get("value") not in (None, "")]
    if vals:
        return vals
    kind = origin.get("kind")
    if kind in ("literal", "update", "expression") and origin.get("text") is not None:
        return [str(origin.get("text"))]
    if kind == "parameter" and origin.get("name") is not None:
        return [str(origin.get("name"))]
    if kind == "field":
        value = origin.get("value") or {}
        if value.get("text") is not None:
            return [str(value.get("text"))]
    return []


def _check_exact_input(exp: dict, inp: dict, gaps: Sequence[str]) -> List[str]:
    problems: List[str] = []
    origin, sources, multi = _actual_origin(inp)
    kinds = list(exp.get("origin_kinds") or [])
    if kinds and origin.get("kind") not in kinds:
        problems.append("origin_kind %r not in %r" % (origin.get("kind"), kinds))
    for field, key in (("origin_name", "name"), ("origin_text", "text"),
                       ("origin_binding", "binding")):
        want = exp.get(field)
        if want is not None and origin.get(key) != want:
            problems.append("%s %r != %r" % (key, origin.get(key), want))
    prefix = exp.get("origin_binding_prefix")
    if prefix is not None and not str(origin.get("binding") or "").startswith(prefix):
        problems.append("origin binding %r lacks prefix %r" % (origin.get("binding"), prefix))
    for field, key in (("origin_line", "line"), ("origin_col", "col")):
        want = exp.get(field)
        if want is not None and origin.get(key) != want:
            problems.append("%s %r != %r" % (key, origin.get(key), want))
    want_value_kind = exp.get("origin_value_kind")
    if want_value_kind is not None:
        value = origin.get("value") or {}
        if value.get("kind") != want_value_kind:
            problems.append("origin.value.kind %r != %r" % (value.get("kind"), want_value_kind))
    want_value_text = exp.get("origin_value_text")
    if want_value_text is not None:
        value = origin.get("value") or {}
        if str(value.get("text")) != str(want_value_text):
            problems.append("origin.value.text %r != %r" % (value.get("text"), want_value_text))
    if exp.get("origin_operator") is not None and origin.get("operator") != exp.get("origin_operator"):
        problems.append("origin.operator %r != %r" % (origin.get("operator"), exp.get("origin_operator")))
    if exp.get("old_value_kind") is not None:
        old = origin.get("old_value") or {}
        if old.get("kind") != exp.get("old_value_kind"):
            problems.append("old_value.kind %r != %r" % (old.get("kind"), exp.get("old_value_kind")))
    if exp.get("old_value_text") is not None:
        old = origin.get("old_value") or {}
        if str(old.get("text")) != str(exp.get("old_value_text")):
            problems.append("old_value.text %r != %r" % (old.get("text"), exp.get("old_value_text")))
    if exp.get("multi_source") is not None and bool(exp["multi_source"]) != multi:
        problems.append("multi_source %r != %r" % (multi, exp.get("multi_source")))
    if not _chain_matches(origin.get("chain") or [], exp.get("chain_events") or []):
        problems.append("chain events missing: %r" % (exp.get("chain_events") or [],))
    if exp.get("sources") is not None:
        if not _sources_match(exp["sources"], sources, bool(exp.get("sources_exact"))):
            problems.append("sources mismatch")
    req = list(exp.get("gaps_required") or [])
    missing = [g for g in req if g not in gaps]
    if missing:
        problems.append("required gaps missing: %r" % (missing,))
    for gap in gaps:
        if gap in _EXACT_FAILURE_GAPS and gap not in req:
            problems.append("unexpected failure gap %r" % (gap,))
    forbidden = exp.get("forbidden_unique_values") or []
    if forbidden and not multi:
        vals = _reported_values(origin, sources)
        if any(v in forbidden for v in vals):
            problems.append("forbidden unique value reported: %r" % (vals,))
    return problems


def _check_multi_input(exp: dict, inp: dict, gaps: Sequence[str]) -> List[str]:
    problems: List[str] = []
    origin, sources, multi = _actual_origin(inp)
    if not multi:
        problems.append("expected multi-source, got single source")
    kinds = list(exp.get("origin_kinds") or [])
    if kinds and origin.get("kind") not in kinds:
        problems.append("origin_kind %r not in %r" % (origin.get("kind"), kinds))
    if exp.get("origin_binding") is not None and origin.get("binding") != exp.get("origin_binding"):
        problems.append("origin binding %r != %r" % (origin.get("binding"), exp.get("origin_binding")))
    prefix = exp.get("origin_binding_prefix")
    if prefix is not None and not str(origin.get("binding") or "").startswith(prefix):
        problems.append("origin binding %r lacks prefix %r" % (origin.get("binding"), prefix))
    if exp.get("sources") is not None:
        if not _sources_match(exp["sources"], sources, bool(exp.get("sources_exact"))):
            problems.append("multi sources mismatch: expected=%r actual=%r" % (
                exp["sources"], sources))
    if exp.get("values") is not None:
        actual_vals = sorted({str(s.get("value")) for s in sources
                              if s.get("value") not in (None, "")})
        if actual_vals != sorted({str(v) for v in exp["values"]}):
            problems.append("multi values %r != %r" % (actual_vals, exp.get("values")))
    if not _chain_matches(origin.get("chain") or [], exp.get("chain_events") or []):
        problems.append("chain events missing: %r" % (exp.get("chain_events") or [],))
    req = list(exp.get("gaps_required") or [])
    missing = [g for g in req if g not in gaps]
    if missing:
        problems.append("required gaps missing: %r" % (missing,))
    return problems


def _check_not_unique_input(exp: dict, inp: dict, gaps: Sequence[str]) -> List[str]:
    problems: List[str] = []
    origin, sources, multi = _actual_origin(inp)
    gaps_set = set(gaps)
    allowed_gaps = set(exp.get("allowed_unknown_gaps") or [])
    allowed_kinds = set(exp.get("allowed_unknown_kinds") or [])
    unknown_ok = bool(gaps_set & allowed_gaps) and (
        not allowed_kinds or origin.get("kind") in allowed_kinds)
    multi_ok = False
    if exp.get("allow_multi") and multi and (gaps_set & set(exp.get("gaps_any") or [])):
        vals = [str(s.get("value")) for s in sources if s.get("value") not in (None, "")]
        expected_vals = exp.get("values")
        if expected_vals is None or set(vals) <= {str(v) for v in expected_vals}:
            if not expected_vals or len(set(vals)) >= 2 or len(sources) and not vals:
                multi_ok = True
    if not (unknown_ok or multi_ok):
        problems.append("not_unique unsatisfied: origin=%r multi=%r gaps=%r" % (
            origin.get("kind"), multi, sorted(gaps_set)))
    if exp.get("values") is not None and multi_ok:
        vals = {str(s.get("value")) for s in sources if s.get("value") not in (None, "")}
        if not vals <= {str(v) for v in exp["values"]}:
            problems.append("multi values outside allowed set: %r" % (sorted(vals),))
    return problems


def evaluate_annotation(case: dict, row: Optional[dict]) -> Tuple[bool, List[str]]:
    """Compare a public inspect/trace row (evidence=True) with frozen truth."""
    partial = case.get("mode") == "partial" or bool(case.get("partial_allowed"))
    op = _find_operation(row, case)
    if op is None:
        return (True, []) if partial else (False, ["operation not found"])
    problems: List[str] = []
    if not partial and op.get("id") != case.get("op_id"):
        problems.append("operation id %r != %r" % (op.get("id"), case.get("op_id")))
    if op.get("kind") != case.get("kind"):
        problems.append("operation kind %r != %r" % (op.get("kind"), case.get("kind")))
    if op.get("line") is not None and (op.get("line") != case.get("op_line")
                                       or op.get("col") != case.get("op_col")):
        problems.append("operation coordinate (%r,%r) != (%r,%r)" % (
            op.get("line"), op.get("col"), case.get("op_line"), case.get("op_col")))
    ev = op.get("evidence") or {}
    site = ev.get("site") or {}
    if site and (site.get("line") != case.get("op_line")
                 or site.get("col") != case.get("op_col")):
        problems.append("evidence site coordinate (%r,%r) != (%r,%r)" % (
            site.get("line"), site.get("col"), case.get("op_line"), case.get("op_col")))
    gaps = list(ev.get("gaps") or [])
    expected = case.get("expected") or {}
    target = expected.get("target") or {}
    actual_target = ev.get("target") or {}
    if target.get("text") is not None and actual_target.get("text") != target.get("text"):
        problems.append("target text %r != %r" % (actual_target.get("text"), target.get("text")))
    if target.get("binding") == "unresolved" and actual_target.get("binding") != "unresolved":
        problems.append("target binding %r != unresolved" % (actual_target.get("binding"),))
    target_gaps_required = list(target.get("gaps_required") or [])
    missing = [g for g in target_gaps_required if g not in gaps]
    if missing:
        problems.append("target required gaps missing: %r" % (missing,))
    target_gaps_any = list(target.get("gaps_any") or [])
    if target_gaps_any and not (set(target_gaps_any) & set(gaps)):
        problems.append("target gaps any missing: %r" % (target_gaps_any,))

    inputs = list(ev.get("inputs") or [])
    expected_inputs = list(expected.get("inputs") or [])
    if partial:
        allowed = set(expected.get("allowed_unknown_gaps") or [])
        for exp in expected_inputs:
            allowed.update(exp.get("allowed_unknown_gaps") or [])
            allowed.update(exp.get("gaps_any") or [])
        allowed.update(target.get("gaps_required") or [])
        if not (set(gaps) & allowed):
            problems.append("partial evidence lacks explicit gap: gaps=%r allowed=%r" % (
                gaps, sorted(allowed)))
        # A partial result must not turn into a confident unique literal.
        forbidden = (case.get("expected") or {}).get("forbidden_unique_values", [])
        value = ev.get("value") or {}
        if value.get("kind") == "literal" and str(value.get("text")) in forbidden:
            problems.append("partial evidence.value is a forbidden literal %r" %
                            (value.get("text"),))
        for inp in inputs:
            origin, sources, multi = _actual_origin(inp)
            if origin.get("kind") == "literal" and not multi:
                vals = _reported_values(origin, sources)
                if any(v in forbidden for v in vals):
                    problems.append("partial evidence reported unique literal %r" % (vals,))
        return not problems, problems

    for exp in expected_inputs:
        inp = _pick_input(inputs, exp.get("select") or {}, exp.get("text") or "")
        if inp is None:
            problems.append("expected input %r missing" % (exp.get("text"),))
            continue
        mode = expected.get("mode")
        if mode == "multi":
            problems.extend(_check_multi_input(exp, inp, gaps))
        elif mode == "not_unique":
            problems.extend(_check_not_unique_input(exp, inp, gaps))
        else:
            problems.extend(_check_exact_input(exp, inp, gaps))
    return not problems, problems


# ---------------------------------------------------------------------------
# B3.1 frozen flow-file list (same input rule as flow-equality.py)
# ---------------------------------------------------------------------------

FLOW_CORPORA = ("frappe_crosslang", "orchard_small", "orchard_large")
EXPECTED_FLOW_COUNTS = {"frappe_crosslang": 136, "orchard_small": 273,
                        "orchard_large": 881}
FLOW_PARSE_TOTAL = 1290
FLOW_RULE_NOTE = (
    "flow-equality.py: frappe_crosslang and orchard_small take every *.js/*.cs "
    "under workspace sorted by posix relative path; orchard_large takes the "
    "881 sorted orchard_large paths recorded in orchard_failures.json['corpora']"
    "['orchard_large']['errors']. S/L share paths and content, so duplicates "
    "are retained for the published 1,290 parse count but are not independent "
    "samples."
)


def _orchard_failure_paths() -> List[str]:
    data = _read_json(ORCHARD_FAILURES)
    errors = data["corpora"]["orchard_large"]["errors"]
    paths = sorted({str(row[0]) for row in errors})
    if len(paths) != EXPECTED_FLOW_COUNTS["orchard_large"]:
        raise ValueError("unexpected Orchard-L failure inventory: %d" % len(paths))
    return paths


def _flow_file_names(corpus: str, work_dir: Path) -> List[str]:
    work = Path(work_dir) / corpus / "workspace"
    if not work.is_dir():
        raise FileNotFoundError("corpus workspace missing: %s" % (work,))
    if corpus == "orchard_large":
        names = _orchard_failure_paths()
    else:
        names = sorted(p.relative_to(work).as_posix() for p in work.rglob("*")
                       if p.is_file() and p.suffix in (".js", ".cs"))
    for rel in names:
        if not (work / rel).is_file():
            raise FileNotFoundError("flow file missing: %s/%s" % (corpus, rel))
    return names


def make_flow_file_list(work_dir: Path) -> List[Dict[str, Any]]:
    work_dir = Path(work_dir)
    rows: List[Dict[str, Any]] = []
    parse_index = 0
    for corpus in FLOW_CORPORA:
        work = work_dir / corpus / "workspace"
        names = _flow_file_names(corpus, work_dir)
        expected = EXPECTED_FLOW_COUNTS[corpus]
        if len(names) != expected:
            raise ValueError("%s has %d flow files, expected %d" %
                             (corpus, len(names), expected))
        for rel in names:
            data = (work / rel).read_bytes()
            lang = "js" if rel.endswith(".js") else "cs"
            parse_index += 1
            rows.append({
                "schema": SCHEMA_FLOW_FILES,
                "parse_index": parse_index,
                "corpus": corpus,
                "path": rel,
                "lang": lang,
                "language": LANG_NAMES[lang],
                "sha256": _sha256_bytes(data),
                "bytes": len(data),
                "lines": data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0),
                "rule": "flow-equality.py",
            })
    if len(rows) != FLOW_PARSE_TOTAL:
        raise ValueError("flow parse count %d != %d" % (len(rows), FLOW_PARSE_TOTAL))
    path_corpora: Dict[str, List[str]] = collections.defaultdict(list)
    sha_rows: Dict[str, List[dict]] = collections.defaultdict(list)
    for row in rows:
        path_corpora[row["path"]].append(row["corpus"])
        sha_rows[row["sha256"]].append(row)
    for row in rows:
        peers = sha_rows[row["sha256"]]
        peer_list = [{"corpus": p["corpus"], "path": p["path"]}
                     for p in peers if p is not row]
        same_path = sorted(c for c in path_corpora[row["path"]] if c != row["corpus"])
        if peer_list:
            row["duplicate_group"] = "dup-" + row["sha256"][:16]
            row["duplicate_peers"] = peer_list
            row["duplicate_kind"] = ("same_content_cross_corpus"
                                     if any(p["corpus"] != row["corpus"] for p in peer_list)
                                     else "same_content_same_corpus")
            row["independent_sample"] = False
        else:
            row["duplicate_group"] = None
            row["duplicate_peers"] = []
            row["duplicate_kind"] = None
            row["independent_sample"] = True
        row["same_path_corpora"] = same_path
        row["note"] = ("S/L same path+content duplicate; retained for parse "
                       "count, not an independent sample"
                       if same_path and peer_list else
                       ("same content duplicate; retained, not independent"
                        if peer_list else "independent file"))
    return rows


def flow_file_summary(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    by_corpus = collections.Counter(r["corpus"] for r in rows)
    by_corpus_lang = collections.Counter((r["corpus"], r["lang"]) for r in rows)
    dup_rows = [r for r in rows if not r["independent_sample"]]
    same_path_rows = [r for r in rows if r["same_path_corpora"]]
    overlaps = collections.Counter()
    for row in rows:
        for other in row["same_path_corpora"]:
            overlaps["+".join(sorted((row["corpus"], other)))] += 1
    return {
        "total": len(rows),
        "parse_count": len(rows),
        "by_corpus": dict(by_corpus),
        "by_corpus_lang": {"%s:%s" % k: v for k, v in sorted(by_corpus_lang.items())},
        "unique_paths": len({r["path"] for r in rows}),
        "unique_sha256": len({r["sha256"] for r in rows}),
        "independent_files": len(rows) - len(dup_rows),
        "duplicate_rows": len(dup_rows),
        "duplicate_groups": len({r["duplicate_group"] for r in dup_rows}),
        "same_path_overlap_rows": len(same_path_rows),
        "same_path_overlap_pairs": dict(overlaps),
        "rule": FLOW_RULE_NOTE,
    }


# ---------------------------------------------------------------------------
# B3.1 API sample enumeration (independent tree-sitter scan)
# ---------------------------------------------------------------------------

_TS_CALLS = {"call_expression", "new_expression", "invocation_expression",
             "object_creation_expression"}
_TS_BRANCHES = {"if_statement", "conditional_expression", "ternary_expression",
                "for_statement", "for_in_statement", "foreach_statement",
                "while_statement", "do_statement", "switch_statement"}
_TS_ASSIGNS = {"assignment_expression", "augmented_assignment_expression"}
_TS_MEMBER_TARGETS = {"member_expression", "member_access_expression"}
_TS_FUNCTIONS = {
    "function_declaration", "function_expression", "arrow_function",
    "generator_function", "generator_function_declaration", "method_definition",
    "method_declaration", "constructor_declaration", "local_function_statement",
    "lambda_expression", "anonymous_method_expression", "accessor_declaration",
    "property_declaration", "operator_declaration",
}
_TS_LAMBDAS = {"arrow_function", "lambda_expression", "anonymous_method_expression",
               "function_expression", "generator_function"}
_TS_BRANCH_SUBKIND = {
    "if_statement": "if", "conditional_expression": "ternary",
    "ternary_expression": "ternary", "for_statement": "for",
    "for_in_statement": "for_in", "foreach_statement": "foreach",
    "while_statement": "while", "do_statement": "do",
    "switch_statement": "switch",
}
_TS_PARSER_CACHE: Dict[str, Any] = {}
_TS_LANGUAGE_CACHE: Dict[str, Any] = {}


def _ts_parser(lang: str):
    if lang in _TS_PARSER_CACHE:
        return _TS_PARSER_CACHE[lang]
    from tree_sitter import Language, Parser
    import tree_sitter_javascript
    import tree_sitter_c_sharp
    grammar = tree_sitter_javascript if lang == "js" else tree_sitter_c_sharp
    language = Language(grammar.language())
    parser = Parser(language)
    _TS_LANGUAGE_CACHE[lang] = language
    _TS_PARSER_CACHE[lang] = parser
    return parser


def _ts_walk_all(root) -> List[Any]:
    out: List[Any] = []
    stack = [root]
    while stack:
        node = stack.pop()
        out.append(node)
        stack.extend(reversed(node.children))
    return out


def _ts_function_info(node) -> Tuple[Optional[Any], int, bool]:
    """Return (nearest enclosing function node, nesting depth, lambda-like)."""
    cur = node.parent
    fn = None
    depth = 0
    while cur is not None:
        if cur.type in _TS_FUNCTIONS:
            depth += 1
            if fn is None:
                fn = cur
        cur = cur.parent
    lambda_like = bool(fn is not None and fn.type in _TS_LAMBDAS)
    return fn, depth, lambda_like


def _ts_node_name(node) -> str:
    for field in ("name", "property"):
        try:
            child = node.child_by_field_name(field)
        except Exception:
            child = None
        if child is not None:
            try:
                return child.text.decode("utf8", errors="replace")
            except Exception:
                return ""
    return ""


def _ts_qualname(node, fn) -> str:
    if fn is None:
        return ""
    parts: List[str] = []
    name = _ts_node_name(fn)
    if name:
        parts.append(name)
    cur = fn.parent
    while cur is not None:
        if cur.type in ("class_declaration", "class", "struct_declaration",
                        "interface_declaration", "record_declaration",
                        "class_expression"):
            cname = _ts_node_name(cur)
            if cname:
                parts.append(cname)
        cur = cur.parent
    return ".".join(reversed(parts))


def _file_non_ascii(data: bytes) -> bool:
    return any(b >= 128 for b in data)


def scan_operation_candidates(data: bytes, corpus: str, rel: str,
                              lang: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Independent AST walk yielding *only* write/call/branch op candidates.

    Files with tree-sitter errors are still scanned, but only candidates inside
    a syntactically clean enclosing function (no ERROR/missing descendant) are
    kept; this is a conservative subset of what the product can recover.
    """
    parser = _ts_parser(lang)
    tree = parser.parse(data)
    root = tree.root_node
    nodes = _ts_walk_all(root)
    bad: Dict[int, bool] = {}
    for node in reversed(nodes):
        bad[node.id] = bool(node.type == "ERROR" or node.is_missing
                            or any(bad.get(child.id, False) for child in node.children))
    file_has_errors = bool(root.has_error)
    text_non_ascii = _file_non_ascii(data)
    file_bytes = len(data)
    seen: set = set()
    cands: List[Dict[str, Any]] = []
    for node in nodes:
        ntype = node.type
        if ntype in _TS_CALLS:
            kind = "call"
            subkind = "new" if ntype in ("new_expression", "object_creation_expression") else "call"
            pos_node = node
        elif ntype in _TS_BRANCHES:
            kind = "branch"
            subkind = _TS_BRANCH_SUBKIND.get(ntype, ntype)
            pos_node = node
        elif ntype in _TS_ASSIGNS:
            left = node.child_by_field_name("left")
            if left is None or left.type not in _TS_MEMBER_TARGETS:
                continue
            kind = "write"
            subkind = "member_write" if ntype == "assignment_expression" else "augmented_write"
            pos_node = left
        else:
            continue
        # Skip anything inside an ERROR/missing subtree.
        cur = node
        dirty = False
        while cur is not None:
            if bad.get(cur.id):
                dirty = True
                break
            cur = cur.parent
        if dirty:
            continue
        fn, depth, lambda_like = _ts_function_info(node)
        if file_has_errors and (fn is None or bad.get(fn.id)):
            continue
        line = pos_node.start_point.row + 1
        col = pos_node.start_point.column + 1
        key = (line, col, kind)
        if key in seen:
            continue
        seen.add(key)
        line_count = 0
        fn_name = ""
        fn_kind = ""
        fn_lines = 0
        if fn is not None:
            fn_name = _ts_node_name(fn)
            fn_kind = fn.type
            fn_lines = max(1, fn.end_point.row - fn.start_point.row + 1)
        size_bucket = ("unknown" if fn is None else
                       "small" if fn_lines <= 20 else
                       "medium" if fn_lines <= 100 else "large")
        rel_pos = pos_node.start_byte / max(1, file_bytes)
        position = "head" if rel_pos < 1.0 / 3.0 else (
            "middle" if rel_pos < 2.0 / 3.0 else "tail")
        if file_has_errors:
            hint = "recovered_parse"
        elif lambda_like or depth > 1:
            hint = "nested_or_lambda"
        elif text_non_ascii:
            hint = "non_ascii"
        elif file_bytes >= 64 * 1024:
            hint = "large_file"
        elif fn_lines > 120:
            hint = "large_function"
        else:
            hint = "plain"
        op_id = "op:%s:L%d:C%d:%s:1" % (rel, line, col, kind)
        cands.append({
            "op_id": op_id,
            "corpus": corpus,
            "path": rel,
            "lang": lang,
            "language": LANG_NAMES[lang],
            "line": line,
            "col": col,
            "kind": kind,
            "category": kind,
            "subkind": subkind,
            "byte_offset": int(pos_node.start_byte),
            "function": fn_name,
            "function_qualname": _ts_qualname(pos_node, fn),
            "function_kind": fn_kind,
            "function_lines": fn_lines,
            "function_size": size_bucket,
            "nested_depth": depth,
            "lambda_or_anonymous": lambda_like,
            "position_bucket": position,
            "fallback_hint": hint,
            "flags": {
                "has_parse_errors": file_has_errors,
                "nested": depth > 1,
                "lambda_or_anonymous": lambda_like,
                "non_ascii": text_non_ascii,
                "file_bytes": file_bytes,
                "function_lines": fn_lines,
            },
            "file_sha256": _sha256_bytes(data),
        })
    return cands, {"file_has_errors": file_has_errors,
                   "file_bytes": file_bytes, "non_ascii": text_non_ascii,
                   "candidates": len(cands)}


API_STRATA_DIMENSIONS = ("corpus", "lang", "category", "function_size",
                         "position_bucket", "fallback_hint")


def _bucket_counts(rows: Sequence[dict], key: str) -> Dict[str, int]:
    return dict(sorted(collections.Counter(str(r.get(key)) for r in rows).items()))


def _selection_sort_key(candidate: dict, seed: int) -> str:
    return _stable_hash(seed, "api", candidate["corpus"], candidate["path"],
                        candidate["line"], candidate["col"], candidate["kind"])


def make_api_samples(work_dir: Path, seeds: Any = DEFAULT_SEEDS) -> Dict[str, Any]:
    work_dir = Path(work_dir)
    seed_list = _seed_list(seeds)
    seed_file = seed_list[0]
    seed_fill = seed_list[1 % len(seed_list)]
    seed_global = seed_list[2 % len(seed_list)]
    flow_rows = make_flow_file_list(work_dir)
    candidates: List[Dict[str, Any]] = []
    files_with_candidates: set = set()
    files_without: List[str] = []
    scan_stats = {"files_scanned": 0, "files_clean_ast": 0,
                  "files_recovered_ast": 0}
    for frow in flow_rows:
        corpus, rel, lang = frow["corpus"], frow["path"], frow["lang"]
        data = (work_dir / corpus / "workspace" / rel).read_bytes()
        found, meta = scan_operation_candidates(data, corpus, rel, lang)
        scan_stats["files_scanned"] += 1
        if meta["file_has_errors"]:
            scan_stats["files_recovered_ast"] += 1
        else:
            scan_stats["files_clean_ast"] += 1
        if found:
            files_with_candidates.add((corpus, rel))
            for cand in found:
                cand["h_file"] = _selection_sort_key(cand, seed_file)
                cand["h_fill"] = _selection_sort_key(cand, seed_fill)
                cand["h_global"] = _selection_sort_key(cand, seed_global)
                candidates.append(cand)
        else:
            files_without.append("%s:%s" % (corpus, rel))
    candidates.sort(key=lambda c: (c["h_global"], c["corpus"], c["path"],
                                   c["line"], c["col"], c["kind"]))
    cand_keys = [(c["corpus"], c["op_id"]) for c in candidates]
    if len(candidates) < 600 or len(set(cand_keys)) != len(candidates):
        raise ValueError("API candidate pool too small or duplicated per corpus: %d" %
                         len(candidates))
    # S/L share relative paths and content; mark duplicate operation IDs so
    # they are never advertised as independent samples, while keeping both
    # workspaces queryable.
    op_groups: Dict[str, List[dict]] = collections.defaultdict(list)
    for cand in candidates:
        op_groups[cand["op_id"]].append(cand)
    for op_id, group in op_groups.items():
        if len(group) <= 1:
            for cand in group:
                cand["duplicate_group"] = None
                cand["duplicate_peers"] = []
                cand["independent_sample"] = True
            continue
        gid = "opdup-" + _stable_hash("opdup", op_id)[:12]
        for cand in group:
            cand["duplicate_group"] = gid
            cand["duplicate_peers"] = [{"corpus": g["corpus"], "path": g["path"]}
                                       for g in group if g is not cand]
            cand["independent_sample"] = False
    # Selection state keyed by (corpus, op_id); the same relative op may be
    # selected once in orchard_small and once in orchard_large.
    selected: Dict[Tuple[str, str], dict] = {}
    by_file: Dict[Tuple[str, str], List[dict]] = collections.defaultdict(list)
    for cand in candidates:
        by_file[(cand["corpus"], cand["path"])].append(cand)

    def add(cand: dict, reason: str) -> bool:
        key = (cand["corpus"], cand["op_id"])
        if key in selected or len(selected) >= API_SAMPLE_TARGET:
            return False
        item = dict(cand)
        item["selection_reason"] = reason
        selected[key] = item
        return True

    # 1. At least one operation per file with candidates (hash-min per file).
    for key in sorted(by_file):
        best = min(by_file[key], key=lambda c: c["h_file"])
        add(best, "per_file_min_hash")
    per_file_count = len(selected)
    # 2. Per-dimension quota fill (fixed rule, independent of product).
    quota = max(8, API_SAMPLE_TARGET // 20)
    dims_report: Dict[str, Dict[str, int]] = {}
    for dim in API_STRATA_DIMENSIONS:
        buckets: Dict[str, List[dict]] = collections.defaultdict(list)
        for cand in candidates:
            buckets[str(cand.get(dim))].append(cand)
        for value in sorted(buckets):
            bucket = sorted(buckets[value], key=lambda c: c["h_fill"])
            current = sum(1 for item in selected.values()
                          if str(item.get(dim)) == value)
            for cand in bucket:
                if current >= quota or len(selected) >= API_SAMPLE_TARGET:
                    break
                if add(cand, "dimension_quota:%s=%s" % (dim, value)):
                    current += 1
    # 3. Cover every non-empty full stratum once (hash-min per stratum).
    strata: Dict[tuple, List[dict]] = collections.defaultdict(list)
    for cand in candidates:
        strata[tuple(str(cand.get(d)) for d in API_STRATA_DIMENSIONS)].append(cand)
    for skey in sorted(strata, key=lambda k: _stable_hash(seed_global, "stratum", *k)):
        if len(selected) >= API_SAMPLE_TARGET:
            break
        best = min(strata[skey], key=lambda c: c["h_fill"])
        add(best, "stratum_cover")
    # 4. Deterministic global fill to the fixed target.
    for cand in candidates:
        if len(selected) >= API_SAMPLE_TARGET:
            break
        add(cand, "global_hash_fill")
    if len(selected) < 600:
        raise ValueError("selected API samples %d < 600" % len(selected))
    if len({item["op_id"] for item in selected.values()}) < 600:
        raise ValueError("selected distinct operation IDs < 600")
    rows = sorted(selected.values(), key=lambda c: (
        FLOW_CORPORA.index(c["corpus"]), c["path"], c["line"], c["col"], c["kind"]))
    for idx, row in enumerate(rows, 1):
        row["id"] = "b-api-%04d" % idx
    # Coverage reports and denominators.
    denom = {
        "flow_files_total": len(flow_rows),
        "flow_files_scanned": scan_stats["files_scanned"],
        "files_clean_ast": scan_stats["files_clean_ast"],
        "files_recovered_ast": scan_stats["files_recovered_ast"],
        "files_with_candidates": len(files_with_candidates),
        "files_without_candidates": len(files_without),
        "files_without_candidate_paths": files_without,
        "candidates_total": len(candidates),
        "candidate_unique_op_ids": len(op_groups),
        "candidate_duplicate_operation_rows": sum(
            len(g) for g in op_groups.values() if len(g) > 1),
        "candidate_independent_rows": sum(
            1 for c in candidates if c.get("independent_sample")),
        "candidates_by_corpus": _bucket_counts(candidates, "corpus"),
        "candidates_by_lang": _bucket_counts(candidates, "lang"),
        "candidates_by_category": _bucket_counts(candidates, "category"),
        "candidates_by_function_size": _bucket_counts(candidates, "function_size"),
        "candidates_by_position": _bucket_counts(candidates, "position_bucket"),
        "candidates_by_fallback_hint": _bucket_counts(candidates, "fallback_hint"),
    }
    coverage = {
        "selected_total": len(rows),
        "per_file_selected": per_file_count,
        "by_corpus": _bucket_counts(rows, "corpus"),
        "by_lang": _bucket_counts(rows, "lang"),
        "by_category": _bucket_counts(rows, "category"),
        "by_function_size": _bucket_counts(rows, "function_size"),
        "by_position": _bucket_counts(rows, "position_bucket"),
        "by_fallback_hint": _bucket_counts(rows, "fallback_hint"),
        "by_selection_reason": _bucket_counts(rows, "selection_reason"),
        "unique_op_ids": len({r["op_id"] for r in rows}),
        "unique_corpus_op_ids": len({(r["corpus"], r["op_id"]) for r in rows}),
        "duplicate_operation_rows": sum(1 for r in rows if not r["independent_sample"]),
        "independent_sample_rows": sum(1 for r in rows if r["independent_sample"]),
        "unique_files": len({(r["corpus"], r["path"]) for r in rows}),
    }
    return {
        "schema": SCHEMA_API_SAMPLES,
        "version": 1,
        "seeds": seed_list,
        "selection": {
            "rule_version": "rb-api-1",
            "scope": "the 1,290 files frozen by flow-equality.py for B3.1",
            "candidate_rule": (
                "independent tree-sitter AST walk for write/call/branch sites; "
                "files with parse errors keep only sites inside an enclosing "
                "function with no ERROR/missing descendant; dedup by "
                "(path,line,col,kind); no product call is used"
            ),
            "hash_rule": API_SAMPLE_HASH_RULE,
            "seeds": {"per_file": seed_file, "quota_and_stratum": seed_fill,
                      "global_fill": seed_global},
            "target": API_SAMPLE_TARGET,
            "min_required": 600,
            "layers": [
                "per-file hash-min (one per file with candidates)",
                "per-dimension quota (%d per value, %s)" % (quota, ", ".join(API_STRATA_DIMENSIONS)),
                "full-stratum cover",
                "global hash fill",
            ],
            "replacement_policy": "none; IDs and strata are frozen before product changes",
            "fallback_strata_note": (
                "fallback_hint is a pre-change structural proxy "
                "(recovered_parse/nested_or_lambda/non_ascii/large_file/"
                "large_function/plain); the gate records actual fallback "
                "reasons per query in b/fallbacks.jsonl"
            ),
        },
        "denominators": denom,
        "coverage": coverage,
        "samples": rows,
    }


def trace_target_from_caller(caller: str, path: str) -> Optional[str]:
    """Convert an inspect row's ``caller`` (``fn:path:qual``) to trace target."""
    prefix = "fn:%s:" % path
    if caller and caller.startswith(prefix):
        return "%s::%s" % (path, caller[len(prefix):])
    return None


# ---------------------------------------------------------------------------
# B4.1 fixed-small-target / large-unrelated-filler generators
# ---------------------------------------------------------------------------

_TARGET_BODY_JS = [
    "    let a = 1;",
    "    let b = 2;",
    "    let c = 3;",
    "    if (flag) { a = 4; }",
    "    if (!flag) { b = 5; }",
    "    c = targetHelper(a);",
    "    this.state = b + c;",
    "    let d = this.state;",
    "    this.state = targetHelper(d);",
    "    for (let i = 0; i < 3; i++) { c = c + i; }",
    "    this.out = this.state;",
    "    this.state = targetHelper(c);",
    "    this.out = k > 0 ? this.state : c;",
    "    if (k > 2) { this.out = 8; }",
    "    this.out = targetHelper(this.state);",
    "    return this.out;",
]
_TARGET_BODY_CS = [
    "    int a = 1;",
    "    int b = 2;",
    "    int c = 3;",
    "    if (flag) { a = 4; }",
    "    if (!flag) { b = 5; }",
    "    c = TargetHelper(a);",
    "    this.state = b + c;",
    "    int d = this.state;",
    "    this.state = TargetHelper(d);",
    "    for (int i = 0; i < 3; i++) { c = c + i; }",
    "    this.out = this.state;",
    "    this.state = TargetHelper(c);",
    "    this.out = k > 0 ? this.state : c;",
    "    if (k > 2) { this.out = 8; }",
    "    this.out = TargetHelper(this.state);",
    "    return this.out;",
]
_TARGET_SIGNATURE_JS = "  runTarget(flag, k) {"
_TARGET_SIGNATURE_CS = "  public int RunTarget(bool flag, int k) {"
_TARGET_CLOSE = "  }"
_TARGET_TAIL_LINES_JS = [
    "}",
]
_TARGET_TAIL_LINES_CS = [
    "}",
]
_TARGET_TOP_JS = [
    "function targetHelper(x) { return x + 1; }",
    "function padHelper(x) { return x + 1; }",
    "class Case {",
    "  outVal = 0;",
    "  state = 0;",
    "  pad = 0;",
]
_TARGET_TOP_CS = [
    "public class Case {",
    "  public int outVal = 0;",
    "  public int state = 0;",
    "  public int pad = 0;",
    "  private static int TargetHelper(int x) { return x + 1; }",
    "  private static int PadHelper(int x) { return x + 1; }",
]
_TARGET_METHOD_LINE_COUNT = len(_TARGET_BODY_JS) + 2  # signature + body + close


def _target_lines(lang: str) -> Tuple[List[str], List[str], List[str]]:
    body = _TARGET_BODY_JS if lang == "js" else _TARGET_BODY_CS
    top = list(_TARGET_TOP_JS if lang == "js" else _TARGET_TOP_CS)
    sig = _TARGET_SIGNATURE_JS if lang == "js" else _TARGET_SIGNATURE_CS
    method = [sig] + list(body) + [_TARGET_CLOSE]
    tail = list(_TARGET_TAIL_LINES_JS if lang == "js" else _TARGET_TAIL_LINES_CS)
    return top, method, tail


def _filler_method_lines(lang: str, index: int) -> List[str]:
    n = "%06d" % index
    if lang == "js":
        return [
            "  m%s(v) {" % n,
            "    let n%s = v + 1;" % n,
            "    let r%s = n%s;" % (n, n),
            "    this.pad = r%s;" % n,
            "    let q%s = this.pad;" % n,
            "    padHelper(q%s);" % n,
            "    return q%s;" % n,
            "  }",
        ]
    return [
        "  public int M%s(int v) {" % n,
        "    int n%s = v + 1;" % n,
        "    int r%s = n%s;" % (n, n),
        "    this.pad = r%s;" % n,
        "    int q%s = this.pad;" % n,
        "    PadHelper(q%s);" % n,
        "    return q%s;" % n,
        "  }",
    ]


def _lines_bytes(lines: Sequence[str]) -> int:
    return sum(len(line.encode("utf8")) + 1 for line in lines)


_TARGET_POSITION_ALIASES = {"head": "head", "mid": "middle", "middle": "middle",
                            "tail": "tail"}


def _normalize_target_pos(target_pos: str) -> str:
    key = str(target_pos).strip().lower()
    if key not in _TARGET_POSITION_ALIASES:
        raise ValueError("unsupported target position: %r" % (target_pos,))
    return _TARGET_POSITION_ALIASES[key]


def _size_label(size_mib: Any) -> str:
    try:
        val = float(size_mib)
    except Exception:
        return str(size_mib)
    if abs(val - round(val)) < 1e-9:
        return str(int(round(val)))
    return ("%g" % val).replace(".", "p")


def _comment_line_of_bytes(n: int) -> str:
    if n < 3:
        raise ValueError("comment line too short: %d" % n)
    if n == 3:
        return "//"
    return "//" + ("x" * (n - 3))


def _comment_lines_for_bytes(n: int) -> List[str]:
    """Line-comment lines whose UTF-8 bytes including newlines sum to n."""
    if n <= 0:
        return []
    full = n // 96
    rem = n - full * 96
    lines: List[str] = []
    if rem in (1, 2):
        # Fold the too-short remainder into the previous line.
        full -= 1
        rem += 96
    if full > 0:
        lines.extend(["//" + ("x" * 93)] * full)  # 96 bytes with newline
    if rem:
        lines.append(_comment_line_of_bytes(rem))
    if _lines_bytes(lines) != n:
        raise AssertionError("comment bytes %d != %d" % (_lines_bytes(lines), n))
    return lines


def _target_layout(lang: str, size_mib: Any, target_pos: str,
                   low_density: bool = False) -> Dict[str, Any]:
    if lang not in ("js", "cs"):
        raise ValueError("unsupported target language: %r" % (lang,))
    target_pos = _normalize_target_pos(target_pos)
    target_bytes = int(round(float(size_mib) * 1024 * 1024))
    if target_bytes <= 0:
        raise ValueError("size_mib must be positive")
    top, method, tail = _target_lines(lang)
    target_method_bytes = _lines_bytes(method)
    if target_method_bytes > TARGET_METHOD_MAX_BYTES:
        raise AssertionError("target method exceeds 4 KiB")
    fixed_bytes = _lines_bytes(top) + target_method_bytes + _lines_bytes(tail)
    tolerance = max(TARGET_SIZE_TOLERANCE_MIN,
                    int(target_bytes * TARGET_SIZE_TOLERANCE_RATIO))
    if low_density:
        budget = target_bytes - fixed_bytes
        if budget < 0:
            raise ValueError("size too small for low-density file")
        if target_pos == "head":
            pre_bytes, post_bytes = 0, budget
        elif target_pos == "middle":
            pre_bytes = budget // 2
            post_bytes = budget - pre_bytes
        else:
            pre_bytes, post_bytes = budget, 0
        pre_lines = _comment_lines_for_bytes(pre_bytes)
        post_lines = _comment_lines_for_bytes(post_bytes)
        target_line = len(top) + len(pre_lines) + 1
        total_lines = len(top) + len(pre_lines) + len(method) + len(post_lines) + len(tail)
        return {
            "lang": lang, "target_pos": target_pos, "low_density": True,
            "requested_bytes": target_bytes, "target_bytes": target_bytes,
            "actual_bytes": target_bytes, "tolerance_bytes": tolerance,
            "filler_count": 0, "pre_filler_count": 0, "post_filler_count": 0,
            "pre_comment_bytes": pre_bytes, "post_comment_bytes": post_bytes,
            "pre_comment_lines": len(pre_lines), "post_comment_lines": len(post_lines),
            "target_method_start_line": target_line,
            "target_method_lines": len(method),
            "target_method_bytes": target_method_bytes,
            "target_op_line": target_line + TARGET_OP_REL_LINE,
            "target_op_col": TARGET_OP_COL,
            "target_op_kind": TARGET_OP_KIND,
            "target_ops_expected": TARGET_OP_EXPECTED,
            "target_op_range": list(TARGET_OP_RANGE),
            "total_lines": total_lines,
            "target_method_sha256": _sha256_text("\n".join(method)),
            "target_method_text": "\n".join(method),
        }
    filler = _filler_method_lines(lang, 1)
    filler_bytes = _lines_bytes(filler)
    filler_lines = len(filler)
    n_est = max(1, int(round((target_bytes - fixed_bytes) / filler_bytes)))
    # round-to-nearest then pick the nearest legal count
    best_n, best_diff = n_est, None
    for cand_n in (n_est - 1, n_est, n_est + 1):
        if cand_n < 1:
            continue
        actual = fixed_bytes + cand_n * filler_bytes
        diff = abs(actual - target_bytes)
        if best_diff is None or diff < best_diff:
            best_n, best_diff = cand_n, diff
    n = best_n
    actual_bytes = fixed_bytes + n * filler_bytes
    if abs(actual_bytes - target_bytes) > tolerance:
        raise ValueError("cannot fit target %d within %d bytes (got %d)" %
                         (target_bytes, tolerance, actual_bytes))
    if target_pos == "head":
        pre, post = 0, n
    elif target_pos == "middle":
        pre = n // 2
        post = n - pre
    else:
        pre, post = n, 0
    target_line = len(top) + pre * filler_lines + 1
    total_lines = len(top) + n * filler_lines + len(method) + len(tail)
    return {
        "lang": lang, "target_pos": target_pos, "low_density": False,
        "requested_bytes": target_bytes, "target_bytes": target_bytes,
        "actual_bytes": actual_bytes, "tolerance_bytes": tolerance,
        "filler_count": n, "pre_filler_count": pre, "post_filler_count": post,
        "pre_comment_bytes": 0, "post_comment_bytes": 0,
        "pre_comment_lines": 0, "post_comment_lines": 0,
        "target_method_start_line": target_line,
        "target_method_lines": len(method),
        "target_method_bytes": target_method_bytes,
        "target_op_line": target_line + TARGET_OP_REL_LINE,
        "target_op_col": TARGET_OP_COL,
        "target_op_kind": TARGET_OP_KIND,
        "target_ops_expected": TARGET_OP_EXPECTED,
        "target_op_range": list(TARGET_OP_RANGE),
        "total_lines": total_lines,
        "filler_method_bytes": filler_bytes,
        "filler_method_lines": filler_lines,
        "target_method_sha256": _sha256_text("\n".join(method)),
        "target_method_text": "\n".join(method),
    }


def plan_target_file(lang: str, size_mib: Any, target_pos: str,
                     low_density: bool = False) -> Dict[str, Any]:
    """Return layout metadata without materialising multi-MiB strings."""
    plan = _target_layout(lang, size_mib, target_pos, low_density)
    out = dict(plan)
    out.pop("target_method_text", None)
    out["target_method_dependency"] = (
        "helper targetHelper/TargetHelper + fields outVal/state "
        "(identical for every size/position)")
    out["filler_contract"] = (
        "each filler method has a local declaration, local read, field write, "
        "field read and helper call; filler uses only pad/padHelper and never "
        "calls the target")
    return out


def _render_target_source(lang: str, size_mib: Any, target_pos: str,
                          low_density: bool = False) -> Tuple[str, Dict[str, Any]]:
    plan = _target_layout(lang, size_mib, target_pos, low_density)
    top, method, tail = _target_lines(lang)
    if low_density:
        pre_lines = _comment_lines_for_bytes(plan["pre_comment_bytes"])
        post_lines = _comment_lines_for_bytes(plan["post_comment_bytes"])
        lines = top + pre_lines + method + post_lines + tail
    else:
        fillers = []
        for idx in range(1, plan["filler_count"] + 1):
            fillers.extend(_filler_method_lines(lang, idx))
        pre_lines = fillers[:plan["pre_filler_count"] * plan["filler_method_lines"]]
        post_lines = fillers[plan["pre_filler_count"] * plan["filler_method_lines"]:]
        lines = top + pre_lines + method + post_lines + tail
    source = "\n".join(lines) + "\n"
    if len(source.encode("utf8")) != plan["actual_bytes"]:
        raise AssertionError("rendered bytes %d != planned %d" %
                             (len(source.encode("utf8")), plan["actual_bytes"]))
    return source, plan


def make_target_js(index: int = 0, size_mib: Any = 1, target_pos: str = "head",
                   low_density: bool = False) -> str:
    del index  # replica number; target and filler content are fixed per size/pos
    return _render_target_source("js", size_mib, target_pos, low_density)[0]


def make_target_cs(index: int = 0, size_mib: Any = 1, target_pos: str = "head",
                   low_density: bool = False) -> str:
    del index
    return _render_target_source("cs", size_mib, target_pos, low_density)[0]


def target_path(lang: str, size_mib: Any, target_pos: str,
                low_density: bool = False) -> str:
    ext = EXTENSIONS[lang]
    target_pos = _normalize_target_pos(target_pos)
    label = _size_label(size_mib)
    if low_density:
        if target_pos == "middle":
            return "perf/%s-%smib-lowdensity.%s" % (lang, label, ext)
        return "perf/%s-%smib-lowdensity-%s.%s" % (lang, label, target_pos, ext)
    return "perf/%s-%smib-%s.%s" % (lang, label, target_pos, ext)


def generate_target_workspace(dest: Path, lang: str, size_mib: Any,
                              target_pos: str, index: int = 0,
                              low_density: bool = False) -> Dict[str, Any]:
    """Write one B4.1 target file (the workspace contains only that file)."""
    dest = Path(dest)
    target_pos = _normalize_target_pos(target_pos)
    dest.mkdir(parents=True, exist_ok=True)
    path = target_path(lang, size_mib, target_pos, low_density)
    source = (make_target_js if lang == "js" else make_target_cs)(
        index, size_mib, target_pos, low_density)
    full = dest / path
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(source, encoding="utf8")
    plan = plan_target_file(lang, size_mib, target_pos, low_density)
    entry_name = TARGET_ENTRY_JS if lang == "js" else TARGET_ENTRY_CS
    entry = "%s::%s" % (path, entry_name)
    op_id = "op:%s:L%d:C%d:%s:1" % (path, plan["target_op_line"],
                                    plan["target_op_col"], plan["target_op_kind"])
    out = dict(plan)
    out.update({
        "workspace": str(dest),
        "path": path,
        "entry": entry,
        "target_op_id": op_id,
        "source_sha256": _sha256_text(source),
        "source_bytes": len(source.encode("utf8")),
        "source_lines": source.count("\n"),
        "replica_index": int(index),
    })
    return out


def _target_combinations() -> List[Dict[str, Any]]:
    combos: List[Dict[str, Any]] = []
    for lang in ("js", "cs"):
        for size_mib in TARGET_SIZE_MIB:
            for pos in TARGET_POSITIONS:
                plan = plan_target_file(lang, size_mib, pos)
                path = target_path(lang, size_mib, pos)
                entry_name = TARGET_ENTRY_JS if lang == "js" else TARGET_ENTRY_CS
                cid = "%s-%dmib-%s" % (lang, size_mib, pos)
                combos.append({
                    "id": cid,
                    "lang": lang,
                    "language": LANG_NAMES[lang],
                    "size_mib": size_mib,
                    "target_pos": pos,
                    "path": path,
                    "entry": "%s::%s" % (path, entry_name),
                    "target_op_id": "op:%s:L%d:C%d:%s:1" % (
                        path, plan["target_op_line"], plan["target_op_col"],
                        plan["target_op_kind"]),
                    **plan,
                })
    return combos


def _low_density_combinations() -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for lang in ("js", "cs"):
        for size_mib in TARGET_SIZE_MIB:
            pos = "middle"
            plan = plan_target_file(lang, size_mib, pos, low_density=True)
            path = target_path(lang, size_mib, pos, low_density=True)
            entry_name = TARGET_ENTRY_JS if lang == "js" else TARGET_ENTRY_CS
            out.append({
                "id": "%s-%dmib-lowdensity" % (lang, size_mib),
                "lang": lang,
                "language": LANG_NAMES[lang],
                "size_mib": size_mib,
                "target_pos": pos,
                "path": path,
                "entry": "%s::%s" % (path, entry_name),
                "target_op_id": "op:%s:L%d:C%d:%s:1" % (
                    path, plan["target_op_line"], plan["target_op_col"],
                    plan["target_op_kind"]),
                **plan,
            })
    return out


# ---------------------------------------------------------------------------
# B4.2 70k anti-spin generator (same layout/targets as backend_g3._check_anti_spin)
# ---------------------------------------------------------------------------

ANTI_SPIN_TARGET_COL = 5


def make_70k_source() -> str:
    """Reproduce the JS source generated by backend_g3._check_anti_spin."""
    n = ANTI_SPIN_N
    lines: List[str] = ["function helper_spin(x, y) { return x; }"]
    for cls, kind, pos in ANTI_SPIN_CLASSES:
        lines.append("class %s {" % cls)
        lines.append("  run() {")
        for i in range(n):
            if kind == "write":
                if i == pos:
                    lines.append("    this.value = Math.min(%d, 99);" % i)
                else:
                    lines.append("    this.value = %d;" % i)
            else:
                if i == pos:
                    lines.append("    helper_spin(%d, 99);" % i)
                else:
                    lines.append("    helper_spin(%d);" % i)
        lines.append("  }")
        lines.append("}")
    lines.append("class %s {" % ANTI_SPIN_CONST_CLASS)
    lines.append("  run() {")
    for i in range(n):
        val = ANTI_SPIN_CONST_VALUE if i == n // 2 else i
        lines.append("    this.value = %d;" % val)
    lines.append("  }")
    lines.append("}")
    return "\n".join(lines) + "\n"


def anti_spin_metadata() -> Dict[str, Any]:
    n = ANTI_SPIN_N
    scenarios: List[Dict[str, Any]] = []
    # helper line 1; each scenario: class + run + n ops + } + } = n + 4 lines
    cursor = 2  # first class line (1-based)
    for cls, kind, pos in ANTI_SPIN_CLASSES:
        run_line = cursor + 1
        first_op = run_line + 1
        anomaly_line = first_op + pos
        first_normal = first_op + (1 if pos == 0 else 0)
        op_kind = "write" if kind == "write" else "call"
        scenarios.append({
            "class": cls,
            "kind": kind,
            "position": pos,
            "entry": "%s::%s.run" % (ANTI_SPIN_PATH, cls),
            "run_line": run_line,
            "first_op_line": first_op,
            "anomaly_line": anomaly_line,
            "anomaly_col": ANTI_SPIN_TARGET_COL,
            "anomaly_op_id": "op:%s:L%d:C%d:%s:1" % (
                ANTI_SPIN_PATH, anomaly_line, ANTI_SPIN_TARGET_COL, op_kind),
            "first_normal_line": first_normal,
            "normal_group_count": n - 1,
            "anomaly_group_count": 1,
            "ops_total": n,
        })
        cursor += n + 4
    const_run_line = cursor + 1
    const_first_op = const_run_line + 1
    const_changed_line = const_first_op + n // 2
    const_scenario = {
        "class": ANTI_SPIN_CONST_CLASS,
        "entry": "%s::%s.run" % (ANTI_SPIN_PATH, ANTI_SPIN_CONST_CLASS),
        "run_line": const_run_line,
        "first_op_line": const_first_op,
        "changed_line": const_changed_line,
        "changed_col": ANTI_SPIN_TARGET_COL,
        "changed_value": str(ANTI_SPIN_CONST_VALUE),
        "changed_op_id": "op:%s:L%d:C%d:write:1" % (
            ANTI_SPIN_PATH, const_changed_line, ANTI_SPIN_TARGET_COL),
        "group_count": n,
        "representative_line": const_first_op,
        "representative_slot": "0",
    }
    total_lines = cursor + n + 4 - 1
    return {
        "path": ANTI_SPIN_PATH,
        "n": n,
        "primary_ops_total": 7 * n,
        "g3_reported_ops": 7 * n + 3,
        "total_lines": total_lines,
        "scenarios": scenarios,
        "const_variant": const_scenario,
    }


def make_70k_workspace(dest: Path) -> Dict[str, Any]:
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    source = make_70k_source()
    path = dest / ANTI_SPIN_PATH
    path.write_text(source, encoding="utf8")
    meta = anti_spin_metadata()
    meta.update({
        "workspace": str(dest),
        "source_bytes": len(source.encode("utf8")),
        "source_chars": len(source),
        "source_sha256": _sha256_text(source),
        "entry_targets": [s["entry"] for s in meta["scenarios"]]
                          + [meta["const_variant"]["entry"]],
    })
    if meta["total_lines"] != source.count("\n"):
        raise AssertionError("anti-spin line mismatch: %d != %d" %
                             (meta["total_lines"], source.count("\n")))
    return meta


def make_70k_cs_source() -> str:
    """C# logical twin used for the separate >=3-round B4.2 check."""
    n = ANTI_SPIN_N
    lines = ["public static class SpinHelper { public static int HelperSpin(int x, int y = 0) { return x; } }"]
    for cls, kind, pos in ANTI_SPIN_CLASSES:
        lines.append("public class %s {" % cls)
        lines.append("  public int value;")
        lines.append("  public void Run() {")
        for i in range(n):
            if kind == "write":
                if i == pos:
                    lines.append("    this.value = 9999;")
                else:
                    lines.append("    this.value = %d;" % i)
            else:
                if i == pos:
                    lines.append("    SpinHelper.HelperSpin(%d, 99);" % i)
                else:
                    lines.append("    SpinHelper.HelperSpin(%d);" % i)
        lines.append("  }")
        lines.append("}")
    lines.append("public class %s {" % ANTI_SPIN_CONST_CLASS)
    lines.append("  public int value;")
    lines.append("  public void Run() {")
    for i in range(n):
        val = ANTI_SPIN_CONST_VALUE if i == n // 2 else i
        lines.append("    this.value = %d;" % val)
    lines.append("  }")
    lines.append("}")
    return "\n".join(lines) + "\n"


def anti_spin_cs_metadata() -> Dict[str, Any]:
    n = ANTI_SPIN_N
    scenarios: List[Dict[str, Any]] = []
    cursor = 2  # helper on line 1, first class on line 2
    for cls, kind, pos in ANTI_SPIN_CLASSES:
        class_line = cursor
        run_line = class_line + 2
        first_op = run_line + 1
        anomaly_line = first_op + pos
        first_normal = first_op + (1 if pos == 0 else 0)
        op_kind = "write" if kind == "write" else "call"
        scenarios.append({
            "class": cls, "kind": kind, "position": pos,
            "entry": "spin.cs::%s.Run" % cls,
            "run_line": run_line, "first_op_line": first_op,
            "anomaly_line": anomaly_line, "anomaly_col": 5,
            "anomaly_op_id": "op:spin.cs:L%d:C5:%s:1" % (anomaly_line, op_kind),
            "first_normal_line": first_normal,
            "normal_group_count": n - 1, "anomaly_group_count": 1,
            "ops_total": n,
        })
        cursor += n + 5  # class, value, run, n ops, }, } = n + 5 lines
    const_run_line = cursor + 2
    const_first_op = const_run_line + 1
    const_changed_line = const_first_op + n // 2
    const_scenario = {
        "class": ANTI_SPIN_CONST_CLASS,
        "entry": "spin.cs::%s.Run" % ANTI_SPIN_CONST_CLASS,
        "run_line": const_run_line, "first_op_line": const_first_op,
        "changed_line": const_changed_line, "changed_col": 5,
        "changed_value": str(ANTI_SPIN_CONST_VALUE),
        "changed_op_id": "op:spin.cs:L%d:C5:write:1" % const_changed_line,
        "group_count": n, "representative_line": const_first_op,
        "representative_slot": "0",
    }
    total_lines = cursor + n + 5 - 1
    return {
        "language": "csharp", "path": "spin.cs", "n": n,
        "primary_ops_total": 7 * n, "total_lines": total_lines,
        "scenarios": scenarios, "const_variant": const_scenario,
    }


def make_70k_cs_workspace(dest: Path) -> Dict[str, Any]:
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    source = make_70k_cs_source()
    (dest / "spin.cs").write_text(source, encoding="utf8")
    meta = anti_spin_cs_metadata()
    meta.update({
        "workspace": str(dest),
        "source_bytes": len(source.encode("utf8")),
        "source_sha256": _sha256_text(source),
        "notes": "C# logical twin; primary ops 70,000; timing recorded separately",
    })
    if meta["total_lines"] != source.count("\n"):
        raise AssertionError("cs anti-spin line mismatch: %d != %d" %
                             (meta["total_lines"], source.count("\n")))
    return meta


# ---------------------------------------------------------------------------
# Minimal negative-case generators for B3.2 / B4.2
# ---------------------------------------------------------------------------


def _annotations_by_id(seeds: Any = DEFAULT_SEEDS) -> Dict[str, Dict[str, Any]]:
    return {row["id"]: row for row in generate_annotations(seeds)}


def _case_view(row: Dict[str, Any], extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    out = {
        "id": row["id"],
        "lang": row["lang"],
        "path": row["path"],
        "source": row["source"],
        "entry": row["entry"],
        "op_line": row["op_line"],
        "op_col": row["op_col"],
        "kind": row["kind"],
        "op_id": row["op_id"],
        "target_text": row["target_text"],
        "mode": row["mode"],
        "must_not_unique": row["must_not_unique"],
        "expected": row["expected"],
        "bindings": row["bindings"],
    }
    if extra:
        out.update(extra)
    return out


def make_closure_case(lang: str, variant: str = "modify") -> Dict[str, Any]:
    """B3.2-1: delete assignment / rename-shadow / escape a closure."""
    if lang not in ("js", "cs"):
        raise ValueError("bad lang")
    mapping = {
        "modify": "%s-c-03",
        "removed": "%s-c-01",
        "shadow": "%s-c-09",
        "escape": "%s-c-05",
    }
    if variant not in mapping:
        raise ValueError("bad closure variant: %r" % (variant,))
    cid = mapping[variant] % lang
    row = _annotations_by_id()[cid]
    extra = {
        "negative_variant": variant,
        "check_rule": (
            "modify: outer read must not be unique 13 or 92 (explicit unknown/"
            "capture/escape or multi-source); removed/shadow: outer read must be "
            "unique 13; escape: outer read must be multi/unknown with an "
            "escaped/capture gap. A result that propagates the initial 13 to "
            "the final read after a modifying closure call fails."),
    }
    return _case_view(row, extra)


def _same_line_lambda_source(lang: str, shifted: bool = False) -> str:
    if lang == "js":
        pre = ""
        if shifted:
            pre = ("  before() {\n"
                   "    // 中文填充一：移动前面的函数行数\n"
                   "    // 中文填充二：字节列不受影响\n"
                   "    return 0;\n"
                   "  }\n")
        return (
            "class Case {\n"
            "  outVal = 0;\n"
            + pre +
            "  run(x) {\n"
            "    const keep = (y) => y + 1; const cap = () => { this.outVal = x; };\n"
            "    cap();\n"
            "  }\n"
            "}\n"
        )
    pre = ""
    if shifted:
        pre = ("  public void Before() {\n"
               "    // 中文填充一：移动前面的函数行数\n"
               "    // 中文填充二：字节列不受影响\n"
               "  }\n")
    return (
        "using System;\n"
        "public class Case {\n"
        "  public int outVal = 0;\n"
        + pre +
        "  public void Run(int x) {\n"
        "    Func<int, int> keep = (y) => y + 1; Action cap = () => { this.outVal = x; };\n"
        "    cap();\n"
        "  }\n"
        "}\n"
    )


def make_same_line_lambda_case(lang: str, shifted: bool = False) -> Dict[str, Any]:
    """B3.2-3: two lambdas on one line, only the second captures parameter x."""
    source = _same_line_lambda_source(lang, shifted)
    ext = EXTENSIONS[lang]
    path = "negatives/same-line-lambda%s.%s" % ("-shifted" if shifted else "", ext)
    target = _span(source, "this.outVal = x;", "this.outVal")
    param_line = "run(x)" if lang == "js" else "public void Run(int x)"
    param = _span(source, param_line, "x")
    y_param = _span(source, "const keep = (y) => y + 1;" if lang == "js"
                    else "Func<int, int> keep = (y) => y + 1;", "y")
    return {
        "id": "b3.2-3-%s-%s" % (lang, "shifted" if shifted else "base"),
        "lang": lang,
        "path": path,
        "source": source,
        "source_sha256": _sha256_text(source),
        "shifted": bool(shifted),
        "target_line": target["line"],
        "target_col": target["col"],
        "target_kind": "write",
        "target_op_id": "op:%s:L%d:C%d:write:1" % (
            path, target["line"], target["col"]),
        "captured_parameter": {"name": "x", **param},
        "non_capturing_parameter": {"name": "y", **y_param},
        "expected": {
            "only_second_lambda_captures_x": True,
            "target_origin_kind": "parameter",
            "target_binding_name": "x",
            "must_not_use_y": True,
            "no_wrapper_pseudo_coordinates": True,
            "duplicate_methods_forbidden": True,
        },
        "check_rule": (
            "Query inspect/trace for the exact op ID at target_line/target_col "
            "(and the enclosing lambda) in both base and shifted sources. The "
            "write target must bind parameter x declared at captured_parameter; "
            "column of this.outVal is identical in both variants (line shifts "
            "only), and no operation/entity lies outside a real source span. "
            "Wrapper-generated pseudo coordinates or duplicate methods fail."),
        "byte_column_preserved": target["col"],
    }


def _force_true_case(lang: str) -> Dict[str, Any]:
    js = lang == "js"
    body = ("let z = 13;\nif (ok) { z = 92; }\nok = true;\n"
            "if (ok) { this.outVal = z; }"
            if js else
            "int z = 13;\nif (ok) { z = 92; }\nok = true;\n"
            "if (ok) { this.outVal = z; }")
    src = _wrap(lang, body, params=[{"name": "ok", "type": "bool"}])
    path = "negatives/force-true-%s.%s" % (lang, EXTENSIONS[lang])
    op = _op(src, path, "write", "if (ok) { this.outVal = z; }", "this.outVal")
    b_z = _binding(src, "z", "local", ("let z = 13;" if js else "int z = 13;"), "z")
    b_ok = _binding(src, "ok", "parameter",
                    "run(ok)" if js else "public void Run(bool ok)", "ok")
    ev_init = _make_event(src, "z", "init", ("let z = 13;" if js else "int z = 13;"),
                          "z", value="13")
    ev_92 = _make_event(src, "z", "assign", "z = 92;", "z", value="92",
                        conditions=[("ok", True)])
    exp = _input_expectation(text="z", selector=_select_write(),
                             origin_kinds=["literal", "unknown"], multi_source=None,
                             values=["13", "92"],
                             gaps_any=["multiple_sources", "uninitialized_or_unknown"],
                             forbidden_unique_values=["13", "92"],
                             allowed_unknown_gaps=["uninitialized_or_unknown",
                                                   "multiple_sources"],
                             allowed_unknown_kinds=["unknown", "field"],
                             allow_multi=True)
    row = _annotate(lang, "force-%s" % lang, "short_circuit_loops", src, path,
                    "%s::Case.%s" % (path, "run" if js else "Run"), op,
                    "not_unique", [exp], bindings=[b_z, b_ok],
                    must_not_unique=True,
                    forbidden_unique_values=["13", "92"],
                    notes=["forcing ok=true after the conditional write must "
                           "not retroactively make 92 definite"])
    return _case_view(row, {
        "events": [_event_source_entry(ev_init), _event_source_entry(ev_92)],
        "negative_variant": "force_true",
        "check_rule": ("forcing ok=true after the conditional write must keep "
                       "both 13 and 92 (or explicit unknown); unique 92 or 13 fails"),
    })


def make_conditional_case(lang: str, variant: str = "keep") -> Dict[str, Any]:
    """B3.2-4: keep / negate / force / && RHS / || RHS / switch / loop."""
    if variant in ("keep", "negate", "and_rhs", "or_rhs", "switch", "loop"):
        ids = {"keep": "%s-l-01", "negate": "%s-l-02", "and_rhs": "%s-l-05",
               "or_rhs": "%s-l-06", "switch": "%s-l-09", "loop": "%s-l-07"}
        row = _annotations_by_id()[ids[variant] % lang]
        extra = {
            "negative_variant": variant,
            "expected": dict(row["expected"], expected_values=[
                92] if variant == "keep" else ([13] if variant == "negate" else
                                               ["13", "92"] if variant in ("and_rhs", "or_rhs", "loop")
                                               else ["13", "92"])),
            "check_rule": {
                "keep": "same guard: unique 92 is required; reporting 13 fails.",
                "negate": "opposite guard polarity: unique 13 is required; reporting 92 fails.",
                "and_rhs": "&& RHS write is conditional: {13,92} or explicit unknown; a unique 92 or 13 fails.",
                "or_rhs": "|| RHS polarity is ok=false: {13,92} or explicit unknown; a unique value fails.",
                "switch": "switch write cannot be proven definite: multi/unknown; unique 13 or 92 fails.",
                "loop": "loop body may not execute: {13,92} plus loop_may_not_execute; unique 92 fails.",
            }[variant],
        }
        return _case_view(row, extra)
    if variant == "force":
        return _force_true_case(lang)
    raise ValueError("bad conditional variant: %r" % (variant,))


def make_versioned_source(lang: str, value: int, *, class_name: str = "Case") -> str:
    body = "this.outVal = %d;" % int(value)
    return _wrap(lang, body, class_name=class_name)


def make_versioned_workspace(dest: Path, value: int, lang: str = "js",
                             path: str = "same") -> Dict[str, Any]:
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    rel = "%s.%s" % (path, EXTENSIONS[lang])
    source = make_versioned_source(lang, value)
    full = dest / rel
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(source, encoding="utf8")
    entry = "%s::%s.%s" % (rel, "Case", "run" if lang == "js" else "Run")
    op = _op(source, rel, "write", "this.outVal = %d;" % int(value), "this.outVal")
    return {"path": rel, "source": source, "entry": entry,
            "op_line": op["line"], "op_col": op["col"], "op_id": op["op_id"],
            "value": int(value), "sha256": _sha256_text(source)}


def make_samename_workspace(dest: Path, variant: str = "method",
                            lang: Optional[str] = None) -> Dict[str, Any]:
    """B3.2-2 minimal workspaces: same method / same script / type / import."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    if variant == "method":
        lang = lang or "js"
        js = lang == "js"
        src = _wrap_methods(lang, [], classes=[
            ("Left", [{"name": "outVal", "init": "0"}],
             [("run" if js else "Run", [], "this.outVal = 13;")]),
            ("Right", [{"name": "outVal", "init": "0"}],
             [("run" if js else "Run", [], "this.outVal = 92;")]),
        ])
        rel = "same-method.%s" % EXTENSIONS[lang]
        (dest / rel).write_text(src, encoding="utf8")
        return {"variant": variant, "lang": lang, "files": [rel],
                "source": src, "target_entry": "%s::Right.%s" % (
                    rel, "run" if js else "Run"),
                "expected_value": 92, "forbidden_value": 13,
                "check_rule": "query Right method; 13 from Left is a mix-up"}
    if variant == "script":
        lang = lang or "js"
        js = lang == "js"
        files = {}
        for sub, val, side in (("a", 13, "Left"), ("b", 92, "Right")):
            src = _wrap(lang, "this.outVal = %d;" % val)
            rel = "%s/site.%s" % (sub, EXTENSIONS[lang])
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(src, encoding="utf8")
            files[rel] = src
        return {"variant": variant, "lang": lang, "files": sorted(files),
                "sources": files,
                "target_entry": "b/site.%s::Case.%s" % (
                    EXTENSIONS[lang], "run" if js else "Run"),
                "expected_value": 92, "forbidden_value": 13,
                "check_rule": "two scripts share basename site.<ext>; queries "
                              "must not reuse the other directory's value"}
    if variant == "type_decl":
        files = {
            "types.cs": ("public class Alpha { public int Value = 13; }\n"
                         "public class Beta { public int Value = 92; }\n"),
            "case_a.cs": ("public class Case {\n  public int outVal = 0;\n"
                          "  public void Run(Alpha obj) { this.outVal = obj.Value; }\n}\n"),
            "case_b.cs": ("public class Case {\n  public int outVal = 0;\n"
                          "  public void Run(Beta obj) { this.outVal = obj.Value; }\n}\n"),
        }
        for rel, src in files.items():
            (dest / rel).write_text(src, encoding="utf8")
        return {"variant": variant, "lang": "cs", "files": sorted(files),
                "sources": files,
                "local_fragment": "{ this.outVal = obj.Value; }",
                "local_fragment_changed_bytes": False,
                "changed": "parameter type Alpha -> Beta",
                "check_rule": "the local fragment bytes are identical but the "
                              "type declaration changes; new evidence must change "
                              "to 92 or become unknown (not stay 13); old snapshot "
                              "must keep 13"}
    if variant == "import":
        files = {
            "lib_a.js": "const value = 13;\nexport { value };\n",
            "lib_b.js": "const value = 92;\nexport { value };\n",
            "case_a.js": ("import { value } from './lib_a.js';\n"
                          "class Case { outVal = 0; run() { this.outVal = value; } }\n"),
            "case_b.js": ("import { value } from './lib_b.js';\n"
                          "class Case { outVal = 0; run() { this.outVal = value; } }\n"),
        }
        for rel, src in files.items():
            (dest / rel).write_text(src, encoding="utf8")
        return {"variant": variant, "lang": "js", "files": sorted(files),
                "sources": files,
                "local_fragment": "class Case { outVal = 0; run() { this.outVal = value; } }",
                "local_fragment_changed_bytes": False,
                "changed": "import target lib_a.js -> lib_b.js",
                "check_rule": "new evidence must change to 92 or unknown; old "
                              "snapshot must keep its 13/old result"}
    raise ValueError("bad samename variant: %r" % (variant,))


def make_budget_workspace(dest: Path, n_ops: int, lang: str = "js") -> Dict[str, Any]:
    """One function with exactly ``n_ops`` field-write operations (B3.2-6)."""
    n_ops = int(n_ops)
    if n_ops < 1:
        raise ValueError("n_ops must be positive")
    js = lang == "js"
    body = "\n".join("this.outVal = %d;" % i for i in range(n_ops))
    source = _wrap(lang, body)
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    rel = "budget-%d.%s" % (n_ops, EXTENSIONS[lang])
    (dest / rel).write_text(source, encoding="utf8")
    entry = "%s::Case.%s" % (rel, "run" if js else "Run")
    first = _op(source, rel, "write", "this.outVal = 0;", "this.outVal")
    last = _op(source, rel, "write", "this.outVal = %d;" % (n_ops - 1), "this.outVal")
    return {
        "lang": lang, "path": rel, "source": source, "entry": entry,
        "op_count": n_ops, "first_op_id": first["op_id"],
        "last_op_id": last["op_id"],
        "first_op_line": first["line"], "last_op_line": last["line"],
        "first_op_col": first["col"], "last_op_col": last["col"],
        "source_bytes": len(source.encode("utf8")),
        "check_rule": "trace/inspect page sizes at 400/1225/2160 ops must keep "
                      "base operation IDs/order/count when evidence toggles; "
                      "evidence JSON must stay <=131072 bytes and omissions "
                      "must carry evidence_default/single-item markers",
    }


def make_query_state_workspace(dest: Path, lang: str = "js") -> Dict[str, Any]:
    """Two-function workspace used for query order/cache/read-only checks."""
    js = lang == "js"
    src = _wrap_methods(lang, [
        ("alpha" if js else "Alpha", [], "this.outVal = 13;"),
        ("beta" if js else "Beta", [], "this.outVal = 92;"),
    ])
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    rel = "query-state.%s" % EXTENSIONS[lang]
    (dest / rel).write_text(src, encoding="utf8")
    return {"lang": lang, "path": rel, "source": src,
            "entries": ["%s::Case.%s" % (rel, "alpha" if js else "Alpha"),
                        "%s::Case.%s" % (rel, "beta" if js else "Beta")],
            "expected_values": {"alpha": 13, "beta": 92},
            "check_rule": "normal/reverse/interleaved order, cleared cache, "
                          "reopen and read-only replay all return identical "
                          "evidence; no local cache state leaks across queries"}


# ---------------------------------------------------------------------------
# Frozen performance and negative specifications
# ---------------------------------------------------------------------------


def build_perf_spec() -> Dict[str, Any]:
    combos = _target_combinations()
    low = _low_density_combinations()
    anti = anti_spin_metadata()
    cs_anti = anti_spin_cs_metadata()
    source = make_70k_source()
    target_top_js, target_method_js, _ = _target_lines("js")
    target_top_cs, target_method_cs, _ = _target_lines("cs")
    return {
        "schema": SCHEMA_PERF_SPEC,
        "version": 1,
        "generator_module": "scripts/backend_r3_b_cases.py",
        "b4_1": {
            "sizes_mib": list(TARGET_SIZE_MIB),
            "languages": ["js", "cs"],
            "target_positions": list(TARGET_POSITIONS),
            "target_position_aliases": dict(_TARGET_POSITION_ALIASES),
            "combination_count": len(combos),
            "low_density_count": len(low),
            "size_rule": (
                "requested bytes = size_mib * 1024 * 1024; normal-density files "
                "are filled with whole independent methods only and land within "
                "max(4096, 2%) bytes of the request"),
            "position_rule": (
                "head: target first after fixed headers/fields; middle: first "
                "half of filler methods before target; tail: all filler before "
                "target; same filler set/content in all three positions"),
            "target_contract": {
                "one_target_method_per_file": True,
                "method_max_bytes": TARGET_METHOD_MAX_BYTES,
                "ops_expected": TARGET_OP_EXPECTED,
                "ops_range": list(TARGET_OP_RANGE),
                "target_op_relative_line_offset": TARGET_OP_REL_LINE,
                "target_op_col": TARGET_OP_COL,
                "target_op_kind": TARGET_OP_KIND,
                "target_method_sha256_js": _sha256_text("\n".join(target_method_js)),
                "target_method_sha256_cs": _sha256_text("\n".join(target_method_cs)),
                "target_method_bytes_js": _lines_bytes(target_method_js),
                "target_method_bytes_cs": _lines_bytes(target_method_cs),
                "target_method_text_js": "\n".join(target_method_js),
                "target_method_text_cs": "\n".join(target_method_cs),
                "dependencies": (
                    "fixed targetHelper/TargetHelper helper plus fields "
                    "outVal/state; identical for every size and position and "
                    "never touched by filler methods"),
            },
            "filler_contract": {
                "each_method": (
                    "local declaration + local read + field write + field read "
                    "+ helper call; unique method/local names; uses pad/padHelper"),
                "no_comments_only_fill": True,
                "filler_count_per_combo": {
                    c["id"]: c["filler_count"] for c in combos
                },
                "target_method_independent_of_filler": True,
            },
            "low_density_rule": (
                "same target method/dependencies and same byte budget, padding "
                "is line comments only (diagnostic, not the density sample)"),
            "generator_api": {
                "make_target_js": "make_target_js(index, size_mib, target_pos, low_density=False) -> str",
                "make_target_cs": "make_target_cs(index, size_mib, target_pos, low_density=False) -> str",
                "plan": "plan_target_file(lang, size_mib, target_pos, low_density=False) -> dict",
                "workspace": "generate_target_workspace(dest, lang, size_mib, target_pos, index=0, low_density=False) -> dict",
                "no_large_source_in_frozen_json": True,
            },
            "combinations": combos,
            "low_density": low,
            "required_measurements": {
                "cold_repeats_min_per_combo": 5,
                "hot_interleaved_min_per_store": 100,
                "commands": ["inspect", "trace", "query_request"],
                "no_evidence_for_hot_metric": False,
                "report_median_p95_max_and_raw": True,
                "require_local_path_hit": True,
                "parsed_unrelated_function_bodies_max": 0,
                "full_source_decompressed_bytes_max_1mib": 1024 * 1024,
                "extra_metadata_decoded_bytes_max_2mib": 2 * 1024 * 1024,
                "cold_median_32mib_max_ms": 300,
                "cold_median_32mib_vs_8mib_rule": "<= 2 * 8MiB median + 30 ms",
                "hot_p95_max_ms": 100,
                "cold_peak_mib_max_8mib_and_32mib": 200,
            },
        },
        "b4_2": {
            "n": ANTI_SPIN_N,
            "path": ANTI_SPIN_PATH,
            "primary_ops_total": anti["primary_ops_total"],
            "g3_reported_ops": anti["g3_reported_ops"],
            "total_lines": anti["total_lines"],
            "source_bytes": len(source.encode("utf8")),
            "source_sha256": _sha256_text(source),
            "scenario_count": len(anti["scenarios"]),
            "scenarios": anti["scenarios"],
            "const_variant": anti["const_variant"],
            "generator_api": {
                "source": "make_70k_source() -> str",
                "workspace": "make_70k_workspace(dest) -> dict",
                "same_layout_as": "scripts/backend_g3.py::_check_anti_spin",
            },
            "required_measurements": {
                "commands": ["compare", "trace", "inspect"],
                "rounds_min": 3,
                "cold_per_process": True,
                "target_addresses_exported_by_independent_process": True,
                "no_warmup_of_target_before_cold": True,
                "per_round_all_7_positions_each_cold_once": True,
                "original_g3_total_preserved": True,
                "build_budget_relative_to_r2": {
                    "write_peak": 1.30, "build_time": 1.30, "db_volume": 1.30,
                    "min_pairs": 3,
                },
            },
            "workload_assertions": {
                "parsed_independent_sibling_function_bodies_max": 0,
                "full_file_source_reconstruction_max": 0,
                "full_file_source_parse_max": 0,
                "target_own_10000_ops_may_be_scanned": True,
                "must_not_truncate_target_function": True,
                "must_not_replace_full_extraction_with_target_only_for_g3": True,
                "cold_inspect_median_seconds_max": 1.5,
                "cold_inspect_median_relative_to_r2_max": 0.40,
                "cold_inspect_p95_seconds_max": 2.5,
                "each_position_median_better_than_r2": True,
                "compare_trace_median_relative_to_r2_max": 1.2,
                "compare_trace_slack_ms": 10.0,
                "first_screen_anomaly_visible": True,
                "normal_group_count": ANTI_SPIN_N - 1,
                "kind_total_count": ANTI_SPIN_N,
                "const_slot_value": str(ANTI_SPIN_CONST_VALUE),
                "const_changed_line": anti["const_variant"]["changed_line"],
                "const_representative_line": anti["const_variant"]["representative_line"],
                "op_id_and_coordinate_consistent": True,
                "original_g3_records_retained": True,
                "cs_twin_min_rounds": 3,
            },
            "csharp_twin": {
                "language": "csharp",
                "generator": "make_70k_cs_workspace(dest) -> dict",
                "path": cs_anti["path"],
                "primary_ops_total": cs_anti["primary_ops_total"],
                "total_lines": cs_anti["total_lines"],
                "source_sha256": _sha256_text(make_70k_cs_source()),
                "scenarios": cs_anti["scenarios"],
                "const_variant": cs_anti["const_variant"],
                "required_measurements": {
                    "rounds_min": 3, "separate_timing": True,
                    "same_workload_and_accuracy_assertions": True,
                },
            },
        },
        "workload_families_total": len(combos) + 1,
        "fixture_note": (
            "Frozen perf-spec stores parameters, coordinates, hashes and the "
            "small fixed target method only; multi-MiB sources are regenerated "
            "deterministically by the generator functions."
        ),
    }


def build_negative_spec() -> Dict[str, Any]:
    cases: List[Dict[str, Any]] = []

    def add(cid: str, area: str, title: str, *, kinds: Sequence[str],
            langs: Sequence[str], generator: Optional[str] = None,
            params: Optional[Dict[str, Any]] = None,
            minimal_case: Optional[Dict[str, Any]] = None,
            check_rule: Sequence[str], must_fail_if: Sequence[str],
            evidence: Sequence[str] = ()) -> None:
        cases.append({
            "id": cid, "area": area, "title": title, "kinds": list(kinds),
            "languages": list(langs), "generator": generator,
            "params": params or {}, "minimal_case": minimal_case or {},
            "check_rule": list(check_rule), "must_fail_if": list(must_fail_if),
            "evidence": list(evidence),
        })

    both = ["js", "cs"]
    # --- B3.2-1 closure modification / deletion / shadow / escape.
    add("b32-1-closure-modify", "B3.2-1", "闭包修改外层 x 后读取",
        kinds=["source"], langs=both, generator="make_closure_case",
        params={"variant": "modify"},
        minimal_case={"note": "outer let x=13; closure sets x=92; call; read x"},
        check_rule=["outer read must be multi-source or explicit escaped/capture/unknown; never unique 13 or 92",
                    "closure call must not leave the initial 13 as the only source"],
        must_fail_if=["evidence reports unique literal 13 after a modifying closure call",
                      "evidence reports unique 92 with no multi/capture/escape marker"])
    add("b32-1-closure-delete-assignment", "B3.2-1", "删除闭包内赋值后读取",
        kinds=["source"], langs=both, generator="make_closure_case",
        params={"variant": "removed"},
        minimal_case={"note": "same outer x=13; closure no longer assigns x"},
        check_rule=["outer read becomes unique 13 (the closure is read-only)"],
        must_fail_if=["result stays multi/unknown solely because a stale capture record was reused",
                      "result reports 92"])
    add("b32-1-closure-shadow", "B3.2-1", "闭包内换名/遮蔽后外层仍为 13",
        kinds=["source"], langs=both, generator="make_closure_case",
        params={"variant": "shadow"},
        check_rule=["outer binding is not modified; unique 13 is expected"],
        must_fail_if=["inner shadowing x=92 leaks into outer source",
                      "outer evidence is unknown only because the inner capture was not scoped"])
    add("b32-1-closure-escape", "B3.2-1", "闭包逃逸后读取",
        kinds=["source"], langs=both, generator="make_closure_case",
        params={"variant": "escape"},
        check_rule=["outer read is multi-source/unknown with escaped_or_unknown or callback/capture gap"],
        must_fail_if=["unique 13 or 92 without a gap after the closure escapes",
                      "escape is silently dropped because the closure is never called locally"])
    # --- B3.2-2 same-name methods/scripts/types/imports/snapshots.
    add("b32-2-same-name-method", "B3.2-2", "同名方法候选不得混用",
        kinds=["source"], langs=both, generator="make_samename_workspace",
        params={"variant": "method"},
        minimal_case={"note": "Left.run writes 13, Right.run writes 92; query Right"},
        check_rule=["Right evidence must be 92; Left 13 is only allowed in unresolved candidates, never as resolved value"],
        must_fail_if=["resolved value 13", "operation ID or caller from Left"])
    add("b32-2-same-name-script", "B3.2-2", "同名脚本（不同目录）不得混用",
        kinds=["source"], langs=both, generator="make_samename_workspace",
        params={"variant": "script"},
        minimal_case={"note": "a/site and b/site share basename, different values"},
        check_rule=["query each path separately; evidence belongs to the queried path/workspace"],
        must_fail_if=["querying b/site returns a/site value or vice versa",
                      "cache key ignores directory/path"])
    add("b32-2-type-decl-change", "B3.2-2", "仅改类型声明保持局部片段字节不变",
        kinds=["source", "mutation"], langs=["cs"],
        generator="make_samename_workspace", params={"variant": "type_decl"},
        minimal_case={"note": "Run(Alpha obj) vs Run(Beta obj) with identical body bytes"},
        check_rule=["new evidence changes to 92 or unknown; old snapshot evidence stays 13"],
        must_fail_if=["local fragment cache ignores the type declaration",
                      "unique 13 survives after switching Alpha to Beta"])
    add("b32-2-import-target-change", "B3.2-2", "仅改导入目标保持局部片段字节不变",
        kinds=["source", "mutation"], langs=["js"],
        generator="make_samename_workspace", params={"variant": "import"},
        minimal_case={"note": "import value from lib_a vs lib_b; same class body"},
        check_rule=["new evidence changes to 92 or unknown; old snapshot untouched"],
        must_fail_if=["unique 13 survives after switching the import target",
                      "cache key ignores imported file identity"])
    add("b32-2-same-path-cross-snapshot", "B3.2-2", "同路径跨快照不得串用",
        kinds=["source", "mutation"], langs=both,
        generator="make_versioned_workspace",
        params={"values": [13, 92], "same_relative_path": "same.<ext>"},
        minimal_case={"note": "publish vA value 13, then vB value 92 at same relative path; query both"},
        check_rule=["querying snapshot A after B returns A's 13 and A's evidence IDs; B returns 92",
                    "reopen and read-only replay agree; no cache keyed only by path/text"],
        must_fail_if=["snapshot A now returns 92", "cached evidence from B used for A",
                      "same relative path collapses two immutable partitions"])
    add("b32-2-external-capture-snapshot", "B3.2-2", "外部捕获变化跨快照",
        kinds=["source", "mutation"], langs=both,
        generator="make_versioned_workspace",
        params={"values": [13, 92], "note": "wrap captured value change as same-path snapshot"},
        check_rule=["changing only an outer binding changes the new result or makes it explicitly unknown; old snapshot unchanged"],
        must_fail_if=["stale captured value 13 reported as definite in new snapshot",
                      "unknown capture promoted to literal"])
    # --- B3.2-3 same-line lambdas / shifted Chinese columns.
    add("b32-3-two-lambdas-one-capture", "B3.2-3", "同行两个 lambda 只有一个捕获参数",
        kinds=["source"], langs=both, generator="make_same_line_lambda_case",
        params={"shifted": False},
        minimal_case={"note": "keep(y) and cap() on one line; only cap captures x"},
        check_rule=["target write binds parameter x at captured_parameter span; y is not used",
                    "no duplicate methods/entities for the two lambdas"],
        must_fail_if=["target origin uses y or literal",
                      "one of the lambdas disappears or is duplicated"])
    add("b32-3-shifted-chinese-column", "B3.2-3", "移动前函数并插入中文后列不变",
        kinds=["source", "coordinate"], langs=both,
        generator="make_same_line_lambda_case", params={"shifted": True},
        minimal_case={"note": "insert Before() with Chinese comments before Run; target line shifts, byte column does not"},
        check_rule=["target line shifts by the inserted line count; byte column equals base target_col",
                    "inspect/trace by the new absolute op ID resolves the same parameter x"],
        must_fail_if=["column changes because chars were counted instead of UTF-8 bytes",
                      "op ID uses a relative/wrapped line or stale old line",
                      "temporary wrapper pseudo coordinates appear outside real source spans"])
    add("b32-3-no-wrapper-pseudo-coords", "B3.2-3", "临时包装不得产生伪坐标/重复方法",
        kinds=["source", "negative"], langs=both,
        generator="make_same_line_lambda_case", params={"shifted": True},
        check_rule=["every indexed operation/binding span maps back into real source text; unique owners; no synthetic wrapper methods"],
        must_fail_if=["coordinate outside source file/lines", "duplicate method entries or duplicated source text"])
    # --- B3.2-4 initial 13 / conditional 92 variants.
    add("b32-4-keep-92", "B3.2-4", "保持条件时唯一 92",
        kinds=["source"], langs=both, generator="make_conditional_case",
        params={"variant": "keep"},
        check_rule=["same guard: 92 only; 13 must not appear as a source"],
        must_fail_if=["unique 13", "multi-source 13/92 when both guard conditions are identical"])
    add("b32-4-negate-13", "B3.2-4", "取反条件时唯一 13",
        kinds=["source"], langs=both, generator="make_conditional_case",
        params={"variant": "negate"},
        check_rule=["opposite polarity: 13 only; 92 must not appear"],
        must_fail_if=["unique 92", "condition direction ignored"])
    add("b32-4-force-true-two-sources", "B3.2-4", "强制设真后仍是两来源",
        kinds=["source"], langs=both, generator="make_conditional_case",
        params={"variant": "force"},
        minimal_case={"note": "initial 13; if(ok) z=92; ok=true; if(ok) read z"},
        check_rule=["13 and 92 both remain possible (or explicit unknown); forcing ok=true after the write must not retroactively make 92 definite"],
        must_fail_if=["unique 92", "unique 13", "silently dropping the conditional write"])
    add("b32-4-and-rhs", "B3.2-4", "&& 右侧写入必须带条件",
        kinds=["source"], langs=both, generator="make_conditional_case",
        params={"variant": "and_rhs"},
        check_rule=["&& RHS is conditional: {13,92} plus multiple_sources or explicit unknown"],
        must_fail_if=["unique 92", "condition ok=true omitted"])
    add("b32-4-or-rhs", "B3.2-4", "|| 右侧写入极性为 ok=false",
        kinds=["source"], langs=both, generator="make_conditional_case",
        params={"variant": "or_rhs"},
        check_rule=["|| RHS condition is ok=false: {13,92} plus multiple_sources or explicit unknown"],
        must_fail_if=["unique 92", "condition polarity recorded as ok=true"])
    add("b32-4-switch-context", "B3.2-4", "switch 分支写入不得唯一确定",
        kinds=["source"], langs=both, generator="make_conditional_case",
        params={"variant": "switch"},
        check_rule=["switch write remains multi/unknown; explicit uninitialized_or_unknown allowed"],
        must_fail_if=["unique 13 or 92", "switch branch treated as straight-line definite write"])
    add("b32-4-loop-context", "B3.2-4", "循环内写入必须保留 loop 缺口",
        kinds=["source"], langs=both, generator="make_conditional_case",
        params={"variant": "loop"},
        check_rule=["{13,92} with loop_may_not_execute + multiple_sources, or explicit unknown"],
        must_fail_if=["unique 92", "loop gap dropped while reporting a definite value"])
    # --- B3.2-5 query state, cache, snapshots, faults.
    add("b32-5-query-order", "B3.2-5", "正常/倒序/交错项目查询一致",
        kinds=["query_state"], langs=both, generator="make_query_state_workspace",
        check_rule=["run normal order, reverse order and interleaved project queries; evidence by op ID identical, values 13/92 unchanged"],
        must_fail_if=["order-dependent evidence", "project/snapshot state leaking between queries"])
    add("b32-5-clear-cache", "B3.2-5", "清空缓存后结果不变",
        kinds=["query_state"], langs=both, generator="make_query_state_workspace",
        check_rule=["clear every in-process cache between queries; repeat and compare raw evidence"],
        must_fail_if=["cleared cache returns different origin/gaps", "results depend on warm state"])
    add("b32-5-reopen-readonly-old", "B3.2-5", "进程重开/只读旧库一致",
        kinds=["query_state"], langs=both, generator="make_versioned_workspace",
        params={"values": [13, 92]},
        check_rule=["reopen in a new process read-only; same snapshots/evidence; DB file hashes unchanged before/after"],
        must_fail_if=["read-only open writes to DB", "reopened process reports empty/not found without gap"])
    add("b32-5-truncated-local-record", "B3.2-5", "截断局部记录不得错用他版",
        kinds=["mutation"], langs=both, generator="make_versioned_workspace",
        params={"values": [13, 92], "mutation": "truncate local record"},
        check_rule=["truncating a local flow/metadata record triggers recorded fallback or explicit gap; never silently returns the other version's value"],
        must_fail_if=["silent not-found without reason", "wrong version value used",
                      "fallback ratio denominator hidden"])
    add("b32-5-replace-version", "B3.2-5", "替换局部记录版本号不得错用",
        kinds=["mutation"], langs=both, generator="make_versioned_workspace",
        params={"values": [13, 92], "mutation": "replace record version"},
        check_rule=["version mismatch invalidates local record; recorded fallback or explicit gap; old/new versions never mixed"],
        must_fail_if=["new version uses old record", "stale record accepted because bytes/IDs match"])
    add("b32-5-lost-block", "B3.2-5", "模拟丢块必须显式回退/缺口",
        kinds=["mutation"], langs=both, generator="make_versioned_workspace",
        params={"values": [13, 92], "mutation": "drop one source block"},
        check_rule=["missing block triggers allowed full fallback or explicit gap; no partial/truncated source fed to local parser as success"],
        must_fail_if=["truncated Fragment parsed successfully", "value guessed from partial block"])
    add("b32-5-cancel-publish", "B3.2-5", "取消发布不得污染当前快照",
        kinds=["mutation"], langs=both, generator="make_versioned_workspace",
        params={"values": [13, 92], "mutation": "cancel publish mid-way"},
        check_rule=["cancelled publish leaves previous pointer/snapshot readable; no half-published partitions visible"],
        must_fail_if=["current snapshot becomes unreadable/partial", "new partial data visible after cancel"])
    add("b32-5-fallback-recorded", "B3.2-5", "允许回退但必须记录原因与分母",
        kinds=["report"], langs=both, generator="make_query_state_workspace",
        check_rule=["b/fallbacks.jsonl lists each fallback input, reason and denominators by files/functions/queries; no silent 'not found'"],
        must_fail_if=["fallback happens without record", "denominator omitted or zero-filled",
                      "full-file path claimed as local hit"])
    # --- B3.2-6 pages / evidence budgets / old 260 cap.
    for n in (400, 1225, 2160):
        add("b32-6-page-%d" % n, "B3.2-6", "同一页 %d 条操作" % n,
            kinds=["budget", "source"], langs=both,
            generator="make_budget_workspace", params={"n_ops": n},
            minimal_case={"note": "one function with %d field writes" % n},
            check_rule=["with evidence on/off: base operation IDs, order, page count and operation count identical",
                        "evidence increment <=131072 compact UTF-8 bytes; omission markers/evidence_default present"],
            must_fail_if=["evidence changes operation order/IDs/page count",
                          "evidence JSON exceeds 131072 bytes", "omitted items unmarked"])
    add("b32-6-tiny-budget", "B3.2-6", "极小证据预算与省略标记",
        kinds=["budget"], langs=both, generator="make_budget_workspace",
        params={"n_ops": 1225, "budget": "tiny"},
        check_rule=["budget-limited response marks evidence_default and/or single-item omitted flags",
                    "base IDs/order/count unchanged"],
        must_fail_if=["budget silently truncates without marker", "base page changes"])
    add("b32-6-omission-recovery", "B3.2-6", "首中尾省略项按 ID 可恢复",
        kinds=["budget", "query_state"], langs=both,
        generator="make_budget_workspace", params={"n_ops": 2160},
        check_rule=["pick omitted items in head/middle/tail; inspect by ID returns the full evidence that the page omitted"],
        must_fail_if=["omitted item cannot be recovered", "continuation returns duplicate/missing evidence"])
    add("b32-6-old-260-limit", "B3.2-6", "旧 260 操作上限回归",
        kinds=["regression"], langs=["python", "js", "cs"],
        minimal_case={"note": "legacy G3 tests already exercise the 260-operation cap"},
        check_rule=["old 260-op limit and old G3 tests remain unchanged and pass"],
        must_fail_if=["raising/changing old 260 limit to hide a regression",
                      "old test IDs skipped"])
    # --- Priority / candidate mixing and fail-closed rules.
    add("b-priority-candidate-mix", "priority", "候选不得混成唯一来源",
        kinds=["negative"], langs=both,
        minimal_case={"ref": ["js-s-07", "cs-s-07", "js-s-08", "cs-s-08"]},
        check_rule=["unknown receiver with same-named fields/methods keeps unresolved/candidate gaps; candidates are never promoted to resolved unique"],
        must_fail_if=["13 or 92 reported as unique for obj.x", "A.get/B.get picked as unique call target"])
    add("b-priority-direct-write", "priority", "同方法直接写优先于初始化",
        kinds=["negative"], langs=both,
        minimal_case={"ref": ["js-f-01", "cs-f-01", "js-f-07", "cs-f-07"]},
        check_rule=["field write in method overrides initializer; same-value sibling field does not leak"],
        must_fail_if=["initializer 17 used after same-method write 92", "right=92 used for left=13"])
    add("b-priority-unknown-not-filled", "priority", "已知缺口不得填成确定值",
        kinds=["negative"], langs=both,
        minimal_case={"ref": ["js-f-02", "cs-f-02", "js-l-09", "cs-l-09"]},
        check_rule=["field initializer/unknown switch remains gap/multi; explicit unknown passes, invented 13/17/92 fails"],
        must_fail_if=["gap removed", "unknown promoted to tie-breaking literal"])
    add("b-complete-flag-honesty", "integrity", "完整/省略标志必须诚实",
        kinds=["report"], langs=both,
        minimal_case={"ref": ["b32-6-page-2160", "b32-5-lost-block"]},
        check_rule=["incomplete/truncated responses never marked complete; every omission is represented or recoverable; gaps list is non-empty when unknown"],
        must_fail_if=["complete=true with dropped evidence", "missing gaps for unknown origin"])
    add("b-readonly-no-mutation", "integrity", "只读打开不得修改数据库",
        kinds=["mutation"], langs=both,
        check_rule=["hash main DB/WAL before and after read-only open/query; content unchanged; no write transaction"],
        must_fail_if=["read-only query updates meta/cache tables", "DB hash changes"])
    add("b-fallback-denominator", "reporting", "回退记录含原因与三类分母",
        kinds=["report"], langs=both,
        check_rule=["b/fallbacks.jsonl records input, reason, and denominators by files/functions/queries; all local-entry hits have read ranges and function lists"],
        must_fail_if=["fallback reasons missing", "denominators omitted", "local hit claimed while full path ran"])
    # --- B4.2 workload assertions.
    add("b42-anti-spin-targets", "B4.2", "70k anti-spin 目标/位置固定",
        kinds=["workload", "source"], langs=["js"],
        generator="make_70k_workspace", params={},
        minimal_case={"note": "spin.js: 6 classes x 10k ops + ConstVariant 10k; 7 target positions"},
        check_rule=["target classes/positions/op IDs match perf-spec scenarios; 7 positions each 10k ops; compare/trace/inspect use same targets",
                    "anomaly line and normal first line match; constant changed line 65028 and representative 60028"],
        must_fail_if=["wrong target line/col", "fewer/more than 10k ops per scenario",
                      "constant group count differs", "target op ID missing"])
    add("b42-anti-spin-first-screen", "B4.2", "首屏可见异类与正常组",
        kinds=["workload"], langs=["js"], generator="make_70k_workspace",
        check_rule=["compare groups limit=5: anomaly unique group count 1 appears on first screen for head/mid/tail writes & calls; normal group count 9999; kind total 10000; unique group first"],
        must_fail_if=["anomaly not visible on first screen", "normal group count/kind total wrong",
                      "first group count not 1"])
    add("b42-anti-spin-const-slot", "B4.2", "常量槽 7777 可见",
        kinds=["workload"], langs=["js"], generator="make_70k_workspace",
        check_rule=["ConstVariant has one 10k-count group; representative line 60028; changed line 65028 slot #0 = 7777; same shape/skeleton"],
        must_fail_if=["group count not 10000", "7777 missing or wrong slot", "changed line mismatch"])
    add("b42-anti-spin-inspect-budget", "B4.2", "inspect 冷查时延与工作量门槛",
        kinds=["workload", "performance"], langs=["js"],
        generator="make_70k_workspace",
        check_rule=["21 cold inspect runs (7 positions x >=3 rounds in fresh processes) median <=1.5s and <=40% of same-machine R2 median; P95 <=2.5s; each position median better than R2",
                    "report raw values, medians, P95, target IDs, result digests, exit codes"],
        must_fail_if=["warm cache/pre-query used for cold", "median/P95 or relative threshold exceeded",
                      "any position slower than R2", "rounds/images mixed or missing"])
    add("b42-anti-spin-compare-trace-budget", "B4.2", "compare/trace 不超 R2",
        kinds=["workload", "performance"], langs=["js"],
        generator="make_70k_workspace",
        check_rule=["compare and no-evidence trace medians <= 1.2*R2 + 10 ms; report separately from inspect"],
        must_fail_if=["evidence inspect time substituted", "R2 baseline omitted", "warm value used"])
    add("b42-anti-spin-workload-proof", "B4.2", "工作量断言：不解析无关函数/不重建全文",
        kinds=["workload"], langs=["js"], generator="make_70k_workspace",
        check_rule=["during a cold target inspect: parsed independent sibling function bodies = 0; full source reconstruction = 0; full source parse = 0; target's own 10k ops may be scanned; source/metadata bytes counted from bottom-up hooks and cross-checked with product counters",
                    "target function itself is not truncated/skipped; original G3 full-path records retained"],
        must_fail_if=["any sibling function body parsed", "whole spin.js reconstructed or parsed",
                      "counts rely only on product self-report", "target ops truncated"])
    add("b42-cold-rounds", "B4.2", "独立进程冷查与地址复核",
        kinds=["workload"], langs=["js"], generator="make_70k_workspace",
        check_rule=[">=3 rounds, each in distinct processes; export target addresses from independent preparation; each round all 7 positions cold; no query to target beforehand"],
        must_fail_if=["reuse of interpreter/cache across rounds", "warmup query to target",
                      "address does not point to same fact"])
    add("b42-build-budget", "B4.2", "70k 建库成本不超过 R2 1.30x",
        kinds=["budget"], langs=["js"], generator="make_70k_workspace",
        check_rule=[">=3 pairs; write peak, build time and persistent DB volume each <=1.30x R2; all persistent auxiliary files included"],
        must_fail_if=["missing pair", "auxiliary/temp files omitted", "cost shifted from query to build without counting"])
    add("b42-csharp-twin", "B4.2", "C# 70k 逻辑生成版至少三轮",
        kinds=["workload"], langs=["cs"], generator="make_70k_cs_workspace",
        params={},
        check_rule=["separate generator/layout; >=3 rounds; same workload/accuracy assertions; timing reported separately from JS original"],
        must_fail_if=["C# variant omitted", "JS timings reused for C#", "fewer than 3 rounds"])
    add("b42-original-g3-retained", "B4.2", "原 G3 总耗时与旧记录保留",
        kinds=["regression"], langs=["js"],
        check_rule=["original G3 anti-spin total-time/perf records remain in legacy evidence; G3 tests still run unchanged"],
        must_fail_if=["old G3 records deleted/replaced", "old G3 test IDs skipped"])
    spec = {
        "schema": SCHEMA_NEGATIVE_SPEC,
        "version": 1,
        "generator_module": "scripts/backend_r3_b_cases.py",
        "case_count": len(cases),
        "areas": sorted({c["area"] for c in cases}),
        "coverage": {
            "b32_1_closure": [c["id"] for c in cases if c["area"] == "B3.2-1"],
            "b32_2_same_name_snapshot": [c["id"] for c in cases if c["area"] == "B3.2-2"],
            "b32_3_same_line_lambda": [c["id"] for c in cases if c["area"] == "B3.2-3"],
            "b32_4_initial_conditional": [c["id"] for c in cases if c["area"] == "B3.2-4"],
            "b32_5_state_cache_faults": [c["id"] for c in cases if c["area"] == "B3.2-5"],
            "b32_6_pages_budget": [c["id"] for c in cases if c["area"] == "B3.2-6"],
            "priority_candidate_integrity": [c["id"] for c in cases
                                             if c["area"] in ("priority", "integrity", "reporting")],
            "b42_workload": [c["id"] for c in cases if c["area"] == "B4.2"],
        },
        "required_b32_six_classes": {
            "closure_modify_shadow_escape": ["b32-1-closure-modify",
                                             "b32-1-closure-delete-assignment",
                                             "b32-1-closure-shadow",
                                             "b32-1-closure-escape"],
            "same_name_method_script_snapshot": ["b32-2-same-name-method",
                                                 "b32-2-same-name-script",
                                                 "b32-2-type-decl-change",
                                                 "b32-2-import-target-change",
                                                 "b32-2-same-path-cross-snapshot"],
            "same_line_two_lambdas_shift_chinese": ["b32-3-two-lambdas-one-capture",
                                                   "b32-3-shifted-chinese-column",
                                                   "b32-3-no-wrapper-pseudo-coords"],
            "initial13_conditional92": ["b32-4-keep-92", "b32-4-negate-13",
                                        "b32-4-force-true-two-sources",
                                        "b32-4-and-rhs", "b32-4-or-rhs",
                                        "b32-4-switch-context", "b32-4-loop-context"],
            "query_state_faults": [c["id"] for c in cases if c["area"] == "B3.2-5"],
            "pages_budgets": [c["id"] for c in cases if c["area"] == "B3.2-6"],
        },
        "required_b42_assertions": {
            "workload_counts_and_targets": ["b42-anti-spin-targets",
                                            "b42-anti-spin-workload-proof"],
            "first_screen_and_const": ["b42-anti-spin-first-screen",
                                       "b42-anti-spin-const-slot"],
            "budgets": ["b42-anti-spin-inspect-budget",
                        "b42-anti-spin-compare-trace-budget",
                        "b42-build-budget"],
            "rounds_and_variants": ["b42-cold-rounds", "b42-csharp-twin",
                                    "b42-original-g3-retained"],
        },
        "cases": cases,
    }
    return spec


# ---------------------------------------------------------------------------
# Freeze entry point and pure frozen-material validation
# ---------------------------------------------------------------------------


def _json_safe_summary(summary: Dict[str, Any]) -> Dict[str, Any]:
    return json.loads(json.dumps(summary, ensure_ascii=False, sort_keys=True))


def freeze_b(frozen_out: Path, work_dir: Path, seeds: Any = DEFAULT_SEEDS) -> Dict[str, Any]:
    """Generate all frozen B inputs under ``frozen_out/b`` (no product call)."""
    frozen_out = Path(frozen_out)
    work_dir = Path(work_dir)
    b_dir = frozen_out / "b"
    b_dir.mkdir(parents=True, exist_ok=True)
    seed_list = _seed_list(seeds)
    annotations = generate_annotations(seed_list)
    ann_summary = annotation_summary(annotations)
    if ann_summary["total"] != 120 or ann_summary["js"] != 60 or ann_summary["cs"] != 60:
        raise ValueError("annotation counts invalid: %r" % (ann_summary,))
    if ann_summary["min_must_not_unique_per_group"] < 3:
        raise ValueError("each group must have >=3 non-unique annotations")
    flow_rows = make_flow_file_list(work_dir)
    flow_summary = flow_file_summary(flow_rows)
    api = make_api_samples(work_dir, seed_list)
    perf = build_perf_spec()
    negative = build_negative_spec()
    if perf["b4_1"]["combination_count"] != 18:
        raise ValueError("B4.1 must expose 18 target combinations")
    if len(negative["coverage"]["b32_1_closure"]) == 0 or \
            not negative["coverage"]["b42_workload"]:
        raise ValueError("negative spec coverage missing")
    annotations_path = b_dir / "annotations.jsonl"
    flow_path = b_dir / "flow-files.jsonl"
    api_path = b_dir / "api-samples.json"
    perf_path = b_dir / "perf-spec.json"
    negative_path = b_dir / "negative-spec.json"
    _write_jsonl(annotations_path, annotations)
    _write_jsonl(flow_path, flow_rows)
    _write_json(api_path, api)
    _write_json(perf_path, perf)
    _write_json(negative_path, negative)
    file_info: Dict[str, Dict[str, Any]] = {}
    for name, digest in (
        ("b/annotations.jsonl", _sha256_bytes(annotations_path.read_bytes())),
        ("b/flow-files.jsonl", _sha256_bytes(flow_path.read_bytes())),
        ("b/api-samples.json", _sha256_bytes(api_path.read_bytes())),
        ("b/perf-spec.json", _sha256_bytes(perf_path.read_bytes())),
        ("b/negative-spec.json", _sha256_bytes(negative_path.read_bytes())),
    ):
        file_info[name] = {"sha256": digest}
    for name, path in (("b/annotations.jsonl", annotations_path),
                       ("b/flow-files.jsonl", flow_path),
                       ("b/api-samples.json", api_path),
                       ("b/perf-spec.json", perf_path),
                       ("b/negative-spec.json", negative_path)):
        file_info[name]["bytes"] = path.stat().st_size
    api_summary = {
        "selected": api["coverage"]["selected_total"],
        "selected_total": api["coverage"]["selected_total"],
        "unique_op_ids": api["coverage"]["unique_op_ids"],
        "unique_corpus_op_ids": api["coverage"]["unique_corpus_op_ids"],
        "duplicate_operation_rows": api["coverage"]["duplicate_operation_rows"],
        "independent_sample_rows": api["coverage"]["independent_sample_rows"],
        "unique_files": api["coverage"]["unique_files"],
        "coverage": api["coverage"],
        "denominators": {
            k: v for k, v in api["denominators"].items()
            if k != "files_without_candidate_paths"
        },
        "target": api["selection"]["target"],
        "hash_rule": api["selection"]["hash_rule"],
    }
    perf_summary = {
        "combination_count": perf["b4_1"]["combination_count"],
        "low_density_count": perf["b4_1"]["low_density_count"],
        "anti_spin_source_sha256": perf["b4_2"]["source_sha256"],
        "anti_spin_cs_source_sha256": perf["b4_2"]["csharp_twin"]["source_sha256"],
        "target_op_expected": perf["b4_1"]["target_contract"]["ops_expected"],
        "b4_1_combinations": perf["b4_1"]["combination_count"],
        "b4_1_low_density": perf["b4_1"]["low_density_count"],
        "b4_2_scenarios": perf["b4_2"]["scenario_count"],
        "b4_2_primary_ops": perf["b4_2"]["primary_ops_total"],
        "families_total": perf["workload_families_total"],
        "target_ops_range": perf["b4_1"]["target_contract"]["ops_range"],
        "target_method_bytes_js": perf["b4_1"]["target_contract"]["target_method_bytes_js"],
        "target_method_bytes_cs": perf["b4_1"]["target_contract"]["target_method_bytes_cs"],
    }
    negative_summary = {
        "case_count": negative["case_count"],
        "areas": negative["areas"],
        "b32_1_closure": len(negative["coverage"]["b32_1_closure"]),
        "b32_2_same_name_snapshot": len(negative["coverage"]["b32_2_same_name_snapshot"]),
        "b32_3_same_line_lambda": len(negative["coverage"]["b32_3_same_line_lambda"]),
        "b32_4_initial_conditional": len(negative["coverage"]["b32_4_initial_conditional"]),
        "b32_5_state_cache_faults": len(negative["coverage"]["b32_5_state_cache_faults"]),
        "b32_6_pages_budget": len(negative["coverage"]["b32_6_pages_budget"]),
        "b42_workload": len(negative["coverage"]["b42_workload"]),
    }
    summary: Dict[str, Any] = {
        "schema": "rb-freeze-summary-1",
        "state": "OK",
        "version": SCHEMA_FROZEN_VERSION,
        "seeds": seed_list,
        "seed_assignment": (
            "annotations: seed = seeds[(case_index + group_index) % len(seeds)] "
            "so every group uses >=2 seeds; API per-file picks use seeds[0], "
            "quota/stratum fill seeds[1], global fill seeds[2]"),
        "files": file_info,
        "frozen_files": {k: v["sha256"] for k, v in file_info.items()},
        "annotations": ann_summary,
        "flow_files": flow_summary,
        "api": {k: api_summary[k] for k in
                ("selected", "unique_op_ids", "unique_files", "coverage")},
        "perf": {k: perf_summary[k] for k in
                 ("combination_count", "low_density_count", "anti_spin_source_sha256",
                  "anti_spin_cs_source_sha256", "target_op_expected")},
        "negative": {"case_count": negative_summary["case_count"],
                     "areas": negative_summary["areas"]},
        "api_samples": api_summary,
        "perf_spec": perf_summary,
        "negative_spec": negative_summary,
    }
    summary_path = b_dir / "freeze-summary.json"
    _write_json(summary_path, summary)
    return _json_safe_summary(summary)

def _slice_line_bytes(line: str, col: int, length: int) -> str:
    data = line.encode("utf8")
    start = max(0, int(col) - 1)
    return data[start:start + length].decode("utf8", errors="replace")


def validate_frozen(frozen_dir: Path) -> List[str]:
    """Pure validation of the five frozen B files (never calls the product)."""
    problems: List[str] = []
    frozen_dir = Path(frozen_dir)
    b_dir = frozen_dir / "b"
    ann = _load_jsonl(b_dir / "annotations.jsonl")
    flow = _load_jsonl(b_dir / "flow-files.jsonl")
    try:
        api = _read_json(b_dir / "api-samples.json")
        perf = _read_json(b_dir / "perf-spec.json")
        negative = _read_json(b_dir / "negative-spec.json")
    except Exception as exc:
        return ["frozen b json unreadable: %s: %s" % (type(exc).__name__, exc)]
    # annotations
    if len(ann) != 120:
        problems.append("annotations count %d != 120" % len(ann))
    langs = collections.Counter(r.get("lang") for r in ann)
    if langs != {"js": 60, "cs": 60}:
        problems.append("annotation language counts %r" % dict(langs))
    for lang in ("js", "cs"):
        for group in ANNOTATION_GROUPS:
            group_rows = [r for r in ann if r.get("lang") == lang and r.get("group") == group]
            if len(group_rows) != 10:
                problems.append("annotation group %s:%s count %d" % (lang, group, len(group_rows)))
            non_unique = sum(1 for r in group_rows if r.get("must_not_unique"))
            if non_unique < 3:
                problems.append("annotation group %s:%s non-unique %d < 3" %
                                (lang, group, non_unique))
    for row in ann:
        cid = row.get("id")
        for key in ("id", "lang", "source", "path", "entry", "query", "op_line",
                    "op_col", "kind", "op_id", "expected", "bindings", "seed", "split"):
            if key not in row:
                problems.append("annotation %s missing %s" % (cid, key))
        source = row.get("source", "")
        if _sha256_text(source) != row.get("source_sha256"):
            problems.append("annotation %s source sha mismatch" % cid)
        lines = source.splitlines()
        if not (1 <= int(row.get("op_line", 0)) <= len(lines)):
            problems.append("annotation %s op_line out of source" % cid)
        else:
            raw = lines[int(row["op_line"]) - 1]
            target = row.get("target_text") or ""
            got = _slice_line_bytes(raw, int(row["op_col"]), len(target.encode("utf8")))
            if target and got != target:
                problems.append("annotation %s op target slice %r != %r" %
                                (cid, got, target))
        expected = row.get("expected") or {}
        if expected.get("mode") != row.get("mode"):
            problems.append("annotation %s mode mismatch" % cid)
        for b in row.get("bindings") or []:
            if b.get("line", 0) < 1 or b.get("line", 0) > len(lines):
                problems.append("annotation %s binding line out of source" % cid)
                continue
            raw = lines[b["line"] - 1]
            got = _slice_line_bytes(raw, int(b["col"]),
                                    int(b["end_col"]) - int(b["col"]))
            if got != b.get("token"):
                problems.append("annotation %s binding token %r != %r" %
                                (cid, got, b.get("token")))
        for inp in expected.get("inputs") or []:
            for ev in inp.get("chain_events") or []:
                if not (1 <= int(ev.get("line", 0)) <= len(lines)):
                    problems.append("annotation %s chain event line out of source" % cid)
            for src_ev in inp.get("sources") or []:
                if not (1 <= int(src_ev.get("line", 0)) <= len(lines)):
                    problems.append("annotation %s source event line out of source" % cid)
                for cond in src_ev.get("conditions") or []:
                    if not (1 <= int(cond.get("line", 0)) <= len(lines)):
                        problems.append("annotation %s condition line out of source" % cid)
        if row.get("mode") == "partial":
            if not row.get("partial_allowed"):
                problems.append("annotation %s partial mode without partial_allowed" % cid)
        else:
            if row.get("partial_allowed"):
                problems.append("annotation %s strict mode marked partial_allowed" % cid)
    # flow files
    if len(flow) != FLOW_PARSE_TOTAL:
        problems.append("flow-files count %d != %d" % (len(flow), FLOW_PARSE_TOTAL))
    if [r.get("parse_index") for r in flow] != list(range(1, len(flow) + 1)):
        problems.append("flow-files parse_index not contiguous")
    by_corpus = collections.Counter(r.get("corpus") for r in flow)
    for corpus, expected in EXPECTED_FLOW_COUNTS.items():
        if by_corpus.get(corpus) != expected:
            problems.append("flow-files %s count %d != %d" %
                            (corpus, by_corpus.get(corpus), expected))
    for row in flow[:1]:
        if str(row.get("path", "")).startswith("/"):
            problems.append("flow-files contains absolute path")
    for row in flow:
        if len(str(row.get("sha256", ""))) != 64:
            problems.append("flow-files bad sha256: %r" % row.get("path"))
        if not row.get("independent_sample") and not row.get("duplicate_peers"):
            problems.append("flow-files duplicate without peers: %r" % row.get("path"))
    # api samples
    rows = api.get("samples") or []
    if len(rows) < 600:
        problems.append("api samples %d < 600" % len(rows))
    ids = [r.get("id") for r in rows]
    if len(set(ids)) != len(rows):
        problems.append("api sample ids not unique")
    opids = {r.get("op_id") for r in rows}
    if len(opids) < 600:
        problems.append("api distinct op ids %d < 600" % len(opids))
    if len({(r.get("corpus"), r.get("op_id")) for r in rows}) != len(rows):
        problems.append("api (corpus,op_id) not unique")
    for dim in API_STRATA_DIMENSIONS:
        if not (api.get("coverage") or {}).get("by_" + {"corpus": "corpus", "lang": "lang",
                                                        "category": "category",
                                                        "function_size": "function_size",
                                                        "position_bucket": "position",
                                                        "fallback_hint": "fallback_hint"}[dim]):
            problems.append("api coverage missing dimension %s" % dim)
    for row in rows:
        for key in ("id", "op_id", "corpus", "path", "lang", "line", "col", "kind",
                    "category", "op_id", "selection_reason"):
            if key not in row:
                problems.append("api sample missing %s: %r" % (key, row.get("id")))
        if str(row.get("path", "")).startswith("/") or str(row.get("op_id", "")).startswith("op:/"):
            problems.append("api sample has absolute path")
    # perf spec
    b41 = perf.get("b4_1") or {}
    combos = b41.get("combinations") or []
    if len(combos) != 18:
        problems.append("perf b4.1 combos %d != 18" % len(combos))
    if len({(c.get("lang"), c.get("size_mib"), c.get("target_pos")) for c in combos}) != len(combos):
        problems.append("perf b4.1 combo keys not unique")
    for c in combos:
        if c.get("target_method_bytes", 99999) > TARGET_METHOD_MAX_BYTES:
            problems.append("perf target method > 4KiB: %r" % c.get("id"))
        if not (TARGET_OP_RANGE[0] <= c.get("target_ops_expected", 0) <= TARGET_OP_RANGE[1]):
            problems.append("perf target ops outside 16-32: %r" % c.get("id"))
        if not ("::Case." in str(c.get("entry"))):
            problems.append("perf entry malformed: %r" % c.get("id"))
    b42 = perf.get("b4_2") or {}
    if len(b42.get("scenarios") or []) != 6 or not b42.get("const_variant"):
        problems.append("perf b4.2 scenarios invalid")
    if (b42.get("primary_ops_total") or 0) != 70000:
        problems.append("perf b4.2 primary ops != 70000")
    # negative spec
    req_areas = {"B3.2-1", "B3.2-2", "B3.2-3", "B3.2-4", "B3.2-5", "B3.2-6", "B4.2"}
    if not req_areas <= set(negative.get("areas") or []):
        problems.append("negative spec missing areas: %r" %
                        sorted(req_areas - set(negative.get("areas") or [])))
    neg_ids = [c.get("id") for c in negative.get("cases") or []]
    if len(set(neg_ids)) != len(neg_ids):
        problems.append("negative case ids not unique")
    for c in negative.get("cases") or []:
        if not c.get("check_rule") or not c.get("must_fail_if"):
            problems.append("negative case lacks rule/must_fail: %r" % c.get("id"))
        gen = c.get("generator")
        if gen and not callable(globals().get(gen)):
            problems.append("negative generator missing: %r" % gen)
    summary_path = b_dir / "freeze-summary.json"
    if summary_path.is_file():
        summary_doc = _read_json(summary_path)
        if summary_doc.get("schema") != "rb-freeze-summary-1":
            problems.append("freeze-summary schema mismatch")
        for name, info in (summary_doc.get("files") or {}).items():
            target = frozen_dir.parent / name if not name.startswith("b/") else frozen_dir / name
            if not target.is_file():
                problems.append("freeze-summary file missing: %s" % name)
                continue
            if _sha256_bytes(target.read_bytes()) != info.get("sha256"):
                problems.append("freeze-summary digest mismatch: %s" % name)
            if target.stat().st_size != info.get("bytes"):
                problems.append("freeze-summary size mismatch: %s" % name)
    return problems
