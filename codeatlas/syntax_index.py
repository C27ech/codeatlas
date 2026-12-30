"""Link syntax observations without claiming runtime dispatch or numeric proofs."""
from __future__ import annotations

import copy
import posixpath
import re
from collections import ChainMap, defaultdict

from . import ANALYSIS_VERSION, RULES_VERSION
from .ir import ProgramModel


def _relative_module(path, spec, programs):
    if not spec.startswith(("./", "../")):
        return None
    base = posixpath.normpath(posixpath.join(posixpath.dirname(path), spec))
    if base in programs:
        return programs[base]
    matches = [programs[s] for stem in (base, base + "/index")
               for ext in (".js", ".mjs", ".cjs", ".jsx")
               for s in [stem + ext] if s in programs]
    return matches[0] if len(matches) == 1 else None


def _strip_type_arguments(text):
    """Remove balanced C# generic argument lists: Foo<T>.Bar<U> -> Foo.Bar."""
    if not isinstance(text, str) or "<" not in text:
        return text or ""
    out, i = [], 0
    while i < len(text):
        ch = text[i]
        if ch == "<":
            depth, j = 1, i + 1
            while j < len(text) and depth:
                if text[j] == "<":
                    depth += 1
                elif text[j] == ">":
                    depth -= 1
                j += 1
            if depth == 0:
                i = j
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _resolve_export(module, symbol, programs, seen=None):
    """Follow exports, import aliases and export-from chains.

    Returns (target_module, local_symbol) or None.  It never invents a target:
    missing modules, namespace/star ambiguities and cycles return None.
    """
    if module is None or getattr(module, "language", None) != "javascript":
        return None
    seen = set() if seen is None else set(seen)
    key = (module.path, symbol)
    if key in seen:
        return None
    seen.add(key)
    reexports = getattr(module, "extra", {}).get("reexports") or {}
    if symbol in reexports:
        spec, imported = reexports[symbol]
        source = _relative_module(module.path, spec, programs)
        if source is None:
            return None
        return _resolve_export(source, imported, programs, seen)
    local = (getattr(module, "extra", {}).get("exports") or {}).get(symbol)
    if not local:
        return None
    for imp in getattr(module, "imports", []) or []:
        if imp.get("kind") != "import" or imp.get("alias") != local:
            continue
        source = _relative_module(module.path, imp.get("module") or "", programs)
        if source is None:
            return None
        target_symbol = imp.get("name") or "default"
        if target_symbol in {"*", "require"}:
            return None
        return _resolve_export(source, target_symbol, programs, seen)
    return module, local


def _import_targets(module, imp, receiver, name, table, lexical, is_call, programs=None):
    if not module or module.language != "javascript":
        return []
    symbol = imp["name"]
    if symbol in {"*", "require"}:
        symbol = name if receiver else "default"
    resolved = _resolve_export(module, symbol, programs if programs is not None else {module.path: module})
    if resolved is None:
        return []
    target_module, local = resolved
    if receiver and local in target_module.types:
        return table.get((target_module.path, local, name), [])
    if is_call and (not receiver or imp["name"] in {"*", "require"}):
        return lexical.get((target_module.path, "", local), [])
    return []


def declarations(units):
    methods, fields, lexical = defaultdict(list), defaultdict(list), defaultdict(list)
    for path, p in units.items():
        scope = path if p.language in ("javascript", "gdscript") else None
        for key, fn in p.functions.items():
            info = p.extra["syntax"][key]
            target = dict(path=path, key=key, name=info["name"], arity=len(fn.params))
            if fn.class_name and not info["parent"] and not info.get("lambda"):
                methods[scope, fn.class_name, info["name"]].append(target)
            else:
                lexical[path, info["parent"], info["name"]].append(target)
        for owner, typ in p.types.items():
            for field in typ.fields:
                fields[scope, owner, field.name].append(f"field:{path}:{owner}.{field.name}")

    return methods, fields, lexical


