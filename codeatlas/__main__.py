"""Package entry point (`python3 -m codeatlas`).

Routes pure CLI commands to ``codeatlas.cli`` without importing ``codeatlas.server``.
``serve`` / ``demo`` lazily delegate to ``codeatlas.web_cli`` (`codeatlas-web`).
"""
from __future__ import annotations

import sys
from typing import List, Optional


def main(argv: Optional[List[str]] = None) -> None:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] in ("serve", "demo"):
        from .web_cli import main as web_main
        raise SystemExit(web_main(raw[1:]))
    from .cli import main as cli_main
    raise SystemExit(cli_main(raw))


if __name__ == "__main__":
    main()
