"""Command: export-openapi. Writes the API's OpenAPI document (docs/openapi.json)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

DEFAULT_PATH = Path("docs/openapi.json")


def export_openapi_command(args: argparse.Namespace) -> int:
    from app.api.main import build_openapi

    path = Path(args.output)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(build_openapi(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"Wrote {path}")
    return 0


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = subparsers.add_parser("export-openapi", help="write the API's OpenAPI document")
    p.add_argument("--output", default=str(DEFAULT_PATH), help=f"default {DEFAULT_PATH}")
    p.set_defaults(handler=export_openapi_command)
