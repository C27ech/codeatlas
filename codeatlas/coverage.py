"""Coverage accounting shared by full builds and streamed publications.

A snapshot records, for every enumerated input, whether it was selected,
excluded, fully extracted, partially recovered, or failed.  Coverage rows are
stored in dedicated tables beside partition/relational rows so query coverage
answers never reopen source files or full snapshot documents.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .languages import language_info
from . import partitions

COVERAGE_VERSION = "ca-coverage-1"
ROW_STATES = ("ok", "partial", "failed", "excluded")
MAX_VISIBLE_GAPS = 8

# Diagnostic codes that describe a real syntax/recovery/extraction gap rather
# than an honest semantic-subset limitation (``analysis-unknown`` etc.).
_GAP_CODE_HINTS = (
    "syntax", "parse", "recover", "frontend-error", "pycparser", "preprocessor",
    "line-splice", "ir-format", "missing", "readable", "unsupported",
)
_FATAL_CODES = {
    "frontend-error", "pycparser-missing", "c-syntax", "c-preprocessor",
    "c-line-splice", "ir-format", "python-syntax", "syntax_error",
}


def _clip(text: Any, limit: int = 512) -> str:
    value = str(text if text is not None else "")
    return value if len(value) <= limit else value[: limit - 1] + "…"


def normalize_gap(item: Dict[str, Any], path: str, default_stage: str = "parse") -> Dict[str, Any]:
    """Normalize one gap/diagnostic record to the public coverage shape."""
    line = item.get("start_line", item.get("line", 1))
    end_line = item.get("end_line", line)
    try:
        line = max(1, int(line or 1))
    except (TypeError, ValueError):
        line = 1
    try:
        end_line = max(line, int(end_line or line))
    except (TypeError, ValueError):
        end_line = line
    stage = str(item.get("stage") or default_stage or "parse")
    code = str(item.get("code") or "syntax_error")
    gap = {"stage": stage, "code": code, "start_line": line, "end_line": end_line}
    for key in ("col", "end_col"):
        if item.get(key) is not None:
            try:
                gap[key] = max(1, int(item[key]))
            except (TypeError, ValueError):
                pass
    if item.get("message"):
        gap["message"] = _clip(item["message"])
    return gap


def _dedupe_gaps(gaps: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen: set = set()
    for gap in gaps:
        key = (gap.get("stage"), gap.get("code"), gap.get("start_line"),
               gap.get("end_line"), gap.get("message"))
        if key in seen:
            continue
        seen.add(key)
        out.append(gap)
    out.sort(key=lambda g: (g.get("start_line", 0), g.get("end_line", 0),
                            g.get("stage", ""), g.get("code", "")))
    return out


def collect_gaps(program: Any, diagnostics: Iterable[Dict[str, Any]], path: str) -> List[Dict[str, Any]]:
    """Collect structured gaps from a frontend ProgramModel/diagnostics."""
    gaps: List[Dict[str, Any]] = []
    extra = getattr(program, "extra", {}) or {}
    for item in extra.get("syntax_gaps") or []:
        if isinstance(item, dict):
            gaps.append(normalize_gap(item, path, "parse"))
    for item in diagnostics or []:
        if not isinstance(item, dict):
            continue
        if item.get("path") not in (None, path):
            continue
        code = str(item.get("code") or "")
        stage = str(item.get("stage") or "")
        severity = str(item.get("severity") or "")
        is_gap = bool(stage in ("parse", "recovery")) or any(h in code for h in _GAP_CODE_HINTS)
        if code in ("analysis-unknown", "python-top-level-skipped",
                    "python-async-unsupported", "python-duplicate-function"):
            is_gap = False
        if item.get("recoverable") is not None:
            is_gap = bool(item.get("recoverable"))
        if is_gap and severity in ("error", "warning", "warn"):
            gaps.append(normalize_gap(item, path, stage or "parse"))
    return _dedupe_gaps(gaps)


_PARSER_FIELDS_CACHE: Dict[str, Tuple[str, str]] = {}


def parser_fields(language: str) -> Tuple[str, str]:
    cached = _PARSER_FIELDS_CACHE.get(language)
    if cached is not None:
        return cached
    info = language_info(language)
    result = (str(info.get("parser") or language or "unknown"),
              str(info.get("parser_version") or "unknown"))
    _PARSER_FIELDS_CACHE[language] = result
    return result


def _capability_fingerprint(language: str, parser: str, version: str) -> str:
    """Stable fingerprint of the parser identity and declared capabilities."""
    try:
        info = language_info(language) or {}
        surface = {
            "language": language, "parser": parser, "parser_version": version,
            "backend": info.get("backend"), "domain": info.get("domain"),
            "capabilities": sorted(str(x) for x in (info.get("capabilities") or [])),
            "suffixes": sorted(str(x) for x in (info.get("suffixes") or [])),
        }
    except Exception:
        surface = {"language": language, "parser": parser, "parser_version": version}
    raw = json.dumps(surface, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf8")).hexdigest()[:16]


def parser_identity(language: str) -> Tuple[str, str, str]:
    """Return the current registry identity (parser, version, capability hash).

    This is only used at publish time and in syntax-cache keys.  Snapshot
    coverage reads never call it: they use the frozen per-snapshot table.
    """
    parser, version = parser_fields(language)
    return parser, version, _capability_fingerprint(language, parser, version)


def _selected_entry(path: str, info: Dict[str, Any]) -> Dict[str, Any]:
    lang = str(info.get("language") or "")
    parser, version = parser_fields(lang)
    parser = str(info.get("parser") or parser)
    version = str(info.get("parser_version") or version)
    state = str(info.get("state") or "failed")
    if state not in ("ok", "partial", "failed"):
        state = "failed"
    raw_counts = info.get("counts") or {}
    counts = {
        "function": int(raw_counts.get("function", 0) or 0),
        "operation": int(raw_counts.get("operation", 0) or 0),
        "unresolved": int(raw_counts.get("unresolved", 0) or 0),
    }
    gaps = _dedupe_gaps(normalize_gap(g, path) for g in (info.get("gaps") or [])
                        if isinstance(g, dict))
    if state == "failed" and not gaps:
        gaps = [normalize_gap({"stage": "parse", "code": "extraction_failed",
                               "start_line": 1, "end_line": 1,
                               "message": "no trustworthy structure extracted"}, path)]
    if state == "ok" and gaps:
        state = "partial"
    if state == "partial" and not gaps:
        state = "ok"
    row = {
        "path": path, "language": lang or None, "state": state,
        "parser": parser, "parser_version": version, "counts": counts,
        "gaps": gaps, "gap_count": len(gaps), "more_gaps": len(gaps) > MAX_VISIBLE_GAPS,
        "reason_codes": list(info.get("reason_codes") or []),
    }
    return row


def _excluded_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
    path = entry["path"]
    lang = _language_for_entry(entry)
    if lang:
        parser, version = parser_fields(lang)
    else:
        parser, version = None, None
    ex = entry.get("exclusion") or {}
    code = str(ex.get("code") or "excluded")
    reason = str(ex.get("reason") or code)
    gap = normalize_gap({"stage": "inventory", "code": code,
                         "start_line": 1, "end_line": 1,
                         "message": str(ex.get("rule") or reason)}, path, "inventory")
    return {
        "path": path, "language": lang or None, "state": "excluded",
        "parser": parser, "parser_version": version,
        "counts": {"function": 0, "operation": 0, "unresolved": 0},
        "gaps": [gap], "gap_count": 1, "more_gaps": False,
        "reason_codes": [reason],
    }


def assemble_coverage(inventory: Dict[str, Any], selected_info: Dict[str, Dict[str, Any]],
                      *, pruned_roots: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Build the complete coverage document from inventory + per-file results."""
    rows: List[Dict[str, Any]] = []
    for entry in inventory.get("entries") or []:
        path = str(entry.get("path") or "")
        if not path:
            continue
        if entry.get("selected"):
            info = selected_info.get(path)
            if info is None:
                info = {
                    "language": "", "state": "failed",
                    "gaps": [{"stage": "parse", "code": "missing_result",
                              "start_line": 1, "end_line": 1,
                              "message": "selected input has no recorded result"}],
                    "counts": {"function": 0, "operation": 0, "unresolved": 0},
                }
            rows.append(_selected_entry(path, info))
        else:
            rows.append(_excluded_entry(entry))
    rows.sort(key=lambda r: r["path"])
    summary = {
        "discovered": len(rows),
        "selected": sum(r["state"] != "excluded" for r in rows),
        "excluded": sum(r["state"] == "excluded" for r in rows),
        "ok": sum(r["state"] == "ok" for r in rows),
        "partial": sum(r["state"] == "partial" for r in rows),
        "failed": sum(r["state"] == "failed" for r in rows),
    }
    pruned = list(pruned_roots if pruned_roots is not None else inventory.get("pruned_roots") or [])
    doc = {
        "version": COVERAGE_VERSION,
        "inventory_complete": bool(inventory.get("inventory_complete", not pruned)),
        "pruned_roots": pruned,
        "summary": summary,
        "rows": rows,
    }
    validate_coverage(doc, inventory=inventory)
    return doc


