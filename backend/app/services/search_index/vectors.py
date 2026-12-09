"""The vector table of the semantic index (ADR-0036, section 4).

`pgvector` is optional, so the table is not made by a migration: the command
`python -m app.cli semantic-init` creates it when the feature is switched on,
with the dimension from the configuration, and can be run again at any time.
`CREATE EXTENSION vector` is the database administrator's step (the
application role is not expected to be a superuser); without it this module
says what to do and nothing else in ICS notices.

Vectors are `halfvec` compared by cosine distance (the provider's reduced
vectors are not normalised). `asyncpg` has no codec for the type, so a vector
travels as its text form, cast in the statement.
"""

from __future__ import annotations

import math
from collections.abc import Collection, Sequence
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.models.search_index import COMMAND_TABLES

TABLE = "chunk_embeddings"
assert TABLE in COMMAND_TABLES

# `halfvec` came with pgvector 0.7 and the iterative index scan, which an HNSW
# index filtered by permissions needs, with 0.8.
MIN_VERSION = (0, 8)

_HALFVEC = "CAST(CAST(:{name} AS text) AS halfvec)"


class VectorSetupError(Exception):
    """The vector table cannot be set up. `code` is stable; the message says
    what the administrator or the operator has to do."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


async def extension_version(db: AsyncConnection | AsyncSession) -> str | None:
    """The installed version of the `vector` extension, None when absent."""
    result = await db.execute(text("SELECT extversion FROM pg_extension WHERE extname = 'vector'"))
    return result.scalar_one_or_none()


async def table_dimensions(db: AsyncConnection | AsyncSession) -> int | None:
    """The dimension of the vector column, None when there is no such column."""
    result = await db.execute(
        text(
            "SELECT atttypmod FROM pg_attribute "
            "WHERE attrelid = to_regclass(:table) AND attname = 'embedding' AND NOT attisdropped"
        ),
        {"table": TABLE},
    )
    return result.scalar_one_or_none()


def _at_least(version: str, minimum: tuple[int, int]) -> bool:
    major, minor, *_ = (int(part) for part in [*version.split("."), "0"])
    return (major, minor) >= minimum


async def ensure_vector_table(
    db: AsyncConnection | AsyncSession, dimensions: int, *, recreate: bool = False
) -> str:
    """Make the vector table exist with `dimensions` dimensions; idempotent.
    Returns `created`, `unchanged` or `recreated`. A table with another
    dimension, or one that lost its vector column, is left alone unless
    `recreate`: a new dimension means new vectors, so the table is dropped and
    the index job computes them again. The caller commits."""
    version = await extension_version(db)
    if version is None:
        raise VectorSetupError(
            "extension_missing",
            "The pgvector extension is not installed in this database. A database "
            "administrator has to run `CREATE EXTENSION vector;` as a superuser in the "
            "ICS database (pgvector 0.8 or newer), then run this command again. The "
            "application role cannot create it.",
        )
    if not _at_least(version, MIN_VERSION):
        raise VectorSetupError(
            "extension_too_old",
            f"pgvector {version} is installed and 0.8 or newer is required (halfvec and "
            "iterative index scans). Ask the database administrator to install a newer "
            "package and run `ALTER EXTENSION vector UPDATE;`.",
        )
    if (await db.execute(text("SELECT to_regclass('asset_chunks')"))).scalar() is None:
        raise VectorSetupError(
            "migrations_missing",
            "The tables of the index are missing: run the database migrations first "
            "(`alembic upgrade head`).",
        )
    if not 1 <= dimensions <= 16000:
        raise VectorSetupError("bad_dimensions", f"{dimensions} dimensions is not supported.")

    have = await table_dimensions(db)
    if have == dimensions:
        return "unchanged"
    exists = (await db.execute(text("SELECT to_regclass(:table)"), {"table": TABLE})).scalar()
    if exists is not None:
        if not recreate:
            if have is None:
                raise VectorSetupError(
                    "table_incomplete",
                    f"The table {TABLE} exists without its vector column, which is what is "
                    "left when the extension was dropped with CASCADE. Run this command with "
                    "--recreate, which drops the table; the indexing job computes the "
                    "vectors again.",
                )
            raise VectorSetupError(
                "dimension_changed",
                f"The vector table holds {have} dimensions but the configuration asks for "
                f"{dimensions}. A new dimension means new vectors: run this command with "
                "--recreate, which drops the table; the indexing job computes the vectors "
                "again.",
            )
        await db.execute(text(f"DROP TABLE {TABLE}"))
    # `dimensions` is an int checked above, and DDL takes no bind parameters.
    await db.execute(
        text(
            f"CREATE TABLE {TABLE} ("
            "chunk_id bigint PRIMARY KEY REFERENCES asset_chunks (id) ON DELETE CASCADE, "
            "profile text NOT NULL, "
            f"embedding halfvec({dimensions}) NOT NULL)"
        )
    )
    return "recreated" if exists is not None else "created"


def vector_literal(values: Sequence[float]) -> str:
    """A vector in the text form that `halfvec` reads: `[0.1,0.2]`."""
    if not values:
        raise ValueError("a vector needs at least one component")
    if not all(math.isfinite(v) for v in values):
        raise ValueError("a vector cannot hold NaN or infinity")
    return "[" + ",".join(repr(float(v)) for v in values) + "]"


async def store_vectors(
    session: AsyncSession, rows: Sequence[tuple[int, str, Sequence[float] | str]]
) -> None:
    """Insert `(chunk_id, profile, vector)` rows; a vector is its components or
    its text form as the database printed it (a stored vector reused as it is).
    The chunks are new: the index job replaces all chunks of a document, or
    keeps new ones beside them while a run is unfinished (`partial`), and their
    vectors go with them by cascade, so there is no upsert."""
    if not rows:
        return
    await session.execute(
        text(
            f"INSERT INTO {TABLE} (chunk_id, profile, embedding) "
            f"VALUES (:chunk_id, :profile, {_HALFVEC.format(name='embedding')})"
        ),
        [
            {
                "chunk_id": chunk_id,
                "profile": profile,
                "embedding": vector if isinstance(vector, str) else vector_literal(vector),
            }
            for chunk_id, profile, vector in rows
        ],
    )


async def reusable(
    session: AsyncSession, asset_id: UUID, profile: str, texts: Collection[str]
) -> dict[str, str]:
    """Vectors the document already has, for the chunk texts among `texts`:
    `{text: vector}` with the vector in its text form, ready for `store_vectors`.
    A text embeds the same however often it is asked for, so an edit pays only
    for the chunks that changed, and a run that follows an unfinished one only
    for what that one was not answered (its vectors are stored chunks too:
    `partial`). Only vectors of `profile` count."""
    stored = await session.execute(
        text(
            f"SELECT c.id, c.text FROM asset_chunks c JOIN {TABLE} e ON e.chunk_id = c.id "
            "WHERE c.asset_id = :asset_id AND e.profile = :profile ORDER BY c.ordinal"
        ),
        {"asset_id": asset_id, "profile": profile},
    )
    wanted = set(texts)
    by_text: dict[str, int] = {}
    for chunk_id, chunk_text in stored:
        if chunk_text in wanted:
            by_text.setdefault(chunk_text, chunk_id)
    if not by_text:
        return {}
    rows = await session.execute(
        text(f"SELECT chunk_id, embedding::text FROM {TABLE} WHERE chunk_id = ANY(:ids)"),
        {"ids": list(by_text.values())},
    )
    vector_of = {chunk_id: vector for chunk_id, vector in rows}
    return {chunk_text: vector_of[chunk_id] for chunk_text, chunk_id in by_text.items()}


async def nearest(
    session: AsyncSession, query: Sequence[float], *, profile: str, limit: int
) -> list[tuple[int, float]]:
    """The `limit` chunks of `profile` nearest to `query` by cosine distance,
    nearest first, as `(chunk_id, distance)`. An exact scan: no index yet."""
    # The vector is cast in a subquery, so that it is parsed once and not for
    # every row when the statement runs under a generic plan.
    result = await session.execute(
        text(
            f"SELECT chunk_id, embedding <=> (SELECT {_HALFVEC.format(name='query')}) AS distance "
            f"FROM {TABLE} WHERE profile = :profile ORDER BY distance, chunk_id LIMIT :limit"
        ),
        {"query": vector_literal(query), "profile": profile, "limit": limit},
    )
    return [(row.chunk_id, float(row.distance)) for row in result]


async def fetch_vector(session: AsyncSession, chunk_id: int) -> list[float] | None:
    """The stored vector of a chunk (halfvec precision), None when it has none."""
    text_form = (
        await session.execute(
            text(f"SELECT embedding::text FROM {TABLE} WHERE chunk_id = :chunk_id"),
            {"chunk_id": chunk_id},
        )
    ).scalar_one_or_none()
    return None if text_form is None else [float(part) for part in text_form.strip("[]").split(",")]
