"""The index state and chunk tables of the semantic search channel (migration
0057): the upgrade and downgrade on a database that already holds documents,
the foreign keys with their indexes, and the cascade when a document or an
account is deleted for good (ADR-0036)."""

from __future__ import annotations

import asyncio
import os
from typing import Any
from uuid import UUID, uuid4

import asyncpg
import pytest
from sqlalchemy import func, select, text

from app.config import get_settings
from app.models import AssetChunk, AssetIndexState
from app.routes.admin_users import delete_user
from app.services import asset_lifecycle
from tests.conftest import mk_admin, mk_asset, mk_user
from tests.test_migration_0036 import _dsn
from tests.test_schema_drift import _alembic, _recreate

TABLES = {"asset_index_state", "asset_chunks"}


# ---------- upgrade and downgrade on a database in use ----------


async def _mk_document(conn: asyncpg.Connection, owner: UUID, kind: str, content: str | None):
    asset_id = uuid4()
    await conn.execute(
        "INSERT INTO assets (id, slug, owner_id, kind, storage_prefix, title, search_content)"
        " VALUES ($1, $2, $3, $4, $5, 'doc', $6)",
        asset_id,
        asset_id.hex[:32],
        owner,
        kind,
        f"assets/{asset_id}",
        content,
    )
    return asset_id


async def _seed_documents(url: str) -> tuple[UUID, list[UUID]]:
    """Documents with text and one without, so `content_hash` is set and NULL."""
    conn = await asyncpg.connect(_dsn(url))
    try:
        owner = uuid4()
        await conn.execute(
            "INSERT INTO users (id, email) VALUES ($1, $2)", owner, f"{owner}@example.com"
        )
        documents = [
            await _mk_document(conn, owner, "md_single", "# Notes\nSome  TEXT"),
            await _mk_document(conn, owner, "html_bundle", None),
            await _mk_document(conn, owner, "md_collection", "# A\n\nbody"),
        ]
        return owner, documents
    finally:
        await conn.close()


async def _assets_snapshot(url: str) -> dict[str, Any]:
    """What the migration must leave alone: the shape of `assets`, its file on
    disk (a rewrite gives it a new one) and its rows (an update gives them a
    new `xmin`)."""
    conn = await asyncpg.connect(_dsn(url))
    try:
        return {
            "columns": [
                tuple(r)
                for r in await conn.fetch(
                    "SELECT column_name, data_type, is_nullable, column_default, is_generated,"
                    " generation_expression FROM information_schema.columns"
                    " WHERE table_schema = 'public' AND table_name = 'assets'"
                    " ORDER BY ordinal_position"
                )
            ],
            "indexes": [
                tuple(r)
                for r in await conn.fetch(
                    "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'assets'"
                    " ORDER BY indexname"
                )
            ],
            "constraints": [
                tuple(r)
                for r in await conn.fetch(
                    "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint"
                    " WHERE conrelid = 'assets'::regclass ORDER BY conname"
                )
            ],
            "file": await conn.fetchval(
                "SELECT relfilenode FROM pg_class WHERE oid = 'assets'::regclass"
            ),
            "rows": [
                tuple(r)
                for r in await conn.fetch(
                    "SELECT id, version, content_hash, xmin::text FROM assets ORDER BY id"
                )
            ],
        }
    finally:
        await conn.close()


async def _tables(conn: asyncpg.Connection) -> set[str]:
    rows = await conn.fetch(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
    )
    return {r["table_name"] for r in rows}


async def _state(conn: asyncpg.Connection, asset_id: UUID, **columns: Any) -> None:
    names = ", ".join(["asset_id", *columns])
    marks = ", ".join(f"${i}" for i in range(1, len(columns) + 2))
    await conn.execute(
        f"INSERT INTO asset_index_state ({names}) VALUES ({marks})", asset_id, *columns.values()
    )


