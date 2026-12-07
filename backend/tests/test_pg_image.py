"""PostgreSQL image of the tests and the local stacks (ADR-0036, section 4).

Semantic search keeps its vectors in `pgvector`. The extension is optional
in production, but every test database must be able to have it, so the test
scripts, the local compose files and CI run one image that carries it.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from urllib.parse import urlparse

import asyncpg
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
_DEFAULT = re.compile(r"\$\{ICS_TEST_PG_IMAGE:-([^}]+)\}")
# Files that start PostgreSQL themselves and so carry the default image.
_WITH_DEFAULT = (
    "scripts/test-backend.sh",
    "compose.dev.yaml",
    "compose.microapps.local.yaml",
)


def _workflow() -> dict:
    return yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))


def test_tests_ci_and_local_stacks_run_one_postgres_image():
    jobs = _workflow()["jobs"]
    images = {job: jobs[job]["services"]["postgres"]["image"] for job in ("backend", "e2e")}
    image = images["backend"]

    assert image.startswith("pgvector/pgvector:") and "-pg18" in image
    assert images["e2e"] == image
    for path in _WITH_DEFAULT:
        text = (ROOT / path).read_text(encoding="utf-8")
        assert _DEFAULT.findall(text) == [image], path
        assert "postgres:18" not in text, path


def _server() -> dict:
    """Connection settings of the test server, without the database."""
    url = urlparse(os.environ["ICS_DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://"))
    return {"host": url.hostname, "port": url.port or 5432, "user": url.username} | {
        "password": url.password
    }


@pytest.mark.asyncio
async def test_test_server_offers_pgvector_with_halfvec_and_iterative_scan():
    """`halfvec` came with 0.7 and the iterative index scan with 0.8."""
    conn = await asyncpg.connect(**_server(), database="postgres")
    try:
        version = await conn.fetchval(
            "SELECT default_version FROM pg_available_extensions WHERE name = 'vector'"
        )
    finally:
        await conn.close()

    assert version is not None, "the PostgreSQL test image has no pgvector"
    assert tuple(int(part) for part in version.split(".")[:2]) >= (0, 8)


@pytest.mark.asyncio
async def test_app_role_uses_the_extension_an_administrator_created():
    """Production: the database belongs to a role that is no superuser, and
    an administrator creates the extension once. The owner cannot create it,
    and afterwards stores vectors, indexes them and searches by distance."""
    admin = await asyncpg.connect(**_server(), database="postgres")
    if not await admin.fetchval("SELECT rolsuper FROM pg_roles WHERE rolname = current_user"):
        await admin.close()
        pytest.skip("the test role is no superuser, so it cannot play the administrator")
    worker = os.environ.get("PYTEST_XDIST_WORKER", "master")
    database, role = f"ics_vector_test_{worker}", f"ics_vector_owner_{worker}"
    owner = _server() | {"user": role, "password": "owner", "database": database}

    async def drop() -> None:
        await admin.execute(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
        await admin.execute(f'DROP ROLE IF EXISTS "{role}"')

    try:
        await drop()
        await admin.execute(f"CREATE ROLE \"{role}\" LOGIN NOSUPERUSER PASSWORD 'owner'")
        await admin.execute(f'CREATE DATABASE "{database}" OWNER "{role}"')

        conn = await asyncpg.connect(**owner)
        try:
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.execute("CREATE EXTENSION vector")
        finally:
            await conn.close()

        as_admin = await asyncpg.connect(**_server(), database=database)
        try:
            await as_admin.execute("CREATE EXTENSION vector")
        finally:
            await as_admin.close()

        conn = await asyncpg.connect(**owner)
        try:
            await conn.execute("CREATE TABLE chunk (id int PRIMARY KEY, embedding halfvec(3))")
            await conn.execute("CREATE INDEX ON chunk USING hnsw (embedding halfvec_cosine_ops)")
            await conn.execute("INSERT INTO chunk VALUES (1, '[1,0,0]'), (2, '[0,1,0]')")
            nearest = await conn.fetchval(
                "SELECT id FROM chunk ORDER BY embedding <=> '[0.1,0.9,0]'::halfvec LIMIT 1"
            )
        finally:
            await conn.close()
        assert nearest == 2
    finally:
        await drop()
        await admin.close()