def validate_coverage(doc: Dict[str, Any], *, inventory: Optional[Dict[str, Any]] = None) -> None:
    if not isinstance(doc, dict) or doc.get("version") != COVERAGE_VERSION:
        raise ValueError("coverage document version mismatch")
    rows = doc.get("rows")
    if not isinstance(rows, list):
        raise ValueError("coverage rows must be a list")
    s = doc.get("summary") or {}
    derived = {
        "discovered": len(rows),
        "selected": sum(r.get("state") != "excluded" for r in rows),
        "excluded": sum(r.get("state") == "excluded" for r in rows),
        "ok": sum(r.get("state") == "ok" for r in rows),
        "partial": sum(r.get("state") == "partial" for r in rows),
        "failed": sum(r.get("state") == "failed" for r in rows),
    }
    for key, value in derived.items():
        if s.get(key) != value:
            raise ValueError(f"coverage summary inconsistent: {key}")
    if s.get("selected") != s.get("ok", 0) + s.get("partial", 0) + s.get("failed", 0):
        raise ValueError("coverage selected != ok+partial+failed")
    if s.get("discovered") != s.get("selected", 0) + s.get("excluded", 0):
        raise ValueError("coverage discovered != selected+excluded")
    seen = set()
    for r in rows:
        path = r.get("path")
        if not path or path in seen:
            raise ValueError("coverage rows must have unique paths")
        seen.add(path)
        if r.get("state") not in ROW_STATES:
            raise ValueError(f"invalid coverage state {r.get('state')!r}")
        if r.get("state") == "partial" and not r.get("gaps"):
            raise ValueError(f"partial row lacks gaps: {path}")
        if r.get("state") == "failed" and not r.get("gaps"):
            raise ValueError(f"failed row lacks gaps: {path}")
    if inventory is not None:
        inv_paths = {e.get("path") for e in inventory.get("entries") or []}
        if seen != inv_paths:
            raise ValueError("coverage rows do not match inventory entries")



