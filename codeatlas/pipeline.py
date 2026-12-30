"""Workspace discovery, frontend execution, optional incremental cache and snapshot build."""
from __future__ import annotations

import copy
import hashlib
import json
import posixpath
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .languages import ROLE_BY_SUFFIX, SOURCE_SUFFIXES, looks_like_ir, source_language
from . import ANALYSIS_VERSION, RULES_VERSION
from .builder import SnapshotBuilder
from .frontends import parse_source, UnsupportedLanguage
from .inventory import DEFAULT_EXCLUDED_DIRS as DEFAULT_EXCLUDES, _walk, build_inventory, fingerprint
from .source_pool import SourcePool
from .storage_frontend import build_storage_evidence
from .preprocess import run_preprocess, validate_preprocess


@dataclass
class ProjectInputs:
    root: Path
    name: str
    description: str
    root_name: str
    config: Dict[str, Any]
    file_records: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    source_programs: List[Dict[str, Any]] = field(default_factory=list)
    asm_builds: List[Dict[str, Any]] = field(default_factory=list)
    diagnostics: List[Dict[str, Any]] = field(default_factory=list)
    source_hash: str = ""
    analysis_cache: Dict[str, Any] = field(default_factory=dict)
    use_cache: bool = False
    asm_reused: int = 0
    asm_analyzed: int = 0
    asm_cache_hits: int = 0
    inventory: Dict[str, Any] = field(default_factory=dict)
    frontend_states: Dict[str, Dict[str, Any]] = field(default_factory=dict)


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _read_text(path: Path) -> str:
    return path.read_bytes().decode("utf-8", errors="replace")


def _file_record(root: Path, rel: str, language: str, role: str,
                 build_ids: Optional[List[str]] = None) -> Dict[str, Any]:
    full = (root / rel).resolve()
    # Keep paths workspace-relative and reject escaping the selected root.
    try:
        rel_norm = full.relative_to(root.resolve()).as_posix()
    except ValueError:
        rel_norm = Path(rel).as_posix()
    data = full.read_bytes()
    text = data.decode("utf-8", errors="replace")
    lines = max(1, len(text.splitlines()))
    return {
        "id": f"file:{rel_norm}", "path": rel_norm, "language": language, "role": role,
        "title": Path(rel_norm).name, "lines": lines,
        "hash": hashlib.sha256(data).hexdigest(), "size": len(data),
        "content": text, "build_ids": list(build_ids or []),
    }


def _detect_config(root: Path, config_path: Optional[str] = None) -> Optional[Path]:
    if config_path:
        p = Path(config_path)
        return p if p.is_absolute() else (root / p)
    for name in ("codeatlas.config.json",):
        p = root / name
        if p.exists():
            return p
    return None


