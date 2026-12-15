"""arq worker settings. Run: arq app.worker.settings.WorkerSettings

Jobs register through ``JOB_MODULES``: each entry is the dotted path of a module that
defines ``FUNCTIONS`` (a list of arq job functions) and optionally ``CRON_JOBS``.
Add one line per feature, for example ``"app.worker.jobs.send",``.
"""

from __future__ import annotations

import importlib
from datetime import UTC
from typing import Any, ClassVar

from arq.connections import RedisSettings

from app.core.config import get_settings
from app.core.logging import configure_logging

JOB_MODULES: list[str] = [
    "app.worker.jobs",
    "app.worker.maintenance",
]


def _collect(attribute: str) -> list[Any]:
    collected: list[Any] = []
    for dotted in JOB_MODULES:
        collected.extend(getattr(importlib.import_module(dotted), attribute, []))
    return collected


async def startup(ctx: dict[str, Any]) -> None:
    configure_logging()
    ctx["settings"] = get_settings()


async def shutdown(ctx: dict[str, Any]) -> None:
    return None


async def ping(ctx: dict[str, Any]) -> str:
    """Built-in job: arq will not start a worker with no functions, and it is a handy probe."""
    return "pong"


class WorkerSettings:
    functions: ClassVar[list[Any]] = [ping, *_collect("FUNCTIONS")]
    cron_jobs: ClassVar[list[Any]] = _collect("CRON_JOBS")
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
    health_check_interval = 30
    timezone = UTC  # cron times (retention at 03:00) are UTC whatever the host says
    max_tries = 1  # retries are scheduled explicitly with backoff (SPEC section 9)
