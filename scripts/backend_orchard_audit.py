#!/usr/bin/env python3
"""Independent audit of Orchard-L C# failure files with no declaration truth.

This module deliberately does **not** import the product parser.  Truth comes
from an independent manual lexical/syntactic rule set for C# semicolon-bodied
type declarations (``public class X : Y;``, ``internal interface I;`` and
``public interface I<T> where T : ...;``) plus an independent tree-sitter
declaration presence check.  Product entities are only *observed* (passed in
by the caller as ``product_entities``) to explain where the former scorer
missed recoverable declarations; they never create truth.

The audit exists because the C# tree-sitter grammar pinned by the acceptance
environment rejects semi-colon type declarations (ERROR node).  The original
scoring denominator therefore excluded 98 Orchard-L failure files even though
97 of them contain real, independently identifiable type declarations.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

ROOT = Path(__file__).resolve().parents[1]
D_DIR = ROOT / "research" / "DS_BACKEND_388f870"

_TS_PARSER = None
_TS_TYPE_NODES = {"class_declaration", "struct_declaration", "record_declaration",
                  "interface_declaration", "enum_declaration"}
_TS_FUNC_NODES = {"method_declaration", "constructor_declaration",
                  "local_function_statement", "operator_declaration",
                  "conversion_operator_declaration", "destructor_declaration"}

_MODIFIERS = ("public", "internal", "private", "protected", "static", "abstract",
              "sealed", "partial", "readonly", "ref", "file", "new", "unsafe",
              "extern", "virtual", "override", "async", "required", "volatile")
_MOD_GROUP = r"(?:(?:" + "|".join(_MODIFIERS) + r")\s+)*"
_TYPE_RE = re.compile(
    r"(?m)^[ \t]*(?P<mods>" + _MOD_GROUP + r")"
    r"(?P<kind>class|record(?:\s+(?:class|struct))?|interface|struct|enum)\s+"
    r"(?P<name>[A-Za-z_]\w*)\s*"
    r"(?P<generic><[^;{}()]*?>)?"
    r"(?P<tail>[^;{}]*?);"
)
_NS_RE = re.compile(r"(?m)^[ \t]*namespace\s+([A-Za-z_][\w.]*)\s*[;{]")
_ASSEMBLY_RE = re.compile(r"(?m)^[ \t]*\[assembly\s*:")


def _independent_parser():
    global _TS_PARSER
    if _TS_PARSER is None:
        from tree_sitter import Language, Parser
        import tree_sitter_c_sharp as grammar
        _TS_PARSER = Parser(Language(grammar.language()))
    return _TS_PARSER


def independent_has_declarations(source: str) -> bool:
    """Independent tree-sitter check: does any declaration node exist?"""
    tree = _independent_parser().parse(source.encode("utf8"))
    found = False

    def walk(node):
        nonlocal found
        if found:
            return
        typ = node.type
        if typ in _TS_TYPE_NODES or typ in _TS_FUNC_NODES:
            if node.child_by_field_name("name") is not None or \
                    node.child_by_field_name("operator") is not None:
                found = True
                return
        if typ == "property_declaration" and node.child_by_field_name("name") is not None:
            found = True
            return
        if typ in ("field_declaration", "event_field_declaration"):
            found = True
            return
        for child in node.named_children:
            walk(child)

    walk(tree.root_node)
    return found


def _mask_comments_and_strings(source: str) -> str:
    """Replace comments/string bodies with spaces, preserving line layout."""
    out = []
    i = 0
    n = len(source)
    state = "code"
    quote = ""
    verbatim = False
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        if state == "line_comment":
            if ch == "\n":
                state = "code"
                out.append("\n")
            else:
                out.append(" ")
            i += 1
            continue
        if state == "block_comment":
            if ch == "*" and nxt == "/":
                state = "code"
                out.append("  ")
                i += 2
                continue
            out.append("\n" if ch == "\n" else " ")
            i += 1
            continue
        if state == "string":
            if quote == '"' and verbatim:
                if ch == '"' and nxt == '"':
                    out.append("  ")
                    i += 2
                    continue
                if ch == '"':
                    state = "code"
                    out.append('"')
                    i += 1
                    continue
            elif ch == "\\":
                out.append("  ")
                i += 2
                continue
            elif ch == quote:
                state = "code"
                out.append(ch)
                i += 1
                continue
            out.append("\n" if ch == "\n" else " ")
            i += 1
            continue
        # code state
        if ch == "/" and nxt == "/":
            state = "line_comment"
            out.append("  ")
            i += 2
            continue
        if ch == "/" and nxt == "*":
            state = "block_comment"
            out.append("  ")
            i += 2
            continue
        if ch in ('"', "'"):
            state = "string"
            quote = ch
            verbatim = ch == '"' and i > 0 and source[i - 1] == "@"
            out.append(ch)
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _line_is_doc(text: str) -> bool:
    stripped = text.strip()
    return not stripped or stripped.startswith("//") or stripped.startswith("///")


def _attribute_lines_before(masked_lines: List[str], line_index: int) -> List[int]:
    """Return 1-based lines of attribute blocks immediately before line_index.

    Supports single-line attributes and multi-line attribute expressions by
    balancing brackets backwards over masked lines (comments/strings blanked).
    """
    idx = line_index - 2
    collected: List[int] = []
    depth = 0
    while idx >= 0:
        masked = masked_lines[idx] if idx < len(masked_lines) else ""
        stripped = masked.strip()
        original = stripped  # masked keeps delimiters/identifiers
        if not stripped or stripped.startswith("///") or stripped.startswith("//"):
            idx -= 1
            continue
        # Scan the line from right to left to update square-bracket depth.
        before = depth
        pos = len(masked) - 1
        while pos >= 0:
            ch = masked[pos]
            if ch == "]":
                depth += 1
            elif ch == "[":
                depth -= 1
            pos -= 1
        if depth < 0:
            # Unbalanced bracket: not a clean attribute block.
            return []
        if depth == 0 and "[" in masked:
            # Found the opening bracket for the attribute block.
            collected.append(idx + 1)
            return sorted(collected)
        if before > 0 or depth > 0:
            # A continuation line inside an attribute expression.
            collected.append(idx + 1)
            idx -= 1
            continue
        # Code without an open attribute: stop.
        break
    return []


def manual_type_candidates(source: str) -> List[dict]:
    """Find semicolon-bodied type declarations using independent manual rules.

    No product parser and no tree-sitter declaration truth is used here: the
    rule is a lexical scan for modifiers + type keyword + name + optional
    generic parameters + tail up to the terminating semicolon.  Comments and
    string literals are masked first so prose cannot create a candidate.
    """
    masked = _mask_comments_and_strings(source)
    lines = source.splitlines()
    masked_lines = masked.splitlines()
    namespace = ""
    ns_match = _NS_RE.search(masked)
    if ns_match:
        namespace = ns_match.group(1)
    candidates: List[dict] = []
    for match in _TYPE_RE.finditer(masked):
        line = masked.count("\n", 0, match.start()) + 1
        end_line = masked.count("\n", 0, match.end()) + 1
        mods = [m for m in re.findall(r"[A-Za-z_]\w*", match.group("mods") or "")]
        visibility = next((m for m in mods
                           if m in ("public", "internal", "private", "protected")),
                          "default")
        kind_raw = " ".join(match.group("kind").split())
        kind = "record" if kind_raw.startswith("record") else kind_raw
        name = match.group("name")
        generic = (match.group("generic") or "").strip()
        tail = (match.group("tail") or "").strip()
        attr_lines = _attribute_lines_before(masked_lines, line)
        # Semicolon location: the end of the matched tail (regex includes ';').
        semicolon_line = end_line
        evidence_start = attr_lines[0] if attr_lines else line
        evidence_end = min(len(lines), max(semicolon_line, line))
        if attr_lines:
            evidence_start = max(1, attr_lines[0])
        evidence = [{"line": ln, "text": lines[ln - 1].strip()}
                    for ln in range(evidence_start, min(len(lines), evidence_end) + 1)]
        owner = namespace or "global"
        candidates.append({
            "name": name,
            "qualified_name": (namespace + "." + name) if namespace else name,
            "kind": kind,
            "kind_keyword": kind_raw,
            "visibility": visibility,
            "modifiers": mods,
            "line": line,
            "column": len(lines[line - 1]) - len(lines[line - 1].lstrip()) + 1,
            "end_line": end_line,
            "declaration_line": line,
            "namespace": namespace,
            "owner": owner,
            "scope": (f"namespace {namespace}" if namespace else "global namespace"),
            "generic_params": generic,
            "generic": bool(generic),
            "tail": tail,
            "trailing_semicolon": True,
            "generic_where_semicolon": bool(generic and re.search(r"\bwhere\b", tail)),
            "attribute_prefixed": bool(attr_lines),
            "attribute_lines": attr_lines,
            "evidence": evidence,
            "range": {"start_line": evidence_start, "end_line": evidence_end},
        })
    return candidates


def is_manifest_assembly_only(source: str) -> bool:
    return bool(_ASSEMBLY_RE.search(_mask_comments_and_strings(source))) and \
        not manual_type_candidates(source) and not independent_has_declarations(source)


def _product_entity_index(entities: Optional[Iterable[dict]]) -> List[dict]:
    out = []
    for ent in entities or []:
        if ent.get("kind") != "type":
            continue
        span = ent.get("span") or {}
        out.append({
            "kind": "type",
            "name": str(ent.get("name") or ""),
            "raw_name": str(ent.get("raw_name") or ent.get("name") or ""),
            "line": int(ent.get("line") or span.get("start_line") or 0),
            "span": {"start_line": int(span.get("start_line") or 0),
                     "end_line": int(span.get("end_line") or 0)},
        })
    return out


def _full_name(name: str) -> str:
    """Strip generic arguments/arity while preserving namespace qualification."""
    s = str(name or "").replace(" ", "")
    while "<" in s and ">" in s:
        new = re.sub(r"<[^<>]*>", "", s)
        if new == s:
            break
        s = new
    return re.sub(r"`\d+", "", s)


def _strip_generic(name: str) -> str:
    return _full_name(name).split(".")[-1]


def _find_product(candidate: dict, entities: List[dict]) -> dict:
    name = candidate["name"]
    qualified = candidate["qualified_name"]
    short_found = False
    qualified_found = False
    matched = None
    for ent in entities:
        raw_full = _full_name(ent.get("raw_name") or ent.get("name") or "")
        raw_simple = raw_full.split(".")[-1]
        # The product stores qualified names for namespaced C# types.  The
        # former scorer looked up the short name, which does not match such a
        # stored name; only an actually unqualified stored name is a short hit.
        if raw_full == name:
            short_found = True
        if raw_full == qualified or raw_full == name:
            qualified_found = True
        if matched is None and (raw_full == qualified or raw_simple == name):
            matched = ent
    if matched is None:
        return {
            "found": False, "entity_name": None, "entity_raw_name": None,
            "entity_line": None, "span": None,
            "short_name_lookup": short_found, "qualified_name_lookup": qualified_found,
            "exact_line": False, "span_covered": False, "recovered": False,
        }
    ent_line = int(matched.get("line") or 0)
    span = matched.get("span") or {}
    start = int(span.get("start_line") or ent_line or 0)
    end = int(span.get("end_line") or ent_line or 0)
    name_line = int(candidate["line"])
    exact_line = ent_line == name_line
    span_covered = bool(start and end and start <= name_line <= end)
    return {
        "found": True,
        "entity_name": matched.get("name"),
        "entity_raw_name": matched.get("raw_name"),
        "entity_line": ent_line,
        "span": {"start_line": start, "end_line": end},
        "short_name_lookup": short_found,
        "qualified_name_lookup": qualified_found,
        "exact_line": exact_line,
        "span_covered": span_covered,
        "recovered": bool(exact_line or span_covered),
    }


def _classify_candidate(candidate: dict, entities: List[dict]) -> dict:
    product = _find_product(candidate, entities)
    scoring_gaps = []
    if product["found"] and not product["short_name_lookup"]:
        scoring_gaps.append("product_qualified_name_only")
    if candidate["attribute_prefixed"] and product["found"] and not product["exact_line"] \
            and product["span_covered"]:
        scoring_gaps.append("scoring_attribute_start_line")
    if candidate["visibility"] in ("internal", "private", "protected"):
        scoring_gaps.append("scoring_visibility_internal")
    if candidate["generic"]:
        scoring_gaps.append("scoring_generic_name")
    out = dict(candidate)
    out["parse"] = {
        "tree_sitter_declaration_present": False,
        "gap": "semicolon_type_declaration_unsupported_by_pinned_grammar",
    }
    out["product"] = product
    out["scoring_gaps"] = scoring_gaps
    out["included_in_revised_denominator"] = True
    out["represents_file"] = True
    return out


def _primary_category(candidate: dict) -> str:
    if candidate["attribute_prefixed"] and candidate["product"].get("found") \
            and not candidate["product"].get("exact_line"):
        return "attribute_start_line"
    if candidate["visibility"] in ("internal", "private", "protected"):
        return "visibility_internal"
    if candidate["generic"]:
        return "generic_name"
    if candidate["product"].get("found"):
        return "product_qualified_name_only"
    return "product_entity_missing"


def build_omitted_audit(errors: Iterable, read_source: Callable[[str], str],
                        product_entities: Optional[Dict[str, List[dict]]] = None,
                        original_denominator: int = 0,
                        original_recovered_files: Optional[int] = None,
                        truth_revision: Optional[dict] = None) -> dict:
    """Classify every supplied failure file that has no tree-sitter declaration truth.

    ``errors`` is the frozen failure list (entries of ``[path, line, category]``
    or path strings).  The caller guarantees these are the omitted files; for
    ``audit_corpus`` this is established with the independent grammar check.
    """
    files: List[dict] = []
    primary_counts: Counter = Counter()
    cause_counts: Counter = Counter()
    omitted_product_recovered = 0
    products_with_structure = 0
    candidate_files = 0
    candidate_declarations = 0
    manual_public_files = 0
    manual_public_candidates = 0
    plain_public = 0
    attr_prefixed = 0
    generic_single_line = 0
    internal_count = 0
    generic_where_multi = 0
    generic_total = 0
    manifest_only = 0
    parse_missing_files = 0
    excluded_files = 0
    included_files = 0
    for entry in errors:
        path = entry[0] if isinstance(entry, (list, tuple)) else str(entry)
        source = read_source(path)
        sha = hashlib.sha256(source.encode("utf8")).hexdigest()
        candidates = manual_type_candidates(source)
        if not candidates and is_manifest_assembly_only(source):
            manifest_only += 1
            excluded_files += 1
            lines = source.splitlines()
            assembly = [{"line": idx + 1, "text": line.strip()}
                        for idx, line in enumerate(lines) if "[assembly" in line]
            files.append({
                "path": path,
                "source_sha256": sha,
                "namespace": None,
                "owner": "assembly",
                "scope": "assembly manifest",
                "evidence": assembly,
                "candidates": [],
                "included_in_revised_denominator": False,
                "exclusion_reason": "manifest_has_only_assembly_attributes_no_type_declaration",
                "primary_category": "manifest_no_type_excluded",
                "gap_kinds": ["manifest_assembly_only_excluded"],
            })
            primary_counts["manifest_no_type_excluded"] += 1
            cause_counts["manifest_assembly_only_excluded"] += 1
            continue
        if not candidates:
            # Unknown omission outside the audited semicolon/manifest families.
            excluded_files += 1
            files.append({
                "path": path,
                "source_sha256": sha,
                "namespace": None,
                "owner": "unknown",
                "scope": "unclassified",
                "evidence": [],
                "candidates": [],
                "included_in_revised_denominator": False,
                "exclusion_reason": "no_independently_identifiable_type_declaration",
                "primary_category": "unclassified_excluded",
                "gap_kinds": ["no_type_declaration_found"],
            })
            primary_counts["unclassified_excluded"] += 1
            cause_counts["no_type_declaration_found"] += 1
            continue
        candidate_files += 1
        candidate_declarations += len(candidates)
        parse_missing_files += 1
        entities = _product_entity_index((product_entities or {}).get(path))
        if entities:
            products_with_structure += 1
        classified = [_classify_candidate(c, entities) for c in candidates]
        has_manual_public = any(
            c["visibility"] == "public" and c["end_line"] == c["line"]
            for c in classified)
        if has_manual_public:
            manual_public_files += 1
        for candidate in classified:
            single_line = candidate["end_line"] == candidate["line"]
            if candidate["visibility"] == "public" and single_line:
                manual_public_candidates += 1
            if candidate["generic"]:
                generic_total += 1
                cause_counts["scoring_generic_name"] += 1
                if single_line:
                    generic_single_line += 1
                else:
                    generic_where_multi += 1
            if candidate["attribute_prefixed"]:
                attr_prefixed += 1
                cause_counts["scoring_attribute_start_line"] += 1
            elif candidate["generic"]:
                pass
            elif candidate["visibility"] in ("internal", "private", "protected"):
                internal_count += 1
                cause_counts["scoring_visibility_internal"] += 1
            elif candidate["visibility"] == "public":
                plain_public += 1
            if candidate["product"].get("found") and not candidate["product"].get("short_name_lookup"):
                cause_counts["product_qualified_name_only"] += 1
            if candidate["product"].get("found"):
                cause_counts["product_entity_found"] += 1
            if candidate["product"].get("recovered"):
                cause_counts["product_recovered_candidate"] += 1
            cause_counts["parse_missing_grammar"] += 1
        included_files += 1
        recovered = any(c["product"].get("recovered") for c in classified)
        if recovered:
            omitted_product_recovered += 1
        primary = _primary_category(classified[0])
        primary_counts[primary] += 1
        gap_kinds = ["parse_missing_semicolon_type"]
        if any(c["product"].get("found") for c in classified):
            gap_kinds.append("product_short_name_lookup_miss")
        for tag in ("scoring_attribute_start_line", "scoring_visibility_internal",
                    "scoring_generic_name"):
            if any(tag in c["scoring_gaps"] for c in classified):
                gap_kinds.append(tag)
        files.append({
            "path": path,
            "source_sha256": sha,
            "namespace": classified[0]["namespace"],
            "owner": classified[0]["owner"],
            "scope": classified[0]["scope"],
            "evidence": classified[0]["evidence"],
            "candidates": classified,
            "included_in_revised_denominator": True,
            "exclusion_reason": "",
            "primary_category": primary,
            "gap_kinds": gap_kinds,
        })
    delta = included_files
    revised_denominator = int(original_denominator) + delta
    revised_recovered = None
    if original_recovered_files is not None:
        revised_recovered = int(original_recovered_files) + omitted_product_recovered
    summary = {
        "omitted_files": len(files),
        "files_with_candidates": candidate_files,
        "candidate_declarations": candidate_declarations,
        "manual_public_rule_files": manual_public_files,
        "manual_public_rule_candidates": manual_public_candidates,
        "plain_public_candidates": plain_public,
        "attribute_prefixed_candidates": attr_prefixed,
        "generic_single_line_candidates": generic_single_line,
        "internal_semicolon_interfaces": internal_count,
        "generic_where_interfaces": generic_where_multi,
        "generic_candidates_total": generic_total,
        "manifest_assembly_only_files": manifest_only,
        "parse_missing_grammar_files": parse_missing_files,
        "parse_missing_grammar_candidates": cause_counts["parse_missing_grammar"],
        "product_qualified_name_only_candidates": cause_counts["product_qualified_name_only"],
        "scoring_attribute_start_line_candidates": cause_counts["scoring_attribute_start_line"],
        "scoring_visibility_internal_candidates": cause_counts["scoring_visibility_internal"],
        "scoring_generic_name_candidates": cause_counts["scoring_generic_name"],
        "excluded_files": excluded_files,
        "included_files": included_files,
        "omitted_product_recovered_files": omitted_product_recovered,
        "products_with_type_structure": products_with_structure,
        "omitted_product_recovered_candidates": cause_counts["product_recovered_candidate"],
        "original_denominator": int(original_denominator),
        "revised_denominator": revised_denominator,
        "revised_denominator_delta": delta,
        "original_recovered_files": (int(original_recovered_files)
                                     if original_recovered_files is not None else None),
        "revised_recovered_files": revised_recovered,
        "primary_category_counts": dict(primary_counts),
        "cause_counts": dict(cause_counts),
    }
    doc = {
        "schema": "orchard-omitted-audit-1",
        "case": "orchard_large",
        "method": "independent manual C# lexical rules + independent tree-sitter declaration-presence check; product entities observed only",
        "original_denominator": int(original_denominator),
        "revised_denominator": revised_denominator,
        "summary": summary,
        "files": files,
    }
    if truth_revision is not None:
        doc["truth_revision"] = truth_revision
    return doc


def audit_corpus(corpus_root: Path, case: str = "orchard_large",
                 product_entities: Optional[Dict[str, List[dict]]] = None,
                 original_recovered_files: Optional[int] = None,
                 truth_revision: Optional[dict] = None) -> dict:
    """Audit every failure file from the frozen fixture that lacks declaration truth."""
    corpus_root = Path(corpus_root)
    fixture = json.loads((D_DIR / "orchard_failures.json").read_text(encoding="utf8"))
    info = (fixture.get("corpora") or {}).get(case)
    if info is None:
        raise ValueError(f"unknown Orchard case: {case}")
    errors = info.get("errors") or []
    sources: Dict[str, str] = {}
    omitted = []
    present = 0
    for entry in errors:
        rel = entry[0] if isinstance(entry, (list, tuple)) else str(entry)
        path = corpus_root / rel
        if not path.is_file():
            # Keep the omission visible instead of silently dropping the row.
            omitted.append([rel, entry[1] if isinstance(entry, (list, tuple)) and len(entry) > 1 else 0,
                            "missing_source"])
            continue
        source = path.read_text(encoding="utf8", errors="replace")
        sources[rel] = source
        if independent_has_declarations(source):
            present += 1
        else:
            omitted.append(entry)

    def read_source(rel: str) -> str:
        if rel not in sources:
            p = corpus_root / rel
            sources[rel] = p.read_text(encoding="utf8", errors="replace") if p.is_file() else ""
        return sources[rel]

    doc = build_omitted_audit(omitted, read_source, product_entities=product_entities,
                              original_denominator=present,
                              original_recovered_files=original_recovered_files,
                              truth_revision=truth_revision)
    doc["case"] = case
    doc["failure_files"] = len(errors)
    doc["original_declaration_denominator"] = present
    doc["revised_declaration_denominator"] = doc["summary"]["revised_denominator"]
    return doc


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--work-dir", type=Path, required=True,
                    help="corpus parent containing orchard_large/workspace")
    ap.add_argument("--case", default="orchard_large")
    ap.add_argument("--out", type=Path)
    args = ap.parse_args(argv)
    root = args.work_dir / args.case / "workspace"
    doc = audit_corpus(root, args.case)
    text = json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf8")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
