"""One run of the index job over one document (ADR-0036, section 3).

The steps are claim, read, cut, embed, replace, and the database is used for
short ones only: the claim, one read, one read of stored vectors, and one
transaction that replaces the chunks, the vectors and the state together.
Nothing holds a connection while the files are read or the provider is called,
which can take minutes behind a rate limit. A claim that is lost meanwhile (a
manager switched the document off, another process took it) stops the call to
the provider within seconds. A result that no longer matches the document
(edited meanwhile) is dropped and the document is picked up again; the vectors
of unchanged chunks are not lost, because the next run reuses what is stored.
A document that needs more than one request to the provider has the vectors of
each answered request kept at once (`partial`), so a run that ends in the
middle, for whatever reason, costs the request in hand and not the document.

Failures are codes, never text: the log and the state row carry the code of
the step that failed, not anything a document or a provider said.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

import structlog
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import undefer

from app.config import Settings
from app.models import Asset, AssetChunk, AssetIndexState
from app.services import bundle_text
from app.services.search_index import indexer, partial, vectors
from app.services.search_index.chunker import Chunk
from app.services.search_index.indexer import ClaimLost, Profile, SessionFactory, Signature
from app.services.search_index.sources import document_chunks
from app.services.semantic.base import EmbeddingError, EmbeddingProvider

logger = structlog.get_logger("semantic_index")

# The provider said "not now": wait, and do not count it against the document.
PAUSE_CODES = frozenset(
    {"embedding_rate_limited", "embedding_budget_minute", "embedding_budget_day"}
)


class Outcome(StrEnum):
    INDEXED = "indexed"  # chunks and vectors replaced
    UNCHANGED = "unchanged"  # the stored chunks already described the document
    SKIPPED = "skipped"  # held by another process, switched off, or gone at the claim
    GONE = "gone"  # purged or in the trash: nothing to index
    STALE = "stale"  # edited while it was embedded: the result is dropped
    LOST = "lost"  # the claim passed to someone else while it was embedded
    PAUSED = "paused"  # rate limit or spent budget: wait, not a failed attempt
    FAILED = "failed"  # a counted attempt, retried after a growing delay


@dataclass(frozen=True)
class Result:
    outcome: Outcome
    # The stable code of a pause or a failure.
    code: str | None = None
    # Seconds to wait, for a pause.
    wait: float = 0.0
    chunks: int = 0
    # Texts sent to the provider; the rest of the chunks reused a vector.
    embedded: int = 0
    # Chunks left out of the index because the document is over its token
    # limit (`semantic_max_document_tokens`); only for a document just indexed.
    truncated: int = 0


class IndexFailure(Exception):
    """A step failed in a way that is the document's or the system's, not the
    provider's. `code` is what the state row keeps."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class _Seen:
    """The document as one read saw it. `live` is computed from the same row
    the chunks are cut from, so the two cannot disagree."""

    asset: Asset
    summary: str | None
    search_content: str | None
    live: Signature
    # The stored chunks already describe this row.
    current: bool


async def _read(factory: SessionFactory, asset_id: UUID, profile: Profile) -> _Seen | None:
    async with factory() as session:
        asset = (
            await session.execute(
                select(Asset)
                .where(Asset.id == asset_id)
                .options(
                    undefer(Asset.summary),
                    undefer(Asset.search_content),
                    undefer(Asset.content_hash),
                )
            )
        ).scalar_one_or_none()
        if asset is None:
            return None
        state = await session.get(AssetIndexState, asset_id)
    live = Signature(
        asset.version,
        asset.content_hash,
        indexer.card_fingerprint(asset.title, asset.summary, asset.tags),
        asset.deleted_at is not None,
    )
    current = (
        state is not None
        and state.indexed_version == live.version
        and state.content_hash == live.content_hash
        and state.card_fingerprint == live.card
        and (state.model, state.dimension, state.chunker_version)
        == (profile.model, profile.dimension, profile.chunker_version)
    )
    return _Seen(asset, asset.summary, asset.search_content, live, current)


async def _claim(factory: SessionFactory, asset_id: UUID, settings: Settings) -> str | None:
    try:
        async with factory() as session:
            token = await indexer.claim(session, asset_id, settings)
            await session.commit()
            return token
    except IntegrityError:
        # Purged between the selection and the claim: the state row has no document.
        return None


async def _give_back(
    factory: SessionFactory, asset_id: UUID, token: str, *, delay: float = 0.0
) -> None:
    try:
        async with factory() as session:
            await indexer.release(session, asset_id, token, delay=delay)
            await session.commit()
    except SQLAlchemyError:
        # The claim runs out on its own and the document is due again.
        logger.warning("semantic_index.release_failed", asset_id=str(asset_id))


async def _settle(factory: SessionFactory, asset_id: UUID, token: str) -> None:
    async with factory() as session:
        await indexer.settle(session, asset_id, token)
        await session.commit()


