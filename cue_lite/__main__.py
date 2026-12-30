"""CLI entry point: `cue-lite serve --host 0.0.0.0 --port 8766`."""

from __future__ import annotations

import argparse

import uvicorn

from .app import create_app


def main(argv: list[str] | None = None):
    parser = argparse.ArgumentParser(prog="cue-lite")
    sub = parser.add_subparsers(dest="command")
    serve = sub.add_parser("serve", help="启动 Web 服务")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8766)
    args = parser.parse_args(argv)
    if args.command != "serve":
        parser.print_help()
        return 1
    app = create_app()
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
