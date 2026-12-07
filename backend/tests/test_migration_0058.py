"""Migration 0058 drops the trigram index on the search text; its downgrade
rebuilds the index as 0006 made it, and the title index is left alone."""

import asyncio
import os

import asyncpg

from tests.test_migration_0036 import _dsn
from tests.test_schema_drift import _alembic, _recreate

TEXT_INDEX = "ix_assets_search_content_trgm"
TITLE_INDEX = "ix_assets_title_lower_trgm"


async def definitions(url: str) -> dict[str, str]:
    conn = await asyncpg.connect(_dsn(url))
    try:
        rows = await conn.fetch(
            "SELECT indexname, indexdef FROM pg_indexes WHERE indexname = ANY($1::text[])",
            [TEXT_INDEX, TITLE_INDEX],
        )
        return {r["indexname"]: r["indexdef"] for r in rows}
    finally:
        await conn.close()


def test_trigram_index_on_the_search_text_goes_and_comes_back():
    base = os.environ["ICS_DATABASE_URL"]
    name = f"ics_mig0058_{os.environ.get('PYTEST_XDIST_WORKER', 'master')}"
    url = base.rsplit("/", 1)[0] + f"/{name}"
    asyncio.run(_recreate(base, name))

    step = _alembic("upgrade", "0057", url=url)
    assert step.returncode == 0, step.stderr
    before = asyncio.run(definitions(url))
    assert set(before) == {TEXT_INDEX, TITLE_INDEX}
    assert "gin_trgm_ops" in before[TEXT_INDEX]
    assert "deleted_at IS NULL" in before[TEXT_INDEX]

    step = _alembic("upgrade", "0058", url=url)
    assert step.returncode == 0, step.stderr
    after = asyncio.run(definitions(url))
    assert set(after) == {TITLE_INDEX}
    assert after[TITLE_INDEX] == before[TITLE_INDEX]

    # Down again: the very index 0006 made, so a rollback loses nothing.
    step = _alembic("downgrade", "0057", url=url)
    assert step.returncode == 0, step.stderr
    assert asyncio.run(definitions(url)) == before

    step = _alembic("upgrade", "head", url=url)
    assert step.returncode == 0, step.stderr
    assert set(asyncio.run(definitions(url))) == {TITLE_INDEX}
