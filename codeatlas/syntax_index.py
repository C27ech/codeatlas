"""Link syntax observations without claiming runtime dispatch or numeric proofs."""
from __future__ import annotations

import copy
import posixpath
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
        scope = path if p.language == "javascript" else None
        for key, fn in p.functions.items():
            info = p.extra["syntax"][key]
            target = dict(path=path, key=key, name=info["name"], arity=len(fn.params))
            if fn.class_name and not info["parent"]:
                methods[scope, fn.class_name, info["name"]].append(target)
            else:
                lexical[path, info["parent"], info["name"]].append(target)
        for owner, typ in p.types.items():
            for field in typ.fields:
                fields[scope, owner, field.name].append(f"field:{path}:{owner}.{field.name}")

    return methods, fields, lexical


def link_syntax(programs: dict[str, ProgramModel], *, catalog=None, symbols=None) -> None:
    """Link one batch against the full workspace's declaration catalog."""
    units = {path: p for path, p in programs.items() if p.domain == "syntax"}
    methods, fields, lexical = declarations(units) if symbols is None else symbols
    all_programs = catalog if catalog is not None else units
    for path, p in units.items():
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
    for site in info["sites"]:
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
                          op_key=site["op_key"], condition=guards, strength="candidate", evidence_ids=[],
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
