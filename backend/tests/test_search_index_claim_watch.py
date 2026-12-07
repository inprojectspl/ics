"""A job that loses its claim stops (ADR-0036, section 3): a manager who switches
a document off does not want the rest of its text sent to the provider, and a
process that was taken over has no use for what it computes. A beat that fails
does not end the watch."""

# Fixtures come from `search_index_rig` and are used as parameters.
# ruff: noqa: F811
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from app.models import AssetIndexState
from app.services.search_index import indexer
from app.services.search_index.pipeline import Outcome
from tests.search_index_rig import (  # noqa: F401
    CHUNKS,
    create_note,
    owner,
    rig,
    semantic_conf,
)

# The watch looks about every second with this lease, so a few seconds is plenty.
_WAIT = 20


async def _started(rig) -> None:
    await asyncio.wait_for(rig.provider.entered.wait(), _WAIT)


@pytest.mark.asyncio
async def test_switching_a_document_off_stops_the_call_to_the_provider(client, owner, rig):
    rig.conf = semantic_conf(semantic_lease_seconds=3)
    asset_id = await create_note(client)
    rig.provider.gate = asyncio.Event()  # never set: only losing the claim ends the call
    running = asyncio.create_task(rig.index(asset_id))
    await _started(rig)

    async with rig.factory() as db:
        await indexer.disable_document(db, asset_id)
        await db.commit()

    result = await asyncio.wait_for(running, _WAIT)
    assert result.outcome is Outcome.LOST
    assert rig.provider.cancelled
    assert await rig.chunks(asset_id) == [] and await rig.vector_count(asset_id) == 0
    assert (await rig.state(asset_id)).status == "disabled"


@pytest.mark.asyncio
async def test_a_process_taken_over_stops_its_call(client, owner, rig):
    rig.conf = semantic_conf(semantic_lease_seconds=3)
    asset_id = await create_note(client)
    rig.provider.gate = asyncio.Event()
    running = asyncio.create_task(rig.index(asset_id))
    await _started(rig)
    await rig.sql(
        "UPDATE asset_index_state SET lease_expires_at = now() - interval '1 second'"
        " WHERE asset_id = :id",
        id=asset_id,
    )
    async with rig.factory() as db:
        assert await indexer.claim(db, asset_id, rig.conf) is not None
        await db.commit()

    assert (await asyncio.wait_for(running, _WAIT)).outcome is Outcome.LOST
    assert rig.provider.cancelled


@pytest.mark.asyncio
async def test_reindex_request_stops_the_call_too(client, owner, rig):
    rig.conf = semantic_conf(semantic_lease_seconds=3)
    asset_id = await create_note(client)
    rig.provider.gate = asyncio.Event()
    running = asyncio.create_task(rig.index(asset_id))
    await _started(rig)

    async with rig.factory() as db:
        await indexer.request_reindex(db, [asset_id])
        await db.commit()

    assert (await asyncio.wait_for(running, _WAIT)).outcome is Outcome.LOST
    assert rig.provider.cancelled


class _FlakyFactory:
    """The session factory, whose next call fails once when told to: a dropped
    connection at the moment of a heartbeat."""

    def __init__(self, inner):
        self.inner = inner
        self.fail_next = False

    def __call__(self):
        if self.fail_next:
            self.fail_next = False
            raise OperationalError("UPDATE", {}, Exception("connection dropped"))
        return self.inner()


@pytest.mark.asyncio
async def test_a_failed_heartbeat_does_not_end_the_watch(client, owner, rig):
    rig.conf = semantic_conf(semantic_lease_seconds=3)
    flaky = _FlakyFactory(rig.factory)
    rig.factory = flaky
    asset_id = await create_note(client)
    rig.provider.gate = asyncio.Event()
    running = asyncio.create_task(rig.index(asset_id))
    await _started(rig)

    async def lease():
        async with flaky.inner() as db:
            return await db.scalar(
                select(AssetIndexState.lease_expires_at).where(AssetIndexState.asset_id == asset_id)
            )

    # The next beat fails; the one after it renews the lease.
    flaky.fail_next = True
    first = await lease()
    for _ in range(100):
        await asyncio.sleep(0.1)
        if await lease() > first:
            break
    assert await lease() > first and not flaky.fail_next

    rig.provider.gate.set()
    assert (await asyncio.wait_for(running, _WAIT)).outcome is Outcome.INDEXED
    assert len(await rig.chunks(asset_id)) == CHUNKS
