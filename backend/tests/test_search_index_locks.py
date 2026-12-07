"""The index job and the row locks of the document (ADR-0036, section 3): it
waits for no writer while it reads and embeds, and a writer of a new version
never waits for it longer than a lock timeout, even when the state row is held
by someone else."""

# Fixtures come from `search_index_rig` and are used as parameters.
# ruff: noqa: F811
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.services.search_index import pipeline
from app.services.search_index.pipeline import Outcome
from tests.search_index_rig import (  # noqa: F401
    create_note,
    owner,
    rig,
)

_WAIT = 20
_DOCUMENT_LOCK = "SELECT id FROM assets WHERE id = :id FOR UPDATE NOWAIT"


async def _started(rig) -> None:
    await asyncio.wait_for(rig.provider.entered.wait(), _WAIT)


async def _document_is_locked(rig, asset_id) -> bool:
    """Whether a writer of a new version (a `FOR UPDATE` lock) would have to wait."""
    async with rig.factory() as db:
        try:
            await db.execute(text(_DOCUMENT_LOCK), {"id": asset_id})
        except DBAPIError:
            return True
        finally:
            await db.rollback()
    return False


@pytest.mark.asyncio
async def test_job_waits_for_no_writer_until_it_writes(client, owner, rig):
    asset_id = await create_note(client)
    await rig.index(asset_id)
    # The title changes, so there is work, and then a writer takes the row for a while.
    await rig.sql(
        "UPDATE assets SET title = 'Renamed while a writer holds the row' WHERE id = :id",
        id=asset_id,
    )
    rig.provider.gate = asyncio.Event()
    rig.provider.started = 0
    writer = rig.factory()
    session = await writer.__aenter__()
    try:
        await session.execute(
            text("SELECT id FROM assets WHERE id = :id FOR UPDATE"), {"id": asset_id}
        )

        running = asyncio.create_task(rig.index(asset_id))
        # The job reads, cuts and calls the provider while the writer still holds the row.
        await _started(rig)
        rig.provider.gate.set()
        await asyncio.sleep(0.5)
        # Its write has to wait for the writer, which was first: it is not done.
        assert not running.done()
    finally:
        await session.rollback()
        await writer.__aexit__(None, None, None)
    result = await asyncio.wait_for(running, _WAIT)
    assert result.outcome is Outcome.INDEXED


@pytest.mark.asyncio
async def test_writer_never_waits_for_the_job_longer_than_a_lock_timeout(
    client, owner, rig, monkeypatch
):
    monkeypatch.setattr(pipeline, "_WRITE_LOCK_TIMEOUT_SQL", "SET LOCAL lock_timeout = '1s'")
    asset_id = await create_note(client)
    rig.provider.gate = asyncio.Event()
    running = asyncio.create_task(rig.index(asset_id))
    await _started(rig)
    # Someone else holds the state row of the document (the claim is the job's, the row lock is not).
    holder = rig.factory()
    session = await holder.__aenter__()
    saw_it_locked = False
    try:
        await session.execute(
            text("SELECT asset_id FROM asset_index_state WHERE asset_id = :id FOR UPDATE"),
            {"id": asset_id},
        )
        rig.provider.gate.set()
        for _ in range(300):
            await asyncio.sleep(0.02)
            if await _document_is_locked(rig, asset_id):
                # The job holds the document row, waiting for the state row.
                saw_it_locked = True
            elif saw_it_locked:
                break
    finally:
        # The job records its failure under the state row, so it is given back.
        await session.rollback()
        await holder.__aexit__(None, None, None)
    result = await asyncio.wait_for(running, _WAIT)

    # It waited, and then gave the document row back: a writer is free again.
    assert saw_it_locked and not await _document_is_locked(rig, asset_id)
    assert (result.outcome, result.code) == (Outcome.FAILED, "write_failed")
    assert await rig.chunks(asset_id) == []
