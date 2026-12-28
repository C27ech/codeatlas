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
