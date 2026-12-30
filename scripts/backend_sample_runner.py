"""Run and verify the 200 minimal-program samples (G2)."""
from __future__ import annotations

import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Sequence

from codeatlas.pipeline import build_snapshot
from codeatlas.store import Store
from scripts.backend_samples import all_samples


def _caller_match(op_func: str, caller: str) -> bool:
    if not op_func:
        return False
    base = str(op_func).split("@", 1)[0]
    return (base == caller or base.endswith("." + caller)
            or base.replace(".", "#").endswith(caller))


def _func_entities(snapshot):
    return [e for e in snapshot.get("entities", []) if e.get("kind") == "function"]


def _match_function(snapshot, name, line):
    for e in _func_entities(snapshot):
        candidates = {str(e.get("name") or ""),
                      str(e.get("qualified_name") or "").rsplit("::", 1)[-1],
                      str(e.get("id") or "").rsplit(":", 1)[-1]}
        for c in candidates:
            if (c == name or c.endswith("." + name)) and int(e.get("line") or (e.get("span") or {}).get("start_line") or 0) == int(line):
                return e
    # Fallback: operation/function map keys in snapshot may expose a longer key.
    for e in _func_entities(snapshot):
        if int(e.get("line") or 0) == int(line) and (str(e.get("id") or "").endswith(":" + name)
                                                      or str(e.get("id") or "").endswith("." + name)):
            return e
    return None


def verify_snapshot_facts(snapshot, facts: Dict[str, Any]) -> List[str]:
    errors: List[str] = []
    ops = snapshot.get("operations") or []
    cov = {r["path"]: r for r in (snapshot.get("coverage") or {}).get("rows", [])}
    for name, line in facts.get("functions", []):
        if not _match_function(snapshot, name, line):
            errors.append(f"function missing: {name}@{line}")
    for caller, callee, line, target in facts.get("calls", []):
        matches = [o for o in ops if o.get("kind") == "call" and _caller_match(o.get("function"), caller)
                   and int(o.get("line") or 0) == int(line)
                   and (o.get("callee_name") == callee or o.get("callee_expr") == callee
                        or str(o.get("callee_name") or "").endswith("." + callee))]
        if not matches:
            errors.append(f"call missing: {caller}->{callee}@{line}")
            continue
        if target is not None:
            if target == "*unresolved*":
                if any(o.get("targets") for o in matches):
                    errors.append(f"call expected unresolved: {caller}->{callee}@{line} got {[t.get('entity_id') for o in matches for t in (o.get('targets') or [])]}")
            elif not any(any(str(t.get("entity_id") or "").endswith(target) for t in (o.get("targets") or [])) for o in matches):
                errors.append(f"call target missing: {caller}->{callee}@{line} expected {target} got {[t.get('entity_id') for o in matches for t in (o.get('targets') or [])]}")
    for category, key in (("write", "writes"), ("read", "reads")):
        for caller, display, line, field in facts.get(key, []):
            matches = [o for o in ops if o.get("kind") == category and _caller_match(o.get("function"), caller)
                       and int(o.get("line") or 0) == int(line) and o.get("display") == display]
            if not matches:
                seen = [(o.get("display"), o.get("line")) for o in ops if o.get("kind") == category and _caller_match(o.get("function"), caller)]
                errors.append(f"{category} missing: {caller} {display}@{line} (seen {seen[:6]})")
                continue
            if field is not None and field != "*any*":
                if field == "*none*":
                    if any(o.get("field_entity") for o in matches):
                        errors.append(f"{category} expected unresolved field: {caller} {display}@{line} got {[o.get('field_entity') for o in matches]}")
                elif not any(str(o.get("field_entity") or "").endswith(field) for o in matches):
                    errors.append(f"{category} field missing: {caller} {display}@{line} expected {field} got {[o.get('field_entity') for o in matches]}")
    for caller, display in facts.get("writes_absent", []):
        if any(o.get("kind") == "write" and _caller_match(o.get("function"), caller) and o.get("display") == display for o in ops):
            errors.append(f"unexpected write present: {caller} {display}")
    for caller, callee in facts.get("calls_absent", []):
        if any(o.get("kind") == "call" and _caller_match(o.get("function"), caller)
               and (o.get("callee_name") == callee or o.get("callee_expr") == callee) for o in ops):
            errors.append(f"unexpected call present: {caller}->{callee}")
    for caller in facts.get("caller_no_ops", []):
        bad = [o for o in ops if o.get("kind") in ("call", "read", "write", "branch") and _caller_match(o.get("function"), caller)]
        if bad:
            errors.append(f"bad-region operations leaked for {caller}: {[(o.get('kind'), o.get('line')) for o in bad[:4]]}")
    for caller, kind, subject, line, expected in facts.get("guards", []):
        matches = []
        for o in ops:
            if o.get("kind") != kind or not _caller_match(o.get("function"), caller) or int(o.get("line") or 0) != int(line):
                continue
            if kind == "call":
                if o.get("callee_name") == subject or o.get("callee_expr") == subject:
                    matches.append(o)
            elif o.get("display") == subject:
                matches.append(o)
        if not matches:
            errors.append(f"guard operation missing: {caller} {kind} {subject}@{line}")
            continue
        got = []
        for o in matches:
            gd = o.get("guard_details")
            if gd:
                got.append([(str(x.get("text")), bool(x.get("taken"))) for x in gd])
        norm_exp = [(str(t), bool(flag)) for t, flag in expected]
        if not any(g == norm_exp for g in got):
            errors.append(f"guards mismatch: {caller} {subject}@{line} expected {norm_exp} got {got}")
    for path, expected_state in (facts.get("state") or {}).items():
        row = cov.get(path)
        if row is None or row.get("state") != expected_state:
            errors.append(f"state mismatch: {path} expected {expected_state} got {row.get('state') if row else None}")
    return errors