async def _chunk(conn: asyncpg.Connection, asset_id: UUID, ordinal: int, kind: str) -> None:
    await conn.execute(
        "INSERT INTO asset_chunks (asset_id, ordinal, kind, text, token_estimate)"
        " VALUES ($1, $2, $3, 'passage', 2)",
        asset_id,
        ordinal,
        kind,
    )


async def _count(conn: asyncpg.Connection, table: str, asset_id: UUID | None = None) -> int:
    if asset_id is None:
        return await conn.fetchval(f"SELECT count(*) FROM {table}")
    return await conn.fetchval(f"SELECT count(*) FROM {table} WHERE asset_id = $1", asset_id)


async def _check_tables(url: str, owner: UUID, documents: list[UUID]) -> None:
    conn = await asyncpg.connect(_dsn(url))
    try:
        assert await _tables(conn) >= TABLES
        # The job that fills them does not exist yet: nothing is backfilled.
        assert [await _count(conn, t) for t in sorted(TABLES)] == [0, 0]

        first, second, _ = documents
        await _state(conn, first)
        row = await conn.fetchrow(
            "SELECT status, attempts, indexed_version, content_hash, lease_token"
            " FROM asset_index_state WHERE asset_id = $1",
            first,
        )
        assert tuple(row) == ("pending", 0, None, None, None)
        # One state row per document, a status from the set, a document that exists.
        with pytest.raises(asyncpg.UniqueViolationError):
            await _state(conn, first)
        with pytest.raises(asyncpg.CheckViolationError):
            await _state(conn, second, status="stale")
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await _state(conn, uuid4())

        await _chunk(conn, first, 0, "card")
        await _chunk(conn, second, 0, "card")  # another document may reuse an ordinal
        with pytest.raises(asyncpg.UniqueViolationError):
            await _chunk(conn, first, 0, "text")
        with pytest.raises(asyncpg.CheckViolationError):
            await _chunk(conn, first, 1, "title")
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await _chunk(conn, uuid4(), 0, "card")

        # A real DELETE of a document takes its state and chunks along, only those.
        gone = await _mk_document(conn, owner, "md_single", "temporary")
        await _state(conn, gone)
        await _chunk(conn, gone, 0, "card")
        await _chunk(conn, gone, 1, "text")
        await conn.execute("DELETE FROM assets WHERE id = $1", gone)
        assert [await _count(conn, t, gone) for t in sorted(TABLES)] == [0, 0]
        assert [await _count(conn, t) for t in sorted(TABLES)] == [2, 1]
    finally:
        await conn.close()


async def _check_dropped(url: str) -> None:
    conn = await asyncpg.connect(_dsn(url))
    try:
        assert not (await _tables(conn) & TABLES)
    finally:
        await conn.close()


def test_upgrade_adds_the_tables_leaves_assets_alone_and_downgrades():
    base = os.environ["ICS_DATABASE_URL"]
    name = f"ics_mig0057_{os.environ.get('PYTEST_XDIST_WORKER', 'master')}"
    url = base.rsplit("/", 1)[0] + f"/{name}"
    asyncio.run(_recreate(base, name))

    step = _alembic("upgrade", "0056", url=url)
    assert step.returncode == 0, step.stderr
    owner, documents = asyncio.run(_seed_documents(url))
    before = asyncio.run(_assets_snapshot(url))

    step = _alembic("upgrade", "0057", url=url)
    assert step.returncode == 0, step.stderr
    assert asyncio.run(_assets_snapshot(url)) == before
    asyncio.run(_check_tables(url, owner, documents))

    # Downgrading with rows in the tables drops them and touches no document.
    step = _alembic("downgrade", "0056", url=url)
    assert step.returncode == 0, step.stderr
    asyncio.run(_check_dropped(url))
    assert asyncio.run(_assets_snapshot(url)) == before

    # Nothing is left behind that would stop the next upgrade.
    step = _alembic("upgrade", "0057", url=url)
    assert step.returncode == 0, step.stderr
    assert asyncio.run(_assets_snapshot(url)) == before


