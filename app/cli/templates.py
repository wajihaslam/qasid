"""Command: seed-templates. Loads seeds/<client>/*.json into a client's templates.

Missing templates are created as published version 1. With --update, a template whose
published content differs from its seed file gets a new published version. Running it
again changes nothing.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import CLI_ACTOR
from app.core.config import get_settings
from app.core.db import session_scope
from app.rendering.engine import TemplateValidationError
from app.services import templates_service as svc
from app.services.clients import get_client_by_name

DEFAULT_SEEDS_DIR = Path("seeds")
SEED_FIELDS = ("key", "name", "description", "subject", "text", "html", "variables")


class SeedError(ValueError):
    """A seed file cannot be used. The message names the file."""


def load_seed(path: Path) -> dict[str, Any]:
    """Read one seed file and check its fields (content is validated by the service)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SeedError(f"{path.name}: cannot read JSON ({exc})") from None
    if not isinstance(data, dict):
        raise SeedError(f"{path.name}: expected a JSON object")
    missing = [name for name in SEED_FIELDS if name not in data]
    extra = sorted(set(data) - set(SEED_FIELDS))
    if missing or extra:
        raise SeedError(f"{path.name}: missing fields {missing}, unknown fields {extra}")
    if not isinstance(data["variables"], list):
        raise SeedError(f"{path.name}: variables must be a list")
    return data


def load_seeds(directory: Path) -> list[tuple[Path, dict[str, Any]]]:
    return [(path, load_seed(path)) for path in sorted(directory.glob("*.json"))]


async def apply_seed(
    session: AsyncSession, client_id: Any, seed: dict[str, Any], *, update: bool
) -> str:
    """Create or update one template; returns a line describing what happened."""
    key = seed["key"]
    content = svc.validate_content(seed["subject"], seed["html"], seed["text"], seed["variables"])
    existing = await svc.find_template(session, client_id, key)
    if existing is None:
        await svc.create_template(
            session, CLI_ACTOR, client_id,
            key=key, name=seed["name"], description=seed["description"],
            subject=seed["subject"], html=seed["html"], text=seed["text"],
            variables=seed["variables"], publish=True,
        )
        return f"created   {key} v1 (published)"

    _, published = await svc.get_published_version(session, client_id, key)
    same_meta = existing.name == seed["name"] and existing.description == seed["description"]
    if published is not None and svc.content_of(published) == content and same_meta:
        return f"unchanged {key} v{published.version}"
    if not update:
        return f"skipped   {key} (differs from the seed; run with --update to replace it)"

    _, latest = await svc.get_version(session, client_id, key, existing.latest_version)
    if svc.content_of(latest) == content:
        # The seed matches an unpublished newer version: publish it instead of duplicating.
        if existing.published_version != latest.version:
            await svc.publish_version(session, CLI_ACTOR, client_id, key, latest.version)
        if not same_meta:
            existing.name, existing.description = seed["name"], seed["description"]
        return f"published {key} v{latest.version}"

    _, version = await svc.create_version(
        session, CLI_ACTOR, client_id, key,
        subject=seed["subject"], html=seed["html"], text=seed["text"],
        variables=seed["variables"], name=seed["name"], description=seed["description"],
        publish=True,
    )
    return f"updated   {key} v{version.version} (published)"


async def seed_templates_command(args: argparse.Namespace) -> int:
    directory = Path(args.seeds_dir) / args.client
    if not directory.is_dir():
        print(f"error: no seed directory {directory}", file=sys.stderr)
        return 1
    try:
        seeds = load_seeds(directory)
    except SeedError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if not seeds:
        print(f"No seed files in {directory}")
        return 0

    failures = 0
    async with session_scope(get_settings()) as session:
        client = await get_client_by_name(session, args.client)
        if client is None:
            print(f"error: no client named {args.client!r}", file=sys.stderr)
            return 1
        for path, seed in seeds:
            try:
                print(await apply_seed(session, client.id, seed, update=args.update))
            except TemplateValidationError as exc:
                failures += 1
                print(f"error: {path.name}: {exc}", file=sys.stderr)
    return 1 if failures else 0


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = subparsers.add_parser(
        "seed-templates",
        help="create a client's templates from seeds/<client>/*.json",
        description="Create missing templates as published version 1. With --update, "
        "templates whose content differs from the seed get a new published version.",
    )
    p.add_argument("--client", required=True, help="client name, e.g. acme")
    p.add_argument("--update", action="store_true", help="publish changed seeds as new versions")
    p.add_argument("--seeds-dir", default=str(DEFAULT_SEEDS_DIR),
                   help=f"directory holding one folder per client (default {DEFAULT_SEEDS_DIR})")
    p.set_defaults(handler=seed_templates_command)
