"""The index job over documents (ADR-0036, section 3): what it writes, what it
reuses, and how the lifecycle of a document (creation, edit, renaming,
restoring a version, the trash, a purge, a new index profile) moves the index.
The provider is an offline fake; the documents are made and edited through the
API."""

# Fixtures come from `search_index_rig` and are used as parameters.
# ruff: noqa: F811
from __future__ import annotations

from uuid import UUID

import pytest
from sqlalchemy import text

from app.models import Asset
from app.services.search_index import indexer
from app.services.search_index.pipeline import Outcome
from tests.conftest import mk_asset, put_blob
from tests.search_index_rig import (  # noqa: F401
    CHUNKS,
    create_note,
    edit_note,
    note,
    owner,
    rig,
    semantic_conf,
)


async def _chunk_text(rig, asset_id: UUID, needle: str) -> str:
    return next(c.text for c in await rig.chunks(asset_id) if needle in c.text)


# ---------- a document is indexed, and only what changed is paid for ----------


@pytest.mark.asyncio
async def test_new_document_gets_its_card_chunks_and_vectors(client, owner, rig):
    asset_id = await create_note(client)

    result = await rig.index(asset_id)

    assert result.outcome is Outcome.INDEXED
    chunks = await rig.chunks(asset_id)
    assert chunks[0].kind == "card" and len(chunks) == CHUNKS
    assert all(c.kind == "text" for c in chunks[1:])
    assert [c.ordinal for c in chunks] == list(range(CHUNKS))
    assert chunks[1].start_line is not None and chunks[1].anchor
    assert await rig.vector_count(asset_id) == CHUNKS
    state = await rig.state(asset_id)
    assert state.status == "ready" and state.attempts == 0 and state.lease_token is None
    assert (state.model, state.dimension) == (rig.conf.semantic_model, rig.conf.semantic_dimensions)
    assert state.indexed_version == 1
    assert rig.embedded() == [CHUNKS]
    assert await rig.due() == []


@pytest.mark.asyncio
async def test_job_finds_a_new_document_by_itself(client, owner, rig):
    asset_id = await create_note(client)
    assert await rig.due() == [asset_id]

    report = await rig.run()

    assert report == {"status": "idle", "indexed": 1}
    assert (await rig.state(asset_id)).status == "ready"
    assert await rig.due() == []


@pytest.mark.asyncio
async def test_edit_embeds_only_the_section_that_changed(client, owner, rig):
    asset_id = await create_note(client)
    await rig.index(asset_id)

    await edit_note(
        client, asset_id, note(Bravo="The bravo section now lists the new holiday rules.")
    )
    assert await rig.due() == [asset_id]
    result = await rig.index(asset_id)

    assert result.outcome is Outcome.INDEXED and result.embedded == 1
    assert rig.embedded() == [CHUNKS, 1]
    assert (await rig.state(asset_id)).indexed_version == 2
    assert "new holiday rules" in await _chunk_text(rig, asset_id, "bravo")
    assert await rig.vector_count(asset_id) == CHUNKS
    assert await rig.due() == []


@pytest.mark.asyncio
async def test_identical_chunks_are_embedded_once(client, owner, rig):
    twice = "## Same\n\nThe very same words in both places of this document."
    asset_id = await create_note(client, f"{twice}\n\n{twice}\n")

    result = await rig.index(asset_id)

    chunks = await rig.chunks(asset_id)
    assert result.outcome is Outcome.INDEXED
    assert [c.kind for c in chunks] == ["card", "text", "text"]
    assert chunks[1].text == chunks[2].text
    # The card, and the repeated text once; every chunk still has its vector.
    assert result.embedded == 2 and rig.embedded() == [2]
    assert await rig.vector_count(asset_id) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["title", "tags"])
