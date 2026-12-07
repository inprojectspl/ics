"""What one run of the index worker does (ADR-0036, section 3): work through
the documents that are due until none is left or the time for the run is up.

Which documents are due is read from data every run (`indexer.due_assets`), so
a run needs no list from anyone, and two runs at once (a second worker) only
meet at the claim of a document. Two things stop a run early. A rate limit or a
spent budget pauses the whole job for the wait the provider or the
configuration names: the pause is a Redis key, so every worker honours it and
no document is charged an attempt. A provider that fails again and again (the
key refused, the gateway down) is a pause too, after a few documents, instead
of a failed attempt for each document in the backlog.
"""

from __future__ import annotations

import json
import math
import time
from collections import Counter
from collections.abc import Callable

import structlog
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models import Asset, AssetIndexState
from app.services.search_index import indexer, pipeline, vectors
from app.services.search_index.indexer import SessionFactory
from app.services.search_index.pipeline import Outcome
from app.services.semantic.base import EmbeddingProvider
from app.util import now as utc_now

logger = structlog.get_logger("semantic_index")

PAUSE_KEY = "ics:semantic:pause"
# When the job last ran and how it ended, so a worker that died does not look
# like one with nothing to do.
LAST_RUN_KEY = "ics:semantic:last-run"
BATCH = 50
# Provider failures in a row after which the run stops and the job pauses.
BREAKER = 3
# Failures that say the provider is the problem, not the document.
PROVIDER_CODES = frozenset({"embedding_auth", "embedding_unavailable", "embedding_bad_response"})
# Outcomes after which the next document is worth a try.
_MOVED = frozenset({Outcome.INDEXED, Outcome.UNCHANGED, Outcome.GONE, Outcome.FAILED})


async def pause(redis: Redis, seconds: float, code: str) -> None:
    """Stop every run for `seconds`; `code` says why. A pause that is already
    longer stays: another worker's short one must not cut a spent daily budget
    down to two minutes."""
    wanted = max(1, math.ceil(seconds))
    if await redis.ttl(PAUSE_KEY) < wanted:
        await redis.set(PAUSE_KEY, code, ex=wanted)


async def paused(redis: Redis) -> tuple[str, int] | None:
    """`(code, seconds left)` while the job is paused."""
    code = await redis.get(PAUSE_KEY)
    if code is None:
        return None
    return code, max(await redis.ttl(PAUSE_KEY), 1)


async def vector_table_problem(session: AsyncSession, settings: Settings) -> str | None:
    """A code when the vector table cannot take what the job writes: the
    command `semantic-init` was not run, or the dimension was changed since."""
    have = await vectors.table_dimensions(session)
    if have is None:
        return "vector_table_missing"
    if have != settings.semantic_dimensions:
        return "vector_table_dimension"
    return None


async def run(
    factory: SessionFactory,
    settings: Settings,
    provider: EmbeddingProvider,
    redis: Redis,
    *,
    seconds: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, object]:
    """One run of at most `seconds` (default `semantic_sweep_seconds`; the
    document in hand is always finished). The counts per outcome and a
    `status`: `idle` (nothing due), `time` (the run's time is up), `paused`,
    `provider` (the breaker stopped it) or a vector table problem."""
    async with factory() as session:
        problem = await vector_table_problem(session, settings)
    if problem is not None:
        logger.error("semantic_index.vector_table", code=problem)
        await redis.set(
            LAST_RUN_KEY,
            json.dumps({"at": utc_now().isoformat(), "status": problem, "counts": {}}),
            ex=7 * 86_400,
        )
        return {"status": problem}
    deadline = clock() + (settings.semantic_sweep_seconds if seconds is None else seconds)
    counts: Counter[str] = Counter()
    outcome = "idle"
    provider_failures = 0
    while outcome == "idle":
        if await paused(redis) is not None:
            outcome = "paused"
        elif clock() >= deadline:
            outcome = "time"
        else:
            async with factory() as session:
                batch = await indexer.due_assets(session, settings, BATCH)
            if not batch:
                break
            moved = False
            for asset_id in batch:
                if clock() >= deadline or await paused(redis) is not None:
                    break
                result = await pipeline.index_document(factory, asset_id, settings, provider)
                counts[result.outcome.value] += 1
                if result.truncated:
                    counts["truncated"] += 1
                moved = moved or result.outcome in _MOVED
                if result.outcome is Outcome.PAUSED:
                    await pause(redis, result.wait, result.code or "")
                    logger.warning("semantic_index.paused", code=result.code, seconds=result.wait)
                    outcome = "paused"
                    break
                if result.outcome is Outcome.FAILED and result.code in PROVIDER_CODES:
                    provider_failures += 1
                    if provider_failures >= BREAKER:
                        await pause(redis, settings.semantic_pause_seconds, result.code or "")
                        logger.warning("semantic_index.provider_down", code=result.code)
                        outcome = "provider"
                        break
                else:
                    provider_failures = 0
            if not moved:
                # Nothing in this batch could be taken or finished: do not spin on it.
                break
    logger.info("semantic_index.run", status=outcome, **counts)
    await redis.set(
        LAST_RUN_KEY,
        json.dumps({"at": utc_now().isoformat(), "status": outcome, "counts": dict(counts)}),
        ex=7 * 86_400,
    )
    return {"status": outcome, **counts}


async def overview(session: AsyncSession, settings: Settings, redis: Redis) -> dict[str, object]:
    """Where the index stands, for the operator: documents per state, how many
    are due, why the failed ones failed, and whether the job is paused. Counts
    and codes only."""
    states = await session.execute(
        select(AssetIndexState.status, func.count()).group_by(AssetIndexState.status)
    )
    errors = await session.execute(
        select(AssetIndexState.error_code, func.count())
        .where(AssetIndexState.status == "failed")
        .group_by(AssetIndexState.error_code)
    )
    documents = await session.scalar(
        select(func.count()).select_from(Asset).where(Asset.deleted_at.is_(None))
    )
    waiting = await paused(redis)
    return {
        "documents": documents,
        "due": await indexer.due_count(session, settings),
        "states": {name: count for name, count in states},
        "failed_for": {code or "unknown": count for code, count in errors},
        "paused": None if waiting is None else {"code": waiting[0], "seconds": waiting[1]},
        "last_run": json.loads(last) if (last := await redis.get(LAST_RUN_KEY)) else None,
        "vector_table": await vector_table_problem(session, settings) or "ok",
    }
