"""One source registry for inventory, workspace loading and single-file analysis."""
SOURCE_SUFFIXES = {
    ".py": "python", ".c": "c", ".json": "ir", ".cs": "csharp",
    ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript", ".jsx": "javascript",
    ".gd": "gdscript",
}
ROLE_BY_SUFFIX = {suffix: "ir" if lang == "ir" else "source"
                  for suffix, lang in SOURCE_SUFFIXES.items()}
ROLE_BY_SUFFIX.update({".s": "assembly", ".asm": "assembly", ".lst": "listing",
                       ".md": "document", ".txt": "document"})
_ALIASES = {suffix[1:]: lang for suffix, lang in SOURCE_SUFFIXES.items()}
_ALIASES.update({"h": "c", "c#": "csharp"})


def source_language(value: str) -> str:
    key = value.lower().lstrip(".")
    return _ALIASES.get(key, key)


def _package_version(name: str, fallback: str = "unknown") -> str:
    try:
        from importlib.metadata import version
        return version(name)
    except Exception:
        return fallback


def _python_version() -> str:
    try:
        import platform
        return "python-" + platform.python_version()
    except Exception:
        return "python-unknown"


# One registration table shared by inventory, single-file parsing, cache,
# streaming and replay.  ``SOURCE_SUFFIXES`` remains the mutable public suffix
# map (tests register tiny probe languages through it); entries below pin the
# production languages and their honest recovery/capability claims.
LANGUAGE_REGISTRY = {
    "python": {
        "language": "python", "suffixes": (".py",), "domain": "int",
        "entry": "python_frontend.parse", "parser": "python-ast",
        "parser_version": _python_version, "backend": "host ast + isolated 3.12 compat",
        "capabilities": ["functions", "classes", "fields", "imports", "calls",
                         "branches", "reads", "writes", "match_case", "async",
                         "decorators", "nested_defs", "relative_imports",
                         "structural_recovery"],
        "recovery": "host ast; isolated Python 3.12 compat for newer syntax; "
                    "structural projection for unmodeled definitions",
        "build_modes": ["single", "full", "cache"],
    },
    "csharp": {
        "language": "csharp", "suffixes": (".cs",), "domain": "syntax",
        "entry": "tree_frontend.parse", "parser": "tree-sitter-c-sharp",
        "parser_version": lambda: _package_version("tree-sitter-c-sharp"),
        "backend": "tree-sitter",
        "capabilities": ["classes", "records", "interfaces", "structs", "partial",
                         "file_scoped_namespaces", "primary_constructors", "generics",
                         "properties", "overloads", "local_functions", "expression_bodies",
                         "collection_expressions", "calls", "branches", "reads", "writes"],
        "recovery": "tree-sitter error nodes + balanced declaration/function recovery",
        "build_modes": ["single", "full", "stream", "cache", "replay"],
    },
    "javascript": {
        "language": "javascript", "suffixes": (".js", ".mjs", ".cjs", ".jsx"),
        "domain": "syntax", "entry": "tree_frontend.parse",
        "parser": "tree-sitter-javascript",
        "parser_version": lambda: _package_version("tree-sitter-javascript"),
        "backend": "tree-sitter",
        "capabilities": ["classes", "functions", "arrows", "closures", "destructuring",
                         "async", "await", "optional_chaining", "template_strings",
                         "imports", "reexports", "commonjs", "jsx", "calls", "branches",
                         "reads", "writes"],
        "recovery": "tree-sitter error nodes + statement/function boundary recovery",
        "build_modes": ["single", "full", "stream", "cache", "replay"],
    },
    "gdscript": {
        "language": "gdscript", "suffixes": (".gd",), "domain": "syntax",
        "entry": "gdscript_frontend.parse", "parser": "gdscript-stdlib",
        "parser_version": "ca-gdscript-4", "backend": "pure python stdlib",
        "capabilities": ["class_name", "extends", "preload", "properties", "accessors",
                         "annotations", "indentation", "multiline", "signals",
                         "dictionary_lambdas", "shadowing", "calls", "branches",
                         "reads", "writes"],
        "recovery": "indentation/statement boundary recovery for local body errors",
        "build_modes": ["single", "full", "stream", "cache", "replay"],
    },
    "c": {
        "language": "c", "suffixes": (".c",), "domain": "u32",
        "entry": "c_frontend.parse", "parser": "pycparser",
        "parser_version": lambda: _package_version("pycparser"),
        "backend": "pycparser",
        "capabilities": ["functions", "structs", "fields", "conditionals", "loops",
                         "pointers", "direct_calls", "assignments", "reads", "writes",
                         "branches"],
        "recovery": "per-top-level-function fragment parse; file-level bad segments isolated",
        "build_modes": ["single", "full", "cache"],
    },
    "ir": {
        "language": "ir", "suffixes": (".json",), "domain": "int|u32",
        "entry": "ir_frontend.parse", "parser": "codeatlas-ir-json",
        "parser_version": "ca-ir-1", "backend": "json",
        "capabilities": ["strict_ir_validation", "functions", "claims"],
        "recovery": "none (strict whole-document validation; never splice broken JSON)",
        "build_modes": ["single", "full", "cache"],
    },
    "assembly": {
        "language": "assembly", "suffixes": (".s", ".asm"), "domain": "asm",
        "entry": "asm_frontend", "parser": "codeatlas-asm-frontend",
        "parser_version": "ca-asm-1", "backend": "internal",
        "capabilities": ["functions", "calls", "branches", "builds"],
        "recovery": "strict per explicit build or standalone assembly input",
        "build_modes": ["single", "full", "cache"],
    },
}