def _sid_key(db, sid: str):
    """Interned snapshot key shared with partition tables (None if unknown)."""
    try:
        return partitions.lookup(db, sid)
    except Exception:
        return None


def _ensure_sid(db, sid: str) -> int:
    key = _sid_key(db, sid)
    if key is not None:
        return key
    fp = partitions.fingerprint(sid)
    cur = db.execute("SELECT id FROM ca_string WHERE fingerprint=? AND value=?", (fp, sid)).fetchone()
    if cur is not None:
        return cur[0]
    return db.execute("INSERT INTO ca_string(fingerprint,value) VALUES(?,?)", (fp, sid)).lastrowid


def persist_coverage(db, sid: str, doc: Dict[str, Any]) -> None:
    """Write coverage atomically in the caller's transaction (idempotent)."""
    sid_key = _ensure_sid(db, sid)
    db.execute("DELETE FROM ca_coverage WHERE sid=?", (sid_key,))
    db.execute("DELETE FROM ca_coverage_meta WHERE sid=?", (sid_key,))
    db.execute(
        "CREATE TABLE IF NOT EXISTS ca_coverage_parser(sid INTEGER NOT NULL, language TEXT NOT NULL, "
        "parser TEXT, parser_version TEXT, capability TEXT, PRIMARY KEY(sid,language)) WITHOUT ROWID")
    db.execute("DELETE FROM ca_coverage_parser WHERE sid=?", (sid_key,))
    summary = json.dumps(doc.get("summary") or {}, ensure_ascii=False, separators=(",", ":"))
    pruned = json.dumps(doc.get("pruned_roots") or [], ensure_ascii=False, separators=(",", ":"))
    db.execute("INSERT INTO ca_coverage_meta(sid,version,summary,inventory_complete,pruned) VALUES(?,?,?,?,?)",
               (sid_key, COVERAGE_VERSION, summary, 1 if doc.get("inventory_complete", True) else 0, pruned))
    rows = []
    parsers: Dict[str, Tuple[str, str, str]] = {}
    for row in doc.get("rows") or []:
        gaps = row.get("gaps") or []
        counts = row.get("counts") or {}
        compact_counts = "%d,%d,%d" % (int(counts.get("function", 0) or 0),
                                       int(counts.get("operation", 0) or 0),
                                       int(counts.get("unresolved", 0) or 0))
        language = row.get("language") or None
        parser = row.get("parser")
        version = row.get("parser_version")
        if language and (not parser or not version):
            fallback_parser, fallback_version = parser_fields(language)
            parser = parser or fallback_parser
            version = version or fallback_version
        capability = row.get("parser_capability")
        if language and parser and version:
            if not capability:
                capability = _capability_fingerprint(language, str(parser), str(version))
            parsers[language] = (str(parser), str(version), str(capability))
        # Freeze parser identity on the snapshot itself.  Never leave NULL for
        # rows written by this version; decode is then pure snapshot data.
        rows.append((
            sid_key, row["path"], language, row["state"],
            str(parser) if parser else None, str(version) if version else None, compact_counts,
            json.dumps(gaps, ensure_ascii=False, separators=(",", ":")),
            int(row.get("gap_count", len(gaps))),
            json.dumps(row.get("reason_codes") or [], ensure_ascii=False, separators=(",", ":")),
        ))
    db.executemany(
        "INSERT INTO ca_coverage(sid,path,language,state,parser,parser_version,counts,gaps,gap_count,reason_codes) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)", rows)
    if parsers:
        db.executemany(
            "INSERT INTO ca_coverage_parser(sid,language,parser,parser_version,capability) VALUES(?,?,?,?,?)",
            [(sid_key, lang, p, v, cap) for lang, (p, v, cap) in sorted(parsers.items())])