def _gd_meta(program) -> dict:
    """GDScript metadata survives both full ProgramModel and stream catalog."""
    extra = getattr(program, "extra", None) or {}
    meta = extra.get("gdscript")
    if isinstance(meta, dict) and meta.get("script_class"):
        return meta
    exports = extra.get("exports")
    if isinstance(exports, dict):
        sentinel = exports.get("__gdscript__")
        if isinstance(sentinel, dict):
            return sentinel
    types = getattr(program, "types", None)
    names = list(types.keys()) if isinstance(types, dict) else sorted(types or [])
    return {
        "class_name": extra.get("class_name") or "",
        "script_class": extra.get("script_class") or (names[0] if len(names) == 1 else ""),
        "inherits": extra.get("inherits") or {},
        "extends": extra.get("extends") or "",
        "types": names,
        "field_types": extra.get("field_types") or {},
    }


_GD_BUILTIN_TYPES = {
    "bool", "int", "float", "String", "StringName", "NodePath", "Vector2", "Vector2i",
    "Vector3", "Vector3i", "Color", "Rect2", "Transform2D", "Transform3D", "Dictionary",
    "Array", "Variant", "void", "null", "Object", "RefCounted", "Node", "Node2D",
    "Control", "Resource", "PackedByteArray", "PackedInt32Array", "PackedInt64Array",
    "PackedFloat32Array", "PackedFloat64Array", "PackedStringArray", "PackedVector2Array",
    "PackedColorArray",
}


