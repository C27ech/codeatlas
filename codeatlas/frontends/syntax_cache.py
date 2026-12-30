"""File-local declarations and observations, before cross-file binding.

Only consumed by the syntax snapshot builder. Single-file parse_source and
load_project_inputs still return full IR. Never persist live parser objects.
"""
from __future__ import annotations

from hashlib import sha256
import json

from .. import ANALYSIS_VERSION
from ..ir import FieldModel, FunctionModel, Param, ProgramModel, Span, TypeModel
from . import gdscript_frontend, tree_frontend


def _pack(p):
    return {
        "path": p.path, "language": p.language, "digest": p.source_hash,
        "extra": p.extra, "imports": p.imports, "diagnostics": p.diagnostics,
        "functions": [[key, [vars(v) for v in fn.params], fn.return_kind, fn.return_type,
                       vars(fn.span), fn.class_name] for key, fn in p.functions.items()],
        "types": [[name, vars(t.span), [[f.name, f.type_name, f.kind, vars(f.span)] for f in t.fields]]
                  for name, t in p.types.items()],
    }


def _unpack(data):
    lang = data["language"]
    p = ProgramModel(data["path"], lang, "syntax", source_hash=data["digest"],
                     extra=data["extra"], imports=data["imports"],
                     diagnostics=list(data.get("diagnostics") or []))
    for name, sp, fields in data["types"]:
        members = [FieldModel(n, ty, kind, Span(**loc)) for n, ty, kind, loc in fields]
        p.types[name] = TypeModel(name, members, Span(**sp), lang)
    for key, params, kind, ret, sp, owner in data["functions"]:
        p.functions[key] = FunctionModel(key, [Param(**v) for v in params], kind, ret,
                                          [], Span(**sp), "syntax", lang, class_name=owner)
    if set(p.extra["syntax"]) != set(p.functions):
        raise ValueError("incomplete syntax cache")
    return p


def _parser_identity(lang):
    try:
        from ..coverage import parser_identity
        return list(parser_identity(lang))
    except Exception:
        return ["unknown", "unknown", ""]


def for_snapshot(record, cache, reuse):
    lang, path = record["language"], record["path"]
    identity = [ANALYSIS_VERSION, "syntax-file-v5", lang, path, record["hash"],
                *_parser_identity(lang)]
    key = "syntax:" + sha256(json.dumps(identity).encode()).hexdigest()
    if reuse and cache is not None:
        saved = cache.get(key)
        if saved:
            try:
                # Parse a fresh copy. link_syntax mutates sites, never cached input.
                value = saved["json"]
                if sha256(value.encode()).hexdigest() == saved["checksum"]:
                    unit = _unpack(json.loads(value))
                    if (unit.path, unit.language) == (path, lang):
                        return unit
            except (TypeError, KeyError, ValueError, AttributeError):
                pass
    if lang == "gdscript":
        unit = gdscript_frontend.parse(record["content"], path, lang, index_only=True)
    else:
        unit = tree_frontend.parse(record["content"], path, lang, index_only=True)
    if cache is not None:
        value = json.dumps(_pack(unit), ensure_ascii=False, separators=(",", ":"))
        cache[key] = {"json": value, "checksum": sha256(value.encode()).hexdigest()}
    return unit