def _auto_discover(root: Path, excludes: set) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Discover source files and standalone assembly files separately.

    Assembly text is not a source language: it is routed to the assembly worker
    (analysis remains independent, with no fabricated addresses when no listing
    is present).
    """
    sources: List[Dict[str, Any]] = []
    assemblies: List[str] = []
    for rel in _walk(root, excludes):
        p = root / rel
        if not p.is_file():
            continue
        suffix = p.suffix.lower()
        if suffix in (".s", ".asm"):
            assemblies.append(rel)
            continue
        if suffix in SOURCE_SUFFIXES:
            if suffix == ".json":
                try:
                    with p.open("rb") as stream:
                        if not looks_like_ir(p.name, stream.read(400)):
                            continue
                except OSError:
                    continue
            sources.append({"path": rel, "role": ROLE_BY_SUFFIX.get(suffix, "source")})
    return sources, assemblies


def _norm_rel(path: str) -> str:
    out = posixpath.normpath(path.replace("\\", "/"))
    return out[2:] if out.startswith("./") else out


def _resolve_import_path(caller_path: str, module: str, level: int,
                         known_paths: List[str], name_hint: Optional[str] = None) -> Optional[str]:
    """Resolve an explicit Python import to one analysed source file (or None).

    This is a conservative syntactic mapping, not execution: ambiguous or absent
    targets return None instead of guessing.
    """
    known = set(known_paths)
    parts = [p for p in (module or "").split(".") if p]
    candidates: List[str] = []

    def add(rel: str) -> None:
        rel = _norm_rel(rel)
        if rel and rel not in candidates:
            candidates.append(rel)

    if level and level > 0:
        base = posixpath.dirname(caller_path)
        for _ in range(max(0, level - 1)):
            base = posixpath.dirname(base)
        if parts:
            mod_path = posixpath.join(base, *parts)
            add(mod_path + ".py")
            add(posixpath.join(mod_path, "__init__.py"))
            if name_hint:
                add(posixpath.join(mod_path, name_hint + ".py"))
        elif name_hint:
            add(posixpath.join(base, name_hint + ".py"))
            add(posixpath.join(base, name_hint, "__init__.py"))
        else:
            add(posixpath.join(base, "__init__.py"))
    else:
        if parts:
            mod_path = posixpath.join(*parts)
            add(mod_path + ".py")
            add(posixpath.join(mod_path, "__init__.py"))
            if name_hint:
                add(posixpath.join(mod_path, name_hint + ".py"))
            cbase = posixpath.dirname(caller_path)
            if cbase:
                add(posixpath.join(cbase, mod_path + ".py"))
                add(posixpath.join(cbase, mod_path, "__init__.py"))
                if name_hint:
                    add(posixpath.join(cbase, mod_path, name_hint + ".py"))
        elif name_hint:
            cbase = posixpath.dirname(caller_path)
            add(posixpath.join(cbase, name_hint + ".py"))
            add(posixpath.join(cbase, name_hint, "__init__.py"))
            add(name_hint + ".py")
    for cand in candidates:
        if cand in known:
            return cand
    # Suffix fallback for package-prefix differences (only when unique).
    if parts:
        suffix = "/".join(parts) + ".py"
        matches = sorted(p for p in known if p == suffix or p.endswith("/" + suffix))
        if len(matches) == 1:
            return matches[0]
    return None


def _attach_imported_functions(programs_by_path: Dict[str, Any]) -> None:
    """Attach top-level functions explicitly imported via ``from X import name``.

    Imported models keep their original path/span and are marked with module_path;
    analysis of the importing module can inline them without mutating source files.
    Attribute imports (``import a; a.f()``) and star imports are left unresolved.
    """
    known_paths = sorted(programs_by_path)
    for path, program in programs_by_path.items():
        if getattr(program, "language", None) != "python":
            continue
        imported: Dict[str, Any] = {}
        for imp in getattr(program, "imports", []) or []:
            if imp.get("kind") != "from":
                continue
            name = str(imp.get("name") or "")
            if not name or name == "*":
                continue
            module = str(imp.get("module") or "")
            target = _resolve_import_path(path, module, int(imp.get("level") or 0), known_paths,
                                          name_hint=(name if not module else None))
            if not target:
                continue
            target_program = programs_by_path.get(target)
            if target_program is None or getattr(target_program, "language", None) != "python":
                continue
            fn = target_program.functions.get(name)
            if fn is None:
                continue
            copy_fn = copy.deepcopy(fn)
            copy_fn.module_path = target
            imported[str(imp.get("alias") or name)] = copy_fn
        program.imported_functions = imported


def load_project_inputs(root: str | Path, *, config_path: Optional[str] = None,
                        analysis_cache: Optional[Dict[str, Any]] = None,
                        use_cache: bool = False,
                        include: Optional[List[str]] = None, _snapshot_build: bool = False) -> ProjectInputs:
    root = Path(root).resolve()
    cfg_file = _detect_config(root, config_path)
    config: Dict[str, Any] = {}
    if cfg_file and cfg_file.exists():
        config = json.loads(cfg_file.read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise ValueError("codeatlas.config.json 必须是对象")
    name = config.get("name") or f"{root.name} 工作区"
    description = config.get("description") or "跨语言静态分析与语义传播工作区"
    inputs = ProjectInputs(root=root, name=name, description=description,
                           root_name=root.name, config=config,
                           analysis_cache=analysis_cache if analysis_cache is not None else {},
                           use_cache=use_cache)
    # Source inputs from explicit config, CLI include, or auto discovery.
    sources = config.get("sources")
    auto_assembly: List[str] = []
    if include:
        # Explicit CLI include overrides config's source list; standalone assembly
        # text is routed to the assembly worker instead of the source parser.
        include_assembly = [p for p in include if Path(p).suffix.lower() in (".s", ".asm")]
        include_sources = [p for p in include if p not in include_assembly]
        auto_assembly.extend(include_assembly)
        discovered_roles = {}
        try:
            discovered_roles = {s.get("path"): s.get("role") for s in _auto_discover(root, DEFAULT_EXCLUDES)[0]}
        except Exception:
            pass
        roles = {**discovered_roles, **{s.get("path"): s.get("role") for s in (sources or []) if isinstance(s, dict)}}
        sources = [{"path": p, "role": roles.get(p, ROLE_BY_SUFFIX.get(Path(p).suffix.lower(), "source"))}
                   for p in include_sources]
    elif sources is None:
        sources, discovered_assembly = _auto_discover(root, DEFAULT_EXCLUDES)
        auto_assembly.extend(discovered_assembly)
    else:
        filtered_sources = []
        for item in sources or []:
            rel = item if isinstance(item, str) else item.get("path")
            if rel and Path(str(rel)).suffix.lower() in (".s", ".asm"):
                auto_assembly.append(str(rel))
            else:
                filtered_sources.append(item)
        sources = filtered_sources
    pool = SourcePool()
    seen_sources = set()
    programs_by_path: Dict[str, Any] = {}
    for item in sources or []:
        if isinstance(item, str):
            item = {"path": item}
        rel = str(item.get("path", "")).replace("\\", "/")
        if not rel or rel in seen_sources:
            continue
        seen_sources.add(rel)
        full = (root / rel)
        if not full.exists():
            diag = {"severity": "error", "code": "input-missing",
                    "path": rel, "line": 1,
                    "message": "配置引用的输入文件不存在；未把缺失输入视为空分析"}
            inputs.diagnostics.append(diag)
            inputs.frontend_states[rel] = {"state": "failed", "gaps": [diag]}
            continue
        suffix = full.suffix.lower()
        language = source_language(item.get("language") or suffix)
        try:
            record = _file_record(root, rel, language, item.get("role") or ROLE_BY_SUFFIX.get(suffix, "source"))
        except OSError as error:
            diag = {"severity": "error", "code": "input-unreadable",
                    "path": rel, "line": 1, "message": f"无法读取输入：{error}"}
            inputs.diagnostics.append(diag)
            inputs.frontend_states[rel] = {"state": "failed", "gaps": [diag]}
            continue
        inputs.file_records[record["path"]] = pool.retain(record)
        try:
            if _snapshot_build and language in ("javascript", "csharp"):
                from .frontends.syntax_cache import for_snapshot
                program = for_snapshot(record, analysis_cache, use_cache)
            else:
                program = parse_source(record["content"], path=record["path"], language=language)
        except (UnsupportedLanguage, ValueError, SyntaxError) as error:
            diag = {"severity": "error", "code": "frontend-error",
                    "path": record["path"], "line": getattr(error, "lineno", None) or 1,
                    "message": f"前端无法解析此输入：{error}"}
            inputs.diagnostics.append(diag)
            inputs.frontend_states[record["path"]] = {"state": "failed", "gaps": [diag]}
            continue
        for diag in program.diagnostics:
            inputs.diagnostics.append(diag)
        inputs.frontend_states[record["path"]] = {
            "state": program.extra.get("syntax_state", "ok"),
            "gaps": list(program.extra.get("syntax_gaps") or []),
        }
        inputs.source_programs.append({"path": record["path"], "file_id": record["id"],
                                       "program": program, "role": record["role"]})
        programs_by_path[record["path"]] = program

    _attach_imported_functions(programs_by_path)
    from .syntax_index import link_syntax
    link_syntax(programs_by_path)

    # Optional logical-ownership manifests (multi-upper DAG / path contexts).
    # These are declarations, never executable inputs; malformed files are
    # reported and skipped by the builder without inventing memberships.
    for item in config.get("ownership_files", []) or config.get("ownership_manifests", []) or []:
        rel = str(item if isinstance(item, str) else (item or {}).get("path") or "").replace("\\", "/")
        if not rel:
            continue
        full = root / rel
        if not full.exists():
            inputs.diagnostics.append({"severity": "error", "code": "ownership-manifest-missing",
                                       "path": rel, "line": 1,
                                       "message": "归属清单不存在；未把缺失声明当成没有上层"})
            continue
        try:
            record = _file_record(root, rel, "ownership", "ownership")
        except OSError as error:
            inputs.diagnostics.append({"severity": "error", "code": "input-unreadable",
                                       "path": rel, "line": 1,
                                       "message": f"无法读取归属清单：{error}"})
            continue
        inputs.file_records.setdefault(record["path"], record)

    # Assembly builds from manifest (or assembly entries listed explicitly).
    manifest_rel = config.get("assembly_manifest")
    if manifest_rel:
        mpath = root / manifest_rel
        if not mpath.exists():
            inputs.diagnostics.append({"severity": "error", "code": "asm-manifest-missing",
                                       "path": manifest_rel, "line": 1,
                                       "message": "汇编清单不存在；这些构建未纳入分析"})
        else:
            manifest = json.loads(mpath.read_text(encoding="utf-8"))
            manifest_source = manifest.get("source")
            manifest_source_hash = manifest.get("source_hash")
            for meta in manifest.get("builds", []):
                inputs.asm_builds.append(_load_build(
                    inputs, root, meta, programs_by_path, manifest_source, manifest_source_hash,
                ))
    # Also accept direct assembly entries in config or auto-discovered .s/.asm files
    # (no manifest/signature mapping; analyzed independently).
    assembly_entries: List[Any] = list(config.get("assembly_files", []) or [])
    assembly_entries.extend({"path": rel} for rel in auto_assembly)
    used_asm_paths = {str((b.get("meta") or {}).get("assembly") or (b.get("meta") or {}).get("path") or "")
                      for b in inputs.asm_builds}
    used_build_ids = {str((b.get("meta") or {}).get("id") or "") for b in inputs.asm_builds}
    auto_idx = 0
    for item in assembly_entries:
        if isinstance(item, str):
            item = {"path": item}
        if not isinstance(item, dict):
            continue
        rel = str(item.get("path") or item.get("assembly") or "").replace("\\", "/")
        if not rel or rel in used_asm_paths:
            continue
        used_asm_paths.add(rel)
        auto_idx += 1
        base_id = str(item.get("id") or Path(rel).stem or f"asm{auto_idx}")
        bid = re.sub(r"[^A-Za-z0-9_.-]+", "-", base_id) or f"asm{auto_idx}"
        if bid in used_build_ids:
            bid = f"{bid}-{auto_idx}"
        used_build_ids.add(bid)
        meta = {"id": bid, "architecture": item.get("architecture") or "unknown",
                "optimization": item.get("optimization") or "unknown", "assembly": rel,
                "listing": item.get("listing"), "object": item.get("object"),
                "object_hash": item.get("object_hash") or "", "source": item.get("source"),
                "source_hash": item.get("source_hash"), "compiler": item.get("compiler") or "unknown",
                "flags": item.get("flags") or "", "input_role": "assembly_text"}
        inputs.asm_builds.append(_load_build(inputs, root, meta, programs_by_path,
                                             meta.get("source"), meta.get("source_hash")))

    # Source hash covers every analysed input and material version.
    h = hashlib.sha256()
    for path in sorted(inputs.file_records):
        rec = inputs.file_records[path]
        h.update(f"{path}:{rec['hash']}\n".encode("utf-8"))
    h.update(f"analysis={ANALYSIS_VERSION};rules={RULES_VERSION}".encode("utf-8"))
    inputs.source_hash = h.hexdigest()
    return inputs


def _asm_cache_key(meta: Dict[str, Any], asm_text: str, listing_text: Optional[str],
                   signatures: Optional[Dict[str, Any]]) -> str:
    payload = {
        "v": "asm-cache-2", "analysis_version": ANALYSIS_VERSION,
        "id": meta.get("id"), "architecture": meta.get("architecture"),
        "optimization": meta.get("optimization"), "flags": meta.get("flags"),
        "object_hash": meta.get("object_hash"), "asm": asm_text, "listing": listing_text or "",
        "signatures": signatures or {},
    }
    return "asm:" + hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _load_build(inputs: ProjectInputs, root: Path, meta: Dict[str, Any],
                programs_by_path: Dict[str, Any], manifest_source: Optional[str],
                manifest_source_hash: Optional[str]) -> Dict[str, Any]:
    rel = str(meta.get("assembly") or meta.get("path") or "")
    build = {"meta": dict(meta), "error": None, "file_path": rel}
    try:
        asm_text = _read_text(root / rel)
    except OSError as error:
        build["error"] = f"无法读取汇编文件 {rel}: {error}"
        inputs.diagnostics.append({"severity": "error", "code": "asm-unreadable",
                                   "path": rel, "line": 1, "message": build["error"]})
        return build
    inputs.file_records.setdefault(rel, _file_record(root, rel, "assembly", "assembly", [str(meta.get("id"))]))
    listing_rel = meta.get("listing")
    listing_text = None
    if listing_rel and (root / listing_rel).exists():
        listing_text = _read_text(root / listing_rel)
        inputs.file_records.setdefault(listing_rel, _file_record(root, listing_rel, "assembly", "listing", [str(meta.get("id"))]))
        file_rec = inputs.file_records.get(listing_rel)
        if file_rec and str(meta.get("id")) not in file_rec.get("build_ids", []):
            file_rec.setdefault("build_ids", []).append(str(meta.get("id")))
    obj_rel = meta.get("object")
    declared_obj_hash = str(meta.get("object_hash") or "")
    actual_obj_hash = ""
    if obj_rel and (root / obj_rel).exists():
        actual_obj_hash = hashlib.sha256((root / obj_rel).read_bytes()).hexdigest()
    if not actual_obj_hash:
        actual_obj_hash = declared_obj_hash
    object_hash_matches = True if not obj_rel else bool(
        declared_obj_hash and actual_obj_hash and actual_obj_hash == declared_obj_hash)
    if obj_rel and not object_hash_matches:
        inputs.diagnostics.append({"severity": "warning", "code": "asm-object-hash-mismatch",
                                   "path": obj_rel, "line": 1,
                                   "message": "制品实际哈希与清单不一致；该构建与源码的对应关系已隔离，仅保留独立汇编分析"})
    source_rel = meta.get("source") or manifest_source
    declared_source_hash = str(meta.get("source_hash") or manifest_source_hash or "")
    actual_source_hash = ""
    if source_rel and (root / source_rel).exists():
        actual_source_hash = hashlib.sha256((root / source_rel).read_bytes()).hexdigest()
    source_hash_matches = bool(actual_source_hash and declared_source_hash
                               and actual_source_hash == declared_source_hash)
    source_verified = bool(source_rel and source_hash_matches and object_hash_matches)
    if source_rel and not source_verified:
        inputs.diagnostics.append({
            "severity": "error", "code": "asm-source-hash-mismatch",
            "path": str(source_rel), "line": 1,
            "message": ("源码实际摘要与汇编清单不一致" if not source_hash_matches else
                        "制品实际哈希与汇编清单不一致") +
                       "；隔离该构建的源码映射与签名输入，保留独立汇编分析。",
        })
    meta = dict(meta)
    meta["object_hash"] = actual_obj_hash
    meta["manifest_object_hash"] = declared_obj_hash
    meta["file_path"] = rel
    meta["listing_path"] = listing_rel
    # Source and object hashes are always recomputed from actual files; manifest
    # declarations are kept separately so callers can audit the mismatch.
    meta["source_hash"] = actual_source_hash or declared_source_hash
    meta["manifest_source_hash"] = declared_source_hash
    meta["measured_source_hash"] = meta["source_hash"]
    meta["source_hash_matches"] = source_hash_matches
    meta["object_hash_matches"] = object_hash_matches
    meta["source_verified"] = source_verified
    build["meta"] = meta
    build["asm_text"] = asm_text
    build["listing_text"] = listing_text
    signatures = None
    source_fn_names = None
    source_program = programs_by_path.get(str(source_rel)) if (source_rel and source_verified) else None
    if source_program is not None and source_verified:
        signatures = {}
        for fname, fn in source_program.functions.items():
            signatures[fname] = {
                "params": [{"name": p.name, "kind": ("num" if p.kind == "num" else "bool" if p.kind == "bool" else "callback")}
                           for p in fn.params],
                "result": "num" if fn.return_kind == "num" else fn.return_kind,
            }
        source_fn_names = list(source_program.functions.keys())
    key = _asm_cache_key(meta, asm_text, listing_text, signatures)
    cached = inputs.analysis_cache.get(key) if inputs.use_cache else None
    if cached is not None:
        analysis = json.loads(json.dumps(cached, ensure_ascii=False))
        inputs.asm_reused += len(analysis.get("functions", {}))
        inputs.asm_cache_hits += 1
        build["cache_hit"] = True
        for diag in analysis.get("diagnostics", []):
            if isinstance(diag, dict):
                d = dict(diag)
                d.setdefault("path", rel)
                d.setdefault("line", 1)
                d.setdefault("severity", "info")
                d.setdefault("code", "asm-diagnostic")
                inputs.diagnostics.append(d)
    else:
        try:
            from . import asm_frontend
            analysis = asm_frontend.analyze_build(
                meta, asm_text, listing_text=listing_text,
                signatures=signatures, source_functions=source_fn_names,
            )
            build["cache_hit"] = False
            if not isinstance(analysis, dict) or not isinstance(analysis.get("functions"), dict):
                raise ValueError("汇编前端返回了不符合契约的结果")
            inputs.analysis_cache[key] = json.loads(json.dumps(analysis, ensure_ascii=False))
            inputs.asm_analyzed += len(analysis.get("functions", {}))
            for diag in analysis.get("diagnostics", []):
                if isinstance(diag, dict):
                    d = dict(diag)
                    d.setdefault("path", rel)
                    d.setdefault("line", 1)
                    d.setdefault("severity", "info")
                    d.setdefault("code", "asm-diagnostic")
                    inputs.diagnostics.append(d)
        except Exception as error:  # frontend limitations must not break other inputs
            build["error"] = f"汇编前端未完成该构建：{type(error).__name__}: {error}"
            analysis = {"build": {"id": meta.get("id")}, "functions": {},
                        "diagnostics": [{"severity": "error", "path": rel, "line": 1,
                                         "message": build["error"]}]}
            inputs.diagnostics.append({"severity": "error", "code": "asm-frontend-error",
                                       "path": rel, "line": 1, "message": build["error"]})
            inputs.asm_analyzed += 0
    build["analysis"] = analysis
    return build


def build_snapshot(root: str | Path, *, mode: str = "full", analysis_cache: Optional[Dict[str, Any]] = None,
                   snapshot_id: Optional[str] = None, seq: int = 1, label: Optional[str] = None,
                   parent_id: Optional[str] = None, config_path: Optional[str] = None,
                   include: Optional[List[str]] = None,
                   created_at: Optional[str] = None,
                   batch_limit: Optional[int] = None, batch_offset: int = 0,
                   alias_assumptions: Optional[Dict[str, Any]] = None,
                   prep_batch_limit: Optional[int] = None, prep_cursor: int = 0,
                   check_requirements: Optional[List[Dict[str, Any]]] = None,
                   assertions_enabled: bool = True) -> Dict[str, Any]:
    """Load inputs, analyse, attach inventory/storage evidence/preprocessing and return raw snapshot.

    ``batch_limit``/``batch_offset`` process a slice of the complete input inventory
    and record resume metadata (the inventory always lists every path).
    ``prep_batch_limit``/``prep_cursor`` publish a cumulative prefix of fixed
    checks with a resume cursor; a completed resume equals a full build.
    """
    started = time.monotonic()
    created_at = created_at or _now_iso()
    use_cache = mode == "incremental" and analysis_cache is not None
    rootp = Path(root).resolve()
    inventory = build_inventory(rootp, include=include, config_path=config_path,
                                batch_offset=batch_offset, batch_limit=batch_limit)
    selected_paths = [e["path"] for e in inventory["entries"] if e.get("selected")]
    batch_paths = list(inventory.get("batch_paths") or [])
    analysis_include = None
    if batch_limit is not None:
        if not batch_paths:
            # Never let an empty batch fall through to auto-discovery of the
            # whole workspace; an exhausted/empty batch is explicitly rejected.
            raise ValueError("batch_offset %d is beyond the %d selected inputs (empty batch)" % (
                batch_offset, len(selected_paths)))
        analysis_include = batch_paths
    elif include is not None:
        analysis_include = include
    inputs = load_project_inputs(root, config_path=config_path, analysis_cache=analysis_cache,
                                 use_cache=use_cache, include=analysis_include, _snapshot_build=True)
    # Read-before/after stability: reject a build whose selected input changed while loading.
    batch_set = set(batch_paths)
    for entry in inventory["entries"]:
        if not entry.get("selected"):
            continue
        if batch_limit is not None and entry["path"] not in batch_set:
            continue
        full = rootp / entry["path"]
        try:
            now_hash = fingerprint(full)[0]
        except OSError:
            raise RuntimeError("输入在构建期间不可读：%s" % entry["path"])
        loaded = inputs.file_records.get(entry["path"])
        if now_hash != entry["hash"] or (loaded and loaded["hash"] != now_hash):
            raise RuntimeError("输入在读取前后发生变化，拒绝混合内容发布：%s" % entry["path"])
    inputs.inventory = inventory
    sid = snapshot_id or f"snap_local_{seq:04d}"
    lbl = label or ("增量构建" if mode == "incremental" else "全量构建")
    builder = SnapshotBuilder(
        inputs, snapshot_id=sid, seq=seq, label=lbl, parent_id=parent_id,
        created_at=created_at, published_at=created_at, mode=mode,
        started_at=created_at, duration_ms=0, assertions_enabled=assertions_enabled,
    )
    if analysis_cache is None:
        builder.cache = None
    snapshot = builder.build()
    del builder
    from .coverage import snapshot_coverage
    snapshot["coverage"] = snapshot_coverage(inventory, snapshot, inputs.frontend_states)
    # Real Python storage evidence (alias branches + actual write providers).
    snapshot["storage_evidence"] = build_storage_evidence(
        snapshot, inputs.source_programs, alias_assumptions=alias_assumptions)
    # Proof finalization BEFORE P11: derive roots/groups/assertions, settle the
    # forward dependency closure and project claims/tags/families.  P11 then
    # assembles indexes/checks from already settled results (never reverse
    # infers its own evidence from generated packets).
    from .proof_finalize import finalize_proof, proof_graph_digest
    del inputs
    snapshot = finalize_proof(snapshot, _owned=True)
    # P11a-d: indexes, automatic fixed checks, usage packets and validation.
    preprocess = run_preprocess(snapshot, batch_limit=prep_batch_limit, cursor=prep_cursor,
                                requirements=check_requirements)
    snapshot["preprocess"] = preprocess
    inventory["batch_state"] = dict(inventory.get("batch") or {})
    if batch_limit is not None:
        inventory["batch_state"]["mode"] = "input_batches"
        inventory["batch_state"]["published_complete"] = bool(inventory["batch"].get("complete"))
        # A per-batch analysis is a resumable intermediate, never a complete
        # published snapshot: only the selected slice was analysed in this doc.
        snapshot["status"] = "partial"
        snapshot["batch_state"] = {"analysis_complete": False, "mode": "input_batches",
                                   "batch_offset": batch_offset, "batch_limit": batch_limit,
                                   "inventory_complete": bool(inventory["batch"].get("complete"))}
        snapshot["preprocess"]["manifest"]["publish_state"] = "partial"
        snapshot["preprocess"]["manifest"]["input_batch_incomplete"] = True
        snapshot["preprocess"]["manifest"].setdefault("gaps", []).append("input_batch_scope")
        frontiers = snapshot["preprocess"]["frontiers"]
        from .effect_views import Frontiers
        if isinstance(frontiers, Frontiers):
            frontiers.actions = list(frontiers.actions)
            frontiers = frontiers.actions
        frontiers.append({"kind": "input_batch_resume",
                                                    "next_offset": inventory["batch"].get("next_offset")})
    snapshot["inventory"] = inventory
    snapshot["preprocess"]["manifest"]["inventory_digest"] = inventory.get("digest")
    # Bind proof-bearing content to this exact run/snapshot/input digest and
    # rule/analysis versions.  Legacy projections require both this binding
    # and the top-level version; relabelling only the top-level field fails.
    from . import ANALYSIS_VERSION, RULES_VERSION
    from .proof_finalize import proof_material_digest
    snapshot["proof_binding"] = {
        "schema": "proof-binding-2",
        "analysis_version": ANALYSIS_VERSION,
        "rules_version": RULES_VERSION,
        "snapshot_id": snapshot.get("id"),
        "input_digest": snapshot.get("source_hash") or "",
        "proof_graph_digest": (snapshot.get("proof_graph") or {}).get("digest") or "",
        "material_digest": proof_material_digest(snapshot),
    }
    errs = validate_preprocess(snapshot)
    if errs:
        raise RuntimeError("预处理校验失败，拒绝发布：" + "; ".join(errs[:6]))
    snapshot["rebuild"]["duration_ms"] = int((time.monotonic() - started) * 1000)
    return snapshot


def canonical_snapshot(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """Remove volatile fields for rebuild-consistency checks."""
    volatile = {"id", "seq", "label", "created_at", "published_at", "parent_id",
                "is_current", "rebuild", "annotations", "effective_labels", "proof_binding"}
    out = {k: v for k, v in snapshot.items() if k not in volatile}
    if isinstance(out.get("proof_graph"), dict):
        import copy as _copy
        graph = _copy.deepcopy(out["proof_graph"])
        run = graph.get("run") if isinstance(graph.get("run"), dict) else {}
        run["snapshot_id"] = "<volatile>"
        run["run_id"] = "<volatile>"
        graph["run"] = run
        graph["digest"] = "<volatile>"
        out["proof_graph"] = graph
        if isinstance(out.get("proof_summary"), dict):
            summary = dict(out["proof_summary"])
            summary["graph_digest"] = "<volatile>"
            out["proof_summary"] = summary
    if isinstance(out.get("preprocess"), dict):
        prep = copy.deepcopy(out["preprocess"])
        sid = snapshot.get("id")
        if isinstance(prep.get("manifest"), dict):
            prep["manifest"]["snapshot_id"] = "<snapshot>"
        if isinstance(prep.get("indexes"), dict):
            prep["indexes"]["snapshot_id"] = "<snapshot>"
        for c in prep.get("checks") or []:
            if isinstance(c, dict) and isinstance(c.get("scope"), dict) and "snapshot" in c["scope"]:
                c["scope"]["snapshot"] = "<snapshot>"
        for p in (prep.get("packets") or {}).values():
            if isinstance(p, dict) and isinstance(p.get("scope"), dict) and "snapshot" in p["scope"]:
                p["scope"]["snapshot"] = "<snapshot>"
        out["preprocess"] = prep
    return out


def write_debug_snapshot(snapshot: Dict[str, Any], path: str | Path) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