class _GdLinker:
    def __init__(self, units, all_programs, methods, fields, lexical):
        self.methods = methods
        self.fields = fields
        self.lexical = lexical
        self.programs = {}
        for source in (all_programs, units):
            if isinstance(source, dict):
                for path, prog in source.items():
                    if getattr(prog, "language", None) == "gdscript":
                        self.programs[path] = prog
        self.meta = {path: _gd_meta(prog) for path, prog in self.programs.items()}
        self.global_classes = defaultdict(list)
        for path, meta in self.meta.items():
            cname = str(meta.get("class_name") or "")
            if cname:
                self.global_classes[cname].append(path)
        self.all_paths = set(self.programs)

    def script_class(self, path: str) -> str:
        meta = self.meta.get(path) or {}
        name = str(meta.get("script_class") or "")
        if name:
            return name
        types = meta.get("types") or []
        return str(types[0]) if types else ""

    def _resolve_resource(self, spec: str, current_path: str):
        if not isinstance(spec, str) or not spec:
            return None
        if spec.startswith("res://"):
            rel = posixpath.normpath(spec[len("res://"):].lstrip("/"))
        elif "://" in spec or spec.startswith("/"):
            return None
        else:
            # GDScript also accepts script paths relative to the caller.
            rel = posixpath.normpath(posixpath.join(posixpath.dirname(current_path), spec))
        if rel.startswith("../") or rel == "..":
            return None
        candidates = []
        for candidate_rel in (rel, rel + ".gd" if not rel.endswith(".gd") else rel):
            if candidate_rel in self.all_paths:
                return candidate_rel
            suffix = "/" + candidate_rel
            matches = [p for p in self.all_paths if p.endswith(suffix)]
            if matches:
                candidates = matches
                break
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]
        # Multiple projects can share the same res:// relative path. Prefer the
        # candidate whose directory shares the longest prefix with the caller.
        cur_dir = posixpath.dirname(current_path)
        scored = []
        for cand in candidates:
            cand_dir = posixpath.dirname(cand)
            try:
                common = posixpath.commonpath([cur_dir, cand_dir])
            except ValueError:
                common = ""
            scored.append((len(common), cand))
        best = max(score for score, _ in scored)
        winners = [cand for score, cand in scored if score == best]
        return winners[0] if len(winners) == 1 else None

    def resolve_type_name(self, name: str, current_path: str):
        if not isinstance(name, str):
            return None
        name = name.strip().strip("\"'")
        if not name or name in _GD_BUILTIN_TYPES:
            return None
        if name.startswith("res://") or name.endswith(".gd"):
            target = self._resolve_resource(name, current_path)
            if target:
                return target, self.script_class(target)
            return None
        if "[" in name or name.startswith(("Array[", "Dictionary[")):
            # Generic containers are not treated as concrete class types.
            return None
        types_here = set(self.meta.get(current_path, {}).get("types") or [])
        if name in types_here:
            return current_path, name
        matches = [t for t in types_here if t.endswith("." + name)]
        if len(matches) == 1:
            return current_path, matches[0]
        if "." in name:
            head, rest = name.split(".", 1)
            paths = self.global_classes.get(head, [])
            if len(paths) == 1:
                target = paths[0]
                types = set(self.meta.get(target, {}).get("types") or [])
                if name in types:
                    return target, name
                sub = [t for t in types if t.endswith("." + rest)]
                if len(sub) == 1:
                    return target, sub[0]
        paths = self.global_classes.get(name, [])
        if len(paths) == 1:
            return paths[0], name
        return None

    def resolve_type_or_alias(self, name: str, path: str):
        resolved = self.resolve_type_name(name, path)
        if resolved is not None:
            return resolved
        if name in self.import_aliases(path):
            return self.resolve_alias(name, path)
        return None

    def parent_of(self, path: str, owner: str):
        raw = (self.meta.get(path, {}).get("inherits") or {}).get(owner)
        if not raw:
            return None
        raw = str(raw).strip().strip("\"'")
        if raw.startswith("res://") or raw.endswith(".gd"):
            target = self._resolve_resource(raw, path)
            if target:
                return target, self.script_class(target)
            return None
        return self.resolve_type_name(raw, path)

    def ancestors(self, path: str, owner: str):
        chain = []
        seen = set()
        cur = (path, owner)
        while cur and cur not in seen and all(cur):
            seen.add(cur)
            chain.append(cur)
            cur = self.parent_of(*cur)
        return chain

    def lookup_method(self, path: str, owner: str, name: str, *, start_parent: bool = False):
        chain = self.ancestors(path, owner)
        for p, o in chain[1:] if start_parent else chain:
            cands = self.methods.get((p, o, name), [])
            if cands:
                return list(cands)
        return []

    def find_field(self, path: str, owner: str, name: str, *, start_parent: bool = False):
        chain = self.ancestors(path, owner)
        for p, o in chain[1:] if start_parent else chain:
            ftypes = (self.meta.get(p, {}).get("field_types") or {}).get(o) or {}
            if name in ftypes:
                return p, o, str(ftypes.get(name) or "")
            if self.fields.get((p, o, name)):
                return p, o, ""
        return None

    def lookup_fields(self, path: str, owner: str, name: str, *, start_parent: bool = False):
        chain = self.ancestors(path, owner)
        for p, o in chain[1:] if start_parent else chain:
            cands = self.fields.get((p, o, name), [])
            if cands:
                return list(cands)
        return []

    def _imports_for(self, path: str):
        program = self.programs.get(path)
        return list(getattr(program, "imports", []) or []) if program is not None else []

    def import_aliases(self, path: str):
        return {str(i.get("alias")) for i in self._imports_for(path)
                if i.get("kind") in ("preload", "load") and i.get("alias")}

    def resolve_alias(self, name: str, path: str):
        targets = []
        for imp in self._imports_for(path):
            if imp.get("kind") in ("preload", "load") and imp.get("alias") == name:
                target = self._resolve_resource(str(imp.get("module") or ""), path)
                if target:
                    targets.append(target)
        targets = list(dict.fromkeys(targets))
        if len(targets) == 1:
            return targets[0], self.script_class(targets[0])
        return None

    def _resolve_simple_receiver(self, receiver: str, path: str, owner: str, local_types):
        parts = receiver.split(".")
        if not parts or not all(p.isidentifier() for p in parts):
            return None, "unresolved"
        first = parts[0]
        origin = "unresolved"
        cur = None
        rest = []
        if first == "self":
            cur = (path, owner); origin = "self"; rest = parts[1:]
        elif first == "super":
            cur = self.parent_of(path, owner); origin = "super"; rest = parts[1:]
        elif first in local_types:
            typ = local_types.get(first) or ""
            if not typ:
                return None, "local"
            seen = {first}
            while typ and typ not in seen and typ in local_types:
                seen.add(typ)
                typ = local_types.get(typ) or ""
            cur = self.resolve_type_or_alias(typ, path)
            if cur is None:
                return None, "local"
            origin = "local"; rest = parts[1:]
        elif first in self.import_aliases(path):
            cur = self.resolve_alias(first, path)
            if cur is None:
                return None, "unresolved_import"
            origin = "import"; rest = parts[1:]
        else:
            field = self.find_field(path, owner, first)
            if field is not None:
                p, o, ftype = field
                if not ftype:
                    return None, "field"
                cur = self.resolve_type_or_alias(ftype, p)
                if cur is None:
                    return None, "field"
                origin = "field"; rest = parts[1:]
            else:
                cur = self.resolve_type_name(first, path)
                if cur is None:
                    return None, "unresolved"
                origin = "class"; rest = parts[1:]
        for part in rest:
            field = self.find_field(cur[0], cur[1], part)
            if field is not None and field[2]:
                nxt = self.resolve_type_name(field[2], field[0])
                if nxt is None:
                    return None, origin
                cur = nxt
                continue
            nested = self.resolve_type_name(cur[0] + "." + part, cur[0])
            if nested is None:
                nested = self.resolve_type_name(part, cur[0])
            if nested is None:
                return None, origin
            cur = nested
        return cur, origin

    def resolve_receiver(self, receiver: str, path: str, owner: str, local_types):
        receiver = (receiver or "").strip()
        if receiver in ("self", "this"):
            return (path, owner), "self"
        if receiver == "super":
            parent = self.parent_of(path, owner)
            return (parent, "super") if parent is not None else (None, "unresolved")
        if receiver.endswith(".new()"):
            base = receiver[:-len(".new()")].strip()
            if base.startswith(("preload(", "load(")):
                target, origin = self.resolve_receiver(base, path, owner, local_types)
                return (target, origin) if target is not None else (None, origin)
            target, origin = self._resolve_simple_receiver(base, path, owner, local_types)
            return (target, origin) if target is not None else (None, origin)
        m = re.fullmatch(r'(?:preload|load)\(\s*["\']([^"\']+)["\']\s*\)', receiver)
        if m:
            target = self._resolve_resource(m.group(1), path)
            if target is None:
                return None, "unresolved_import"
            return (target, self.script_class(target)), "import"
        return self._resolve_simple_receiver(receiver, path, owner, local_types)

    def resolve_field(self, receiver: str, field: str, path: str, owner: str, local_types):
        target, origin = self.resolve_receiver(receiver, path, owner, local_types)
        if target is None:
            return None, origin
        chain = self.ancestors(target[0], target[1])
        for p, o in chain:
            cands = self.fields.get((p, o, field), [])
            if cands:
                return cands[0], origin
        return None, origin