def coverage_tables_present(db) -> bool:
    row = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ca_coverage_meta'").fetchone()
    if not row:
        return False
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ca_coverage'").fetchone())


def load_snapshot_meta(db, sid: str) -> Optional[Dict[str, Any]]:
    if not coverage_tables_present(db):
        return None
    sid_key = _sid_key(db, sid)
    if sid_key is None:
        return None
    row = db.execute("SELECT version,summary,inventory_complete,pruned FROM ca_coverage_meta WHERE sid=?",
                     (sid_key,)).fetchone()
    if row is None or row[0] != COVERAGE_VERSION:
        return None
    try:
        summary = json.loads(row[1])
        pruned = json.loads(row[3]) if row[3] else []
    except (TypeError, ValueError):
        return None
    return {"version": row[0], "summary": summary,
            "inventory_complete": bool(row[2]), "pruned_roots": pruned}


def _load_parser_map(db, sid_key: int) -> Dict[str, Dict[str, Any]]:
    try:
        rows = db.execute(
            "SELECT language,parser,parser_version,capability FROM ca_coverage_parser WHERE sid=?",
            (sid_key,)).fetchall()
    except Exception:
        return {}
    return {str(r[0]): {"parser": r[1], "parser_version": r[2], "capability": r[3]}
            for r in rows if r and r[0] is not None}


