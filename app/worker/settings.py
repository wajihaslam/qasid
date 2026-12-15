"""arq worker settings. Run: arq app.worker.settings.WorkerSettings

Jobs register through ``JOB_MODULES``: each entry is the dotted path of a module that
defines ``FUNCTIONS`` (a list of arq job functions) and optionally ``CRON_JOBS``.
Add one line per feature, for example ``"app.worker.jobs.send",``.
"""

from __future__ import annotations

import importlib
import logging
from datetime import UTC
from typing import Any, ClassVar

from arq.connections import RedisSettings

from app.core.config import get_settings
from app.core.db import session_scope
from app.core.logging import configure_logging
from app.services.alerts import alert_email_problem

logger = logging.getLogger(__name__)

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
    await _check_alert_email(ctx)


async def _check_alert_email(ctx: dict[str, Any]) -> None:
    """Warn at start when ALERT_EMAIL is set but alerts could not be emailed."""
    settings = ctx["settings"]
    if not settings.alert_email:
        return
    try:
        async with session_scope(settings) as session:
            problem = await alert_email_problem(session, ctx["redis"], settings)
    except Exception:
        logger.warning("could not check the ALERT_EMAIL setup", exc_info=True)
        return
    if problem:
        logger.warning("%s; alerts are only logged and audited until then", problem)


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
