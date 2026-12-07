"""The vector table of the semantic index (ADR-0036, section 4).

`pgvector` is optional: the table is made by a command, not a migration, and
a database without the extension must keep working. The test server is a
pgvector image; the extension is made and dropped per test (`pgvector`
fixture), so the other tests run on a database without it.
"""

from __future__ import annotations

import os

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app import cli
from app.config import get_settings
from app.models import AssetChunk
from app.services.search_index import vectors
from app.services.search_index.vectors import VectorSetupError
from tests.conftest import mk_asset, mk_user
from tests.test_pg_image import _server
from tests.test_schema_drift import _alembic, _recreate

DIMENSIONS = get_settings().semantic_dimensions
PROFILE = "model:768:1"


def _axis(index: int, dims: int = DIMENSIONS) -> list[float]:
    """The unit vector along one axis."""
    vector = [0.0] * dims
    vector[index] = 1.0
    return vector


async def _chunks(session, count: int) -> list[int]:
    """The ids of `count` chunks of a new document."""
    user = await mk_user(session)
    asset = await mk_asset(session, user, kind="md_single", entry_path="doc.md")
    await session.commit()
    rows = [
        AssetChunk(asset_id=asset.id, ordinal=n, kind="text", text=f"chunk {n}", token_estimate=3)
        for n in range(count)
    ]
    session.add_all(rows)
    await session.commit()
    return [row.id for row in rows]


# ---------- the command: idempotent, and for a role that did not make the extension ----------


