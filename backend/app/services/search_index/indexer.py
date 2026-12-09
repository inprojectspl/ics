"""Keeping the semantic index current: the rules around one document
(ADR-0036, section 3).

ICS has no change stream to rely on, so what needs work is read from data. A
document is due when it has no state row, when its row differs from the live
document (version, content hash, card, index profile), or when it waits for a
retry. A process claims a document with a lease that it renews while it works,
and a process that outlived its lease matches no row, so it cannot write
through the claim of another. A failed attempt waits, longer each time, and
nothing stays failed for good; a rate limit or a spent budget is a pause, not a
failure. A document's managers can switch it out of the index. The work itself,
embedding outside any transaction and one short write, is in `pipeline`.
"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, cast
from uuid import UUID

import structlog
from sqlalchemy import delete, select, text, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker

from app.config import Settings
from app.db import uuid_in
from app.models import AssetChunk, AssetIndexState
from app.services.search_index.chunker import CHUNKER_VERSION
from app.util import now as utc_now

SessionFactory = async_sessionmaker[AsyncSession]

logger = structlog.get_logger("semantic_index")


@dataclass(frozen=True)
class Profile:
    """What an index is built with: a change of any part re-indexes everything."""

    model: str
    dimension: int
    chunker_version: int

    @property
    def key(self) -> str:
        """The profile as `chunk_embeddings.profile` stores it."""
        return f"{self.model}:{self.dimension}:{self.chunker_version}"


def current_profile(settings: Settings) -> Profile:
    return Profile(settings.semantic_model, settings.semantic_dimensions, CHUNKER_VERSION)


def card_fingerprint(title: str | None, summary: str | None, tags: Sequence[str]) -> str:
    """What the card chunk of a document is made of, as a digest. `_CARD_SQL`
    computes the same value in the database (`card_sql`)."""
    return hashlib.sha256("\n".join([title or "", summary or "", *tags]).encode()).hexdigest()


def card_sql(alias: str) -> str:
    """The same digest in SQL, for the table or alias `alias` of `assets`."""
    return (
        "encode(sha256(convert_to(array_to_string("
        f"ARRAY[coalesce({alias}.title, ''), coalesce({alias}.summary, '')] "
        f"|| coalesce({alias}.tags, '{{}}'), "
        "E'\\n'), 'UTF8')), 'hex')"
    )


_CARD_SQL = card_sql("a")

# Not in the trash, not switched off, free of a live claim, past any wait, and
# either asked for again or different from what the stored chunks describe.
_DUE_FROM = f"""
    FROM assets a
    LEFT JOIN asset_index_state s ON s.asset_id = a.id
    WHERE a.deleted_at IS NULL
      AND (s.asset_id IS NULL OR (
            s.status <> 'disabled'
        AND (s.status <> 'running' OR s.lease_expires_at IS NULL OR s.lease_expires_at < :now)
        AND (s.next_attempt_at IS NULL OR s.next_attempt_at <= :now)
        AND (
              s.status IN ('pending', 'failed', 'running')
           OR s.indexed_version IS DISTINCT FROM a.version
           OR s.content_hash IS DISTINCT FROM a.content_hash
           OR s.card_fingerprint IS DISTINCT FROM {_CARD_SQL}
           OR s.model IS DISTINCT FROM :model
           OR s.dimension IS DISTINCT FROM :dimension
           OR s.chunker_version IS DISTINCT FROM :chunker
        )))
"""
_DUE = text(f"SELECT a.id {_DUE_FROM} ORDER BY a.updated_at DESC, a.id LIMIT :limit")
_DUE_COUNT = text(f"SELECT count(*) {_DUE_FROM}")

_SIGNATURE = f"""
    SELECT a.version, a.content_hash, {_CARD_SQL} AS card, a.deleted_at IS NOT NULL AS deleted
    FROM assets a WHERE a.id = :id
