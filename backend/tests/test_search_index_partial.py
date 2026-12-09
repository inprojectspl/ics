"""Vectors of a run that did not finish (ADR-0036, section 3, "Partial
results"): a document that needs several requests to the provider keeps what
each answered request returned, the next run asks for the rest only, and until
a run finishes nothing of it reaches a search. The provider is the offline
fake, made to answer a few texts a request and to fail at a chosen one."""

# Fixtures come from `search_index_rig` and are used as parameters.
# ruff: noqa: F811
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.models import AssetChunk
from app.services.search_index import indexer, pipeline, vectors
from app.services.search_index.pipeline import Outcome
from app.services.semantic.base import EmbeddingError
from tests.search_index_rig import (  # noqa: F401
    CHUNKS,
    create_note,
    edit_note,
    hybrid,
    note,
    owner,
    rig,
    semantic_conf,
)
from tests.test_hybrid_search import INVOICES, _hybrid, _ids, _note

_WAIT = 20


async def _stopped(
    rig, asset_id, *, size: int = 2, at: int = 3, code: str = "embedding_unavailable"
):
    """One run with `size` texts a request, in which the provider fails at the
    request numbered `at`. The provider works again afterwards."""
    rig.provider.batch_size = size
    rig.provider.down = EmbeddingError(code, "scripted")
    rig.provider.down_from = rig.provider.started + at
    try:
        return await rig.index(asset_id)
    finally:
        rig.provider.down = None


async def _kept(rig, asset_id) -> list[AssetChunk]:
    return [chunk for chunk in await rig.chunks(asset_id) if chunk.ordinal < 0]


async def _vectors_of(rig, chunk_ids: list[int]) -> int:
    async with rig.factory() as session:
        return await session.scalar(
            text("SELECT count(*) FROM chunk_embeddings WHERE chunk_id = ANY(:ids)"),
            {"ids": chunk_ids},
        )


# ---------- what an unfinished run leaves, and what the next one pays for ----------


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["embedding_unavailable", "embedding_rate_limited"])
async def test_run_stopped_at_the_third_request_keeps_two_and_the_next_asks_for_the_rest(
    client, owner, rig, code
):
    asset_id = await create_note(client)

    stopped = await _stopped(rig, asset_id, code=code)

    # A failure is a counted attempt and a rate limit a pause: both keep the vectors.
    paused = code == "embedding_rate_limited"
    assert stopped.outcome is (Outcome.PAUSED if paused else Outcome.FAILED)
    assert (await rig.state(asset_id)).status == ("pending" if paused else "failed")
    # The card and three sections were answered, two texts a request: they are stored.
    kept = await _kept(rig, asset_id)
    assert len(kept) == 4 and await _vectors_of(rig, [chunk.id for chunk in kept]) == 4
    assert rig.embedded() == [2, 2, 1]

    finished = await rig.index(asset_id)

    # Only the text of the request that failed is sent again.
    assert finished.outcome is Outcome.INDEXED and finished.embedded == 1
    assert rig.embedded() == [2, 2, 1, 1]
    chunks = await rig.chunks(asset_id)
    assert [chunk.ordinal for chunk in chunks] == list(range(CHUNKS))
    assert await rig.vector_count(asset_id) == CHUNKS
    assert (await rig.state(asset_id)).status == "ready" and await rig.due() == []


@pytest.mark.asyncio
async def test_document_of_one_request_is_written_once(client, owner, rig, monkeypatch):
    async def never(*_args, **_kwargs):
        raise AssertionError("nothing to keep: the write follows the only request")

    monkeypatch.setattr(pipeline.partial, "keep", never)
    asset_id = await create_note(client)

    result = await rig.index(asset_id)

    assert result.outcome is Outcome.INDEXED and rig.embedded() == [CHUNKS]


# ---------- a search never sees a partial result ----------


@pytest.mark.asyncio
async def test_document_with_a_partial_result_is_absent_from_the_semantic_channel(
    client, owner, hybrid
):
    asset_id = await _note(client, *INVOICES)
    before = (await hybrid.index(asset_id)).chunks
    # No word of either question is in the document: only the meaning finds it.
    invoices, parking = "kto akceptuje rachunki", "parkingowy"
    assert _ids(await _hybrid(client, invoices)) == [str(asset_id)]

    title, body = INVOICES
    # Two more sections, each long enough for a chunk of its own.
    longer = (
        f"# {title}\n\n{body}\n## Parking\n\nMiejsca postojowe przed budynkiem głównym "
        "przydziela administracja na wniosek kierownika działu, a parking podziemny jest "
        "dostępny tylko dla gości firmy.\n\n## Urlopy\n\nPracownik składa wniosek urlopowy "
        "w systemie kadrowym najpóźniej dwa tygodnie przed planowanym wypoczynkiem, a "
        "przełożony odpowiada na niego w ciągu trzech dni.\n"
    )
    await edit_note(client, asset_id, longer)
    stopped = await _stopped(hybrid, asset_id, size=1, at=3)

    assert stopped.outcome is Outcome.FAILED
    # The heading and the text of the section about parking were answered.
    kept = await _kept(hybrid, asset_id)
    assert len(kept) == 2 and any("postojowe" in chunk.text for chunk in kept)
    for question in (invoices, parking):
        answer = await _hybrid(client, question)
        # Neither the chunks of the version before nor the kept vector of the new one.
        assert _ids(answer) == [] and answer["semantic"] == "partial"

    finished = await hybrid.index(asset_id)

    # The chunks the edit added, less the two that were kept.
    assert finished.outcome is Outcome.INDEXED
    assert finished.embedded == finished.chunks - before - len(kept) > 0
    answer = await _hybrid(client, parking)
    assert _ids(answer) == [str(asset_id)] and answer["semantic"] == "ready"
    # The passage is of the new section, read from the version that has it.
    [passage] = answer["items"][0]["passages"]
    assert "parking" in passage["text"].lower() and passage["version"] == 2


