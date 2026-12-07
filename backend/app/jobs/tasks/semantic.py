"""Arq task of the semantic index job (ADR-0036, section 3). The work is in
`services.search_index.job`; this wrapper only binds the worker's session
factory, the provider and Redis.

It runs in the index worker (`app.jobs.index_worker`), the one worker that holds
the embedding key. Without the key the provider is None and a run does nothing.
"""

from __future__ import annotations

from app.config import get_settings
from app.db import SessionLocal
from app.redis_client import get_redis
from app.services.search_index import job
from app.services.semantic import get_provider


async def semantic_index(ctx: dict) -> dict:
    settings = get_settings()
    provider = get_provider(settings)
    if provider is None:
        return {"status": "off"}
    return await job.run(SessionLocal, settings, provider, get_redis())