def _gd_current_method_name(key: str, meta: dict) -> str:
    cur = key
    seen = set()
    while cur and cur not in seen:
        seen.add(cur)
        info = meta.get(cur) or {}
        if info.get("lambda"):
            cur = info.get("parent") or ""
            continue
        name = info.get("name")
        if name:
            return str(name).rsplit(".", 1)[-1]
        return str(cur).rsplit(".", 1)[-1]
    return key.rsplit(".", 1)[-1]


def _link_gdscript_file(p: ProgramModel, path: str, linker: _GdLinker) -> None:
    meta = p.extra.get("syntax") or {}
    module_locals = p.extra.get("module_locals") or {}
    deferred_by_caller: dict[str, list] = {}
    for desc in p.extra.get("deferred_bare_members") or []:
        deferred_by_caller.setdefault(desc.get("caller") or "", []).append(desc)
    for key, fn in p.functions.items():
        info = meta.get(key) or {}
        scopes = []
        cur = key
        while cur:
            scopes.append(cur)
            cur = (meta.get(cur) or {}).get("parent") or ""
        scopes.append("")
        local_types = ChainMap(*(meta[s].get("locals") or {} for s in scopes if s), module_locals)
        owner = fn.class_name or p.extra.get("script_class") or ""
        for site in info.get("sites") or []:
            category = site.get("category")
            if category == "branch":
                continue
            if category == "call":
                receiver = str(site.get("receiver") or "")
                name = str(site.get("callee_name") or "")
                candidates, basis = [], "unresolved"
                if receiver == "super":
                    if name == "super":
                        name = _gd_current_method_name(key, meta)
                    candidates = linker.lookup_method(path, owner, name, start_parent=True)
                    basis = "member_name" if candidates else "unresolved"
                elif receiver:
                    target, origin = linker.resolve_receiver(receiver, path, owner, local_types)
                    if origin == "unresolved_import":
                        basis = "unresolved_import"
                    elif target is not None:
                        tp, to = target
                        lookup_name = "_init" if name == "new" else name
                        candidates = linker.lookup_method(tp, to, lookup_name)
                        if candidates:
                            basis = "explicit_import" if origin == "import" else "member_name"
                        else:
                            basis = "unresolved"
                    else:
                        basis = "unresolved"
                else:
                    for parent in scopes:
                        cands = linker.lexical.get((path, parent, name), [])
                        if cands:
                            candidates = cands
                            basis = "local_definition"
                            break
                        if parent and name in (meta.get(parent, {}).get("locals") or {}):
                            basis = "shadowed"
                            break
                    if candidates:
                        pass
                    elif basis == "unresolved":
                        if name == "super":
                            name = _gd_current_method_name(key, meta)
                            candidates = linker.lookup_method(path, owner, name, start_parent=True)
                        else:
                            candidates = linker.lookup_method(path, owner, name)
                        if candidates:
                            basis = "member_name"
                site["basis"] = basis
                site.update(candidates=candidates, resolved=False, call_kind="syntactic")
            elif category in ("read", "write"):
                receiver = str(site.get("receiver") or "self")
                field = str(site.get("field") or "")
                target, origin = linker.resolve_field(receiver, field, path, owner, local_types)
                if target is not None:
                    site["field_entity"] = target
                    site["loc_key"] = target
                    site["basis"] = "explicit_import" if origin == "import" else "member_name"
                else:
                    site["field_entity"] = None
                    site["loc_key"] = f"{path}:{key}:{site.get('display') or field}"
                    site["basis"] = "unresolved_import" if origin == "unresolved_import" else "unresolved"
        pending = deferred_by_caller.get(key) or []
        if pending:
            sites = list(info.get("sites") or [])
            for desc in pending:
                field = str(desc.get("field") or "")
                if not field or field in local_types:
                    continue
                target, origin = linker.resolve_field("self", field, path, owner, local_types)
                if target is None:
                    continue
                span = desc.get("span") or {}
                category = desc.get("category") or "read"
                site = {
                    "category": category, "caller": key,
                    "line": desc.get("line", 0), "col": desc.get("col", 0),
                    "span": dict(span), "guards": list(desc.get("guards") or []),
                    "op_key": f"{key}:{category}:{span.get('start_offset', 0)}:{span.get('end_offset', 0)}",
                    "receiver": "self", "field": field,
                    "display": desc.get("display") or field,
                    "operator": desc.get("operator") or "",
                    "field_entity": target, "loc_key": target,
                    "basis": "explicit_import" if origin == "import" else "member_name",
                }
                if category == "write":
                    site["source"] = desc.get("source") or ""
                sites.append(site)
            sites.sort(key=lambda item: (item.get("line", 0), item.get("col", 0)))
            info["sites"] = sites


