"""Source frontends. Each converts one input file into a ``ProgramModel``.

No frontend imports, executes or compiles the analysed file.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from ..ir import ProgramModel
from ..languages import source_language
from . import c_frontend, gdscript_frontend, ir_frontend, python_frontend


def parse_source(text: str, path: str, language: Optional[str] = None) -> ProgramModel:
    """Parse source or IR text, choosing a frontend from ``language``/extension."""
    lang = source_language(language or Path(path).suffix)
    if lang == "gdscript":
        return gdscript_frontend.parse(text, path, lang)
    if lang in ("javascript", "csharp"):
        from .tree_frontend import parse
        return parse(text, path, lang)
    if lang == "python":
        return python_frontend.parse(text, path=path)
    if lang == "c":
        return c_frontend.parse(text, path=path)
    if lang == "ir":
        return ir_frontend.parse(text, path=path)
    raise UnsupportedLanguage(f"未注册的输入格式: {path}")


class UnsupportedLanguage(ValueError):
    pass


__all__ = ["parse_source", "python_frontend", "c_frontend", "ir_frontend", "gdscript_frontend", "UnsupportedLanguage"]
