"""Workspace discovery, frontend execution, optional incremental cache and snapshot build."""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import ANALYSIS_VERSION, RULES_VERSION
from .builder import SnapshotBuilder
from .frontends import parse_source, UnsupportedLanguage

DEFAULT_EXCLUDES = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist",
                    "data", "web", "codeatlas", "tests", "scripts", "docs", "工程框架",
                    "fixtures"}
SOURCE_SUFFIXES = {".py": "python", ".c": "c", ".json": "ir"}
ROLE_BY_SUFFIX = {".py": "source", ".c": "source", ".json": "ir",
                  ".s": "assembly", ".asm": "assembly", ".lst": "listing"}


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


def _auto_discover(root: Path, excludes: set) -> List[Dict[str, Any]]:
    out = []
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(root).parts
        if any(part in excludes or part.startswith(".") for part in rel_parts[:-1]):
            continue
        suffix = p.suffix.lower()
        if suffix in SOURCE_SUFFIXES:
            if suffix == ".json":
                try:
                    if '"version"' not in p.read_text(encoding="utf-8", errors="ignore")[:200]:
                        continue
                except OSError:
                    continue
            out.append({"path": p.relative_to(root).as_posix(), "role": ROLE_BY_SUFFIX.get(suffix, "source")})
        elif suffix in (".s", ".asm") and len(out) < 200:
            out.append({"path": p.relative_to(root).as_posix(), "role": "assembly"})
    return out


def load_project_inputs(root: str | Path, *, config_path: Optional[str] = None,
                        analysis_cache: Optional[Dict[str, Any]] = None,
                        use_cache: bool = False,
                        include: Optional[List[str]] = None) -> ProjectInputs:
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
    if sources is None:
        sources = [{"path": p, "role": "source"} for p in include] if include else _auto_discover(root, DEFAULT_EXCLUDES)
    if include:
        # Explicit CLI include overrides config's source list; preserve roles when possible.
        role_by_path = {s.get("path"): s.get("role") for s in (sources or []) if isinstance(s, dict)}
        sources = [{"path": p, "role": role_by_path.get(p, ROLE_BY_SUFFIX.get(Path(p).suffix.lower(), "source"))}
                   for p in include]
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
            inputs.diagnostics.append({"severity": "error", "code": "input-missing",
                                       "path": rel, "line": 1,
                                       "message": "配置引用的输入文件不存在；未把缺失输入视为空分析"})
            continue
        suffix = full.suffix.lower()
        language = item.get("language") or {"py": "python", "c": "c", "json": "ir"}.get(suffix.lstrip("."), "")
        try:
            record = _file_record(root, rel, language, item.get("role") or ROLE_BY_SUFFIX.get(suffix, "source"))
        except OSError as error:
            inputs.diagnostics.append({"severity": "error", "code": "input-unreadable",
                                       "path": rel, "line": 1, "message": f"无法读取输入：{error}"})
            continue
        inputs.file_records[record["path"]] = record
        try:
            program = parse_source(record["content"], path=record["path"], language=language)
        except (UnsupportedLanguage, ValueError, SyntaxError) as error:
            inputs.diagnostics.append({"severity": "error", "code": "frontend-error",
                                       "path": record["path"], "line": 1,
                                       "message": f"前端无法解析此输入：{error}"})
            continue
        for diag in program.diagnostics:
            inputs.diagnostics.append(diag)
        inputs.source_programs.append({"path": record["path"], "file_id": record["id"],
                                       "program": program, "role": record["role"]})
        programs_by_path[record["path"]] = program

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
    # Also accept direct assembly entries in config (no manifest/signature mapping).
    for item in config.get("assembly_files", []) or []:
        rel = item if isinstance(item, str) else item.get("path")
        if not rel:
            continue
        meta = {"id": (Path(rel).stem or "build"), "architecture": "unknown",
                "optimization": "unknown", "assembly": rel, "listing": None,
                "object_hash": "", "source": None, "source_hash": None,
                "compiler": "unknown", "flags": "", "input_role": "assembly_text"}
        inputs.asm_builds.append(_load_build(inputs, root, meta, programs_by_path, None, None))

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
    actual_obj_hash = meta.get("object_hash") or ""
    if obj_rel and (root / obj_rel).exists():
        actual_obj_hash = hashlib.sha256((root / obj_rel).read_bytes()).hexdigest()
        if meta.get("object_hash") and actual_obj_hash != meta.get("object_hash"):
            inputs.diagnostics.append({"severity": "warning", "code": "object-hash-mismatch",
                                       "path": obj_rel, "line": 1,
                                       "message": "制品哈希与清单不一致；使用实际制品哈希并在构建中注明"})
    source_rel = meta.get("source") or manifest_source
    source_hash = meta.get("source_hash") or manifest_source_hash
    if source_rel and (root / source_rel).exists() and not source_hash:
        source_hash = hashlib.sha256((root / source_rel).read_bytes()).hexdigest()
    meta = dict(meta)
    meta["object_hash"] = actual_obj_hash
    meta["file_path"] = rel
    meta["listing_path"] = listing_rel
    meta["measured_source_hash"] = source_hash
    build["meta"] = meta
    build["asm_text"] = asm_text
    build["listing_text"] = listing_text
    signatures = None
    source_fn_names = None
    source_program = programs_by_path.get(str(source_rel)) if source_rel else None
    if source_program is not None:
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
                   created_at: Optional[str] = None) -> Dict[str, Any]:
    """Load inputs, analyse and return an unpersisted raw snapshot (API decorates it later)."""
    started = time.monotonic()
    created_at = created_at or _now_iso()
    use_cache = mode == "incremental" and analysis_cache is not None
    inputs = load_project_inputs(root, config_path=config_path, analysis_cache=analysis_cache,
                                 use_cache=use_cache, include=include)
    sid = snapshot_id or f"snap_local_{seq:04d}"
    lbl = label or ("增量构建" if mode == "incremental" else "全量构建")
    builder = SnapshotBuilder(
        inputs, snapshot_id=sid, seq=seq, label=lbl, parent_id=parent_id,
        created_at=created_at, published_at=created_at, mode=mode,
        started_at=created_at, duration_ms=0,
    )
    snapshot = builder.build()
    snapshot["rebuild"]["duration_ms"] = int((time.monotonic() - started) * 1000)
    return snapshot


def canonical_snapshot(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """Remove volatile fields for rebuild-consistency checks."""
    volatile = {"id", "seq", "label", "created_at", "published_at", "parent_id",
                "is_current", "rebuild", "annotations", "effective_labels"}
    return {k: v for k, v in snapshot.items() if k not in volatile}


def write_debug_snapshot(snapshot: Dict[str, Any], path: str | Path) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
