"""What the index job makes of the pages of an HTML bundle (ADR-0036): a
converter that could not run at all is a failure to be tried again, never a
bundle indexed without its pages, while a page that fails by itself is left
out as it is when the bundle is written."""

# Fixtures come from `search_index_rig` and are used as parameters.
# ruff: noqa: F811
from __future__ import annotations

import pytest
from sqlalchemy import text

from app.services import bundle_text, html_pages
from app.services.search_index import indexer
from app.services.search_index.pipeline import Outcome
from tests.search_index_rig import rig, semantic_conf  # noqa: F401
from tests.test_search_html_pages import _bundle_in_storage, _page

_FILES = {
    "index.html": _page("<h1>Entry</h1><p>The entry page of this bundle.</p>"),
    "second.html": _page("<h1>Second</h1><p>The second page of this bundle.</p>"),
    "notes.md": "# Notes\n\nA text file of this bundle.\n",
}


async def _indexed_bundle(session, files=None):
    asset = await _bundle_in_storage(session, files or _FILES)
    # The word index has the bundle's text, which is what makes its files worth reading.
    await session.execute(
        text("UPDATE assets SET search_content = 'text of the bundle' WHERE id = :id"),
        {"id": asset.id},
    )
    await session.commit()
    return asset


@pytest.mark.asyncio
async def test_converter_that_died_fails_the_bundle_instead_of_indexing_it_without_pages(
    session, rig, monkeypatch
):
    asset = await _indexed_bundle(session)

    async def dead(*_args, **_kwargs):
        return None  # a child that exits with an error: killed for memory, say

    monkeypatch.setattr(bundle_text, "run_child", dead)
    result = await rig.index(asset.id)

    assert (result.outcome, result.code) == (Outcome.FAILED, "conversion_unavailable")
    assert await rig.chunks(asset.id) == [] and rig.provider.calls == []
    state = await rig.state(asset.id)
    assert (state.status, state.attempts, state.error_code) == (
        "failed",
        1,
        "conversion_unavailable",
    )

    # The converter is back: the bundle is indexed with every page.
    monkeypatch.undo()
    async with rig.factory() as db:
        assert await indexer.retry_failed(db) == 1
        await db.commit()
    assert (await rig.index(asset.id)).outcome is Outcome.INDEXED
    paths = {c.path for c in await rig.chunks(asset.id)}
    assert {"index.html", "second.html", "notes.md"} <= paths


@pytest.mark.asyncio
async def test_bundle_with_no_free_conversion_place_is_failed_and_tried_again(session, rig):
    rig.conf = semantic_conf(html_convert_max_parallel=1, html_convert_queue_seconds=0.05)
    asset = await _indexed_bundle(session)

    async with html_pages.place(rig.conf):
        busy = await rig.index(asset.id)
    async with rig.factory() as db:
        await indexer.retry_failed(db)
        await db.commit()
    free = await rig.index(asset.id)

    assert (busy.outcome, busy.code) == (Outcome.FAILED, "conversion_unavailable")
    assert free.outcome is Outcome.INDEXED


@pytest.mark.asyncio
async def test_page_that_cannot_be_converted_by_itself_does_not_fail_the_bundle(session, rig):
    asset = await _indexed_bundle(session, {**_FILES, "broken.html": b"\xff\xfe not text"})

    result = await rig.index(asset.id)

    assert result.outcome is Outcome.INDEXED
    paths = {c.path for c in await rig.chunks(asset.id)}
    assert {"index.html", "second.html", "notes.md"} <= paths and "broken.html" not in paths


@pytest.mark.asyncio
async def test_bundle_without_text_is_indexed_by_its_card_without_converting_anything(
    session, rig, monkeypatch
):
    asset = await _bundle_in_storage(session, _FILES)  # no search text: an empty bundle

    async def never(*_args, **_kwargs):
        raise AssertionError("nothing is converted for a bundle without text")

    monkeypatch.setattr(bundle_text, "run_child", never)
    result = await rig.index(asset.id)

    assert result.outcome is Outcome.INDEXED
    assert [c.kind for c in await rig.chunks(asset.id)] == ["card"]