async def _fail(
    factory: SessionFactory, asset_id: UUID, token: str, code: str, settings: Settings
) -> Result:
    try:
        async with factory() as session:
            await indexer.fail(session, asset_id, token, code, settings)
            await session.commit()
    except SQLAlchemyError:
        logger.warning("semantic_index.fail_not_recorded", asset_id=str(asset_id), code=code)
    return Result(Outcome.FAILED, code=code)


def _rows(asset_id: UUID, chunks: list[Chunk]) -> list[AssetChunk]:
    return [
        AssetChunk(
            asset_id=asset_id,
            ordinal=chunk.ordinal,
            kind="card" if chunk.locator is None else "text",
            path=chunk.locator.path if chunk.locator else None,
            start_line=chunk.locator.lines[0] if chunk.locator else None,
            end_line=chunk.locator.lines[1] if chunk.locator else None,
            page=chunk.locator.page if chunk.locator else None,
            anchor=chunk.locator.anchor if chunk.locator else None,
            text=chunk.text,
            token_estimate=chunk.tokens,
        )
        for chunk in chunks
    ]


async def _replace(
    factory: SessionFactory,
    asset_id: UUID,
    token: str,
    profile: Profile,
    seen: Signature,
    chunks: list[Chunk],
    vector_of: dict[str, list[float] | str],
) -> Outcome:
    """The one write that ends a run: the chunks, their vectors and the state,
    or nothing. The rows are locked in the order of `indexer.hold`. Every stored
    chunk of the document goes, the vectors kept from unfinished runs with them
    (`partial`), so what is left describes the document as `seen`."""
    async with factory() as session:
        try:
            live = await indexer.hold(session, asset_id, token)
        except ClaimLost:
            # Another process took the document, or a manager switched it off:
            # that outcome stands, this one is dropped.
            return Outcome.LOST
        if live is None:
            return Outcome.GONE
        if live.deleted or live != seen:
            await indexer.release(session, asset_id, token)
            await session.commit()
            return Outcome.GONE if live.deleted else Outcome.STALE
        await session.execute(delete(AssetChunk).where(AssetChunk.asset_id == asset_id))
        rows = _rows(asset_id, chunks)
        session.add_all(rows)
        await session.flush()
        await vectors.store_vectors(
            session,
            [
                (row.id, profile.key, vector_of[chunk.text])
                for row, chunk in zip(rows, chunks, strict=True)
            ],
        )
        await indexer.mark_ready(session, asset_id, token, profile, live)
        await session.commit()
        return Outcome.INDEXED


@dataclass(frozen=True)
class _Prepared:
    """What the write needs: the signature the chunks were cut under, the
    chunks, and a vector for the text of each (`embedded` of them are new)."""

    live: Signature
    chunks: list[Chunk]
    vector_of: dict[str, list[float] | str]
    embedded: int
    truncated: int


def _within_limit(chunks: list[Chunk], limit: int) -> tuple[list[Chunk], int]:
    """The chunks from the start of the document that fit `limit` tokens, and
    how many were left out. The card, which comes first, always stays: a
    document is found by it even when none of its text is embedded."""
    kept: list[Chunk] = []
    used = 0
    for chunk in chunks:
        if kept and used + chunk.tokens > limit:
            break
        kept.append(chunk)
        used += chunk.tokens
    return kept, len(chunks) - len(kept)


async def _until_lost[T](lost: asyncio.Event, call: Awaitable[T]) -> T:
    """`call`, given up the moment the claim is found lost: what it would
    compute is for nobody, and the provider would be sent the rest of the text
    of a document that a manager has switched off."""
    if lost.is_set():
        raise ClaimLost
    task = asyncio.ensure_future(call)
    watch = asyncio.ensure_future(lost.wait())
    try:
        await asyncio.wait({task, watch}, return_when=asyncio.FIRST_COMPLETED)
        if not task.done():
            raise ClaimLost
        return task.result()
    finally:
        for pending in (task, watch):
            pending.cancel()
        await asyncio.gather(task, watch, return_exceptions=True)


async def _keep(
    factory: SessionFactory,
    asset_id: UUID,
    token: str,
    profile: Profile,
    chunks: list[Chunk],
    produced: list[list[float]],
) -> None:
    """Keep the vectors of one answered request (`partial.keep`). A database
    that cannot take them would not take the final write either, so the run
    stops here as a failed write and pays for nothing more."""
    try:
        await partial.keep(factory, asset_id, token, profile, _rows(asset_id, chunks), produced)
    except SQLAlchemyError as exc:
        logger.warning("semantic_index.partial_write_failed", error=type(exc).__name__)
        raise IndexFailure("write_failed") from exc