async def test_card_change_embeds_only_the_card(client, owner, rig, change):
    asset_id = await create_note(client)
    await rig.index(asset_id)
    assert await rig.due() == []

    if change == "title":
        r = await client.patch(f"/api/assets/{asset_id}", json={"title": "Employee handbook 2027"})
    else:
        r = await client.put(f"/api/assets/{asset_id}/tags", json={"tags": ["hr", "policy"]})
    assert r.status_code == 200, r.text
    assert await rig.due() == [asset_id]
    result = await rig.index(asset_id)

    assert result.outcome is Outcome.INDEXED and result.embedded == 1
    assert rig.embedded() == [CHUNKS, 1]
    state = await rig.state(asset_id)
    assert state.indexed_version == 1 and state.status == "ready"
    card = (await rig.chunks(asset_id))[0]
    assert card.kind == "card"
    assert ("2027" if change == "title" else "policy") in card.text
    assert await rig.due() == []


@pytest.mark.asyncio
async def test_text_change_inside_one_version_is_caught_by_the_hash(client, session, owner, rig):
    """What finished OCR does: the text of a version changes, the version does not."""
    asset_id = await create_note(client)
    await rig.index(asset_id)
    asset = await session.get(Asset, asset_id)
    assert asset is not None
    new_text = note(Delta="The delta section covers parking and bicycle permits.")
    await put_blob(asset, "handbook.md", new_text.encode())
    await session.execute(
        text("UPDATE assets SET search_content = :t WHERE id = :id"),
        {"t": new_text, "id": asset_id},
    )
    await session.commit()

    assert await rig.due() == [asset_id]
    result = await rig.index(asset_id)

    assert result.outcome is Outcome.INDEXED and result.embedded == 1
    state = await rig.state(asset_id)
    assert state.indexed_version == 1
    assert "bicycle" in await _chunk_text(rig, asset_id, "delta")
    assert await rig.due() == []


@pytest.mark.asyncio
async def test_restoring_an_older_version_indexes_it_again(client, owner, rig):
    asset_id = await create_note(client)
    await edit_note(
        client, asset_id, note(Bravo="Another rule for holidays, written in version two.")
    )
    await rig.index(asset_id)
    assert (await rig.state(asset_id)).indexed_version == 2

    r = await client.post(f"/api/assets/{asset_id}/versions/1/restore")
    assert r.status_code == 201, r.text
    assert await rig.due() == [asset_id]
    result = await rig.index(asset_id)

    assert result.outcome is Outcome.INDEXED and result.embedded == 1
    assert (await rig.state(asset_id)).indexed_version == 3
    assert "holiday rules that apply" in await _chunk_text(rig, asset_id, "bravo")


# ---------- the trash and the purge ----------


@pytest.mark.asyncio
async def test_trashed_document_keeps_its_index_and_needs_no_work_when_back(client, owner, rig):
    asset_id = await create_note(client)
    await rig.index(asset_id)

    assert (await client.delete(f"/api/assets/{asset_id}")).status_code == 204
    assert await rig.due() == []
    assert (await rig.run()) == {"status": "idle"}
    assert len(await rig.chunks(asset_id)) == CHUNKS

    assert (await client.post(f"/api/assets/{asset_id}/undelete")).status_code == 200
    assert await rig.due() == []
    assert rig.embedded() == [CHUNKS]


@pytest.mark.asyncio
async def test_document_in_the_trash_is_not_indexed_until_it_is_back(client, owner, rig):
    asset_id = await create_note(client)
    assert (await client.delete(f"/api/assets/{asset_id}")).status_code == 204

    assert await rig.due() == []
    # Taken in a race with the trash: nothing is read, nothing is sent.
    assert (await rig.index(asset_id)).outcome is Outcome.GONE
    assert rig.provider.calls == [] and await rig.chunks(asset_id) == []
    state = await rig.state(asset_id)
    assert state.status == "pending" and state.lease_token is None and state.attempts == 0

    assert (await client.post(f"/api/assets/{asset_id}/undelete")).status_code == 200
    assert await rig.due() == [asset_id]
    assert (await rig.index(asset_id)).outcome is Outcome.INDEXED


@pytest.mark.asyncio
async def test_purge_takes_state_chunks_and_vectors_with_the_document(client, owner, rig):
    asset_id = await create_note(client)
    await rig.index(asset_id)
    assert await rig.vector_count(asset_id) == CHUNKS
    assert (await client.delete(f"/api/assets/{asset_id}")).status_code == 204

    assert (await client.post(f"/api/assets/{asset_id}/purge")).status_code == 200

    assert await rig.state(asset_id) is None
    assert await rig.chunks(asset_id) == []
    assert await rig.vector_count(asset_id) == 0