def link_syntax(programs: dict[str, ProgramModel], *, catalog=None, symbols=None) -> None:
    """Link one batch against the full workspace's declaration catalog."""
    units = {path: p for path, p in programs.items() if p.domain == "syntax"}
    methods, fields, lexical = declarations(units) if symbols is None else symbols
    all_programs = catalog if catalog is not None else units
    gd_linker = None
    if any(prog.language == "gdscript" for prog in units.values()):
        gd_linker = _GdLinker(units, all_programs, methods, fields, lexical)
    for path, p in units.items():
        if p.language == "gdscript":
            _link_gdscript_file(p, path, gd_linker)
            continue
        js = p.language == "javascript"
        scope = path if js else None
        imports = {i["alias"]: (_relative_module(path, i["module"], all_programs), i)
                   for i in p.imports if i["kind"] == "import"}
        using = [i["module"] for i in p.imports if i["kind"] == "using"]
        meta = p.extra["syntax"]
        for key, fn in p.functions.items():
            info = meta[key]
            scopes = []
            cur = key
            while cur:
                scopes.append(cur)
                cur = meta[cur]["parent"]
            scopes.append("")
            local_types = ChainMap(*(meta[s]["locals"] for s in scopes if s),
                                   p.extra.get("module_locals", {}))
            for site in info["sites"]:
                category = site["category"]
                if category == "branch":
                    continue
                receiver = site["receiver"]
                name = site.get("callee_name") or site.get("field")
                if site.get("constructor"):
                    receiver = name
                    name = "constructor" if js else name.rsplit(".", 1)[-1]
                table = methods if category == "call" else fields
                candidates, basis = [], "unresolved"
                if not receiver:
                    for parent in scopes:
                        candidates = lexical.get((path, parent, name), [])
                        if candidates:
                            basis = "local_definition"
                            break
                        if parent and name in meta[parent]["locals"]:
                            basis = "shadowed"
                            break
                typ = local_types.get(receiver, receiver)
                if not js and receiver and receiver not in local_types and receiver not in ("", "this"):
                    # C#: a bare field used as a receiver (`helper.Twice()`) carries
                    # its declared field type even though it is not a local.
                    cls_model = p.types.get(fn.class_name) if fn.class_name else None
                    if cls_model is None and fn.class_name:
                        cls_model = next((t for name, t in p.types.items()
                                          if name.split(".")[-1] == fn.class_name.split(".")[-1]), None)
                    if cls_model is not None:
                        for fld in cls_model.fields:
                            if fld.name == receiver and fld.type_name:
                                typ = fld.type_name
                                break
                if not js and typ:
                    # Generic/local annotations and qualified names all map to
                    # their declared type symbol for catalog lookup.
                    typ = _strip_type_arguments(typ)
                    if typ.startswith("global::"):
                        typ = typ[len("global::"):]
                symbol = typ if receiver else name
                if receiver in imports and not typ and not any(
                        receiver in meta[s]["locals"] for s in scopes if s and s != "<module>"):
                    symbol = receiver  # top-level require(...)
                if basis == "unresolved" and symbol in imports:
                    module, imp = imports[symbol]
                    candidates = _import_targets(module, imp, receiver, name, table, lexical,
                                                 category == "call", all_programs)
                    basis = "explicit_import" if candidates else "unresolved_import"
                if basis == "unresolved" and (receiver or not js):
                    if receiver in ("", "this"):
                        owners = [fn.class_name]
                    else:
                        owners = [typ]
                        if not js and typ:
                            owners += [ns + "." + typ for ns in [info["namespace"]] + using if ns]
                    candidates = [c for owner in dict.fromkeys(owners) if owner
                                  for c in table.get((scope, owner, name), [])]
                    if candidates:
                        basis = "member_name"
                # Same-class C# overload candidates are partitioned by the
                # actual argument count before publishing (no guessing).
                if candidates and category == "call" and not js and basis == "member_name":
                    argc = len(site.get("args") or [])
                    def _candidate_arity(cand):
                        if isinstance(cand.get("arity"), int):
                            return cand["arity"]
                        prog = units.get(cand.get("path")) or all_programs.get(cand.get("path"))
                        target_fn = getattr(prog, "functions", {}).get(cand.get("key")) if prog is not None else None
                        return len(target_fn.params) if target_fn is not None else -1
                    filtered = [c for c in candidates if _candidate_arity(c) == argc]
                    candidates = filtered
                    if not candidates:
                        basis = "unresolved_overload_arity"
                site["basis"] = basis
                if category == "call":
                    site.update(candidates=candidates, resolved=False, call_kind="syntactic")
                else:
                    fid = candidates[0] if len(candidates) == 1 else None
                    site["field_entity"] = fid
                    site["loc_key"] = fid or f"{path}:{key}:{site['display']}"