@pytest.mark.asyncio
async def test_command_is_idempotent_for_a_role_that_did_not_make_the_extension():
    """Production: an administrator creates the extension once and the
    application role, no superuser, makes the table and uses it."""
    worker = os.environ.get("PYTEST_XDIST_WORKER", "master")
    database, role = f"ics_vecs_{worker}", f"ics_vecs_owner_{worker}"
    server = _server()
    admin = await asyncpg.connect(**server, database="postgres")
    if not await admin.fetchval("SELECT rolsuper FROM pg_roles WHERE rolname = current_user"):
        await admin.close()
        pytest.skip("the test role is no superuser, so it cannot play the administrator")

    async def drop() -> None:
        await admin.execute(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
        await admin.execute(f'DROP ROLE IF EXISTS "{role}"')

    engine = None
    try:
        await drop()
        await admin.execute(f"CREATE ROLE \"{role}\" LOGIN NOSUPERUSER PASSWORD 'owner'")
        await admin.execute(f'CREATE DATABASE "{database}" OWNER "{role}"')
        as_admin = await asyncpg.connect(**server, database=database)
        try:
            await as_admin.execute("CREATE EXTENSION vector")
        finally:
            await as_admin.close()

        url = f"postgresql+asyncpg://{role}:owner@{server['host']}:{server['port']}/{database}"
        engine = create_async_engine(url, poolclass=NullPool)
        async with engine.begin() as conn:
            # The migrations make the real table; this one is enough for the key.
            await conn.execute(text("CREATE TABLE asset_chunks (id bigint PRIMARY KEY)"))
        outcomes = []
        for _ in range(2):
            async with engine.begin() as conn:
                outcomes.append(await vectors.ensure_vector_table(conn, DIMENSIONS))
        assert outcomes == ["created", "unchanged"]

        async with engine.begin() as conn:
            assert await vectors.table_dimensions(conn) == DIMENSIONS
            await conn.execute(text("INSERT INTO asset_chunks VALUES (1)"))
            await conn.execute(
                text(
                    f"INSERT INTO {vectors.TABLE} VALUES (1, 'p', CAST(CAST(:v AS text) AS halfvec))"
                ),
                {"v": vectors.vector_literal(_axis(0))},
            )
            await conn.execute(text("DELETE FROM asset_chunks WHERE id = 1"))
            left = await conn.scalar(text(f"SELECT count(*) FROM {vectors.TABLE}"))
        # The vector goes with its chunk.
        assert left == 0
    finally:
        if engine is not None:
            await engine.dispose()
        await drop()
        await admin.close()


@pytest.mark.asyncio
async def test_command_creates_the_table_once_and_reports_it(session, pgvector, capsys):
    assert await cli.semantic_init(False, session.bind) == 0
    assert await cli.semantic_init(False, session.bind) == 0

    out = capsys.readouterr().out
    assert f"{vectors.TABLE}: created ({DIMENSIONS} dimensions)" in out
    assert f"{vectors.TABLE}: unchanged ({DIMENSIONS} dimensions)" in out


@pytest.mark.asyncio
async def test_new_dimension_needs_an_explicit_recreate(session, vector_store, monkeypatch, capsys):
    with pytest.raises(VectorSetupError) as refused:
        await vectors.ensure_vector_table(session, 1024)
    assert refused.value.code == "dimension_changed"
    assert "--recreate" in str(refused.value)
    assert await vectors.table_dimensions(session) == DIMENSIONS

    assert await vectors.ensure_vector_table(session, 1024, recreate=True) == "recreated"
    assert await vectors.table_dimensions(session) == 1024

    # The command reads the dimension from the configuration the same way.
    await session.commit()
    monkeypatch.setattr(get_settings(), "semantic_dimensions", 1024)
    assert await cli.semantic_init(False, session.bind) == 0
    assert "unchanged (1024 dimensions)" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_table_left_without_its_vector_column_asks_for_a_recreate(session, vector_store):
    """Dropping the extension with CASCADE takes the column and leaves the table."""
    await session.commit()
    engine = create_async_engine(
        get_settings().database_url, poolclass=NullPool, isolation_level="AUTOCOMMIT"
    )
    try:
        async with engine.connect() as conn:
            await conn.execute(text("DROP EXTENSION vector CASCADE"))
            await conn.execute(text("CREATE EXTENSION vector"))
    finally:
        await engine.dispose()
    assert await vectors.table_dimensions(session) is None

    with pytest.raises(VectorSetupError) as refused:
        await vectors.ensure_vector_table(session, DIMENSIONS)
    assert refused.value.code == "table_incomplete"
    assert "--recreate" in str(refused.value)
    assert await vectors.ensure_vector_table(session, DIMENSIONS, recreate=True) == "recreated"
    assert await vectors.table_dimensions(session) == DIMENSIONS


# ---------- no extension: the backend starts, the command says what to do ----------


@pytest.mark.asyncio
async def test_backend_starts_and_answers_without_the_extension(client, session):
    assert await vectors.extension_version(session) is None

    assert (await client.get("/healthz")).status_code == 200
    assert (await client.get("/readyz")).status_code == 200


@pytest.mark.asyncio
async def test_missing_extension_tells_the_administrator_what_to_do(session, capsys):
    assert await vectors.extension_version(session) is None

    with pytest.raises(VectorSetupError) as refused:
        await vectors.ensure_vector_table(session, DIMENSIONS)
    assert refused.value.code == "extension_missing"
    assert "CREATE EXTENSION vector" in str(refused.value)

    assert await cli.semantic_init(False, session.bind) == 1
    captured = capsys.readouterr()
    assert "CREATE EXTENSION vector" in captured.err
    assert captured.out == ""


@pytest.mark.asyncio
async def test_extension_too_old_names_its_version(session, monkeypatch):
    async def old(_db):
        return "0.7.4"

    monkeypatch.setattr(vectors, "extension_version", old)

    with pytest.raises(VectorSetupError) as refused:
        await vectors.ensure_vector_table(session, DIMENSIONS)
    assert refused.value.code == "extension_too_old"
    assert "0.7.4" in str(refused.value)


# ---------- the schema comparison leaves the table alone ----------


@pytest.mark.asyncio
async def test_alembic_check_ignores_the_vector_table():
    """The table is made by a command, so it is in no migration and no model:
    the next autogenerated revision must not drop it."""
    base = os.environ["ICS_DATABASE_URL"]
    name = f"ics_vecdrift_{os.environ.get('PYTEST_XDIST_WORKER', 'master')}"
    url = base.rsplit("/", 1)[0] + f"/{name}"
    await _recreate(base, name)
    try:
        upgrade = _alembic("upgrade", "head", url=url)
        assert upgrade.returncode == 0, upgrade.stderr
        server = _server()
        as_admin = await asyncpg.connect(**server, database=name)
        try:
            await as_admin.execute("CREATE EXTENSION vector")
        finally:
            await as_admin.close()
        engine = create_async_engine(url, poolclass=NullPool)
        try:
            async with engine.begin() as conn:
                assert await vectors.ensure_vector_table(conn, DIMENSIONS) == "created"
        finally:
            await engine.dispose()

        check = _alembic("check", url=url)

        assert check.returncode == 0, check.stdout + check.stderr
    finally:
        admin = await asyncpg.connect(**_server(), database="postgres")
        try:
            await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        finally:
            await admin.close()


# ---------- vectors: write, read, order by cosine distance ----------


@pytest.mark.asyncio
async def test_vector_is_stored_read_back_and_found_by_cosine_distance(session, vector_store):
    first, second, between = await _chunks(session, 3)
    rows = [
        (first, PROFILE, _axis(0)),
        (second, PROFILE, _axis(1)),
        # Half way between the two axes, and not of unit length: the provider's
        # reduced vectors are not normalised, so the order must not depend on it.
        (between, PROFILE, [3.0 if i < 2 else 0.0 for i in range(DIMENSIONS)]),
    ]

    await vectors.store_vectors(session, rows)
    await session.commit()

    stored = await vectors.fetch_vector(session, first)
    assert stored is not None and len(stored) == DIMENSIONS
    assert stored[0] == pytest.approx(1.0, abs=1e-3) and stored[1] == pytest.approx(0.0, abs=1e-3)
    # A query much nearer the first axis: first, then the one between, then second.
    query = [0.0] * DIMENSIONS
    query[0], query[1] = 0.9, 0.1
    found = await vectors.nearest(session, query, profile=PROFILE, limit=3)
    assert [chunk for chunk, _ in found] == [first, between, second]
    distances = [distance for _, distance in found]
    assert distances == sorted(distances)
    assert distances[0] < 0.01 and distances[2] > 0.5
    # Direction decides, not length: the long vector between the axes is as near
    # as its unit twin.
    twin = await vectors.nearest(
        session, [1.0, 1.0] + [0.0] * (DIMENSIONS - 2), profile=PROFILE, limit=1
    )
    assert twin[0][0] == between and twin[0][1] < 0.01


@pytest.mark.asyncio
async def test_other_profile_and_limit_are_respected(session, vector_store):
    mine, other = await _chunks(session, 2)
    await vectors.store_vectors(
        session, [(mine, PROFILE, _axis(5)), (other, "another:768:1", _axis(5))]
    )
    await session.commit()

    found = await vectors.nearest(session, _axis(5), profile=PROFILE, limit=10)
    assert [chunk for chunk, _ in found] == [mine]
    assert await vectors.nearest(session, _axis(5), profile="none", limit=10) == []
    assert await vectors.fetch_vector(session, other) is not None
    assert await vectors.fetch_vector(session, 10**9) is None


@pytest.mark.asyncio
async def test_deleting_a_document_removes_its_vectors(session, vector_store):
    (chunk,) = await _chunks(session, 1)
    await vectors.store_vectors(session, [(chunk, PROFILE, _axis(0))])
    await session.commit()

    await session.execute(text("DELETE FROM asset_chunks WHERE id = :id"), {"id": chunk})
    await session.commit()

    assert await vectors.fetch_vector(session, chunk) is None


@pytest.mark.parametrize(
    "bad", [[], [0.5, float("nan")], [float("inf"), 0.0]], ids=["empty", "nan", "infinity"]
)
def test_vector_literal_refuses_what_halfvec_cannot_hold(bad):
    with pytest.raises(ValueError):
        vectors.vector_literal(bad)


def test_vector_literal_is_the_text_form_halfvec_reads():
    assert vectors.vector_literal([0.5, 1, -2.25]) == "[0.5,1.0,-2.25]"
