"""A job module used by tests/test_worker.py to check JOB_MODULES registration."""

from typing import Any


async def example_job(ctx: dict[str, Any]) -> None:
    return None


FUNCTIONS = [example_job]