def _store_row_matches(row, name):
    candidates = [str(row.get("name") or ""), str(row.get("qualified_name") or ""),
                  str(row.get("id") or "").rsplit(":", 1)[-1]]
    return any(c == name or c.endswith("." + name) or c.endswith("::" + name)
               or c.startswith(name + "@") for c in candidates)


def _store_facts(store: Store, facts: Dict[str, Any]) -> List[str]:
    """Verify expected facts through indexed query APIs (post-save / streamed)."""
    errors: List[str] = []
    for name, line in facts.get("functions", []):
        rows = store.query_indexed("locate", name, limit=100)["rows"]
        if not any(r.get("kind") == "function" and int(r.get("line") or 0) == int(line)
                   and _store_row_matches(r, name) for r in rows):
            errors.append(f"store function missing: {name}@{line}")
    callers = set()
    for key in ("calls", "writes", "reads", "guards", "writes_absent", "calls_absent", "caller_no_ops"):
        for item in facts.get(key, []):
            callers.add(item[0])
    for caller in callers:
        rows = store.query_indexed("locate", caller, limit=100)["rows"]
        target_rows = [r for r in rows if r.get("kind") == "function" and _store_row_matches(r, caller)]
        if not target_rows:
            if any(item[0] == caller for key in ("calls", "writes", "reads") for item in facts.get(key, [])):
                errors.append(f"store caller missing: {caller}")
            continue
        ops = []
        for tr in target_rows:
            res = store.query_indexed("trace", tr["id"], limit=100, evidence=True)
            for row in res.get("rows", []):
                ops.extend(row.get("operations") or [])
        for c, callee, line, target in facts.get("calls", []):
            if c != caller:
                continue
            def _ev(o):
                return o.get("evidence") or {}
            hits = []
            for o in ops:
                if o.get("kind") != "call" or int(o.get("line") or 0) != int(line):
                    continue
                et = str((_ev(o).get("target") or {}).get("text") or "")
                if et == callee or et.endswith("." + callee) or callee in et.split("(")[-1] or not et:
                    hits.append(o)
            if not hits:
                # label fallback
                hits = [o for o in ops if o.get("kind") == "call" and int(o.get("line") or 0) == int(line)]
            if not hits:
                errors.append(f"store call ops missing: {caller}->{callee}@{line}")
                continue
            if target is not None:
                tids = [((_ev(o).get("target") or {}).get("entity_id")) for o in hits]
                if target == "*unresolved*":
                    if any(tids):
                        errors.append(f"store call expected unresolved: {caller}->{callee}@{line} got {tids}")
                elif not any(t and t.endswith(target) for t in tids):
                    errors.append(f"store call target missing: {caller}->{callee}@{line} expected {target} got {tids}")
        for category, key in (("write", "writes"), ("read", "reads")):
            for c, display, line, field in facts.get(key, []):
                if c != caller:
                    continue
                hits = [o for o in ops if o.get("kind") == category and int(o.get("line") or 0) == int(line)
                        and ((o.get("evidence") or {}).get("target") or {}).get("text") == display]
                if not hits:
                    # C evidence preserves exact source display after normalization; fallback dot/arrow equivalent
                    hits = [o for o in ops if o.get("kind") == category and int(o.get("line") or 0) == int(line)
                            and str(((o.get("evidence") or {}).get("target") or {}).get("text") or "").replace("->", ".") == display.replace("->", ".")]
                if not hits:
                    errors.append(f"store {category} missing: {caller} {display}@{line}")
                    continue
                if field is not None and field != "*any*":
                    fids = [((o.get("evidence") or {}).get("target") or {}).get("entity_id") for o in hits]
                    if field == "*none*":
                        if any(fids):
                            errors.append(f"store {category} expected unresolved field: {display} got {fids}")
                    elif not any(f and f.endswith(field) for f in fids):
                        errors.append(f"store {category} field missing: {display} expected {field} got {fids}")
    for path, expected_state in (facts.get("state") or {}).items():
        cov = store.index_coverage(path=path)
        if not cov.get("rows") or cov["rows"][0].get("state") != expected_state:
            errors.append(f"store state mismatch: {path} expected {expected_state} got {cov.get('rows')}")
    return errors

