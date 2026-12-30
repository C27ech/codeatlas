"""Independent strict truth for R3-A C# loop/switch control facts.

This module deliberately parses source with tree-sitter and derives declaration
ranges, control regions, labels, outer guard conditions and operation phases
without calling the product frontend or the legacy truth oracle.
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

CALLABLE_TYPES = {
    "method_declaration", "constructor_declaration", "destructor_declaration",
    "operator_declaration", "conversion_operator_declaration",
    "local_function_statement", "accessor_declaration", "lambda_expression",
    "anonymous_method_expression",
}
BRANCH_TYPES = {
    "foreach_statement": "foreach",
    "for_statement": "for",
    "while_statement": "while",
    "switch_statement": "switch",
}
LOOP_TYPES = {"foreach_statement", "for_statement", "while_statement"}
TYPE_NODES = {"class_declaration", "struct_declaration", "record_declaration",
              "interface_declaration", "enum_declaration"}


def _parser():
    from tree_sitter import Language, Parser
    import tree_sitter_c_sharp as grammar
    return Parser(Language(grammar.language()))


def _text(data: bytes, node) -> str:
    return data[node.start_byte:node.end_byte].decode("utf8", "replace")


def _ref(data: bytes, node) -> Optional[List[int]]:
    if node is None:
        return None
    return [node.start_point[0] + 1, node.start_point[1] + 1,
            node.end_point[0] + 1, node.end_point[1] + 1,
            node.start_byte, node.end_byte]


def _for_phases(node):
    # Partition direct children at the header separators, independently of
    # how the frontend collects repeated fields. Nested delimiters stay local.
    phases = [[], [], []]
    phase = 0
    for child in node.children:
        if child.type == ")":
            break
        if child.type == ";":
            phase += 1
        elif phase < 3 and child.is_named and child.type != "comment":
            phases[phase].append(child)
    return phases


def _phase_ref(items):
    if not items:
        return None
    a, b = items[0], items[-1]
    return [a.start_point[0]+1, a.start_point[1]+1, b.end_point[0]+1,
            b.end_point[1]+1, a.start_byte, b.end_byte]


def _children(node):
    return [c for c in node.named_children if c.type != "comment"]


def _callee_parts(text: str):
    # local, deliberately simple key used for condition comparison
    out = []
    quote = None
    i = 0
    while i < len(text):
        ch = text[i]
        if quote is not None:
            out.append(ch)
            if ch == "\\" and i + 1 < len(text):
                out.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
            out.append(ch)
        elif not ch.isspace():
            out.append(ch)
        i += 1
    return "".join(out)


def _cond_key(text: Any) -> Tuple[str, bool]:
    raw = str(text or "").strip()
    neg = False
    while raw.startswith("!(") and raw.endswith(")"):
        raw = raw[2:-1].strip()
        neg = not neg
    if raw.startswith("!") and not raw.startswith("!("):
        raw = raw[1:].strip()
        neg = not neg
    # preserve string-internal spaces; remove whitespace outside quotes
    out = []
    quote = None
    i = 0
    while i < len(raw):
        ch = raw[i]
        if quote:
            out.append(ch)
            if ch == "\\" and i + 1 < len(raw):
                out.append(raw[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in ('"', "'"):
            quote = ch
            out.append(ch)
        elif not ch.isspace():
            out.append(ch)
        i += 1
    return "".join(out), (not neg)


def _conditions_match(truth_conditions: Sequence[Any],
                      product_conditions: Sequence[Any]) -> bool:
    truth = list(truth_conditions or [])
    prod = list(product_conditions or [])
    if len(truth) != len(prod):
        return False
    for t, p in zip(truth, prod):
        if isinstance(t, (list, tuple)) and len(t) >= 2:
            base, taken = t[0], bool(t[1])
        else:
            base, taken = t, True
        tk, tp = _cond_key(base)
        if not taken:
            tp = not tp
        pk, pp = _cond_key(p)
        if tk != pk or tp != pp:
            return False
    return True


def _condition_text(node) -> str:
    return _text(b"", node).strip() if node is not None else ""


def _condition_text_bytes(data: bytes, node) -> str:
    if node is None:
        return ""
    return data[node.start_byte:node.end_byte].decode("utf8", "replace").strip()


def _switch_label_truth(section, data: bytes) -> Optional[dict]:
    raw = _text(data, section).lstrip()
    colon = -1
    quote = None
    depth = 0
    i = 0
    while i < len(raw):
        ch = raw[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        elif ch == ":" and depth == 0:
            colon = i
            break
        i += 1
    head = raw[:colon].strip() if colon >= 0 else raw.strip()
    if head.startswith("default"):
        return {"kind": "default", "text": "",
                "line": section.start_point[0] + 1,
                "col": section.start_point[1] + 1}
    if head.startswith("case"):
        return {"kind": "case", "text": head[4:].strip(),
                "line": section.start_point[0] + 1,
                "col": section.start_point[1] + 1}
    return None


def _nearest_callable(node):
    cur = node.parent
    while cur is not None:
        if cur.type in CALLABLE_TYPES:
            return cur
        if cur.type == "property_declaration":
            if any(c.type == "arrow_expression_clause" for c in cur.named_children):
                return cur
        cur = cur.parent
    return None


def strict_csharp_branches(source: str, path: str = "<memory>") -> List[dict]:
    """Return independent four-kind (plus do extension) branch truth rows."""
    data = source.encode("utf8")
    tree = _parser().parse(data)
    rows: List[dict] = []

    def add_branch(node, kind, conditions):
        callable_node = _nearest_callable(node)
        owner_range = _ref(data, callable_node) if callable_node is not None else [
            1, 1, source.count("\n") + 1, 1, 0, len(data)]
        owner_label = None
        if callable_node is not None:
            name = callable_node.child_by_field_name("name")
            owner_label = _text(data, name) if name is not None else callable_node.type
        if node.type == "for_statement":
            test_node = node.child_by_field_name("condition")
            init, _, update = _for_phases(node)
            regions = {"init": _phase_ref(init),
                       "condition": _ref(data, test_node),
                       "update": _phase_ref(update),
                       "body": _ref(data, node.child_by_field_name("body"))}
        elif node.type == "foreach_statement":
            test_node = node.child_by_field_name("right")
            regions = {"iterable": _ref(data, test_node),
                       "target": _ref(data, node.child_by_field_name("left")),
                       "body": _ref(data, node.child_by_field_name("body"))}
        elif node.type == "while_statement":
            test_node = node.child_by_field_name("condition")
            regions = {"condition": _ref(data, test_node),
                       "body": _ref(data, node.child_by_field_name("body"))}
        elif node.type == "do_statement":
            test_node = node.child_by_field_name("condition")
            regions = {"condition": _ref(data, test_node),
                       "body": _ref(data, node.child_by_field_name("body"))}
        else:
            test_node = node.child_by_field_name("value")
            regions = {"selector": _ref(data, test_node),
                       "body": _ref(data, node.child_by_field_name("body"))}
        test = _condition_text_bytes(data, test_node)
        is_loop = node.type in LOOP_TYPES or node.type == "do_statement"
        control = {"kind": kind, "test": test,
                   "head": "loop" if is_loop else "switch",
                   "regions": {k: v for k, v in regions.items() if v is not None}}
        if node.type == "do_statement":
            control["first_entry"] = "before_condition"
        elif node.type in LOOP_TYPES:
            if node.type == "for_statement" and test_node is None:
                control["condition_absent"] = True
            else:
                control["zero_iterations"] = True
            if node.type in ("while_statement", "for_statement"):
                control["condition_repeated"] = True
        else:
            labels = []
            body = node.child_by_field_name("body")
            if body is not None:
                for child in _children(body):
                    if child.type in ("switch_section", "switch_case", "switch_default"):
                        label = _switch_label_truth(child, data)
                        if label is not None:
                            labels.append(label)
            control["labels"] = labels
        rows.append({
            "id": "%s:%s:%d:%d" % (path, kind, node.start_point[0] + 1,
                                   node.start_point[1] + 1),
            "path": path, "kind": kind,
            "line": node.start_point[0] + 1,
            "col": node.start_point[1] + 1,
            "test": test,
            "outer_conditions": list(conditions),
            "owner_label": owner_label,
            "owner_range": owner_range,
            "control": control,
            "locatable": True,
        })

    def walk(node, conditions):
        if node is None:
            return
        typ = node.type
        if typ in ("lambda_expression", "anonymous_method_expression",
                   "local_function_statement"):
            # Independent declaration body: outer guards do not carry in.
            for child in _children(node):
                walk(child, [])
            return
        if typ == "binary_expression":
            op = next((c.type for c in node.children if c.type in ("&&", "||")), None)
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            if op and left is not None and right is not None:
                walk(left, conditions)
                gate = [_condition_text_bytes(data, left), op == "&&"]
                walk(right, list(conditions) + [gate])
                return
        if typ == "if_statement":
            test = node.child_by_field_name("condition")
            text = _condition_text_bytes(data, test)
            if test is not None:
                walk(test, conditions)
            cons = node.child_by_field_name("consequence")
            alt = node.child_by_field_name("alternative")
            if cons is not None:
                walk(cons, list(conditions) + [[text, True]])
            if alt is not None:
                walk(alt, list(conditions) + [[text, False]])
            return
        if typ == "conditional_expression":
            test = node.child_by_field_name("condition")
            text = _condition_text_bytes(data, test)
            if test is not None:
                walk(test, conditions)
            cons = node.child_by_field_name("consequence")
            alt = node.child_by_field_name("alternative")
            if cons is not None:
                walk(cons, list(conditions) + [[text, True]])
            if alt is not None:
                walk(alt, list(conditions) + [[text, False]])
            return
        if typ in BRANCH_TYPES or typ == "do_statement":
            add_branch(node, BRANCH_TYPES.get(typ, "do"), conditions)
            # Regions do not add to the legacy guard channel; descendant
            # branches only carry their own enclosing if/ternary guards.
            for child in _children(node):
                walk(child, conditions)
            return
        for child in _children(node):
            walk(child, conditions)

    walk(tree.root_node, [])
    return rows


def product_entity_index(snapshot: dict) -> Dict[str, dict]:
    return {e["id"]: e for e in (snapshot.get("entities") or [])
            if e.get("id") and e.get("kind") == "function"}


def _branches_by_path(snapshot: dict) -> Dict[str, List[dict]]:
    out = defaultdict(list)
    for op in snapshot.get("operations") or []:
        if op.get("kind") != "branch":
            continue
        kind = op.get("branch_kind")
        if kind in ("foreach", "for", "while", "switch", "do"):
            out[op.get("path")].append(op)
    return out


def compare_branches(paths: Sequence[str], source_root: Path,
                     snapshot: dict, out_dir: Path,
                     write_artifacts: bool = True) -> dict:
    """Compare independent branch truth with product operations one-to-one."""
    entities = product_entity_index(snapshot)
    product = _branches_by_path(snapshot)
    truth_rows: List[dict] = []
    result_rows: List[dict] = []
    matched_product_ids = set()
    counts = {
        "truth": Counter(), "matched": Counter(), "missing": Counter(),
        "extra": Counter(), "owner_errors": Counter(), "control_errors": Counter(),
        "test_errors": Counter(), "condition_errors": Counter(),
    }
    for rel in paths:
        data = (source_root / rel).read_bytes()
        source = data.decode("utf8", "replace")
        truth = strict_csharp_branches(source, rel)
        for row in truth:
            truth_rows.append(row)
        pops = product.get(rel, [])
        # exact one-to-one by kind,line,col; duplicates are extra product rows.
        used = [False] * len(pops)
        for t in truth:
            counts["truth"][t["kind"]] += 1
            match_idx = None
            for i, p in enumerate(pops):
                if used[i]:
                    continue
                if (p.get("branch_kind") == t["kind"]
                        and p.get("line") == t["line"]
                        and p.get("col") == t["col"]):
                    match_idx = i
                    break
            if match_idx is None:
                counts["missing"][t["kind"]] += 1
                result_rows.append(dict(
                    id=t["id"], path=rel, kind=t["kind"], line=t["line"],
                    col=t["col"], status="MISSING", matched=False,
                    truth=t, product=None))
                continue
            used[match_idx] = True
            p = pops[match_idx]
            matched_product_ids.add(p.get("id"))
            counts["matched"][t["kind"]] += 1
            wrong = []
            # owner declaration range compare
            ent = entities.get(p.get("entity_id"))
            prod_range = ((ent or {}).get("span") or {})
            prod_span = None
            if prod_range:
                prod_span = [prod_range.get("start_line"),
                             prod_range.get("start_col"),
                             prod_range.get("end_line"),
                             prod_range.get("end_col"),
                             prod_range.get("start_offset"),
                             prod_range.get("end_offset")]
            if not prod_span or prod_span != t["owner_range"]:
                counts["owner_errors"][t["kind"]] += 1
                wrong.append("owner_range")
            # test expression compare (literal-extent whitespace normalised)
            if _callee_parts(str(p.get("test") or "")) != _callee_parts(t["test"]):
                counts["test_errors"][t["kind"]] += 1
                wrong.append("test")
            # outer guard conditions compare
            if not _conditions_match(t["outer_conditions"],
                                     p.get("condition") or []):
                counts["condition_errors"][t["kind"]] += 1
                wrong.append("conditions")
            # control record compare
            ctrl = p.get("control")
            if not isinstance(ctrl, dict):
                counts["control_errors"][t["kind"]] += 1
                wrong.append("control_missing")
            else:
                expected = t["control"]
                c_bad = []
                if ctrl.get("kind") != expected["kind"]:
                    c_bad.append("kind")
                if _callee_parts(str(ctrl.get("test") or "")) != _callee_parts(expected["test"]):
                    c_bad.append("test")
                if ctrl.get("head") != expected["head"]:
                    c_bad.append("head")
                if ctrl.get("regions") != expected["regions"]:
                    c_bad.append("regions")
                for flag in ("zero_iterations", "condition_absent",
                             "condition_repeated", "first_entry"):
                    if bool(ctrl.get(flag)) != bool(expected.get(flag)):
                        c_bad.append(flag)
                if expected["head"] == "switch":
                    if ctrl.get("labels") != expected.get("labels"):
                        c_bad.append("labels")
                if c_bad:
                    counts["control_errors"][t["kind"]] += 1
                    wrong.extend("control:" + x for x in c_bad)
            result_rows.append(dict(
                id=t["id"], path=rel, kind=t["kind"], line=t["line"],
                col=t["col"], status="PASS" if not wrong else "FAIL",
                matched=True, errors=wrong, truth=t, product=p,
                product_owner=p.get("function"), product_span=prod_span))
        for i, p in enumerate(pops):
            if used[i]:
                continue
            counts["extra"][p.get("branch_kind") or "?"] += 1
            result_rows.append(dict(
                id="extra:%s:%s:%s:%s" % (rel, p.get("branch_kind"),
                                          p.get("line"), p.get("col")),
                path=rel, kind=p.get("branch_kind"), line=p.get("line"),
                col=p.get("col"), status="EXTRA", matched=False,
                truth=None, product=p, errors=["duplicate_or_unbacked"]))
    if write_artifacts:
        out_dir.mkdir(parents=True, exist_ok=True)
        with (out_dir / "strict-truth.jsonl").open("w", encoding="utf8") as fh:
            for r in truth_rows:
                fh.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n")
        with (out_dir / "strict-results.jsonl").open("w", encoding="utf8") as fh:
            for r in result_rows:
                fh.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n")
    four = ("foreach", "for", "while", "switch")
    recall = {}
    for k in four:
        total = counts["truth"][k]
        hit = counts["matched"][k] - counts["owner_errors"][k] - \
            counts["control_errors"][k] - counts["test_errors"][k] - \
            counts["condition_errors"][k]
        recall[k] = (hit / total) if total else None
    errors = sum(counts["owner_errors"].values()) + \
        sum(counts["control_errors"].values()) + \
        sum(counts["test_errors"].values()) + \
        sum(counts["condition_errors"].values()) + \
        sum(counts["extra"].values()) + sum(counts["missing"].values())
    return {
        "counts": {k: dict(v) for k, v in counts.items()},
        "recall": recall,
        "errors": errors,
        "truth_rows": len(truth_rows),
        "result_rows": len(result_rows),
        "missing": dict(counts["missing"]),
        "extra": dict(counts["extra"]),
    }
