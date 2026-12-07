"""The index job under contention (ADR-0036, section 3): two processes on one
document, a process that outlived its claim, an edit while the provider works,
and the promise that the database is not held during the provider call."""

# Fixtures come from `search_index_rig` and are used as parameters.
# ruff: noqa: F811
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select, text

from app.models import AssetIndexState
from app.services.search_index import indexer
from app.services.search_index.pipeline import Outcome
from tests.search_index_rig import (  # noqa: F401
    CHUNKS,
    create_note,
    edit_note,
    note,
    owner,
    rig,
)

# Long enough for a slow machine, short enough to fail a hang quickly.
_WAIT = 15


async def _started(rig) -> None:
    await asyncio.wait_for(rig.provider.entered.wait(), _WAIT)


@pytest.mark.asyncio
async def test_two_processes_on_one_document_leave_a_complete_set(client, owner, rig):
    asset_id = await create_note(client)
    rig.provider.gate = asyncio.Event()
    first = asyncio.create_task(rig.index(asset_id))
    await _started(rig)

    # The second process finds the document held and leaves it alone.
    second = await rig.index(asset_id)
    assert second.outcome is Outcome.SKIPPED
    assert (await rig.state(asset_id)).status == "running"
    assert await rig.chunks(asset_id) == []

    rig.provider.gate.set()
    assert (await asyncio.wait_for(first, _WAIT)).outcome is Outcome.INDEXED

    assert len(await rig.chunks(asset_id)) == CHUNKS
    assert await rig.vector_count(asset_id) == CHUNKS
    assert rig.embedded() == [CHUNKS]
    state = await rig.state(asset_id)
    assert state.status == "ready" and state.lease_token is None


@pytest.mark.asyncio
async def test_process_that_outlived_its_claim_writes_nothing(client, owner, rig):
    asset_id = await create_note(client)
    rig.provider.gate = asyncio.Event()
    old = asyncio.create_task(rig.index(asset_id))
    await _started(rig)
    # The old process is still working, but its lease ran out: another takes the
    # document, and the document has changed in the meantime.
    await rig.sql(
        "UPDATE asset_index_state SET lease_expires_at = now() - interval '1 second' "
        "WHERE asset_id = :id",
        id=asset_id,
    )
    await edit_note(client, asset_id, note(Bravo="Version two of the bravo section, newer."))

    taken = await rig.index(asset_id)
    assert taken.outcome is Outcome.INDEXED
    after_taken = [(c.ordinal, c.text) for c in await rig.chunks(asset_id)]

    rig.provider.gate.set()
    # Its result is for the old text, under a claim that is no longer its own.
    assert (await asyncio.wait_for(old, _WAIT)).outcome is Outcome.LOST

    assert [(c.ordinal, c.text) for c in await rig.chunks(asset_id)] == after_taken
    assert len(after_taken) == CHUNKS and await rig.vector_count(asset_id) == CHUNKS
    assert any("Version two" in chunk_text for _, chunk_text in after_taken)
    state = await rig.state(asset_id)
    assert state.status == "ready" and state.indexed_version == 2 and state.lease_token is None


@pytest.mark.asyncio
async def test_abandoned_claim_is_taken_over_after_its_lease(client, owner, rig):
    asset_id = await create_note(client)
    async with rig.factory() as session:
        assert await indexer.claim(session, asset_id, rig.conf) is not None
        await session.commit()
    # Held under a live lease: not due, and not to be taken.
    assert await rig.due() == []
    assert (await rig.index(asset_id)).outcome is Outcome.SKIPPED

    await rig.sql(
        "UPDATE asset_index_state SET lease_expires_at = now() - interval '1 second'"
        " WHERE asset_id = :id",
        id=asset_id,
    )
    assert await rig.due() == [asset_id]
    assert (await rig.index(asset_id)).outcome is Outcome.INDEXED


