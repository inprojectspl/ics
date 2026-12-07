"""Arq worker of the semantic index (ADR-0036, section 3):
`arq app.jobs.index_worker.IndexWorkerSettings`.

Its own queue and process, so a backlog of embedding calls (minutes behind a
rate limit) never delays outlines, notifications or OCR, and the embedding key
stays out of the environment the other workers share. A cron starts a run each
minute; a run works through what is due for up to `semantic_sweep_seconds` and
a second run, in this or another container, meets the first only at the claim of
a document. No Arq retries: what is stale is read from data, so the next run
simply finds it again.
"""

from __future__ import annotations

from typing import ClassVar

from arq import cron, func

from app.config import get_settings
from app.jobs.queue import worker_redis_settings
from app.jobs.tasks.semantic import semantic_index

_settings = get_settings()


class IndexWorkerSettings:
    redis_settings = worker_redis_settings()
    queue_name = _settings.semantic_queue_name
    functions: ClassVar[list] = [
        func(semantic_index, max_tries=1, timeout=_settings.semantic_run_timeout_seconds)
    ]
    cron_jobs: ClassVar[list] = [
        cron(semantic_index, max_tries=1, timeout=_settings.semantic_run_timeout_seconds),
    ]
    max_jobs = 1
    # No kept results: nothing polls Arq for the outcome, the state rows hold it.
    keep_result = 0

    @staticmethod
    async def on_startup(ctx):
        import structlog

        structlog.get_logger("arq").info("index_worker.started")

    @staticmethod
    async def on_shutdown(ctx):
        from app.storage import close_storages

        await close_storages()