async def _prepare(
    factory: SessionFactory,
    asset_id: UUID,
    token: str,
    settings: Settings,
    provider: EmbeddingProvider,
    profile: Profile,
    lost: asyncio.Event,
) -> Result | _Prepared:
    """Everything before the write. A `Result` when there is nothing to write."""
    seen = await _read(factory, asset_id, profile)
    if seen is None or seen.live.deleted:
        await _give_back(factory, asset_id, token)
        return Result(Outcome.GONE)
    if seen.current:
        await _settle(factory, asset_id, token)
        return Result(Outcome.UNCHANGED)

    try:
        chunks = await document_chunks(
            seen.asset, settings, summary=seen.summary, search_content=seen.search_content
        )
    except bundle_text.ConversionUnavailable as exc:
        # The converter could not do its work at all (no free place, killed,
        # died): a bundle without its pages would be marked as indexed.
        logger.warning("semantic_index.conversion_unavailable", reason=exc.reason)
        raise IndexFailure("conversion_unavailable") from exc
    except Exception as exc:
        # Storage or a converter; the message may quote the document.
        logger.warning("semantic_index.source_failed", error=type(exc).__name__)
        raise IndexFailure("source_unreadable") from exc

    chunks, cut = _within_limit(chunks, settings.semantic_max_document_tokens)
    if cut:
        # Counts only: the document's text never goes to the log.
        logger.warning(
            "semantic_index.truncated",
            asset_id=str(asset_id),
            kept=len(chunks),
            cut=cut,
            limit=settings.semantic_max_document_tokens,
        )

    texts = list(dict.fromkeys(chunk.text for chunk in chunks))
    async with factory() as session:
        known = await vectors.reusable(session, asset_id, profile.key, texts)
    fresh = [text for text in texts if text not in known]
    vector_of: dict[str, list[float] | str] = dict(known)
    chunk_of: dict[str, Chunk] = {}
    for chunk in chunks:
        chunk_of.setdefault(chunk.text, chunk)
    # One call for each request to the provider, so that what is answered can be
    # kept before the next request is sent.
    for start in range(0, len(fresh), provider.batch_size):
        batch = fresh[start : start + provider.batch_size]
        produced = await _until_lost(lost, provider.embed_documents(batch))
        if len(produced) != len(batch):
            raise EmbeddingError("embedding_bad_response", "the provider answered a wrong count")
        vector_of.update(zip(batch, produced, strict=True))
        if start + provider.batch_size < len(fresh):
            # The vectors of the last request go with the write that follows it.
            await _keep(
                factory, asset_id, token, profile, [chunk_of[text] for text in batch], produced
            )
    return _Prepared(seen.live, chunks, vector_of, embedded=len(fresh), truncated=cut)


async def index_document(
    factory: SessionFactory, asset_id: UUID, settings: Settings, provider: EmbeddingProvider
) -> Result:
    """Bring the index of one document up to date. Never raises for what a
    document or a provider does: the outcome and its code are in the result and
    in the state row."""
    profile = indexer.current_profile(settings)
    token = await _claim(factory, asset_id, settings)
    if token is None:
        return Result(Outcome.SKIPPED)
    try:
        async with indexer.renewed(factory, asset_id, token, settings) as lost:
            prepared = await _prepare(factory, asset_id, token, settings, provider, profile, lost)
        if isinstance(prepared, Result):
            result = prepared
        else:
            try:
                outcome = await _replace(
                    factory,
                    asset_id,
                    token,
                    profile,
                    prepared.live,
                    prepared.chunks,
                    prepared.vector_of,
                )
            except SQLAlchemyError as exc:
                logger.warning("semantic_index.write_failed", error=type(exc).__name__)
                raise IndexFailure("write_failed") from exc
            result = Result(
                outcome,
                chunks=len(prepared.chunks),
                embedded=prepared.embedded,
                truncated=prepared.truncated if outcome is Outcome.INDEXED else 0,
            )
    except ClaimLost:
        # Not ours any more: nothing to give back, nothing to write.
        result = Result(Outcome.LOST)
    except EmbeddingError as exc:
        if exc.code in PAUSE_CODES:
            # At least the configured interval, whatever the provider asked for.
            wait = min(
                max(exc.retry_after or 0.0, float(settings.semantic_pause_seconds)),
                float(settings.semantic_retry_max_seconds),
            )
            await _give_back(factory, asset_id, token, delay=wait)
            result = Result(Outcome.PAUSED, code=exc.code, wait=wait)
        else:
            result = await _fail(factory, asset_id, token, exc.code, settings)
    except IndexFailure as exc:
        result = await _fail(factory, asset_id, token, exc.code, settings)
    except Exception as exc:
        logger.warning("semantic_index.unexpected", error=type(exc).__name__)
        result = await _fail(factory, asset_id, token, "index_failed", settings)
    logger.info(
        "semantic_index.document",
        asset_id=str(asset_id),
        outcome=result.outcome.value,
        code=result.code,
        chunks=result.chunks,
        embedded=result.embedded,
        truncated=result.truncated,
    )
    return result
