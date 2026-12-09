"""The semantic channel of a hybrid search at query time (ADR-0036, "Query").

A question is embedded once and the vector is cached, then the nearest chunks
are read from the documents the person may see whose index is current, reduced
to the best chunk of each document, so that one large bundle cannot fill the
list. Who may see a document, the archive, the trash and the filters are the
predicates of the word channel (`search_scope`), evaluated against live rows:
nothing about access is stored in the index. A document is current when its
state row says `ready` for the version, the text, the card and the profile it
has now (the opposite of what the index job calls due), so a document that was
edited since, or is still being indexed, is absent from this channel only and
is never cited from old text.

The scan is exact: a distance for every chunk of the documents in scope.
"""

from __future__ import annotations

import base64
import hashlib
import struct
import unicodedata
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import (
    BigInteger,
    ColumnElement,
    Float,
    Select,
    Text,
    and_,
    cast,
    column,
    func,
    literal,
    literal_column,
    or_,
    select,
    table,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import UserDefinedType

from app.config import Settings
from app.models import Asset, AssetChunk, AssetIndexState, User
from app.services import graph_signals
from app.services.search_index import vectors
from app.services.search_index.indexer import Profile, card_sql, current_profile
from app.services.semantic.base import EmbeddingError, EmbeddingProvider

log = structlog.get_logger("semantic_query")


class HalfVec(UserDefinedType[Any]):
    """The type of the vector column, which the application's metadata does not
    know (the table is made by a command, not a migration)."""

    cache_ok = True

    def get_col_spec(self, **kw: Any) -> str:
        return "halfvec"


EMBEDDINGS = table(
    vectors.TABLE,
    column("chunk_id", BigInteger),
    column("profile", Text),
    column("embedding", HalfVec()),
)


@dataclass(frozen=True)
class Candidate:
    """The best chunk of a document for a question, and how far it is."""

    asset_id: UUID
    kind: str
    version: int
    entry_path: str | None
    distance: float
    chunk_kind: str
    path: str | None
    start_line: int | None
    end_line: int | None
    page: int | None
    anchor: str | None
    text: str
    # What the word channel's ranking multiplies a score by for this document
    # (a superseded one is demoted), so that this channel can do the same.
    weight: float


def is_current(profile: Profile) -> ColumnElement[bool]:
    """The state of a document describes the document as it is now, under this
    profile. `indexer._DUE_FROM` is the same rule from the other side."""
    return and_(
        AssetIndexState.status == "ready",
        AssetIndexState.indexed_version == Asset.version,
        AssetIndexState.content_hash.is_not_distinct_from(Asset.content_hash),
        AssetIndexState.card_fingerprint == literal_column(card_sql(Asset.__tablename__)),
        AssetIndexState.model == profile.model,
        AssetIndexState.dimension == profile.dimension,
        AssetIndexState.chunker_version == profile.chunker_version,
    )


async def table_ready(session: AsyncSession, settings: Settings) -> bool:
    """The vector table exists with the configured dimension (a fresh
    installation, or one that never ran `semantic-init`, has none)."""
    return await vectors.table_dimensions(session) == settings.semantic_dimensions


# ---------- the vector of a question ----------


def _cache_key(settings: Settings, question: str) -> str:
    # Whitespace and Unicode form do not change what is asked. The text itself
    # is never in the key.
    normalized = " ".join(unicodedata.normalize("NFC", question).split())
    digest = hashlib.sha256(normalized.encode()).hexdigest()
    return f"ics:semantic:q:{settings.semantic_model}:{settings.semantic_dimensions}:{digest}"


def _pack(vector: Sequence[float]) -> str:
    return base64.b64encode(struct.pack(f"<{len(vector)}f", *vector)).decode()


def _unpack(packed: str, dimensions: int) -> list[float] | None:
    try:
        raw = base64.b64decode(packed, validate=True)
        if len(raw) != 4 * dimensions:
            return None
        return list(struct.unpack(f"<{dimensions}f", raw))
    except (ValueError, struct.error):
        return None


# A failure that holds for every question (the endpoint is down or answers
# wrongly, refuses the key, or limits the whole account) is remembered for a few
# seconds, so that an outage of the provider costs one slow request and not one
# for every search. A question the provider rejected, and our own budget, are
# not: they say nothing about the next question.
_DOWN_KEY = "ics:semantic:q-down"
_REMEMBERED = frozenset(
    {"embedding_unavailable", "embedding_bad_response", "embedding_auth", "embedding_rate_limited"}
)
_DOWN_SECONDS = 15
_DOWN_MAX_SECONDS = 60


async def _failed_recently(cache: Redis) -> bool:
    try:
        return await cache.get(_DOWN_KEY) is not None
    except RedisError:
        return False


async def _remember_failure(cache: Redis, error: EmbeddingError) -> None:
    wait = _DOWN_SECONDS
    if error.retry_after is not None:
        wait = int(min(max(error.retry_after, 5), _DOWN_MAX_SECONDS))
    try:
        await cache.set(_DOWN_KEY, error.code, ex=wait)
    except RedisError:
        log.warning("semantic_query.cache_unavailable")


async def embed_question(
    provider: EmbeddingProvider,
    cache: Redis,
    settings: Settings,
    question: str,
    *,
    admit: Callable[[], Awaitable[bool]] | None = None,
) -> list[float]:
    """The vector of `question`, from the cache when it holds one. The cache is
    a convenience: a cache that fails is skipped. Only an `EmbeddingError`
    reaches the caller: the provider's, one remembered from a moment ago, or
    `embedding_rate_limited` when `admit`, asked before a call that costs
    something, says the account has asked too often. Nothing of the question is
    logged."""
    key = _cache_key(settings, question)
    ttl = settings.semantic_query_cache_seconds
    if ttl:
        try:
            cached = await cache.get(key)
        except RedisError:
            cached = None
        if cached is not None:
            vector = _unpack(cached, settings.semantic_dimensions)
            if vector is not None:
                return vector
    if await _failed_recently(cache):
        raise EmbeddingError("embedding_unavailable", "the embedding endpoint failed a moment ago")
    if admit is not None and not await admit():
        raise EmbeddingError("embedding_rate_limited", "too many questions from this account")
    try:
        vector = await provider.embed_query(question)
    except EmbeddingError as error:
        if error.code in _REMEMBERED:
            await _remember_failure(cache, error)
        raise
    if ttl:
        try:
            await cache.set(key, _pack(vector), ex=ttl)
        except RedisError:
            log.warning("semantic_query.cache_unavailable")
    return vector


# ---------- the nearest chunks ----------


def _distance(query: Sequence[float]) -> ColumnElement[float]:
    # A vector travels as its text form: asyncpg has no codec for `halfvec`. The
    # cast is a scalar subquery, so it is evaluated once: as a bare expression
    # over a parameter, a generic plan (which a prepared statement gets after a
    # few runs) parses the whole text again for every chunk of the scan.
    literal_vector = cast(cast(literal(vectors.vector_literal(query)), Text), HalfVec())
    return EMBEDDINGS.c.embedding.op("<=>", return_type=Float)(
        select(literal_vector).scalar_subquery()
    )


def _rank(row: Any, penalty: float) -> ColumnElement[float]:
    """What the list is ordered by: the distance of the document's best chunk,
    plus the size correction when one is set. The best of many chunks is nearer
    to any question than the best of few, whatever the document is about, so
    the correction grows with the logarithm of the number of chunks: nothing
    for a document of one chunk, twice the penalty for one of a hundred."""
    distance: ColumnElement[float] = row.c.distance
    if penalty <= 0:
        return distance
    return distance + penalty * func.log10(cast(row.c.chunks, Float))


def nearest_statement(
    user: User,
    query: Sequence[float],
    scope: Sequence[ColumnElement[bool]],
    settings: Settings,
) -> Select[Any]:
    """The statement of `nearest_documents`."""
    profile = current_profile(settings)
    penalty = settings.semantic_size_penalty
    columns: list[ColumnElement[Any]] = [
        AssetChunk.asset_id.label("asset_id"),
        AssetChunk.id.label("chunk_id"),
        Asset.kind.label("kind"),
        Asset.version.label("version"),
        Asset.entry_path.label("entry_path"),
        _distance(query).label("distance"),
    ]
    if penalty > 0:
        # The chunks of the document that are in the index, for `_rank`. Without
        # a penalty the statement is the one it was before the setting existed.
        columns.append(func.count().over(partition_by=AssetChunk.asset_id).label("chunks"))
    scored = (
        select(*columns)
        .select_from(AssetChunk)
        .join(EMBEDDINGS, EMBEDDINGS.c.chunk_id == AssetChunk.id)
        .join(Asset, Asset.id == AssetChunk.asset_id)
        .join(AssetIndexState, AssetIndexState.asset_id == Asset.id)
        # An ordinal below 0 is a vector kept from an unfinished run (`partial`),
        # not a chunk of the indexed version.
        .where(
            EMBEDDINGS.c.profile == profile.key,
            AssetChunk.ordinal >= 0,
            is_current(profile),
            *scope,
        )
        .cte("scored")
    )
    # One row per document first, then the list: otherwise the chunks of one
    # large document would fill it. The text of the few chunks that are kept is
    # read last, so it is not carried through the sort.
    best = (
        select(scored)
        .distinct(scored.c.asset_id)
        .order_by(scored.c.asset_id, scored.c.distance, scored.c.chunk_id)
        .cte("best")
    )
    nearest = select(best)
    # The cap is about the passage, so it reads the raw distance, as the
    # `distance` of the answer does; only the order takes the size into account.
    if settings.semantic_max_distance > 0:
        nearest = nearest.where(best.c.distance <= settings.semantic_max_distance)
    top = (
        nearest.order_by(_rank(best, penalty), best.c.asset_id)
        .limit(settings.semantic_fusion_depth)
        .cte("top")
    )
    return (
        select(
            top.c.asset_id,
            top.c.kind,
            top.c.version,
            top.c.entry_path,
            top.c.distance,
            AssetChunk.kind.label("chunk_kind"),
            AssetChunk.path,
            AssetChunk.start_line,
            AssetChunk.end_line,
            AssetChunk.page,
            AssetChunk.anchor,
            AssetChunk.text,
            graph_signals.rank_factor(user, top.c.asset_id).label("weight"),
        )
        .join_from(top, AssetChunk, AssetChunk.id == top.c.chunk_id)
        .order_by(_rank(top, penalty), top.c.asset_id)
    )


async def nearest_documents(
    session: AsyncSession,
    user: User,
    query: Sequence[float],
    scope: Sequence[ColumnElement[bool]],
    settings: Settings,
) -> list[Candidate]:
    """The documents in `scope` nearest to `query`, nearest first, at most
    `semantic_fusion_depth`, each with its best chunk. A chunk farther than
    `semantic_max_distance` (when set) is no match. With `semantic_size_penalty`
    the order is by the distance corrected for the size of the document
    (`_rank`); the `distance` of a candidate is always the raw one."""
    rows = await session.execute(nearest_statement(user, query, scope, settings))
    return [Candidate(*row) for row in rows.all()]


async def coverage(
    session: AsyncSession, scope: Sequence[ColumnElement[bool]], settings: Settings
) -> tuple[int, int]:
    """`(documents, current)`: how many documents in `scope` the semantic index
    should cover, and how many of them it covers now. A document a manager left
    out of the index is not counted: it is never going to be covered."""
    profile = current_profile(settings)
    row = (
        await session.execute(
            select(
                func.count().label("documents"),
                func.count().filter(is_current(profile)).label("current"),
            )
            .select_from(Asset)
            .outerjoin(AssetIndexState, AssetIndexState.asset_id == Asset.id)
            .where(
                or_(AssetIndexState.status.is_(None), AssetIndexState.status != "disabled"),
                *scope,
            )
        )
    ).one()
    return int(row.documents), int(row.current)