def syntax_report(p, key, assertions_enabled):
    fn = p.functions[key]
    info = p.extra["syntax"][key]
    groups = {"calls": [], "reads": [], "writes": [], "branches": []}
    for site in list(info["sites"]) + list(info.get("controls") or []):
        group = "branches" if site["category"] == "branch" else site["category"] + "s"
        groups[group].append(copy.deepcopy(site))
    counts = {k: len(v) for k, v in groups.items()}
    counts.update(cyclomatic=1 + counts["branches"], unknowns=1,
                  external_calls=sum(not c["candidates"] for c in groups["calls"]),
                  lines=fn.span.end_line - fn.span.start_line + 1)
    summary = (f"语法索引 · 调用 {counts['calls']} 处，分支 {counts['branches']} 处，"
               f"成员读 {counts['reads']} 处，写 {counts['writes']} 处。绑定及运行结果未验证。")
    return dict(name=key, short_name=info["name"], path=p.path, language=p.language,
                domain=p.domain, span=fn.span.to_dict(), params=[v.to_dict() for v in fn.params],
                return_kind=fn.return_kind, signature=fn.signature(), status="unknown", result=None,
                summary=summary, reason="仅分析语法结构，未推断运行时结果", syntactic=True,
                behavior_tags=["structural_only", "unknown"], metrics=counts, poly_signature=None,
                effects=[], exceptions=[], steps=[], rules_used=[], assumptions=[], unknowns=[],
                structured_assumptions=[], call_events=[], assertions_enabled=assertions_enabled,
                proof_gaps=[], field_trace=[], analysis_version=ANALYSIS_VERSION,
                rules_version=RULES_VERSION, **groups)


