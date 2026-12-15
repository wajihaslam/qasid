"""Qasid command line. Run: python -m app.cli <command> (or the ``qasid`` script).

Commands register through ``COMMAND_MODULES``: each entry is the dotted path of a module
that defines ``register(subparsers)``. A command sets ``handler`` with
``parser.set_defaults(handler=...)``; the handler takes the parsed arguments and returns
an exit code, and may be async. Add one line per feature.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import inspect
import sys
from collections.abc import Sequence

COMMAND_MODULES: list[str] = [
    "app.cli.clients",
    "app.cli.admin_users",
    "app.cli.openapi",
    "app.cli.templates",
]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="qasid", description="Qasid administration")
    subparsers = parser.add_subparsers(dest="command", metavar="<command>", required=True)
    for dotted in COMMAND_MODULES:
        importlib.import_module(dotted).register(subparsers)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    result = args.handler(args)
    if inspect.isawaitable(result):
        result = asyncio.run(result)
    return int(result or 0)


if __name__ == "__main__":
    sys.exit(main())