# ---------- foreign keys and indexes ----------

# The first column of an index serves the lookup of a foreign key; the
# cascade from `assets` scans the child table by it.
FOREIGN_KEYS = """
SELECT c.conrelid::regclass::text AS child, a.attname AS col,
       c.confrelid::regclass::text AS parent, c.confdeltype::text AS on_delete,
       EXISTS (
           SELECT 1 FROM pg_index i
           WHERE i.indrelid = c.conrelid AND i.indisvalid AND i.indkey[0] = c.conkey[1]
       ) AS indexed
FROM pg_constraint c
JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
WHERE c.contype = 'f'
  AND c.conrelid IN ('asset_index_state'::regclass, 'asset_chunks'::regclass)
"""


async def test_every_foreign_key_of_the_index_tables_cascades_and_has_an_index(session):
    rows = (await session.execute(text(FOREIGN_KEYS))).mappings().all()
    assert {(r["child"], r["col"], r["parent"], r["on_delete"]) for r in rows} == {
        ("asset_index_state", "asset_id", "assets", "c"),
        ("asset_chunks", "asset_id", "assets", "c"),
    }
    assert [r["child"] for r in rows if not r["indexed"]] == []


# ---------- deleting documents and accounts ----------


async def _index(session, asset) -> None:
    """A ready state row and two chunks for `asset`."""
    session.add(
        AssetIndexState(
            asset_id=asset.id,
            status="ready",
            model="model-a",
            dimension=768,
            chunker_version=1,
            indexed_version=asset.version,
            card_fingerprint="card",
        )
    )
    session.add_all(
        [
            AssetChunk(asset_id=asset.id, ordinal=0, kind="card", text="Title", token_estimate=2),
            AssetChunk(
                asset_id=asset.id,
                ordinal=1,
                kind="text",
                path="doc.md",
                start_line=1,
                end_line=3,
                anchor="intro",
                text="Body",
                token_estimate=1,
            ),
        ]
    )
    await session.flush()


async def _rows(session, asset_id: UUID) -> tuple[int, int]:
    """How many state rows and chunks `asset_id` has."""
    states = await session.scalar(
        select(func.count())
        .select_from(AssetIndexState)
        .where(AssetIndexState.asset_id == asset_id)
    )
    chunks = await session.scalar(
        select(func.count()).select_from(AssetChunk).where(AssetChunk.asset_id == asset_id)
    )
    return states, chunks


@pytest.mark.usefixtures("fs_storage")
async def test_a_purge_removes_the_state_and_chunks_but_the_trash_keeps_them(session):
    user = await mk_user(session)
    asset = await mk_asset(session, user)
    other = await mk_asset(session, user)
    await _index(session, asset)
    await _index(session, other)
    await session.commit()

    settings = get_settings()
    await asset_lifecycle.move_to_trash(session, settings, user, asset)
    await session.commit()
    # In the trash a document keeps its index: queries filter it out, and a
    # restore needs no new run.
    assert await _rows(session, asset.id) == (1, 2)

    assert await asset_lifecycle.purge(session, settings, [asset.id], actor="test") == 1
    assert await _rows(session, asset.id) == (0, 0)
    assert await _rows(session, other.id) == (1, 2)


@pytest.mark.usefixtures("fs_storage")
async def test_deleting_an_account_removes_the_state_and_chunks_of_its_documents(session):
    admin = await mk_admin(session)
    victim = await mk_user(session)
    bystander = await mk_user(session)
    owned = [await mk_asset(session, victim), await mk_asset(session, victim)]
    kept = await mk_asset(session, bystander)
    for asset in (*owned, kept):
        await _index(session, asset)
    await session.commit()

    out = await delete_user(victim.id, admin, session, get_settings())
    assert out == {"deleted": True, "cascade_assets": 2}
    assert [await _rows(session, a.id) for a in owned] == [(0, 0), (0, 0)]
    assert await _rows(session, kept.id) == (1, 2)
