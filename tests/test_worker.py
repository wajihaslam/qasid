from __future__ import annotations

import pytest
from arq.worker import Worker

from app.worker import settings as worker_settings
from app.worker.settings import WorkerSettings, ping


async def test_ping_job() -> None:
    assert await ping({}) == "pong"


def test_worker_settings_are_valid_for_arq() -> None:
    assert ping in WorkerSettings.functions
    assert WorkerSettings.max_tries == 1
    assert WorkerSettings.health_check_interval == 30
    assert WorkerSettings.redis_settings.host
    # arq validates the function list when a Worker is built; no Redis connection is made.
    worker = Worker(
        functions=WorkerSettings.functions,
        cron_jobs=WorkerSettings.cron_jobs,
        redis_settings=WorkerSettings.redis_settings,
    )
    assert "ping" in worker.functions


def test_job_modules_register_functions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker_settings, "JOB_MODULES", ["tests.worker_jobs_example"])
    assert [f.__name__ for f in worker_settings._collect("FUNCTIONS")] == ["example_job"]
    assert worker_settings._collect("CRON_JOBS") == []