@pytest.mark.asyncio
async def test_kept_row_is_never_a_passage(client, owner, hybrid):
    """The query reads the chunks of the indexed version only. No run leaves a
    kept row beside an index that is current, so the test puts one there."""
    asset_id = await _note(client, *INVOICES)
    await hybrid.index(asset_id)
    stray = "Miejsca postojowe przydziela administracja."
    async with hybrid.factory() as session:
        row = AssetChunk(asset_id=asset_id, ordinal=-1, kind="text", text=stray, token_estimate=1)
        session.add(row)
        await session.flush()
        profile = indexer.current_profile(hybrid.conf)
        await vectors.store_vectors(session, [(row.id, profile.key, hybrid.provider.vector(stray))])
        await session.commit()

    answer = await _hybrid(client, "parkingowy")

    # With no distance cap the document is still the nearest there is, by a chunk of its own.
    [item] = answer["items"]
    [passage] = item["passages"]
    assert item["id"] == str(asset_id) and "postojowe" not in passage["text"]


# ---------- what changes between two runs ----------


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["version", "model"])
async def test_partial_result_serves_unchanged_texts_only_and_leaves_no_row_behind(
    client, owner, rig, change
):
    asset_id = await create_note(client)
    await _stopped(rig, asset_id)
    assert len(await _kept(rig, asset_id)) == 4

    if change == "version":
        await edit_note(
            client, asset_id, note(Alpha="The alpha section now explains purchase orders.")
        )
        # The rewritten section, and the one that was never answered.
        paid = 2
    else:
        rig.conf = semantic_conf(semantic_model="another-embedding-model")
        # Vectors of another profile are not this document's vectors.
        paid = CHUNKS
    finished = await rig.index(asset_id)

    assert finished.outcome is Outcome.INDEXED and finished.embedded == paid
    assert await _kept(rig, asset_id) == []
    chunks = await rig.chunks(asset_id)
    assert [chunk.ordinal for chunk in chunks] == list(range(CHUNKS))
    assert await rig.vector_count(asset_id) == CHUNKS
    async with rig.factory() as session:
        stored = await session.execute(
            text(
                "SELECT DISTINCT e.profile FROM chunk_embeddings e "
                "JOIN asset_chunks c ON c.id = e.chunk_id WHERE c.asset_id = :id"
            ),
            {"id": asset_id},
        )
    assert set(stored.scalars()) == {indexer.current_profile(rig.conf).key}
    if change == "version":
        alpha = next(chunk.text for chunk in chunks if "alpha" in chunk.text)
        assert "purchase orders" in alpha


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["purge", "switch_off"])
async def test_purge_and_switching_off_take_the_partial_result(client, owner, rig, how):
    asset_id = await create_note(client)
    await _stopped(rig, asset_id)
    kept = [chunk.id for chunk in await _kept(rig, asset_id)]
    assert len(kept) == 4 and await _vectors_of(rig, kept) == 4

    if how == "purge":
        assert (await client.delete(f"/api/assets/{asset_id}")).status_code == 204
        assert (await client.post(f"/api/assets/{asset_id}/purge")).status_code == 200
    else:
        r = await client.put(f"/api/assets/{asset_id}/semantic-index", json={"enabled": False})
        assert r.status_code == 200, r.text

    assert await rig.chunks(asset_id) == []
    assert await _vectors_of(rig, kept) == 0


# ---------- a run that may not write any more ----------


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["taken", "purged"])
async def test_run_without_its_claim_keeps_nothing_and_asks_for_nothing_more(
    client, owner, rig, how
):
    asset_id = await create_note(client)
    rig.provider.batch_size = 2
    rig.provider.gate = asyncio.Event()
    running = asyncio.create_task(rig.index(asset_id))
    await asyncio.wait_for(rig.provider.entered.wait(), _WAIT)

    # While the first request is out, the document passes to someone else or is gone.
    if how == "taken":
        await rig.sql(
            "UPDATE asset_index_state SET lease_token = 'another-process' WHERE asset_id = :id",
            id=asset_id,
        )
    else:
        assert (await client.delete(f"/api/assets/{asset_id}")).status_code == 204
        assert (await client.post(f"/api/assets/{asset_id}/purge")).status_code == 200
    rig.provider.gate.set()
    result = await asyncio.wait_for(running, _WAIT)

    assert result.outcome is Outcome.LOST
    assert await rig.chunks(asset_id) == []
    assert rig.embedded() == [2]


@pytest.mark.asyncio
async def test_database_that_cannot_keep_a_request_ends_the_run_there(
    client, owner, rig, monkeypatch
):
    async def broken(*_args, **_kwargs):
        raise OperationalError("INSERT", {}, Exception("the database went away"))

    monkeypatch.setattr(pipeline.partial, "keep", broken)
    asset_id = await create_note(client)
    rig.provider.batch_size = 2

    result = await rig.index(asset_id)

    # A counted attempt, and no second request is paid for.
    assert (result.outcome, result.code) == (Outcome.FAILED, "write_failed")
    assert rig.embedded() == [2]
    state = await rig.state(asset_id)
    assert (state.status, state.attempts) == ("failed", 1)
