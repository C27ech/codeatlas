"""Complete input inventory (P00): paths, content identity, scope and batch state."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .languages import ROLE_BY_SUFFIX, SOURCE_SUFFIXES, looks_like_ir

DEFAULT_EXCLUDED_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist",
                         "data", "web", "codeatlas", "tests", "scripts", "docs", "工程框架",
                         "fixtures"}
SELECTED_ROLES = {"source", "ir", "assembly"}
# Dependency/build/hidden trees are never traversed for coverage statistics;
# default-excluded source-adjacent directories (scripts/docs/...) are counted
# as explicit excluded inputs so denominators stay reviewable without reading
# or analysing their contents.
PRUNED_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "data"}
ENUMERABLE_EXCLUDED_DIRS = DEFAULT_EXCLUDED_DIRS - PRUNED_DIRS


def fingerprint(path: Path):
    """Hash all bytes, including non-source assets, without reading a whole asset at once."""
    state = hashlib.sha256()
    with path.open("rb") as stream:
        prefix = stream.read(400)
        state.update(prefix)
        size = len(prefix)
        for block in iter(lambda: stream.read(1 << 20), b""):
            state.update(block)
            size += len(block)
    return state.hexdigest(), size, prefix


def _walk(root: Path, excluded_dirs: Optional[Iterable[str]] = None) -> List[str]:
    excluded = set(DEFAULT_EXCLUDED_DIRS if excluded_dirs is None else excluded_dirs)
    out: List[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in excluded and not d.startswith("."))
        for fn in sorted(filenames):
            rel = (Path(dirpath) / fn).relative_to(root).as_posix()
            out.append(rel)
    return sorted(out)


def _coverage_walk(root: Path, names: Iterable[str]):
    """Enumerate non-pruned files plus explicit default-excluded inputs.

    Returns (all_entries, pruned_roots).  Each entry is (rel, excluded_rule).
    Hidden/dependency/build roots are pruned without traversal, so they are
    reported as pruned_roots with inventory_complete=False rather than guessed.
    """
    pruned = []
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        if rel_dir == ".":
            rel_dir = ""
        keep = []
        for d in sorted(dirnames):
            rel = (rel_dir + "/" + d).lstrip("/")
            full = Path(dirpath) / d
            if d in PRUNED_DIRS or d.startswith("."):
                pruned.append({"path": rel, "rule": "pruned_dependency_build_or_hidden",
                               "traversed": False})
                continue
            if full.is_symlink():
                pruned.append({"path": rel, "rule": "symlink_directory_not_followed",
                               "traversed": False})
                continue
            keep.append(d)
        dirnames[:] = keep
        top = rel_dir.split("/", 1)[0] if rel_dir else ""
        excluded_rule = None
        if top in DEFAULT_EXCLUDED_DIRS or rel_dir in DEFAULT_EXCLUDED_DIRS:
            excluded_rule = "excluded_dir:" + (top or rel_dir)
        elif any(part in DEFAULT_EXCLUDED_DIRS for part in rel_dir.split("/") if part):
            hit = next(part for part in rel_dir.split("/") if part in DEFAULT_EXCLUDED_DIRS)
            excluded_rule = "excluded_dir:" + hit
        for fn in sorted(filenames):
            rel = (rel_dir + "/" + fn).lstrip("/")
            out.append((rel, excluded_rule))
    return out, pruned


def build_inventory(root: str | Path, *, include: Optional[Sequence[str]] = None,
                    config_path: Optional[str] = None,
                    excluded_dirs: Optional[Iterable[str]] = None,
                    batch_offset: int = 0, batch_limit: Optional[int] = None) -> Dict[str, Any]:
    """Enumerate every non-excluded path before any per-batch analysis.

    Identical content shares ``content_id`` but never collapses path entries.
    Explicit include/config selections are recorded separately from what was
    chosen for analysis; unsupported files remain visible with a reason.
    """
    rootp = Path(root).resolve()
    cfg_file = Path(config_path) if config_path else (rootp / "codeatlas.config.json")
    if (not cfg_file.is_absolute()):
        cand = rootp / cfg_file
        cfg_file = cand if cand.exists() else cfg_file
    config: Dict[str, Any] = {}
    if cfg_file.exists():
        try:
            loaded = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                config = loaded
        except (OSError, ValueError):
            config = {}
    # Coverage denominator: list non-pruned files on disk (including files in
    # source-adjacent default-excluded dirs, which remain excluded), then add
    # explicitly included/configured paths.  Pruned dependency trees are only
    # recorded by rule, never scanned for a pseudo-precise count.
    walked, pruned_roots = _coverage_walk(rootp, include or [])
    if excluded_dirs is not None:
        selected_dirs = set(DEFAULT_EXCLUDED_DIRS) - set(excluded_dirs)
        walked = [(rel, None if not any(part in selected_dirs for part in rel.split("/")[:-1])
                   else "excluded_dir:" + next(part for part in rel.split("/")[:-1] if part in selected_dirs))
                  for rel, _rule in walked]
        pruned_roots = []
    rule_by_path = {rel: rule for rel, rule in walked}
    paths = [rel for rel, _rule in walked]
    forced_paths = set()
    if include:
        inc = [str(p).replace("\\", "/") for p in include]
        for p in inc:
            if p not in rule_by_path and (rootp / p).exists():
                paths.append(p)
                rule_by_path[p] = None
            forced_paths.add(p)
        paths = sorted(dict.fromkeys(paths))
    cfg_sources = config.get("sources")
    cfg_assembly = config.get("assembly_files") or []
    # Config-selected inputs may live inside default-excluded directories
    # (e.g. tests/tiny.py); they must appear in the manifest as selected paths.
    if not include:
        for item in list(cfg_sources or []) + list(cfg_assembly or []):
            rel = item if isinstance(item, str) else (
                (item or {}).get("path") if isinstance(item, dict) else None)
            if not rel:
                continue
            rel = str(rel).replace("\\", "/")
            if (rootp / rel).is_file() and rel not in rule_by_path:
                paths.append(rel)
                rule_by_path[rel] = None
        paths = sorted(dict.fromkeys(paths))
    if include:
        selected_scope = set(str(p).replace("\\", "/") for p in include)
        scope_kind = "include"
    elif cfg_sources is not None or cfg_assembly:
        selected_scope = set()
        for item in cfg_sources or []:
            rel = item if isinstance(item, str) else (item or {}).get("path")
            if rel:
                selected_scope.add(str(rel).replace("\\", "/"))
        for item in cfg_assembly:
            rel = item if isinstance(item, str) else (item or {}).get("path") or (item or {}).get("assembly")
            if rel:
                selected_scope.add(str(rel).replace("\\", "/"))
        scope_kind = "config"
    else:
        selected_scope = None
        scope_kind = "auto_discover"
    entries: List[Dict[str, Any]] = []
    for rel in paths:
        full = rootp / rel
        try:
            digest, length, data = fingerprint(full)
            readable = True
        except OSError:
            data = b""
            digest = hashlib.sha256(b"").hexdigest()
            length = 0
            readable = False
        suffix = Path(rel).suffix.lower()
        role = ROLE_BY_SUFFIX.get(suffix, "other")
        if suffix == ".json":
            role = "ir" if looks_like_ir(full.name, data[:400]) else "document"
        supported = role in SELECTED_ROLES and readable
        excluded_dir_reason = rule_by_path.get(rel)
        if selected_scope is not None:
            selected = rel in selected_scope and supported
        else:
            selected = supported and not excluded_dir_reason and rel not in forced_paths or (
                selected_scope is None and rel in forced_paths and supported)
        if not readable:
            exclusion = {"stage": "inventory", "code": "unreadable_input",
                         "reason": "file_unreadable", "rule": "attempted fingerprint failed"}
            input_state = "excluded"
        elif selected:
            exclusion = None
            input_state = "selected"
        elif excluded_dir_reason:
            exclusion = {"stage": "inventory", "code": "excluded_dir",
                         "reason": excluded_dir_reason, "rule": "DEFAULT_EXCLUDED_DIRS"}
            input_state = "excluded"
        elif not supported:
            is_language = role not in SELECTED_ROLES
            exclusion = {"stage": "inventory",
                         "code": "unsupported_language" if is_language else "unsupported_role",
                         "reason": ("unsupported_language:" + (suffix or role)) if is_language else ("unsupported_role:" + role),
                         "rule": "role_or_language_registry"}
            input_state = "excluded"
        else:
            exclusion = {"stage": "inventory", "code": "not_selected",
                         "reason": ("not_selected_config" if selected_scope is not None else "not_selected"),
                         "rule": "explicit_scope"}
            input_state = "excluded"
        entry = {
            "path_id": "input:" + rel, "path": rel,
            "content_id": "sha256:" + digest, "hash": digest, "length": length,
            "role": role, "build_refs": ([Path(rel).stem] if role == "assembly" else []),
            "selected": bool(selected),
            "excluded": not bool(selected),
            "exclusion": exclusion,
            "exclusion_reason": exclusion.get("reason") if exclusion else None,
            "input_state": input_state,
            "analysis_state": "pending" if selected else "not_applicable",
            "diagnostic_refs": [] if readable else ["unreadable"],
        }
        entries.append(entry)
    selected_entries = [e for e in entries if e["selected"]]
    # Optional batch cursor marks the next chunk to process; the full entry
    # list is always retained so duplicate content/paths cannot disappear.
    offset = max(0, int(batch_offset or 0))
    limit = None if batch_limit is None else max(1, int(batch_limit))
    chunk_paths: List[str] = []
    if limit is None:
        if offset == 0:
            chunk_paths = [e["path"] for e in selected_entries]
    else:
        chunk_paths = [e["path"] for e in selected_entries[offset:offset + limit]]
    chunk_set = set(chunk_paths)
    processed = 0 if limit is None else min(offset, len(selected_entries))
    for e in entries:
        if e["path"] in chunk_set:
            e["analysis_state"] = "processed"
            e["input_state"] = "selected"
    if limit is None and offset == 0:
        for e in entries:
            if e["selected"]:
                e["analysis_state"] = "processed"
        processed = len(selected_entries)
        remaining = 0
        next_offset = len(selected_entries)
    else:
        processed = min(offset + len(chunk_paths), len(selected_entries))
        remaining = max(0, len(selected_entries) - processed)
        next_offset = processed
    excluded_entries = [e for e in entries if not e["selected"]]
    inv = {
        "schema": "inventory-1",
        "workspace": str(rootp),
        "scope": {"kind": scope_kind,
                  "selected_count": len(selected_entries),
                  "total_paths": len(entries)},
        "entries": entries,
        "discovered": len(entries),
        "selected": len(selected_entries),
        "excluded": len(excluded_entries),
        "pruned_roots": pruned_roots,
        "inventory_complete": not pruned_roots,
        "counts": {
            "total": len(entries), "selected": len(selected_entries),
            "excluded": len(excluded_entries),
            "processed": processed, "remaining": remaining,
            "deferred": remaining,
            "by_role": {r: sum(1 for e in entries if e["role"] == r)
                        for r in sorted({e["role"] for e in entries})},
        },
        "batch": {"offset": offset, "limit": limit, "processed": processed,
                  "remaining": remaining, "next_offset": next_offset,
                  "complete": remaining == 0},
        "selected_paths": [e["path"] for e in selected_entries],
        "batch_paths": chunk_paths,
    }
    inv["digest"] = hashlib.sha256(json.dumps(
        [(e["path"], e["content_id"], e["role"], e["selected"]) for e in entries],
        ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
    return inv