@pytest.mark.asyncio
async def test_edit_during_indexing_drops_the_result_and_the_next_run_catches_up(
    client, owner, rig
):
    """The provider call takes as long as it takes, and the document may change
    under it: the write that follows checks the document again."""
    asset_id = await create_note(client)
    rig.provider.gate = asyncio.Event()
    running = asyncio.create_task(rig.index(asset_id))
    await _started(rig)

    # An edit is not held up by the job that is waiting for the provider.
    await asyncio.wait_for(
        edit_note(client, asset_id, note(Delta="The delta text was rewritten.")), _WAIT
    )
    rig.provider.gate.set()
    assert (await asyncio.wait_for(running, _WAIT)).outcome is Outcome.STALE

    assert await rig.chunks(asset_id) == []
    state = await rig.state(asset_id)
    assert state.status == "pending" and state.indexed_version is None and state.lease_token is None
    assert await rig.due() == [asset_id]
    assert (await rig.run()) == {"status": "idle", "indexed": 1}
    assert (await rig.state(asset_id)).indexed_version == 2
    assert any("rewritten" in c.text for c in await rig.chunks(asset_id))


@pytest.mark.asyncio
async def test_no_database_connection_is_held_while_the_provider_works(client, session, owner, rig):
    pool = session.bind.pool
    asset_id = await create_note(client)
    await session.rollback()
    seen: list[int] = []

    async def probe():
        seen.append(pool.checkedout())

    original = rig.provider.embed_documents

    async def watched(texts):
        await probe()
        return await original(texts)

    rig.provider.embed_documents = watched

    async with rig.factory() as db:
        # The probe sees a connection when one is in use.
        await db.execute(text("SELECT 1"))
        await probe()
    assert seen == [1]
    seen.clear()

    assert (await rig.index(asset_id)).outcome is Outcome.INDEXED

    assert seen == [0]


@pytest.mark.asyncio
async def test_job_does_not_hold_a_lock_on_the_document_while_waiting(client, session, owner, rig):
    """A writer takes the row lock of the document for its whole transaction;
    the job must neither wait on it nor hold it against the writer."""
    asset_id = await create_note(client)
    rig.provider.gate = asyncio.Event()
    running = asyncio.create_task(rig.index(asset_id))
    await _started(rig)

    async with rig.factory() as writer:
        await asyncio.wait_for(
            writer.execute(
                text("SELECT id FROM assets WHERE id = :id FOR UPDATE NOWAIT"), {"id": asset_id}
            ),
            _WAIT,
        )
        await writer.rollback()

    rig.provider.gate.set()
    assert (await asyncio.wait_for(running, _WAIT)).outcome is Outcome.INDEXED


@pytest.mark.asyncio
async def test_switching_a_document_off_while_it_is_indexed_wins(client, owner, rig):
    asset_id = await create_note(client)
    rig.provider.gate = asyncio.Event()
    running = asyncio.create_task(rig.index(asset_id))
    await _started(rig)

    async with rig.factory() as db:
        await indexer.disable_document(db, asset_id)
        await db.commit()
    rig.provider.gate.set()

    assert (await asyncio.wait_for(running, _WAIT)).outcome is Outcome.LOST
    assert await rig.chunks(asset_id) == [] and await rig.vector_count(asset_id) == 0
    state = await rig.state(asset_id)
    assert state.status == "disabled" and state.lease_token is None
    assert await rig.due() == []


@pytest.mark.asyncio
async def test_heartbeat_renews_the_claim_while_the_provider_works(client, owner, rig):
    rig.conf = rig.conf.model_copy(update={"semantic_lease_seconds": 1})
    asset_id = await create_note(client)
    rig.provider.gate = asyncio.Event()
    running = asyncio.create_task(rig.index(asset_id))
    await _started(rig)

    async def lease():
        async with rig.factory() as db:
            return await db.scalar(
                select(AssetIndexState.lease_expires_at).where(AssetIndexState.asset_id == asset_id)
            )

    first = await lease()
    for _ in range(100):
        await asyncio.sleep(0.1)
        if await lease() > first:
            break
    assert await lease() > first

    rig.provider.gate.set()
    assert (await asyncio.wait_for(running, _WAIT)).outcome is Outcome.INDEXED