@pytest.mark.asyncio
async def test_document_purged_between_selection_and_claim_is_skipped(client, owner, rig):
    asset_id = await create_note(client)
    assert (await client.delete(f"/api/assets/{asset_id}")).status_code == 204
    assert (await client.post(f"/api/assets/{asset_id}/purge")).status_code == 200

    assert (await rig.index(asset_id)).outcome is Outcome.SKIPPED
    assert rig.provider.calls == []


# ---------- the index profile ----------


@pytest.mark.asyncio
@pytest.mark.parametrize("part", ["model", "chunker"])
async def test_new_profile_indexes_everything_again(client, owner, rig, monkeypatch, part):
    first, second = (
        await create_note(client),
        await create_note(
            client, note(Alpha="The alpha section was rewritten to explain purchase orders.")
        ),
    )
    await rig.run()
    assert await rig.due() == []

    if part == "model":
        rig.conf = semantic_conf(semantic_model="another-embedding-model")
    else:
        monkeypatch.setattr(indexer, "CHUNKER_VERSION", indexer.CHUNKER_VERSION + 1)
    assert sorted(await rig.due()) == sorted([first, second])
    report = await rig.run()

    assert report["indexed"] == 2
    profile = indexer.current_profile(rig.conf)
    for asset_id in (first, second):
        state = await rig.state(asset_id)
        assert (state.model, state.chunker_version) == (profile.model, profile.chunker_version)
        # Vectors of the old profile are never mixed with the new ones.
        assert await rig.vector_count(asset_id) == CHUNKS
    async with rig.factory() as session:
        profiles = set(
            (await session.execute(text("SELECT DISTINCT profile FROM chunk_embeddings"))).scalars()
        )
    assert profiles == {profile.key}
    # All of it was embedded again: nothing of the old profile was reused.
    assert sum(rig.embedded()) == 2 * CHUNKS + 2 * CHUNKS


# ---------- documents without text, and forced re-indexing ----------


@pytest.mark.asyncio
async def test_document_without_text_still_gets_a_card(session, owner, rig):
    asset = await mk_asset(
        session, owner, kind="html_bundle", entry_path="index.html", title="Dashboard"
    )
    await session.commit()

    result = await rig.index(asset.id)

    assert result.outcome is Outcome.INDEXED
    chunks = await rig.chunks(asset.id)
    assert [c.kind for c in chunks] == ["card"] and "Dashboard" in chunks[0].text
    assert await rig.vector_count(asset.id) == 1
    state = await rig.state(asset.id)
    assert state.status == "ready" and state.content_hash is None
    assert await rig.due() == []


@pytest.mark.asyncio
async def test_reindex_request_forgets_what_is_stored(client, owner, rig):
    asset_id = await create_note(client)
    await rig.index(asset_id)

    async with rig.factory() as session:
        assert await indexer.request_reindex(session, [asset_id]) == 1
        await session.commit()
    assert await rig.chunks(asset_id) == [] and await rig.vector_count(asset_id) == 0
    assert await rig.due() == [asset_id]
    result = await rig.index(asset_id)

    # Nothing stored, so nothing to reuse: everything is embedded again.
    assert result.outcome is Outcome.INDEXED and result.embedded == CHUNKS
    assert rig.embedded() == [CHUNKS, CHUNKS]


@pytest.mark.asyncio
async def test_signature_in_the_database_matches_the_card_fingerprint(session, owner, rig):
    cards = [
        ("Plain title", "A summary.", ["a", "b"]),
        ("Zażółć gęślą jaźń", "Ścieżka — łódź", ["hr", "żaba"]),
        ("", None, []),
        (None, "only a summary", ["only-tag"]),
    ]
    for title, summary, tags in cards:
        asset = await mk_asset(session, owner, title=title or "x")
        asset.title, asset.summary, asset.tags = title, summary, tags
        await session.commit()

        async with rig.factory() as db:
            live = await indexer.signature(db, asset.id)

        assert live is not None
        assert live.card == indexer.card_fingerprint(title, summary, tags)