def publish_syntax(builder, program, results, file_id):
    """Project source observations to the standard snapshot without proof claims."""
    path = program.path
    for key, report in results.items():
        caller = builder.fn_id_by_path_name[path, key]
        for group in ("calls", "reads", "writes", "branches"):
            for site in report[group]:
                kind = site["category"]
                line, col = site["line"], site["col"]
                oid = builder.next_op_id(path, line, col, kind)
                guards = site["guards"]
                scope = dict(entry=key, build_id=None, context="syntactic", caller_path=path)
                op = dict(id=oid, kind=kind, entity_id=caller, function=key, path=path, file_id=file_id,
                          language=program.language, span=site["span"], line=line, col=col,
                          op_key=site["op_key"], condition=guards, guard_details=site.get("guard_details"),
                          strength="candidate", evidence_ids=[],
                          callee_name=None, callee_entity=None, targets=[], target_closure="open",
                          call_kind=None, result=None, effect=False, args=[], arg_origins=[], param_map={},
                          binding_scope=scope, address=None, address_hex=None, build_id=None, location=None,
                          field_entity=None, value=None, old_value=None, new_value=None, role_labels=[],
                          syntactic=True, binding_verified=False, binding_basis=site.get("basis"))
                edges = []
                if kind == "call":
                    for flag in ('constructor', 'awaited'):
                        if site.get(flag):
                            op[flag] = True
                    op.update(label=f"调用 {site['callee_expr']}(…)", callee_expr=site["callee_expr"],
                              callee_name=site["callee_name"], args=site["args"], args_count=len(site["args"]),
                              call_kind="unknown", syntactic_call=True,
                              detail="语法调用点。候选依据为名称与作用域，未验证运行时目标。"
                              if site["candidates"] else "已定位调用点，目标待确认。")
                    for cand in site["candidates"]:
                        tid = builder.fn_id_by_path_name[cand["path"], cand["key"]]
                        op["targets"].append(dict(entity_id=tid, name=cand["name"], condition=guards,
                                                  certainty="candidate", entries=[], basis=site["basis"],
                                                  verified=False))
                        edges.append(("MAY_CALL", tid))
                        builder.call_edges.append(dict(caller=caller, target=tid, entry=key, guards=guards,
                                                       call_kind="syntactic", op_id=oid, line=line))
                elif kind == "branch":
                    op.update(label="条件分支 · " + site["test"], test=site["test"], value=site["test"],
                              branch_kind=site["kind"], detail="源代码中的分支，未判断路径是否可达。")
                    if site.get("control") is not None:
                        op["control"] = site["control"]
                else:
                    fid = site["field_entity"]
                    label = ("读取 " if kind == "read" else "写入 ") + site["display"]
                    op.update(label=label, display=site["display"], field_entity=fid, member_name=site["field"],
                              operator=site["operator"],
                              location=dict(key=site["loc_key"], entity_id=fid), source=site.get("source"),
                              detail=f"语法位置 · {site.get('source') or label}。对象身份及数值未验证。")
                    if fid:
                        edges.append(("READS" if kind == "read" else "WRITES", fid))
                        index = builder.field_reads if kind == "read" else builder.field_writes
                        index[fid].add(oid)
                builder.op_by_id[oid] = op
                builder.operations.append(op)
                for relation, tid in edges:
                    builder.add_relation(relation, oid, tid, label=op["label"], certainty="candidate",
                                         span=site["span"], condition=guards, scope=scope,
                                         qualifiers=dict(binding=site["basis"], verified=False,
                                                         syntactic=True, caller=key))
