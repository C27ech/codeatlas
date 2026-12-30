"""Restricted C -> CodeAtlas IR and structural syntax sites.

No preprocessor, compiler or analysed program is executed.  The implementation
lives in :mod:`codeatlas.frontends.c_syntax`:

* whole-file pycparser parsing for valid restricted C (functions, structs,
  fields, conditionals, loops, pointers, direct calls, assignments, returns);
* balanced top-level segment recovery so one malformed function/segment does
  not discard independent functions around it, with absolute original
  line/column/span positions;
* ``extra["syntax_state"]`` (``ok`` / ``partial`` / ``failed``) and
  ``extra["syntax_gaps"]`` gap records; recoverable errors emit
  ``syntax-recovered`` warnings and mark the model ``partial``;
* ``extra["syntax_sites"]`` (also ``extra["syntax"]`` and
  :func:`analyze_syntax`) with call/read/write/branch sites, guarded by
  ``guards`` and structured ``guard_details`` including else/early-exit/switch
  polarity.
"""
from __future__ import annotations

from .c_syntax import (SYNTAX_SITES_VERSION, analyze_syntax, build_c_program,
                       syntax_sites)


def parse(text: str, path: str = "<memory>"):
    """Parse one C translation unit without executing it."""
    return build_c_program(text, path=path)


def parse_file(path: str):
    with open(path, "r", encoding="utf-8") as handle:
        return parse(handle.read(), path=path)


__all__ = ["parse", "parse_file", "analyze_syntax", "syntax_sites",
           "SYNTAX_SITES_VERSION"]
