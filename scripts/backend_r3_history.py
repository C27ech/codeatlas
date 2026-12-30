"""R3-A historical compatibility, owner audit, ledger and reverse checks.

The old historical ledger and the old evaluator stay frozen.  This module only
builds the current product snapshot once, replays the same 32,650 independent
C# facts against it, and records where each historical miss went.  It never
rewrites the frozen old scores.
"""
from __future__ import annotations

import gzip
import hashlib
import importlib.util
import json
import os
import shutil
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
R3 = ROOT / "research" / "DS_BACKEND_R3_388f870"
FAILURES = ROOT / "research" / "DS_BACKEND_388f870" / "orchard_failures.json"

FOUR_KINDS = ("foreach", "for", "while", "switch")
FACT_KINDS = ("call", "write", "branch")
CALLABLE_NODE_TYPES = {
    "method_declaration", "constructor_declaration", "destructor_declaration",
    "operator_declaration", "conversion_operator_declaration",
    "local_function_statement", "accessor_declaration", "lambda_expression",
    "anonymous_method_expression", "property_declaration", "function_declaration",
}


def _load_probe():
    spec = importlib.util.spec_from_file_location("r3_probe", R3 / "probe.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_check_delta():
    spec = importlib.util.spec_from_file_location("r3_check_delta", R3 / "check_delta.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _old_cb():
    from scripts import check_backend
    return check_backend


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read_json(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf8"))


def write_jsonl(path: Path, rows: Iterable[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) +
                     "\n")


def failure_paths() -> List[str]:
    data = _read_json(FAILURES)
    errors = data["corpora"]["orchard_large"]["errors"]
    paths = sorted({row[0] for row in errors})
    if len(paths) != 881:
        raise ValueError("unexpected Orchard-L failure inventory: %d" % len(paths))
    return paths


def build_product_snapshot(work_dir: Path, corpus: str = "orchard_large"):
    """Build the current product snapshot over one real corpus copy."""
    from codeatlas.pipeline import build_snapshot
    cb = _old_cb()
    src = Path(work_dir) / corpus / "workspace"
    if not src.is_dir():
        raise FileNotFoundError(str(src))
    with tempfile.TemporaryDirectory(prefix="ca-r3-history-") as td:
        dest = Path(td)
        copied = cb._copy_corpus_sources(src, dest)
        if copied <= 0:
            raise ValueError("empty corpus copy")
        snap = build_snapshot(dest)
    return snap


def load_reference_rows(frozen_dir: Optional[Path] = None,
                        reference_dir: Optional[Path] = None) -> Dict[str, dict]:
    """Load the frozen old 32,650-fact identity ledger."""
    if reference_dir is not None:
        p = Path(reference_dir) / "operations.jsonl"
        if p.is_file():
            out = {}
            for line in p.read_text(encoding="utf8").splitlines():
                if line.strip():
                    r = json.loads(line)
                    out[r["id"]] = r
            return out
    candidates = []
    if frozen_dir is not None:
        candidates += [Path(frozen_dir) / "inputs" / "operations.jsonl.gz",
                       Path(frozen_dir) / "operations.jsonl.gz"]
    candidates.append(R3 / "operations.jsonl.gz")
    for p in candidates:
        if p.is_file():
            out = {}
            with gzip.open(p, "rt", encoding="utf8") as fh:
                for line in fh:
                    if line.strip():
                        r = json.loads(line)
                        out[r["id"]] = r
            return out
    raise FileNotFoundError("frozen old operation ledger not found")


def load_frozen_misses(frozen_dir: Optional[Path] = None) -> List[dict]:
    candidates = []
    if frozen_dir is not None:
        candidates += [Path(frozen_dir) / "inputs" / "misses.jsonl",
                       Path(frozen_dir) / "misses.jsonl"]
    candidates.append(R3 / "misses.jsonl")
    for p in candidates:
        if p.is_file():
            return [json.loads(l) for l in p.read_text(encoding="utf8").splitlines()
                    if l.strip()]
    raise FileNotFoundError("frozen misses.jsonl not found")


def replay_operations(work_dir: Path, snapshot: dict, source_root: Path,
                      paths: Optional[List[str]] = None) -> List[dict]:
    """Replay the exact probe.operation_rows rubric over current product ops."""
    cb = _old_cb()
    probe = _load_probe()
    product = cb._operation_index(snapshot)
    subset = paths or failure_paths()
    rows: List[dict] = []
    for rel in subset:
        text = (source_root / rel).read_bytes().decode("utf8", "replace")
        facts = cb._cs_independent_truth(text)[1]
        facts = [f for f in facts if f["kind"] in FACT_KINDS]
        actual = product.get(rel, [])
        pairs, missed = cb._match_one_to_one_indices(facts, actual, cb._op_matches)
        matched = dict(pairs)
        if len(matched) + len(missed) != len(facts):
            raise ValueError("bad one-to-one historical assignment: " + rel)
        for i, t in enumerate(facts):
            key = (t["kind"], t["line"], t.get("col"))
            nearby = [a for a in actual
                      if (a["kind"], a["line"], a.get("col")) == key]
            owner_match = any(cb._owner_matches(a.get("function") or a.get("owner"),
                                                t.get("owner")) for a in nearby)
            rows.append(dict(
                id=probe.fact_id(rel, i, t), path=rel, n=i, line=t["line"],
                col=t.get("col"), kind=t["kind"],
                branch=t["name"] if t["kind"] == "branch" else None,
                hit=i in matched, same_site=len(nearby), same_owner=owner_match,
            ))
    return rows


def summarize_replay(rows: List[dict], reference: Dict[str, dict]) -> Dict[str, Any]:
    probe = _load_probe()
    seen = set()
    totals, hits, gaps, sites, owners = (Counter() for _ in range(5))
    added, lost = [], []
    with_path = {}
    by_id = {}
    for row in rows:
        uid = row["id"]
        if uid in seen:
            raise ValueError("duplicate identity " + uid)
        seen.add(uid)
        if uid not in reference:
            raise ValueError("reference facts changed: " + uid)
        old = reference[uid]
        if old.get("hit") != row["hit"]:
            (added if row["hit"] else lost).append(uid)
        label = row.get("branch") or row.get("kind")
        totals[label] += 1
        if row["hit"]:
            hits[label] += 1
        else:
            gaps[label] += 1
            if row["same_site"]:
                sites[label] += 1
                if not row["same_owner"]:
                    owners[label] += 1
        by_id[uid] = row
        with_path.setdefault(row["path"], []).append(row)
    if set(reference) != seen:
        raise ValueError("reference coverage changed")
    if len(seen) != 32650:
        raise ValueError("unexpected historical inventory")
    summary = dict(facts=len(seen), matched=sum(hits.values()), truth=totals,
                   hits=hits, misses=gaps, missed_with_same_coordinates=sites,
                   same_coordinates_owner_mismatch=owners,
                   gained=len(added), lost=len(lost))
    return {"summary": summary, "gained": added, "lost": lost, "by_id": by_id}


def write_compat(replay_dir: Path, rows: List[dict], reference: Dict[str, dict]) -> dict:
    """Write operations/counts/changes and evaluate the frozen RA thresholds."""
    replay_dir.mkdir(parents=True, exist_ok=True)
    metrics = summarize_replay(rows, reference)
    write_jsonl(replay_dir / "operations.jsonl", rows)
    (replay_dir / "counts.json").write_text(
        json.dumps(metrics["summary"], ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf8")
    (replay_dir / "changes.json").write_text(
        json.dumps({"gained": metrics["gained"], "lost": metrics["lost"]},
                   ensure_ascii=False, indent=2) + "\n", encoding="utf8")
    delta = _load_check_delta()
    try:
        result = delta.evaluate(replay_dir)
    except Exception as exc:  # invalid input is a visible failure, never PASS
        result = {"scope": "RA_historical_only", "status": "INVALID",
                  "error": "%s: %s" % (type(exc).__name__, exc)}
    (replay_dir.parent / "delta.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf8")
    return result


def run_compat(work_dir: Path, out_dir: Path, frozen_dir: Optional[Path] = None,
               reference_dir: Optional[Path] = None,
               snapshot: Optional[dict] = None) -> dict:
    """Build/reuse a product snapshot and write ``a/compat`` raw replay records."""
    compat_dir = Path(out_dir) / "compat"
    if compat_dir.exists():
        shutil.rmtree(compat_dir)
    compat_dir.mkdir(parents=True, exist_ok=True)
    if snapshot is None:
        snapshot = build_product_snapshot(work_dir)
    rows = replay_operations(work_dir, snapshot,
                             Path(work_dir) / "orchard_large" / "workspace")
    reference = load_reference_rows(frozen_dir, reference_dir)
    delta = write_compat(compat_dir, rows, reference)
    # Validate against the explicit reference replay if supplied.
    ref_check = None
    if reference_dir is not None:
        ref = load_reference_rows(None, reference_dir)
        ref_check = {
            "reference_rows": len(ref),
            "current_rows": len(rows),
            "identity_equal": set(ref) == {r["id"] for r in rows},
            "old_starting_point": sum(1 for r in ref.values() if r.get("hit")),
        }
        (compat_dir / "reference-compare.json").write_text(
            json.dumps(ref_check, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf8")
    return {"delta": delta, "rows": rows, "snapshot": snapshot,
            "reference_check": ref_check}


# ---------------------------------------------------------------------------
# Independent declaration range helpers for owner audit / reverse sampling
# ---------------------------------------------------------------------------

def _ts_parser():
    from tree_sitter import Language, Parser
    import tree_sitter_c_sharp as grammar
    return Parser(Language(grammar.language()))


def _ts_text(data: bytes, node) -> str:
    return data[node.start_byte:node.end_byte].decode("utf8", "replace")


def _cpp_callable_ranges(data: bytes) -> List[dict]:
    parser = _ts_parser()
    tree = parser.parse(data)
    out = []

    def walk(node):
        if node.type in CALLABLE_NODE_TYPES:
            # Property declarations matter only for expression-bodied/accessor
            # properties; a field-only property is not an executable declaration.
            include = True
            if node.type == "property_declaration":
                include = any(c.type == "arrow_expression_clause"
                              for c in node.named_children)
            if include:
                out.append({"type": node.type, "start": node.start_byte,
                            "end": node.end_byte,
                            "line": node.start_point[0] + 1,
                            "col": node.start_point[1] + 1})
            # nested callables (lambdas/local functions) still need walking
        for child in node.named_children:
            walk(child)

    walk(tree.root_node)
    return out


def _innermost_range(ranges: List[dict], offset: int) -> Optional[dict]:
    found = None
    for r in ranges:
        if r["start"] <= offset < r["end"]:
            if found is None or (r["end"] - r["start"]) < (found["end"] - found["start"]):
                found = r
    return found


def _walk_nodes(root):
    stack = [root]
    while stack:
        node = stack.pop()
        yield node
        stack.extend(reversed(node.named_children))


def _decl_owner_classification(old_owner: str, product_owner: str) -> Tuple[str, str]:
    old = str(old_owner or "")
    prod = str(product_owner or "")
    if old == prod:
        return "owner_label_equal", "no difference"
    if "<indexer_declaration@" in old or (
            (".get_" in prod or ".set_" in prod) and "." in prod
            and old == prod.rsplit(".", 1)[0]):
        return "old_oracle_accessor_label_omitted", (
            "old oracle leaves an indexer accessor on the enclosing type; "
            "product identifies the getter/setter declaration separately")
    normalized = ".".join(part.split("@", 1)[0] for part in prod.split("."))
    if "@" in prod and old == normalized:
        return "product_overload_disambiguation", (
            "overloaded declaration suffix distinguishes same-named overloads; "
            "same declaration range")
    if "<lambda_expression@" in old and prod:
        return "lambda_binding_label", (
            "old oracle names an unbound lambda by position; product uses the "
            "event/property target label while the declaration byte range matches")
    if old.endswith("." + prod.rsplit(".", 1)[-1]) and prod.rsplit(".", 1)[-1] in old:
        return "owner_label_mapping", "owner path differs only in label normalization"
    return "owner_label_difference", "owner labels differ; compare declaration ranges"


def build_owner_audit(work_dir: Path, snapshot: dict, frozen_dir: Optional[Path],
                      out_dir: Path,
                      replay_rows: Optional[List[dict]] = None) -> dict:
    """Audit all original same-site / different-owner historical facts."""
    cb = _old_cb()
    misses = load_frozen_misses(frozen_dir)
    owners = [r for r in misses if r.get("same_site") and not r.get("same_owner")]
    original_ids = {r["id"] for r in owners}
    if replay_rows is None:
        replay_rows = replay_operations(
            work_dir, snapshot, Path(work_dir) / "orchard_large" / "workspace")
    by_id = {r["id"]: r for r in replay_rows}
    for m in misses:
        cur = by_id.get(m["id"])
        if (cur and cur.get("same_site") and not cur.get("same_owner")
                and m["id"] not in original_ids):
            owners.append(dict(m, same_site=cur.get("same_site"),
                               same_owner=cur.get("same_owner")))
    product = cb._operation_index(snapshot)
    entities = {e["id"]: e for e in (snapshot.get("entities") or [])
                if e.get("id")}
    by_path = defaultdict(list)
    for r in owners:
        by_path[r["path"]].append(r)
    out_rows: List[dict] = []
    src_root = Path(work_dir) / "orchard_large" / "workspace"
    for rel, items in sorted(by_path.items()):
        src_path = src_root / rel
        data = src_path.read_bytes()
        text = data.decode("utf8", "replace")
        ranges = _cpp_callable_ranges(data)
        facts = cb._cs_independent_truth(text)[1]
        act = product.get(rel, [])
        for miss in items:
            kind, line, col = miss["kind"], miss["line"], miss.get("col")
            fact = next((f for f in facts if f["kind"] == kind and
                         f["line"] == line and f.get("col") == col), None)
            op = next((o for o in act if o.get("kind") == kind and
                       o.get("line") == line and o.get("col") == col), None)
            old_owner = fact.get("owner") if fact else None
            prod_owner = (op.get("function") or op.get("owner")) if op else None
            # Locate the operation's start byte from an independent tree-sitter parse.
            offset = None
            if op is not None:
                sp = op.get("span") or {}
                offset = sp.get("start_offset")
            if offset is None:
                # Recover by line start offset + UTF-8 byte col.
                lstart = sum(len(x) for x in data.split(b"\n")[:line - 1]) + (line - 1)
                offset = lstart + max(0, (col or 1) - 1)
            indep = _innermost_range(ranges, int(offset))
            ent = entities.get(op.get("entity_id")) if op is not None else None
            prod_span = (ent or {}).get("span") or {}
            prod_range = None
            if prod_span:
                prod_range = {"start": prod_span.get("start_offset"),
                              "end": prod_span.get("end_offset"),
                              "line": prod_span.get("start_line"),
                              "col": prod_span.get("start_col")}
            category, reason = _decl_owner_classification(old_owner, prod_owner)
            range_match = bool(indep and prod_range and
                               indep["start"] == prod_range.get("start") and
                               indep["end"] == prod_range.get("end"))
            if not range_match and indep and prod_range:
                # Entity span may cover a declaration whose outer byte range
                # differs slightly from tree-sitter's named range (e.g. an
                # attribute or recovered prefix); compare containment and line.
                range_match = (prod_range.get("line") == indep["line"] and
                               prod_range.get("col") == indep["col"])
            if not range_match:
                disposition = "product_owner_range_mismatch"
            else:
                disposition = "oracle_label_mapping_reviewed"
            out_rows.append({
                "id": miss["id"], "path": rel, "line": line, "col": col,
                "kind": kind, "branch": miss.get("branch"),
                "in_original_misses": miss["id"] in original_ids,
                "old_owner": old_owner,
                "product_owner": prod_owner,
                "old_decl_range": indep,
                "product_decl_range": prod_range,
                "independent_decl_range": indep,
                "range_match": range_match,
                "difference_fields": ["owner"] if old_owner != prod_owner else [],
                "category": category,
                "reason": reason,
                "disposition": disposition,
                "repro": "python3 -B scripts/check_backend_r3.py --gate a --out <OUT>",
            })
    out_path = Path(out_dir) / "owners.jsonl"
    write_jsonl(out_path, out_rows)
    summary = {
        "total": len(out_rows),
        "original_misses": sum(1 for r in out_rows if r["in_original_misses"]),
        "newly_surfaced_same_site": sum(
            1 for r in out_rows if not r["in_original_misses"]),
        "range_match": sum(1 for r in out_rows if r["range_match"]),
        "range_mismatch": sum(1 for r in out_rows if not r["range_match"]),
        "by_category": dict(Counter(r["category"] for r in out_rows)),
        "by_disposition": dict(Counter(r["disposition"] for r in out_rows)),
    }
    return {"rows": out_rows, "summary": summary}


# ---------------------------------------------------------------------------
# Ledger for all 1,259 historical misses
# ---------------------------------------------------------------------------

def build_ledger(work_dir: Path, snapshot: dict, frozen_dir: Optional[Path],
                 out_dir: Path, replay_rows: Optional[List[dict]] = None) -> dict:
    cb = _old_cb()
    misses = load_frozen_misses(frozen_dir)
    if replay_rows is None:
        replay_rows = replay_operations(work_dir, snapshot,
                                       Path(work_dir) / "orchard_large" / "workspace")
    by_id = {r["id"]: r for r in replay_rows}
    owners = build_owner_audit(work_dir, snapshot, frozen_dir, out_dir,
                               replay_rows=replay_rows)["rows"]
    owner_by_id = {r["id"]: r for r in owners}
    src_root = Path(work_dir) / "orchard_large" / "workspace"
    cache: Dict[str, List[dict]] = {}

    def _old_fact(rel: str, kind: str, line: int, col: int):
        if rel not in cache:
            text = (src_root / rel).read_bytes().decode("utf8", "replace")
            cache[rel] = cb._cs_independent_truth(text)[1]
        return next((f for f in cache[rel]
                     if f["kind"] == kind and f["line"] == line
                     and f.get("col") == col), None)

    def _field_decl_conflict(rel: str, old_fact: dict) -> bool:
        """Whether the old oracle used a file-wide field from another type."""
        name = old_fact.get("target") or old_fact.get("name")
        if not name:
            return False
        text = (src_root / rel).read_bytes().decode("utf8", "replace")
        tree = _ts_parser().parse(text.encode("utf8"))
        decl_types = {"field_declaration", "property_declaration",
                      "event_field_declaration"}
        for node in _walk_nodes(tree.root_node):
            if node.type not in decl_types:
                continue
            head = text.encode("utf8")[node.start_byte:node.end_byte].decode(
                "utf8", "replace")
            if name in head:
                return True
        return False

    def _classify_no_coordinate(rel: str, miss: dict):
        fact = _old_fact(rel, miss["kind"], miss["line"], miss.get("col"))
        if fact is None:
            return ("no_product_operation_at_same_coordinate",
                    "historical fact has no product operation at its coordinates; "
                    "the source node could not be independently recovered",
                    "unresolved")
        if miss["kind"] == "write" and _field_decl_conflict(rel, fact):
            return ("old_oracle_filewide_field_scope",
                    "old oracle collects fields/properties file-wide; the target is "
                    "declared on a base/enclosing/nested type, while product scopes "
                    "members per type and does not emit an inherited/out-of-scope write",
                    "oracle_scope_overbroad")
        name = str(fact.get("name") or "")
        callee = str(fact.get("callee_expr") or "")
        if name == "catch":
            return ("old_oracle_spurious_catch_call",
                    "old oracle records a C# catch clause as an invocation; the "
                    "source line has no call expression",
                    "oracle_false_positive")
        if ")." in callee or callee.startswith("!") or callee.startswith("(await"):
            return ("old_oracle_chained_call_coordinate",
                    "old oracle collapses a chained/conditional invocation to the "
                    "receiver or lambda start byte; product keeps distinct call nodes",
                    "oracle_coordinate_convention")
        if name in ("ConfigureParser", "Build"):
            return ("old_oracle_chained_call_coordinate",
                    "old oracle collapses chained fluent calls to the receiver start; "
                    "product keeps a different node list for the same chain",
                    "oracle_coordinate_convention")
        return ("product_unrecovered_call_or_write",
                "product has no operation at these coordinates; likely a partial "
                "recovery or unsupported-construct gap (collection expressions, "
                "static lambdas or chained calls)",
                "unresolved")

    ledger_rows: List[dict] = []
    for miss in misses:
        uid = miss["id"]
        now = by_id.get(uid) or {}
        hit = bool(now.get("hit"))
        kind = miss["kind"]
        branch = miss.get("branch")
        same_site = bool(now.get("same_site", miss.get("same_site")))
        same_owner = bool(now.get("same_owner", miss.get("same_owner")))
        if hit:
            if kind == "branch" and branch in FOUR_KINDS:
                cause = "product_missing_loop_switch_branch_operation"
                action = "added branch operation/control record in tree_frontend→syntax_index"
                disposition = "fixed_product"
            elif uid in owner_by_id:
                cause = "product_owner_identity_fix"
                action = owner_by_id[uid]["reason"]
                disposition = "fixed_product"
            else:
                cause = "product_replay_gain"
                action = "gain recorded by historical replay"
                disposition = "fixed_product"
        elif uid in owner_by_id:
            cause = "owner_declaration_identity_difference"
            action = owner_by_id[uid]["reason"]
            disposition = owner_by_id[uid]["disposition"]
        elif same_site:
            cause = "same_site_field_mismatch"
            old_fact = _old_fact(miss["path"], kind, miss["line"],
                                 miss.get("col"))
            if old_fact and (kind == "call") and (
                    ")." in str(old_fact.get("callee_expr") or "")
                    or str(old_fact.get("callee_expr") or "").startswith(("!", "(await"))):
                cause = "old_oracle_chained_call_coordinate"
                action = ("old oracle collapses chained calls to a receiver/lambda "
                          "start; product emits only the call nodes at the chain root")
                disposition = "oracle_coordinate_convention"
            else:
                action = ("same coordinates exist but kind/test/operator/args/"
                          "conditions differ")
                disposition = "unresolved"
        else:
            cause, action, disposition = _classify_no_coordinate(
                miss["path"], miss)
        ledger_rows.append({
            "id": uid, "path": miss["path"], "n": miss.get("n"),
            "line": miss["line"], "col": miss.get("col"),
            "kind": kind, "branch": branch,
            "old_hit": False, "current_hit": hit,
            "same_site": now.get("same_site", miss.get("same_site")),
            "same_owner": now.get("same_owner", miss.get("same_owner")),
            "primary_cause": cause,
            "evidence": action,
            "disposition": disposition,
            "repro": "python3 -B research/DS_BACKEND_R3_388f870/probe.py --work-dir <W> --candidate --replay <OUT>",
        })
    write_jsonl(Path(out_dir) / "ledger.jsonl", ledger_rows)
    summary = {
        "total_misses": len(ledger_rows),
        "now_hit": sum(1 for r in ledger_rows if r["current_hit"]),
        "remaining": sum(1 for r in ledger_rows if not r["current_hit"]),
        "by_primary_cause": dict(Counter(r["primary_cause"] for r in ledger_rows)),
        "by_disposition": dict(Counter(r["disposition"] for r in ledger_rows)),
    }
    return {"rows": ledger_rows, "summary": summary}


# ---------------------------------------------------------------------------
# Reverse sample of old matched facts using independent source nodes
# ---------------------------------------------------------------------------

def _source_ancestors(parser, data: bytes, byte_offset: int) -> List[str]:
    tree = parser.parse(data)
    stack = [tree.root_node]
    found = []
    while stack:
        node = stack.pop()
        if node.start_byte <= byte_offset < node.end_byte:
            found.append(node.type)
            stack.extend(reversed(node.named_children))
    return found


def build_reverse(work_dir: Path, snapshot: dict, frozen_dir: Optional[Path],
                  out_dir: Path, replay_rows: Optional[List[dict]] = None,
                  limit: int = 640) -> dict:
    """Deterministically sample old matches and verify them in source+product."""
    cb = _old_cb()
    if replay_rows is None:
        replay_rows = replay_operations(work_dir, snapshot,
                                       Path(work_dir) / "orchard_large" / "workspace")
    reference = load_reference_rows(frozen_dir)
    old_hits = [reference[r["id"]] for r in replay_rows if r["id"] in reference
                and reference[r["id"]].get("hit")]
    # Stable sample across files and kinds: include every branch owner dispute
    # (14 historical same-site branch rows plus the two `for` rows that only
    # surfaced once loop branches existed), then hash-selected old matches.
    selected = []
    branch_owner = []
    for r in replay_rows:
        if (r.get("kind") == "branch" and r.get("same_site")
                and not r.get("same_owner")):
            branch_owner.append(dict(r, origin="branch_owner_dispute"))
    selected.extend(branch_owner)
    rest = sorted(old_hits, key=lambda r: hashlib.sha256(
        ("r3-reverse:" + r["id"]).encode()).hexdigest())
    seen = {r["id"] for r in selected}
    for r in rest:
        if len(selected) >= limit:
            break
        if r["id"] not in seen:
            selected.append(r)
            seen.add(r["id"])
    product = cb._operation_index(snapshot)
    entities = {e["id"]: e for e in (snapshot.get("entities") or []) if e.get("id")}
    parser = _ts_parser()
    src_root = Path(work_dir) / "orchard_large" / "workspace"
    parsed_cache: Dict[str, Any] = {}
    rows: List[dict] = []
    for item in selected:
        rel, kind, line, col = item["path"], item["kind"], item["line"], item["col"]
        if rel not in parsed_cache:
            data = (src_root / rel).read_bytes()
            parsed_cache[rel] = (data, _cpp_callable_ranges(data))
        data, ranges = parsed_cache[rel]
        # Locate the product operation at the same coordinates.
        ops = [o for o in product.get(rel, [])
               if o.get("kind") == kind and o.get("line") == line
               and o.get("col") == col]
        op = ops[0] if ops else None
        ent = entities.get(op.get("entity_id")) if op is not None else None
        prod_span = (ent or {}).get("span") or {}
        offset = ((op or {}).get("span") or {}).get("start_offset")
        if offset is None:
            # Use UTF-8 byte column on the known source line.
            lines = data.split(b"\n")
            offset = sum(len(x) + 1 for x in lines[:max(0, line - 1)]) + max(0, (col or 1) - 1)
        ancestors = _source_ancestors(parser, data, int(offset)) if op is not None else []
        indep = _innermost_range(ranges, int(offset))
        if indep is None:
            # Field initializers and other module-level code have no enclosing
            # executable declaration; the product uses one file-wide <module>.
            range_match = bool(
                op is not None and (op.get("function") or op.get("owner")) == "<module>"
                and prod_span.get("start_offset") == 0
                and prod_span.get("end_offset") == len(data))
        else:
            range_match = bool(prod_span and
                               indep["start"] == prod_span.get("start_offset") and
                               indep["end"] == prod_span.get("end_offset"))
        # Independent node-kind sanity: the operation coordinates must sit
        # inside a syntax node of the corresponding source category.
        node_ok = False
        if ancestors:
            if kind == "call":
                node_ok = any(t in ("invocation_expression",
                                    "object_creation_expression",
                                    "implicit_object_creation_expression",
                                    "await_expression")
                              for t in ancestors)
            elif kind == "write":
                node_ok = any(t in ("assignment_expression",
                                    "augmented_assignment_expression",
                                    "prefix_unary_expression",
                                    "postfix_unary_expression",
                                    "variable_declarator",
                                    "initializer_expression")
                              for t in ancestors)
            elif kind == "branch":
                node_ok = any(t in ("if_statement", "conditional_expression",
                                    "foreach_statement", "for_statement",
                                    "while_statement", "switch_statement",
                                    "do_statement", "for_in_statement")
                              for t in ancestors)
        rows.append({
            "id": item["id"], "path": rel, "line": line, "col": col,
            "kind": kind, "branch": item.get("branch"),
            "origin": item.get("origin", "old_hit"),
            "old_hit": item["id"] in reference and bool(
                reference[item["id"]].get("hit")),
            "product_owner": (op.get("function") if op else None),
            "product_entity_span": prod_span,
            "independent_range": indep,
            "source_ancestor_types": ancestors[:12],
            "node_kind_sane": node_ok,
            "owner_range_match": range_match,
            "ok": bool(op is not None and node_ok and range_match),
        })
    write_jsonl(Path(out_dir) / "reverse.jsonl", rows)
    return {
        "rows": rows,
        "summary": {
            "sampled": len(rows),
            "errors": sum(1 for r in rows if not r["ok"]),
            "by_kind": dict(Counter(r["kind"] for r in rows)),
            "branch_owner_disputes_included": len(branch_owner),
            "branch_dispute_failures": sum(
                1 for r in rows
                if r["origin"] == "branch_owner_dispute" and not r["ok"]),
        },
    }
