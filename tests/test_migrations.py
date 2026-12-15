"""The foundation migration creates exactly the tables and columns the models describe."""

from __future__ import annotations

import asyncio
from pathlib import Path

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import inspect

from app.core.db import create_engine
from app.core.models import Base

ROOT = Path(__file__).resolve().parent.parent
EXPECTED_TABLES = {
    "clients",
    "api_keys",
    "provider_settings",
    "templates",
    "template_versions",
    "messages",
    "message_events",
    "admin_users",
    "admin_sessions",
    "audit_log",
}


def _config(url: str) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.attributes["database_url"] = url
    config.attributes["configure_logger"] = False
    return config


async def _diff_and_tables(url: str) -> tuple[list[object], set[str]]:
    engine = create_engine(url)
    try:
        async with engine.connect() as connection:

            def run(sync_connection: object) -> tuple[list[object], set[str]]:
                context = MigrationContext.configure(
                    sync_connection, opts={"compare_type": True}  # type: ignore[arg-type]
                )
                diff = compare_metadata(context, Base.metadata)
                tables = set(inspect(sync_connection).get_table_names())  # type: ignore[arg-type]
                return diff, tables

            return await connection.run_sync(run)
    finally:
        await engine.dispose()


def test_upgrade_matches_models_and_downgrade_removes_everything(tmp_path: Path) -> None:
    url = f"sqlite+aiosqlite:///{tmp_path / 'migrate.db'}"
    config = _config(url)

    command.upgrade(config, "head")
    diff, tables = asyncio.run(_diff_and_tables(url))
    assert tables - {"alembic_version"} == EXPECTED_TABLES
    assert diff == []

    command.downgrade(config, "base")
    _, tables = asyncio.run(_diff_and_tables(url))
    assert tables - {"alembic_version"} == set()


def test_models_define_every_spec_table() -> None:
    assert set(Base.metadata.tables) == EXPECTED_TABLES
