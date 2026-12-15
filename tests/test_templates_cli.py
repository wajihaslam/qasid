"""seed-templates against a temporary SQLite file database."""

from __future__ import annotations

import asyncio
import json
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from app.cli.main import build_parser, main
from app.core.db import create_engine, create_sessionmaker
from app.core.models import AuditLog, Base, Template, TemplateVersion

ACME_SEEDS = Path(__file__).resolve().parents[1] / "seeds" / "acme"


@pytest.fixture
def db_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    url = f"sqlite+aiosqlite:///{tmp_path / 'cli.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("CONSOLE_PROVIDER_ENABLED", "true")

    async def create() -> None:
        engine = create_engine(url)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        await engine.dispose()

    asyncio.run(create())
    assert main(["create-client", "--name", "acme", "--providers", "console",
                 "--from-email", "no-reply@example.com"]) == 0
    yield url


@pytest.fixture
def seeds_dir(tmp_path: Path) -> Path:
    root = tmp_path / "seeds"
    shutil.copytree(ACME_SEEDS, root / "acme")
    return root


def query(url: str, statement: Any) -> list[Any]:
    async def run() -> list[Any]:
        engine = create_engine(url)
        try:
            async with create_sessionmaker(engine)() as session:
                return list((await session.scalars(statement)).all())
        finally:
            await engine.dispose()

    return asyncio.run(run())


def seed(seeds_dir: Path, *extra: str) -> int:
    return main(["seed-templates", "--client", "acme", "--seeds-dir", str(seeds_dir), *extra])


def test_parser_lists_seed_templates() -> None:
    assert "seed-templates" in build_parser().format_help()


def test_seed_twice_creates_nothing_the_second_time(
    db_url: str, seeds_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    assert seed(seeds_dir) == 0
    out = capsys.readouterr().out
    assert out.count("created") == 3
    templates = query(db_url, select(Template).order_by(Template.key))
    assert [t.key for t in templates] == ["otp-code", "security-notice", "welcome"]
    assert all(t.published_version == 1 == t.latest_version for t in templates)
    audits = len(query(db_url, select(AuditLog)))

    assert seed(seeds_dir) == 0
    out = capsys.readouterr().out
    assert "created" not in out and out.count("unchanged") == 3
    assert len(query(db_url, select(TemplateVersion))) == 3
    assert len(query(db_url, select(AuditLog))) == audits

    assert seed(seeds_dir, "--update") == 0  # nothing differs, so --update changes nothing
    assert capsys.readouterr().out.count("unchanged") == 3
    assert len(query(db_url, select(TemplateVersion))) == 3


def test_update_publishes_changed_seed(
    db_url: str, seeds_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert seed(seeds_dir) == 0
    path = seeds_dir / "acme" / "welcome.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["text"] = data["text"].replace("is ready", "is ready to use")
    path.write_text(json.dumps(data), encoding="utf-8")
    capsys.readouterr()

    assert seed(seeds_dir) == 0  # without --update a changed seed is only reported
    assert "skipped   welcome" in capsys.readouterr().out
    assert len(query(db_url, select(TemplateVersion))) == 3

    assert seed(seeds_dir, "--update") == 0
    assert "updated   welcome v2 (published)" in capsys.readouterr().out
    [welcome] = query(db_url, select(Template).where(Template.key == "welcome"))
    assert welcome.published_version == 2

    assert seed(seeds_dir, "--update") == 0
    assert capsys.readouterr().out.count("unchanged") == 3


def test_invalid_seed_is_reported(
    db_url: str, seeds_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = json.loads((seeds_dir / "acme" / "welcome.json").read_text(encoding="utf-8"))
    bad |= {"key": "broken", "text": "{{ undeclared }}", "html": ""}
    (seeds_dir / "acme" / "broken.json").write_text(json.dumps(bad), encoding="utf-8")
    assert seed(seeds_dir) == 1
    assert "broken.json" in capsys.readouterr().err
    assert len(query(db_url, select(Template))) == 3


def test_unknown_client_or_directory(
    db_url: str, seeds_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    shutil.copytree(seeds_dir / "acme", seeds_dir / "shop")
    assert main(["seed-templates", "--client", "shop", "--seeds-dir", str(seeds_dir)]) == 1
    assert "no client named 'shop'" in capsys.readouterr().err
    assert main(["seed-templates", "--client", "nope", "--seeds-dir", str(seeds_dir)]) == 1
    assert "no seed directory" in capsys.readouterr().err