def decode_coverage_row(row, parsers: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    raw_counts = row["counts"] or ""
    if isinstance(raw_counts, str) and raw_counts.startswith("{"):
        try:
            counts = json.loads(raw_counts)
        except (TypeError, ValueError):
            counts = {"function": 0, "operation": 0, "unresolved": 0}
    elif isinstance(raw_counts, str) and "," in raw_counts:
        try:
            a, b, c = (int(x) for x in raw_counts.split(",", 2))
            counts = {"function": a, "operation": b, "unresolved": c}
        except (TypeError, ValueError):
            counts = {"function": 0, "operation": 0, "unresolved": 0}
    else:
        counts = {"function": 0, "operation": 0, "unresolved": 0}
    try:
        gaps = json.loads(row["gaps"] or "[]")
    except (TypeError, ValueError):
        gaps = []
    try:
        reasons = json.loads(row["reason_codes"] or "[]")
    except (TypeError, ValueError):
        reasons = []
    gap_count = int(row["gap_count"] if row["gap_count"] is not None else len(gaps))
    visible = gaps[:MAX_VISIBLE_GAPS]
    language = row["language"]
    parser = row["parser"]
    parser_version = row["parser_version"]
    capability = None
    evidence = "unknown"
    if parser is None or parser_version is None:
        frozen = (parsers or {}).get(str(language)) if language else None
        if frozen and frozen.get("parser") and frozen.get("parser_version"):
            parser, parser_version = frozen["parser"], frozen["parser_version"]
            capability = frozen.get("capability")
            evidence = "frozen"
        else:
            parser, parser_version = None, None
    else:
        evidence = "frozen"
        if parsers and language:
            capability = (parsers.get(str(language)) or {}).get("capability")
    item = {
        "path": row["path"], "language": language, "state": row["state"],
        "parser": parser, "parser_version": parser_version,
        "parser_capability": capability, "parser_evidence": evidence,
        "counts": counts, "gaps": visible, "gap_count": gap_count,
        "more_gaps": gap_count > len(visible),
    }
    if reasons:
        item["reason_codes"] = reasons
    return item


def coverage_row_for_path(db, sid: str, path: str) -> Optional[Dict[str, Any]]:
    if not coverage_tables_present(db):
        return None
    sid_key = _sid_key(db, sid)
    if sid_key is None:
        return None
    row = db.execute("SELECT * FROM ca_coverage WHERE sid=? AND path=?", (sid_key, path)).fetchone()
    return decode_coverage_row(row, _load_parser_map(db, sid_key)) if row is not None else None


def coverage_rows_page(db, sid: str, *, path: Optional[str] = None,
                       limit: int = 100, offset: int = 0) -> Tuple[List[Dict[str, Any]], bool]:
    sid_key = _sid_key(db, sid)
    if sid_key is None:
        return [], False
    if path is not None:
        row = db.execute("SELECT * FROM ca_coverage WHERE sid=? AND path=?", (sid_key, path)).fetchone()
        if row is None or offset >= 1:
            return [], False
        return [decode_coverage_row(row, _load_parser_map(db, sid_key))], False
    rows = db.execute("SELECT * FROM ca_coverage WHERE sid=? ORDER BY path LIMIT ? OFFSET ?",
                      (sid_key, limit + 1, offset)).fetchall()
    more = len(rows) > limit
    parsers = _load_parser_map(db, sid_key)
    return [decode_coverage_row(r, parsers) for r in rows[:limit]], more


def _unresolved_operation(op: Dict[str, Any]) -> bool:
    kind = op.get("kind")
    if kind == "call":
        return not (op.get("targets") or [])
    if kind in ("read", "write"):
        return op.get("field_entity") in (None, "")
    if kind in ("unknown", "unsupported"):
        return True
    return False


def snapshot_coverage(inventory: Dict[str, Any], snapshot: Dict[str, Any],
                      frontend_states: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Derive per-file coverage from a complete/partial snapshot and inventory.

    Full builds isolate frontend failures per file; recovered operations are
    counted for partial rows, while files with no trustworthy declarations or
    operations and an error are failed (never marked partial for a mere file
    shell).
    """
    frontend_states = frontend_states or {}
    counts_by_path: Dict[str, Dict[str, int]] = {}
    type_counts: Dict[str, int] = {}
    for ent in snapshot.get("entities") or []:
        path = ent.get("path")
        if not path:
            continue
        if ent.get("kind") == "function":
            counts_by_path.setdefault(path, {"function": 0, "operation": 0, "unresolved": 0})["function"] += 1
        elif ent.get("kind") == "type":
            type_counts[path] = type_counts.get(path, 0) + 1
    for op in snapshot.get("operations") or []:
        path = op.get("path")
        if not path:
            continue
        c = counts_by_path.setdefault(path, {"function": 0, "operation": 0, "unresolved": 0})
        c["operation"] += 1
        if _unresolved_operation(op):
            c["unresolved"] += 1
    diags_by_path: Dict[str, List[Dict[str, Any]]] = {}
    for diag in snapshot.get("diagnostics") or []:
        if isinstance(diag, dict) and diag.get("path"):
            diags_by_path.setdefault(str(diag["path"]), []).append(diag)
    selected_info: Dict[str, Dict[str, Any]] = {}
    for entry in inventory.get("entries") or []:
        if not entry.get("selected"):
            continue
        path = entry.get("path")
        if not path:
            continue
        counts = counts_by_path.get(path, {"function": 0, "operation": 0, "unresolved": 0})
        recovered = counts["function"] > 0 or counts["operation"] > 0 or type_counts.get(path, 0) > 0
        pstate = frontend_states.get(path) or {}
        diags = diags_by_path.get(path, [])
        p_gaps = [normalize_gap(g, path) for g in (pstate.get("gaps") or []) if isinstance(g, dict)]
        gaps = _dedupe_gaps(list(p_gaps) + collect_gaps(None, diags, path))
        state = pstate.get("state")
        fatal_diag = any(str(d.get("code") or "") in _FATAL_CODES and d.get("severity") == "error"
                         for d in diags)
        if state == "failed" or (fatal_diag and not recovered):
            state = "failed"
        elif state == "partial" or gaps:
            state = "partial" if recovered else "failed"
        else:
            state = "ok"
        if state == "failed" and not gaps:
            first = next((d for d in diags if d.get("severity") == "error"), None)
            gaps = [normalize_gap(first or {"code": "extraction_failed",
                                             "stage": "parse", "line": 1, "message": "no trustworthy structure"},
                                  path)]
        selected_info[path] = {
            "language": entry.get("role") and _language_for_entry(entry) or _language_for_entry(entry),
            "state": state, "counts": counts, "gaps": gaps,
            "reason_codes": [g.get("code") for g in gaps if g.get("code")][:8],
        }
    return assemble_coverage(inventory, selected_info)


def _language_for_entry(entry: Dict[str, Any]) -> str:
    try:
        from .languages import SOURCE_SUFFIXES
        path = str(entry.get("path") or "")
        name = path.rsplit("/", 1)[-1]
        suffix = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
        role = entry.get("role")
        if role == "assembly" or suffix in (".s", ".asm"):
            return "assembly"
        if role == "ir":
            return "ir"
        if role in ("source", None):
            return SOURCE_SUFFIXES.get(suffix, "")
    except Exception:
        pass
    return ""


def file_info(path: str, language: str, entities: Iterable[Dict[str, Any]],
              operations: Iterable[Dict[str, Any]], *, program: Any = None,
              diagnostics: Iterable[Dict[str, Any]] = (), failure: Optional[Dict[str, Any]] = None,
              extra_gaps: Iterable[Dict[str, Any]] = ()) -> Dict[str, Any]:
    """Build one selected-file coverage result from already-extracted parts."""
    ents = [e for e in entities if isinstance(e, dict) and (e.get("path") in (None, path))]
    ops = [o for o in operations if isinstance(o, dict) and (o.get("path") in (None, path))]
    counts = {"function": sum(e.get("kind") == "function" for e in ents),
              "operation": len(ops),
              "unresolved": sum(_unresolved_operation(o) for o in ops)}
    type_count = sum(e.get("kind") == "type" for e in ents)
    diags = [d for d in diagnostics if isinstance(d, dict) and d.get("path") in (None, path)]
    gaps: List[Dict[str, Any]] = []
    for g in extra_gaps:
        if isinstance(g, dict):
            gaps.append(normalize_gap(g, path))
    if program is not None:
        extra = getattr(program, "extra", {}) or {}
        for g in extra.get("syntax_gaps") or []:
            if isinstance(g, dict):
                gaps.append(normalize_gap(g, path))
    if failure:
        gaps.append(normalize_gap(failure, path))
    gaps += collect_gaps(None, diags, path)
    gaps = _dedupe_gaps(gaps)
    pstate = (getattr(program, "extra", {}) or {}).get("syntax_state") if program is not None else None
    recovered = counts["function"] > 0 or counts["operation"] > 0 or type_count > 0
    fatal = any(str(d.get("code") or "") in _FATAL_CODES and d.get("severity") == "error" for d in diags)
    if failure or pstate == "failed" or (fatal and not recovered):
        state = "failed"
    elif pstate == "partial" or gaps:
        state = "partial" if recovered else "failed"
    else:
        state = "ok"
    if state == "failed" and not gaps:
        gaps = [normalize_gap({"stage": "parse", "code": "extraction_failed",
                               "start_line": 1, "end_line": 1,
                               "message": "no trustworthy structure extracted"}, path)]
    return {"language": language, "state": state, "counts": counts, "gaps": gaps,
            "reason_codes": [g.get("code") for g in gaps if g.get("code")][:8]}


# ---------------------------------------------------------------------------
# Query-time coverage.analysis (interface B)
# ---------------------------------------------------------------------------

_PATH_EXTENSIONS = {
    "py", "js", "mjs", "cjs", "jsx", "cs", "gd", "c", "json", "s", "asm", "lst",
    "md", "txt", "h", "hpp", "cpp", "cc", "ts", "tsx", "java", "go", "rs",
}


def _looks_like_path(value: str) -> bool:
    if not value or "::" in value:
        return False
    if value.startswith("file:"):
        return True
    if "/" in value:
        return True
    name = value.rsplit("/", 1)[-1]
    if "." in name:
        ext = name.rsplit(".", 1)[-1].lower()
        if ext in _PATH_EXTENSIONS:
            return True
    return False


def _target_path_hint(target: str, reader) -> Tuple[Optional[str], bool]:
    """Return (path, explicit_path_target) without mutating query semantics."""
    if not isinstance(target, str) or not target:
        return None, False
    if "::" in target:
        prefix = target.rpartition("::")[0]
        return (prefix, True) if prefix else (None, False)
    if target.startswith("file:"):
        return target[5:], True
    if ":" in target:
        prefix, _sep, suffix = target.rpartition(":")
        if prefix and suffix.isascii() and suffix.isdecimal():
            name = prefix.rsplit("/", 1)[-1]
            if "/" in prefix or ("." in name and name.rsplit(".", 1)[-1].lower() in _PATH_EXTENSIONS):
                return prefix, True
    if _looks_like_path(target):
        try:
            part = reader.file_part(target)
        except ValueError:
            return target, True
        if part is not None:
            try:
                return reader.path(part), True
            except Exception:
                return target, True
        return target, True
    return None, False


def _file_analysis(meta: Optional[Dict[str, Any]], db, sid: str, path: str,
                   *, found_target: bool = True) -> Dict[str, Any]:
    if meta is None:
        return {"state": "unknown", "scope": "file", "path": path,
                "reason_codes": ["coverage_not_recorded"]}
    row = coverage_row_for_path(db, sid, path)
    if row is not None:
        reasons = []
        if row["state"] == "partial":
            reasons.append("file_partial")
        elif row["state"] == "failed":
            reasons.append("file_failed")
        elif row["state"] == "excluded":
            reasons.extend(row.get("reason_codes") or ["file_excluded"])
        if not found_target and row["state"] == "ok":
            reasons.append("target_not_found")
        return {"state": row["state"], "scope": "file", "path": path,
                "reason_codes": list(reasons)}
    # Not present: explain pruned roots versus simply absent from inventory.
    reason = "path_not_in_inventory"
    for root in meta.get("pruned_roots") or []:
        root_path = str((root or {}).get("path") or "").rstrip("/")
        if root_path and (path == root_path or path.startswith(root_path + "/")):
            reason = "pruned_root"
            break
    return {"state": "unknown", "scope": "file", "path": path,
            "reason_codes": [reason]}


def _snapshot_state(meta: Optional[Dict[str, Any]]) -> Tuple[str, List[str]]:
    if meta is None:
        return "unknown", ["coverage_not_recorded"]
    summary = meta.get("summary") or {}
    reasons = []
    if summary.get("partial"):
        reasons.append("snapshot_has_partial_files")
    if summary.get("failed"):
        reasons.append("snapshot_has_failed_files")
    if summary.get("failed") and not summary.get("ok") and not summary.get("partial"):
        return "failed", reasons
    if summary.get("partial") or summary.get("failed"):
        return "partial", reasons
    return "ok", reasons


def _snapshot_analysis(meta: Optional[Dict[str, Any]], db, sid: str,
                       matched_paths: Iterable[str], *, target_found: bool) -> Dict[str, Any]:
    if meta is None:
        return {"state": "unknown", "scope": "snapshot",
                "reason_codes": ["coverage_not_recorded"]}
    state, reasons = _snapshot_state(meta)
    matched_files = {}
    incomplete = []
    for path in sorted(dict.fromkeys(p for p in matched_paths if p)):
        row = coverage_row_for_path(db, sid, path)
        st = row["state"] if row else "unknown"
        matched_files[path] = st
        if st != "ok":
            incomplete.append(path)
            reasons.append("matched_file_partial" if st == "partial" else
                           "matched_file_failed" if st == "failed" else
                           "matched_file_unknown")
    if not target_found:
        reasons.append("target_not_found")
    out = {"state": state, "scope": "snapshot", "reason_codes": list(dict.fromkeys(reasons)),
           "matched_files": matched_files}
    if incomplete:
        out["incomplete_matched_files"] = incomplete
    return out


def _combine_pair(left: Dict[str, Any], right: Dict[str, Any]) -> Tuple[str, List[str]]:
    states = [left.get("state"), right.get("state")]
    reasons = list(dict.fromkeys(list(left.get("reason_codes") or []) +
                                 list(right.get("reason_codes") or [])))
    if all(s == "ok" for s in states):
        return "ok", reasons
    if all(s == "failed" for s in states):
        return "failed", reasons
    if all(s == "unknown" for s in states):
        return "unknown", reasons
    return "partial", reasons


def analysis_for_query(db, sid: str, project: str, op: str, target: str,
                       rows: List[Dict[str, Any]], peer_target: Optional[str],
                       reader) -> Dict[str, Any]:
    """Compute coverage.analysis from already-resolved rows and coverage rows."""
    meta = load_snapshot_meta(db, sid)
    # Compare pairs keep independent left/right coverage state.
    if peer_target is not None and rows and isinstance(rows[0], dict) and rows[0].get("mode") in (
            "function_pair", "container_pair"):
        row = rows[0]
        sides = {}
        for side, raw_target in (("left", target), ("right", peer_target)):
            info = row.get(side) or {}
            path = str(info.get("path") or "")
            hint, explicit = _target_path_hint(raw_target, reader)
            if explicit and hint:
                side_path = hint
            else:
                side_path = path
            if not side_path:
                sides[side] = {"state": "unknown", "scope": "file", "reason_codes": ["target_not_found"]}
                continue
            if explicit and hint and hint != path and path and not _same_path(hint, path):
                # Target named a file that did not resolve to the matched entity.
                sides[side] = _file_analysis(meta, db, sid, hint)
                sides[side]["reason_codes"] = list(dict.fromkeys(
                    list(sides[side].get("reason_codes") or []) + ["target_path_mismatch"]))
            else:
                sides[side] = _file_analysis(meta, db, sid, side_path)
        state, reasons = _combine_pair(sides["left"], sides["right"])
        return {"state": state, "scope": "pair", "reason_codes": reasons,
                "left": sides["left"], "right": sides["right"]}

    hint, explicit = _target_path_hint(target, reader)
    if explicit and hint:
        file_info = _file_analysis(meta, db, sid, hint, found_target=bool(rows))
        # A file-scoped target that is simply absent from an otherwise complete
        # snapshot still reports why it is unknown rather than claiming a miss.
        return file_info

    matched_paths = []
    for row in rows or []:
        if isinstance(row, dict) and row.get("path"):
            matched_paths.append(str(row["path"]))
    if len(set(matched_paths)) == 1 and op != "compare":
        return _file_analysis(meta, db, sid, matched_paths[0])
    return _snapshot_analysis(meta, db, sid, matched_paths,
                              target_found=bool(rows))


def _same_path(a: str, b: str) -> bool:
    a = a.replace("\\", "/").lstrip("./")
    b = b.replace("\\", "/").lstrip("./")
    return a == b or a.endswith("/" + b) or b.endswith("/" + a)