def _projection_for_store(store: Store, facts: Dict[str, Any]) -> List[str]:
    """Compare facts against Store query APIs (lighter projection)."""
    return _store_facts(store, facts)


def run_samples(rec) -> Dict[str, Any]:
    cases = all_samples()
    lang_counts = defaultdict(lambda: defaultdict(int))
    failures = []
    for idx, case in enumerate(cases):
        lang = case["language"]
        cat = case["category"]
        lang_counts[lang][cat] += 1
        td, root = _write_case(case["files"])
        errors: List[str] = []
        try:
            snap = build_snapshot(root)
            errors.extend(verify_snapshot_facts(snap, case["facts"]))
            # Reopen/save projection for every case with a language whose full build can publish.
            db_td = tempfile.TemporaryDirectory(prefix="ca-store-")
            try:
                db = Path(db_td.name) / "full.sqlite3"
                store = Store(db, root)
                store.save_snapshot(snap)
                ro = Store(db, root, read_only=True)
                errors.extend(_store_facts(ro, case["facts"]))
                # Stream projection for syntax-domain languages.
                if lang in ("javascript", "csharp", "gdscript"):
                    stream_db = Path(db_td.name) / "stream.sqlite3"
                    st = Store(stream_db, root)
                    st.publish_workspace(allow_partial=True)
                    sro = Store(stream_db, root, read_only=True)
                    errors.extend(_store_facts(sro, case["facts"]))
            finally:
                db_td.cleanup()
            # Cross-file mutation: rebuild in place and verify changed facts.
            if case.get("mutate"):
                for rel, text in case["mutate"].items():
                    p = root / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(text, encoding="utf8")
                snap2 = build_snapshot(root)
                if case.get("facts_after") is not None:
                    errors.extend(verify_snapshot_facts(snap2, case["facts_after"]))
                # Also stream rebuild must reflect the change for syntax-domain languages.
                if lang in ("javascript", "csharp", "gdscript"):
                    with tempfile.TemporaryDirectory(prefix="ca-stream-mut-") as sd:
                        st = Store(Path(sd) / "db.sqlite3", root)
                        st.publish_workspace(allow_partial=True)
                        ro2 = Store(Path(sd) / "db.sqlite3", root, read_only=True)
                        if case.get("facts_after") is not None:
                            errors.extend(_store_facts(ro2, case["facts_after"]))
        except Exception as exc:
            import traceback
            errors.append(f"exception {type(exc).__name__}: {str(exc)[:200]}")
            traceback.print_exc()
        finally:
            td.cleanup()
        status = "PASS" if not errors else "FAIL"
        if errors:
            failures.append((case["name"], lang, cat, errors[:4]))
            rec.case("G2", lang, cat, case["name"], expected="facts", actual=errors,
                     tp=0, fp=1, fn=0, status="FAIL")
            print(f"[FAIL] G2 sample {lang}/{cat}/{case['name']}: {errors[:3]}")
        else:
            n = max(1, sum(len(case["facts"].get(k, [])) for k in ("functions", "calls", "writes", "reads", "guards")))
            rec.case("G2", lang, cat, case["name"], expected="facts", actual="facts",
                     tp=n, fp=0, fn=0, status="PASS")
    return {"cases": len(cases), "failures": failures, "language_counts": {k: dict(v) for k, v in lang_counts.items()}}


def _write_case(files):
    td = tempfile.TemporaryDirectory(prefix="ca-g2-sample-")
    root = Path(td.name)
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf8")
    return td, root
