"""R3 cross-gate cases: loop + closure capture + short-circuit write.

Sources are generated from explicit template parameters; expected positions,
branch/test text, write coordinate, value source and search coordinate are
computed while rendering, never from product output.  Five C# and five JS
combinations plus rename/move/condition/constant update and local-damage
variants are produced.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
SEEDS = (621301, 621302, 621303)


class _Lines:
    def __init__(self):
        self.lines: List[str] = []

    def add(self, text: str) -> int:
        self.lines.append(text)
        return len(self.lines)

    def extend(self, lines) -> None:
        for line in lines:
            self.lines.append(line)

    def text(self) -> str:
        return "\n".join(self.lines) + "\n"


def _byte_col(line: str, token: str) -> int:
    at = line.index(token)
    return len(line[:at].encode("utf8")) + 1


def _csharp_case(index: int, *, path: str, cls: str, method: str,
                 loop_kind: str, cond: str, const: int,
                 damaged: bool = False) -> Dict[str, Any]:
    b = _Lines()
    b.add("using System;")
    b.add("using System.Collections.Generic;")
    b.add("namespace Demo {")
    b.add("  public class " + cls + " {")
    b.add("    public int total;")
    b.add("    public void Helper(int value) { }")
    b.add("    public int " + method + "(List<int> items, bool flag) {")
    indent = "      "
    if loop_kind == "foreach":
        b.add(indent + "foreach (var item in items) {")
        loop_line = len(b.lines)
        loop_test = "items"
        inner_indent = indent + "  "
    elif loop_kind == "for":
        b.add(indent + "for (int i = 0; i < items.Count; i++) {")
        loop_line = len(b.lines)
        loop_test = "i < items.Count"
        inner_indent = indent + "  "
    else:
        b.add(indent + "int i = 0;")
        b.add(indent + "while (i < items.Count) {")
        loop_line = len(b.lines)
        loop_test = "i < items.Count"
        inner_indent = indent + "  "
    b.add(inner_indent + ("int item = items[i];" if loop_kind in ("for", "while") else ""))
    b.add(inner_indent + "var captured = item;")
    b.add(inner_indent + "Action<int> apply = (value) => { Helper(value + captured); };")
    b.add(inner_indent + "apply(item);")
    condition_text = "flag && " + cond
    b.add(inner_indent + "if (" + condition_text + ") {")
    condition_line = len(b.lines)
    write_indent = inner_indent + "  "
    write_expr = "this.total = item + %d;" % const
    b.add(write_indent + write_expr)
    write_line = len(b.lines)
    b.add(inner_indent + "}")
    if loop_kind == "while":
        b.add(inner_indent + "i++;")
    b.add(indent + "}")
    b.add("      return this.total;")
    b.add("    }")
    b.add("  }")
    if damaged:
        b.add("  public class Broken" + str(index) + " {")
        b.add("    public void bad() { int x = ; }")
        b.add("  }")
    b.add("}")
    source = b.text()
    search_pattern = condition_text
    search_line = condition_line
    search_line_text = source.splitlines()[search_line - 1]
    search_col = _byte_col(search_line_text, search_pattern)
    return {
        "id": "cross-cs-%02d" % index,
        "language": "csharp",
        "path": path,
        "entry": path + "::Demo." + cls + "." + method,
        "source": source,
        "expected": {
            "loop": {"kind": loop_kind, "line": loop_line,
                     "col": len(indent.encode("utf8")) + 1,
                     "test": loop_test},
            "write": {"line": write_line, "col": len(write_indent.encode("utf8")) + 1,
                      "target": "this.total", "text": write_expr,
                      "input": "item", "origin_kind": None,
                      "condition": condition_text},
            "search": {"pattern": search_pattern, "line": search_line,
                       "col": search_col},
        },
        "damaged": damaged,
    }


def _js_case(index: int, *, path: str, cls: str, method: str,
              loop_kind: str, cond: str, const: int,
              damaged: bool = False) -> Dict[str, Any]:
    b = _Lines()
    b.add("class " + cls + " {")
    b.add("  " + method + "(items, flag) {")
    indent = "    "
    b.add(indent + "this.total = 0;")
    if loop_kind == "for":
        b.add(indent + "for (let i = 0; i < items.length; i++) {")
        loop_line = len(b.lines)
        loop_test = "i < items.length"
        inner = indent + "  "
        b.add(inner + "const item = items[i];")
    elif loop_kind == "for-of":
        b.add(indent + "for (const item of items) {")
        loop_line = len(b.lines)
        loop_test = "items"
        inner = indent + "  "
    elif loop_kind == "for-in":
        b.add(indent + "for (const key in items) {")
        loop_line = len(b.lines)
        loop_test = "items"
        inner = indent + "  "
        b.add(inner + "const item = Number(key);")
    elif loop_kind == "while":
        b.add(indent + "let i = 0;")
        b.add(indent + "while (i < items.length) {")
        loop_line = len(b.lines)
        loop_test = "(i < items.length)"
        inner = indent + "  "
        b.add(inner + "const item = items[i];")
    else:
        b.add(indent + "for (let i = 0; i < items.length; i++) {")
        loop_line = len(b.lines)
        loop_test = "i < items.length"
        inner = indent + "  "
        b.add(inner + "for (const item of [items[i]]) {")
        inner = inner + "  "
    b.add(inner + "const captured = item;")
    b.add(inner + "const apply = (value) => { helper(value + captured); };")
    b.add(inner + "apply(item);")
    condition_text = "flag && " + cond
    b.add(inner + "if (" + condition_text + ") {")
    condition_line = len(b.lines)
    write_indent = inner + "  "
    write_expr = "this.total = item + %d;" % const
    b.add(write_indent + write_expr)
    write_line = len(b.lines)
    b.add(inner + "}")
    if loop_kind == "while":
        b.add(inner + "i++;")
    if loop_kind == "nested":
        b.add(indent + "  }")
    b.add(indent + "}")
    b.add("    return this.total;")
    b.add("  }")
    b.add("}")
    if damaged:
        b.add("class Broken" + str(index) + " {")
        b.add("  bad() { const x = ; }")
        b.add("}")
    source = b.text()
    search_pattern = condition_text
    search_line = condition_line
    search_line_text = source.splitlines()[search_line - 1]
    search_col = _byte_col(search_line_text, search_pattern)
    return {
        "id": "cross-js-%02d" % index,
        "language": "javascript",
        "path": path,
        "entry": path + "::" + cls + "." + method,
        "source": source,
        "expected": {
            "loop": {"kind": ("foreach" if loop_kind == "for-of" else
                              ("for_in" if loop_kind == "for-in" else
                               ("for" if loop_kind == "nested" else loop_kind))),
                     "line": loop_line,
                     "col": len(indent.encode("utf8")) + 1,
                     "test": loop_test},
            "write": {"line": write_line, "col": len(write_indent.encode("utf8")) + 1,
                      "target": "this.total", "text": write_expr,
                      "input": "item", "origin_kind": None,
                      "condition": condition_text},
            "search": {"pattern": search_pattern, "line": search_line,
                       "col": search_col},
        },
        "damaged": damaged,
    }


def generate_cross_cases(seeds=SEEDS) -> List[Dict[str, Any]]:
    cs_loops = ("foreach", "for", "while", "for", "foreach")
    js_loops = ("for", "for-of", "for-in", "while", "nested")
    cases = []
    for i in range(5):
        cond = "value > %d" % (0 + i)
        const = 7 + 2 * i
        base = _csharp_case(i + 1, path="cross/cs_%02d.cs" % (i + 1),
                            cls="CrossC%d" % (i + 1), method="Run",
                            loop_kind=cs_loops[i], cond=cond, const=const,
                            damaged=i in (0, 2))
        # version 2: move + rename + updated condition/constant
        v2 = _csharp_case(i + 1, path="cross/moved/cs_%02d.cs" % (i + 1),
                          cls="RenamedC%d" % (i + 1), method="RunMoved",
                          loop_kind=cs_loops[i],
                          cond="value > %d" % (2 + i), const=const + 2,
                          damaged=False)
        base["version2"] = {"path": v2["path"], "entry": v2["entry"],
                            "source": v2["source"],
                            "expected": v2["expected"]}
        cases.append(base)
        base = _js_case(i + 1, path="cross/js_%02d.js" % (i + 1),
                        cls="CrossJs%d" % (i + 1), method="run",
                        loop_kind=js_loops[i], cond=cond, const=const,
                        damaged=i in (0, 2))
        v2 = _js_case(i + 1, path="cross/moved/js_%02d.js" % (i + 1),
                      cls="RenamedJs%d" % (i + 1), method="runMoved",
                      loop_kind=js_loops[i],
                      cond="value > %d" % (2 + i), const=const + 2,
                      damaged=False)
        base["version2"] = {"path": v2["path"], "entry": v2["entry"],
                            "source": v2["source"],
                            "expected": v2["expected"]}
        cases.append(base)
    return cases


def freeze_cross(out: Path, seeds=SEEDS) -> dict:
    cases = generate_cross_cases(seeds)
    d = Path(out) / "cross"
    d.mkdir(parents=True, exist_ok=True)
    with (d / "cases.jsonl").open("w", encoding="utf8") as fh:
        for row in cases:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
    return {"cases": len(cases),
            "languages": {"csharp": sum(1 for c in cases if c["language"] == "csharp"),
                          "javascript": sum(1 for c in cases if c["language"] == "javascript")},
            "damaged": sum(1 for c in cases if c.get("damaged")),
            "version2": len(cases)}


def _condition_texts(evidence: dict) -> List[str]:
    out = []
    for cond in evidence.get("conditions") or []:
        if isinstance(cond, dict):
            out.append(str(cond.get("text") or ""))
        else:
            out.append(str(cond))
    return out


def _find_evidence_inputs(ev: dict) -> List[dict]:
    return [x for x in (ev.get("inputs") or []) if isinstance(x, dict)]


def _evidence_conditions_ok(ev: dict, cond: str) -> bool:
    texts = _condition_texts(ev)
    norm = lambda s: "".join(str(s or "").split())
    target = norm(cond)
    if not texts:
        return False
    for t in texts:
        if norm(t) == target:
            return True
    # Flow facts may split `a && b` into two detail guards while the public
    # evidence keeps either the combined test or both operands.
    if "&&" in cond:
        parts = [x.strip() for x in cond.split("&&")]
        return all(any(norm(p) in norm(t) for t in texts) for p in parts)
    return False


def run_cross_cases(cases: List[dict], out_dir: Optional[Path] = None) -> dict:
    """Execute cross A/B/C consistency through public Store APIs."""
    import shutil
    import tempfile
    from codeatlas.store import Store

    rows: List[dict] = []
    with tempfile.TemporaryDirectory(prefix="ca-r3-cross-") as td:
        base = Path(td)
        for case in cases:
            root = base / case["id"]
            root.mkdir(parents=True, exist_ok=True)
            path = pathlib_path(case["path"])
            fp = root / path
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(case["source"], encoding="utf8")
            db = root / "atlas.sqlite3"
            stw = Store(db, root)
            failures: List[str] = []
            try:
                publish = stw.publish_workspace(
                    allow_partial=bool(case.get("damaged")))
                sid1 = publish["snapshot_id"]
            except Exception as exc:
                rows.append({"case_id": case["id"], "ok": False,
                             "failures": ["publish_base: %s: %s" %
                                          (type(exc).__name__, exc)]})
                continue
            ro = Store(db, root, read_only=True)
            exp = case["expected"]
            try:
                trace = ro.query_indexed("trace", case["entry"],
                                         snapshot_id=sid1, evidence=True)
                ops = (trace.get("rows") or [{}])[0].get("operations") or []
                branches = [o for o in ops if o.get("kind") == "branch"]
                loop = exp["loop"]
                loop_op = next((o for o in branches
                                if o.get("line") == loop["line"]
                                and o.get("col") == loop["col"]), None)
                if loop_op is None:
                    failures.append("loop_branch_missing")
                else:
                    ev = loop_op.get("evidence") or {}
                    ctrl = ev.get("control") or {}
                    if ctrl.get("kind") != loop["kind"]:
                        failures.append("loop_kind:%r!=%r" %
                                        (ctrl.get("kind"), loop["kind"]))
                    if str(ctrl.get("test") or "").strip() != str(loop["test"]):
                        failures.append("loop_test:%r!=%r" %
                                        (ctrl.get("test"), loop["test"]))
                w = exp["write"]
                write_op = next((o for o in ops
                                 if o.get("kind") == "write"
                                 and o.get("line") == w["line"]
                                 and o.get("col") == w["col"]), None)
                if write_op is None:
                    failures.append("write_missing")
                    write_evidence = {}
                else:
                    write_evidence = write_op.get("evidence") or {}
                    if "flow_facts_unavailable" in (write_evidence.get("gaps") or []):
                        failures.append("write_flow_unavailable")
                    target_txt = str(((write_evidence.get("target") or {}).get("text")
                                      or ""))
                    if target_txt != w["target"]:
                        failures.append("write_target:%r!=%r" %
                                        (target_txt, w["target"]))
                    ins = _find_evidence_inputs(write_evidence)
                    value_in = next((x for x in ins
                                     if str(x.get("text") or "").strip() == w["input"]),
                                    None)
                    if value_in is None:
                        failures.append("write_input_missing:" + w["input"])
                    else:
                        okind = (value_in.get("origin") or {}).get("kind")
                        if w.get("origin_kind") is not None and okind != w["origin_kind"]:
                            failures.append("write_origin:%r!=%r" %
                                            (okind, w["origin_kind"]))
                        if okind == "literal":
                            failures.append("write_origin:literal_for_loop_value")
                    if not _evidence_conditions_ok(write_evidence, w["condition"]):
                        failures.append("write_condition_mismatch")
                    # A/B consistency: inspect by op id and query_request must
                    # return the exact same evidence and owner identity.
                    if write_op is not None:
                        inspec = ro.query_indexed("inspect", write_op["id"],
                                                  snapshot_id=sid1, evidence=True)
                        irow = (inspec.get("rows") or [{}])[0]
                        iev = irow.get("evidence")
                        if iev != write_evidence:
                            failures.append("inspect_evidence_differs")
                        req = {"v": "ca-index-1", "snapshot": sid1,
                               "op": "trace",
                               "args": {"target": case["entry"],
                                        "evidence": True}}
                        via_req = ro.query_request(req)
                        rops = (via_req.get("rows") or [{}])[0].get("operations") or []
                        rop = next((o for o in rops if o.get("id") == write_op["id"]),
                                   None)
                        if rop is None or rop.get("evidence") != write_evidence:
                            failures.append("query_request_evidence_differs")
                        if str(rop.get("function") or "") != str(
                                write_op.get("function") or ""):
                            failures.append("query_request_owner_differs")
                        if str(irow.get("function") or "") != str(
                                write_op.get("function") or ""):
                            failures.append("inspect_owner_differs")
                # C search: exact expression and coordinate back to source.
                sp = exp["search"]
                sr = ro.search_indexed_text(sp["pattern"], snapshot_id=sid1,
                                            limit=5, offset=0)
                hits = sr.get("hits") or []
                if not sr.get("complete") or len(hits) != 1:
                    failures.append("search_count:%r/%r" %
                                    (sr.get("complete"), len(hits)))
                else:
                    h = hits[0]
                    if (h.get("path") != case["path"]
                            or h.get("line") != sp["line"]
                            or h.get("col") != sp["col"]):
                        failures.append("search_coordinate")
                    lines = ro.read_indexed_lines(case["path"], sp["line"],
                                                  sp["line"])
                    text = (lines.get("lines") or [{}])[0].get("text") or ""
                    if sp["pattern"] not in text:
                        failures.append("search_source_roundtrip")
                # ---- version 2: move + rename + update condition/constant
                v2 = case["version2"]
                fp.unlink()
                p2 = root / pathlib_path(v2["path"])
                p2.parent.mkdir(parents=True, exist_ok=True)
                p2.write_text(v2["source"], encoding="utf8")
                publish2 = stw.publish_workspace()
                sid2 = publish2["snapshot_id"]
                if sid2 == sid1:
                    failures.append("version_not_new")
                # old snapshot query unchanged
                old_trace = ro.query_indexed("trace", case["entry"],
                                             snapshot_id=sid1, evidence=True)
                old_ops = (old_trace.get("rows") or [{}])[0].get("operations") or []
                old_write = next((o for o in old_ops
                                  if o.get("kind") == "write"
                                  and o.get("line") == w["line"]), None)
                if old_write is None or old_write.get("id") != (write_op or {}).get("id"):
                    failures.append("old_snapshot_changed")
                old_sr = ro.search_indexed_text(sp["pattern"], snapshot_id=sid1,
                                                limit=5, offset=0)
                if len(old_sr.get("hits") or []) != 1 or \
                        old_sr["hits"][0].get("line") != sp["line"]:
                    failures.append("old_search_changed")
                # new snapshot has moved path/entry and updated facts
                v2exp = v2["expected"]
                new_trace = ro.query_indexed("trace", v2["entry"],
                                             snapshot_id=sid2, evidence=True)
                new_ops = (new_trace.get("rows") or [{}])[0].get("operations") or []
                new_write = next((o for o in new_ops
                                  if o.get("kind") == "write"
                                  and o.get("line") == v2exp["write"]["line"]), None)
                if new_write is None:
                    failures.append("v2_write_missing")
                else:
                    nev = new_write.get("evidence") or {}
                    if not _evidence_conditions_ok(nev, v2exp["write"]["condition"]):
                        failures.append("v2_condition_not_updated")
                    if "path" in (nev.get("site") or {}) and \
                            nev["site"]["path"] != v2["path"]:
                        failures.append("v2_path_mismatch")
                v2sr = ro.search_indexed_text(v2exp["search"]["pattern"],
                                              snapshot_id=sid2, limit=5, offset=0)
                v2hits = v2sr.get("hits") or []
                if not v2sr.get("complete") or len(v2hits) != 1 or \
                        v2hits[0].get("path") != v2["path"] or \
                        v2hits[0].get("line") != v2exp["search"]["line"]:
                    failures.append("v2_search_mismatch")
                # read-only reopen sees both old and new snapshots
                ro2 = Store(db, root, read_only=True)
                if not (ro2.search_indexed_text(sp["pattern"], snapshot_id=sid1)
                        .get("hits")):
                    failures.append("reopen_old_snapshot_missing")
                if not (ro2.search_indexed_text(v2exp["search"]["pattern"],
                                                snapshot_id=sid2).get("hits")):
                    failures.append("reopen_new_snapshot_missing")
            except Exception as exc:
                failures.append("runtime: %s: %s" % (type(exc).__name__, exc))
            # local damage variant (independent temp database)
            if case.get("damaged"):
                droot = base / (case["id"] + "-damaged")
                droot.mkdir(parents=True, exist_ok=True)
                dfp = droot / path
                dfp.parent.mkdir(parents=True, exist_ok=True)
                # append non-well-formed sibling after the intact main type
                dsrc = case["source"].rstrip("\n")
                if case["language"] == "csharp":
                    dsrc += "\nnamespace Demo { public class BrokenTail { public void bad() { int x = ; } } }\n"
                else:
                    dsrc += "\nclass BrokenTail { bad() { const x = ; } }\n"
                dfp.write_text(dsrc, encoding="utf8")
                try:
                    dst = Store(droot / "atlas.sqlite3", droot)
                    dsid = dst.publish_workspace(allow_partial=True)["snapshot_id"]
                    dro = Store(droot / "atlas.sqlite3", droot, read_only=True)
                    dtr = dro.query_indexed("trace", case["entry"],
                                            snapshot_id=dsid, evidence=True)
                    dops = (dtr.get("rows") or [{}])[0].get("operations") or []
                    dw = next((o for o in dops
                               if o.get("kind") == "write"
                               and o.get("line") == w["line"]
                               and o.get("col") == w["col"]), None)
                    if dw is None:
                        failures.append("damaged_target_missing")
                    else:
                        dev = dw.get("evidence") or {}
                        if "flow_facts_unavailable" in (dev.get("gaps") or []):
                            failures.append("damaged_flow_unavailable")
                except Exception as exc:
                    failures.append("damaged_publish: %s: %s" %
                                    (type(exc).__name__, exc))
            rows.append({"case_id": case["id"], "language": case["language"],
                         "path": case["path"], "ok": not failures,
                         "failures": failures,
                         "checked": ["A_loop_control", "B_evidence",
                                     "C_search_roundtrip", "versioning",
                                     "cross_api_consistency"] +
                                    (["local_damage"] if case.get("damaged") else [])})
    if out_dir is not None:
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        with (out_dir / "results.jsonl").open("w", encoding="utf8") as fh:
            for r in rows:
                fh.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n")
    return {"rows": rows, "total": len(rows),
            "passed": sum(1 for r in rows if r["ok"]),
            "failed": sum(1 for r in rows if not r["ok"])}


def pathlib_path(rel: str) -> Path:
    return Path(*str(rel).replace("\\", "/").split("/"))