_LANGUAGE_INFO_CACHE = {}


def language_info(language: str) -> dict:
    """Return the shared registration metadata for one language.

    Custom syntax languages registered through ``SOURCE_SUFFIXES`` (used by
    extension tests) receive an explicit generic syntax entry rather than
    falling through to a C#/JavaScript parser.  Production parser-version
    discovery is cached because coverage/accounting calls this per file.
    """
    key = source_language(language)
    cached = _LANGUAGE_INFO_CACHE.get(key)
    if cached is not None:
        return dict(cached)
    entry = LANGUAGE_REGISTRY.get(key)
    if entry is None:
        return {
            "language": key, "suffixes": tuple(s for s, l in SOURCE_SUFFIXES.items() if l == key),
            "domain": "syntax", "entry": "syntax_cache.for_snapshot",
            "parser": key or "unknown", "parser_version": "custom",
            "backend": "registered-custom", "capabilities": [],
            "recovery": "unknown", "build_modes": ["single", "full", "stream", "cache", "replay"],
        }
    out = dict(entry)
    version = out.get("parser_version")
    if callable(version):
        out["parser_version"] = version()
    _LANGUAGE_INFO_CACHE[key] = dict(out)
    return out


def registered_syntax_languages() -> list:
    return sorted({lang for lang in SOURCE_SUFFIXES.values()
                   if language_info(lang)["domain"] == "syntax"})


def languages_for_suffix(suffix: str) -> str:
    """Inventory/single-file/full/cache/stream all resolve suffixes here."""
    key = suffix.lower()
    return SOURCE_SUFFIXES.get(key) or ROLE_BY_SUFFIX.get(key) or "other"


_NON_IR_JSON_NAMES = {
    "package.json", "package-lock.json", "npm-shrinkwrap.json",
    "project.assets.json", "packages.lock.json", "global.json",
    "launch.json", "tsconfig.json", "jsconfig.json", "manifest.json",
    "bower.json", "composer.json", "vendored_libraries.json",
}


def looks_like_ir(name: str, prefix: bytes) -> bool:
    # Common package, IDE, and CMS recipe manifests also declare "version".
    low = name.lower()
    if low in _NON_IR_JSON_NAMES or low.endswith((".recipe.json", ".schema.json", ".config.json")):
        return False
    return b'"version"' in prefix
