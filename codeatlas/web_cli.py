"""Standalone Web launcher for CodeAtlas (`codeatlas-web` or `python3 -m codeatlas.web_cli`)."""
from __future__ import annotations

import argparse
import sys
from typing import List, Optional

from . import APP_NAME, __version__


def build_web_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="codeatlas-web",
        description=f"{APP_NAME} Web — 本地代码索引浏览界面",
    )
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {__version__}")
    parser.add_argument("--root", default=".", help="项目根目录（默认当前目录）")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    parser.add_argument("--db", default=None, help="SQLite 索引数据库路径（默认 <root>/data/codeatlas.sqlite3）")
    parser.add_argument("--config", default=None, help="工作区配置文件路径")
    parser.add_argument("--dist", default=None, help="前端静态资源目录（默认 web/dist）")
    parser.add_argument("--no-seed", action="store_true", help="库为空时不自动构建初始快照")
    return parser


def serve_from_args(args: argparse.Namespace) -> int:
    from .server import AppState, make_server

    app = AppState(
        args.root,
        db_path=args.db,
        config_path=args.config,
        dist_dir=args.dist,
        seed=not args.no_seed,
    )
    try:
        server = make_server(app, host=args.host, port=args.port)
    except OSError as error:
        print(f"无法监听 {args.host}:{args.port}：{error}", file=sys.stderr)
        return 2
    host, port = server.server_address[:2]
    print(f"{APP_NAME} v{__version__} Web 服务已启动")
    print(f"  地址: http://{host}:{port}")
    print(f"  数据库: {app.db_path}")
    print("  按 Ctrl+C 停止。", flush=True)
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        print("\n已关闭 CodeAtlas Web 服务。")
    finally:
        server.server_close()
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    args = build_web_parser().parse_args(sys.argv[1:] if argv is None else argv)
    return serve_from_args(args)


def entrypoint() -> None:
    raise SystemExit(main())


if __name__ == "__main__":
    entrypoint()