"""

_CLAIM = text(
    """
    INSERT INTO asset_index_state (asset_id, status, lease_token, lease_expires_at, heartbeat_at)
    VALUES (:id, 'running', :token, :expires, :now)
    ON CONFLICT (asset_id) DO UPDATE
       SET status = 'running', lease_token = :token,
           lease_expires_at = :expires, heartbeat_at = :now
     WHERE asset_index_state.status <> 'disabled'
       AND (asset_index_state.status <> 'running'
            OR asset_index_state.lease_expires_at IS NULL
            OR asset_index_state.lease_expires_at < :now)
    RETURNING asset_id
    """
)

_FAIL = text(
    """
    UPDATE asset_index_state
       SET status = 'failed', attempts = attempts + 1, error_code = :code,
           next_attempt_at = CAST(:now AS timestamptz) + make_interval(secs => LEAST(
               CAST(:base AS double precision) * POWER(2, LEAST(attempts, 20)),
               CAST(:cap AS double precision))),
           lease_token = NULL, lease_expires_at = NULL, heartbeat_at = NULL
     WHERE asset_id = :id AND lease_token = :token
    RETURNING attempts
    """
)

_DISABLE = text(
    """
    INSERT INTO asset_index_state (asset_id, status) VALUES (:id, 'disabled')
    ON CONFLICT (asset_id) DO UPDATE
       SET status = 'disabled', model = NULL, dimension = NULL, chunker_version = NULL,
           indexed_version = NULL, content_hash = NULL, card_fingerprint = NULL,
           attempts = 0, next_attempt_at = NULL, error_code = NULL, lease_token = NULL,
           lease_expires_at = NULL, heartbeat_at = NULL
    """
)

_REINDEX = text(
    """
    INSERT INTO asset_index_state (asset_id, status) VALUES (:id, 'pending')
    ON CONFLICT (asset_id) DO UPDATE
       SET status = 'pending', indexed_version = NULL, attempts = 0, next_attempt_at = NULL,
           error_code = NULL, lease_token = NULL, lease_expires_at = NULL, heartbeat_at = NULL
     WHERE asset_index_state.status <> 'disabled'
    """
)


def _due_params(settings: Settings) -> dict[str, object]:
    profile = current_profile(settings)
    return {
        "now": utc_now(),
        "model": profile.model,
        "dimension": profile.dimension,
        "chunker": profile.chunker_version,
    }


async def due_assets(session: AsyncSession, settings: Settings, limit: int) -> list[UUID]:
    """Documents that need work, newest first."""
    result = await session.execute(_DUE, {**_due_params(settings), "limit": limit})
    return list(result.scalars())


async def due_count(session: AsyncSession, settings: Settings) -> int:
    """How many documents need work now."""
    return (await session.execute(_DUE_COUNT, _due_params(settings))).scalar_one()


@dataclass(frozen=True)
class Signature:
    """A live document as the index compares it: the version, the hash of its
    text, the fingerprint of its card, and whether it is in the trash."""

    version: int
    content_hash: str | None
    card: str
    deleted: bool


async def signature(
    session: AsyncSession, asset_id: UUID, *, lock: bool = False
) -> Signature | None:
    """The live signature, None when the document is gone. With `lock` the row
    is held against deletion and a new version until the transaction ends (a
    key-share lock: titles, tags and other plain updates go on)."""
    statement = text(_SIGNATURE + (" FOR KEY SHARE OF a" if lock else ""))
    row = (await session.execute(statement, {"id": asset_id})).one_or_none()
    return None if row is None else Signature(row.version, row.content_hash, row.card, row.deleted)


async def claim(session: AsyncSession, asset_id: UUID, settings: Settings) -> str | None:
    """Take a document, for `semantic_lease_seconds`; the token that guards
    every later write, or None when another process holds it, it is switched
    off, or it has no row to take. The caller commits."""
    token = secrets.token_hex(16)
    now = utc_now()
    result = await session.execute(
        _CLAIM,
        {
            "id": asset_id,
            "token": token,
            "now": now,
            "expires": now + timedelta(seconds=settings.semantic_lease_seconds),
        },
    )
    return token if result.scalar_one_or_none() is not None else None


# What a document's row says once its chunks match it.
_FINISHED: dict[str, Any] = {
    "status": "ready",
    "attempts": 0,
    "next_attempt_at": None,
    "error_code": None,
}


async def _end_claim(session: AsyncSession, asset_id: UUID, token: str, **values: Any) -> bool:
    """Write `values` to the row of a document and end the claim `token` holds
    on it, in one update that matches only that claim: False when it was lost."""
    result = await session.execute(
        update(AssetIndexState)
        .where(AssetIndexState.asset_id == asset_id, AssetIndexState.lease_token == token)
        .values(**values, lease_token=None, lease_expires_at=None, heartbeat_at=None)
    )
    return cast(CursorResult, result).rowcount == 1


async def release(session: AsyncSession, asset_id: UUID, token: str, *, delay: float = 0.0) -> bool:
    """Give a claim back without counting a failed attempt: a pause, or a
    result that no longer matches the document. False when the claim was lost.
    The caller commits."""
    wait = utc_now() + timedelta(seconds=delay) if delay else None
    return await _end_claim(session, asset_id, token, status="pending", next_attempt_at=wait)


async def settle(session: AsyncSession, asset_id: UUID, token: str) -> bool:
    """End a claim on a document whose stored chunks turned out to match it
    already (another process finished first). False when the claim was lost.
    The caller commits."""
    return await _end_claim(session, asset_id, token, **_FINISHED)


async def mark_ready(
    session: AsyncSession, asset_id: UUID, token: str, profile: Profile, live: Signature
) -> bool:
    """Record that the stored chunks now describe the document as `live` and
    were built with `profile`. False when the claim was lost. The caller
    commits, in the transaction that wrote the chunks."""
    return await _end_claim(
        session,
        asset_id,
        token,
        **_FINISHED,
        model=profile.model,
        dimension=profile.dimension,
        chunker_version=profile.chunker_version,
        indexed_version=live.version,
        content_hash=live.content_hash,
        card_fingerprint=live.card,
    )


async def fail(
    session: AsyncSession, asset_id: UUID, token: str, code: str, settings: Settings
) -> int | None:
    """Count a failed attempt under a stable `code`: the document is tried
    again after `retry_base_seconds`, doubling per failure up to
    `retry_max_seconds`. The number of failures in a row, None when the claim
    was lost. The caller commits."""
    result = await session.execute(
        _FAIL,
        {
            "id": asset_id,
            "token": token,
            "code": code,
            "now": utc_now(),
            "base": settings.semantic_retry_base_seconds,
            "cap": settings.semantic_retry_max_seconds,
        },
    )
    return result.scalar_one_or_none()


class ClaimLost(Exception):
    """The claim a job works under is gone: another process took the document
    after the lease ran out, or a manager switched it off or asked for it again.
    What the job still computes is for nobody, so it stops."""


# How long a write under a claim waits for the state row once it holds the
# document row: a writer of a new version waits for the whole of it, so it stays
# short.
_WRITE_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '5s'"


async def hold(session: AsyncSession, asset_id: UUID, token: str) -> Signature | None:
    """Open a write under the claim `token`. The document row is read first and
    held against deletion and a new version until the commit, then the state
    row, the order every writer of these rows uses; the chunks come after. The
    job waits for a writer of a new version (it was first), and a writer of a
    new version waits for the job, but only while the job waits for the state
    row, which a lock timeout bounds. The live signature, None when the
    document is gone. Raises `ClaimLost` when the claim is not this one any
    more: the lease ran out and another process took the document, or a manager
    switched it off."""
    live = await signature(session, asset_id, lock=True)
    if live is None:
        return None
    await session.execute(text(_WRITE_LOCK_TIMEOUT_SQL))
    held = (
        await session.execute(
            select(AssetIndexState.lease_token)
            .where(AssetIndexState.asset_id == asset_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if held != token:
        raise ClaimLost
    return live


# How often a running job looks whether its claim is still its own, at the most.
# A document that a manager switches off stops being sent to the provider within
# about this long, not when the whole document is done.
WATCH_SECONDS = 15.0


@asynccontextmanager
async def renewed(
    factory: SessionFactory, asset_id: UUID, token: str, settings: Settings
) -> AsyncIterator[asyncio.Event]:
    """Keep a claim alive while the job works on the document (embedding can
    take minutes behind a rate limit): a short transaction renews the lease at
    least three times in each lease period and every `WATCH_SECONDS`. It yields
    an event that is set as soon as a renewal finds the claim gone; a failed
    renewal (a dropped connection) is tried again at the next beat."""
    lost = asyncio.Event()
    interval = min(settings.semantic_lease_seconds / 3, WATCH_SECONDS)

    async def beat() -> None:
        while True:
            await asyncio.sleep(interval)
            now = utc_now()
            try:
                async with factory() as session:
                    result = await session.execute(
                        update(AssetIndexState)
                        .where(
                            AssetIndexState.asset_id == asset_id,
                            AssetIndexState.lease_token == token,
                        )
                        .values(
                            heartbeat_at=now,
                            lease_expires_at=now
                            + timedelta(seconds=settings.semantic_lease_seconds),
                        )
                    )
                    await session.commit()
            except SQLAlchemyError:
                logger.warning("semantic_index.heartbeat_failed", asset_id=str(asset_id))
                continue
            if cast(CursorResult, result).rowcount != 1:
                lost.set()
                return

    task = asyncio.create_task(beat())
    try:
        yield lost
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def disable_document(session: AsyncSession, asset_id: UUID) -> None:
    """Switch a document out of the semantic index: its chunks and vectors go
    (the foreign keys cascade) and nothing more is sent to the provider, while
    the word channel is untouched. A process that holds it loses its claim.
    The caller commits."""
    # The state row first, then the chunks: the order of `pipeline._replace`.
    await session.execute(_DISABLE, {"id": asset_id})
    await session.execute(delete(AssetChunk).where(AssetChunk.asset_id == asset_id))


async def enable_document(session: AsyncSession, asset_id: UUID) -> None:
    """Take a switched-off document back: it is indexed again from scratch."""
    await session.execute(
        update(AssetIndexState)
        .where(AssetIndexState.asset_id == asset_id, AssetIndexState.status == "disabled")
        .values(status="pending", attempts=0, next_attempt_at=None, error_code=None)
    )


async def request_reindex(session: AsyncSession, asset_ids: Sequence[UUID]) -> int:
    """Ask for the given documents to be embedded again from scratch (a
    switched-off one stays off): the stored chunks and vectors are forgotten, so
    no stored vector is reused, and a process that holds the document loses
    its claim. Until the job is done the document is absent from the semantic
    channel, as any document with a stale index. The number asked for. The
    caller commits."""
    if asset_ids:
        # The state row first, then the chunks (the order of `pipeline._replace`).
        # A switched-off document has no chunks, so there is nothing to tell apart.
        await session.execute(_REINDEX, [{"id": asset_id} for asset_id in asset_ids])
        await session.execute(delete(AssetChunk).where(uuid_in(AssetChunk.asset_id, asset_ids)))
    return len(asset_ids)


async def forget_stored_index(db: AsyncSession | AsyncConnection) -> int:
    """Every vector is gone (the vector table was made again), so the chunks
    that point at none are forgotten and every document that is not switched
    off is due again, to be embedded from scratch. The number of documents. The
    caller commits."""
    await db.execute(text("DELETE FROM asset_chunks"))
    result = await db.execute(
        text(
            "UPDATE asset_index_state SET status = 'pending', indexed_version = NULL, "
            "attempts = 0, next_attempt_at = NULL, error_code = NULL, lease_token = NULL, "
            "lease_expires_at = NULL, heartbeat_at = NULL WHERE status <> 'disabled'"
        )
    )
    return cast(CursorResult, result).rowcount


async def retry_failed(session: AsyncSession) -> int:
    """End the wait of every failed document: it is tried at the next run, and
    its stored chunks stay. For an operator who fixed what failed (a key, the
    gateway) and does not want to wait out the delay. The number of documents.
    The caller commits."""
    result = await session.execute(
        update(AssetIndexState)
        .where(AssetIndexState.status == "failed")
        .values(attempts=0, next_attempt_at=None)
    )
    return cast(CursorResult, result).rowcount
