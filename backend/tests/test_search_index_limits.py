"""The most that is embedded of one document (ADR-0036, section 3): a very
large document is cut to the start of it, so it cannot hold the job for hours,
and the word search still has all of it."""

# Fixtures come from `search_index_rig` and are used as parameters.
# ruff: noqa: F811
from __future__ import annotations

import pytest

from app.config import get_settings
from app.services.search_index.pipeline import Outcome
from tests.search_index_rig import (  # noqa: F401
    create_note,
    edit_note,
    note,
    owner,
    rig,
    semantic_conf,
)

SECTIONS = 12


def _long_note(**changes: str) -> str:
    """Twelve sections of about 25 tokens each, in a known order."""
    bodies = {
        f"S{n:02d}": f"The section number {n:02d} says something quite different."
        for n in range(SECTIONS)
    }
    bodies.update(changes)
    return "# Long\n\n" + "\n\n".join(f"## {name}\n\n{body}" for name, body in bodies.items())


async def _texts(rig, asset_id) -> list[str]:
    return [c.text for c in await rig.chunks(asset_id)]


def test_the_limit_is_a_setting_with_a_default_that_fits_the_budget():
    # 20 minutes of the default 20,000 tokens a minute at best, up to twice that
    # in practice (the provider asks for the tokens of 16 chunks at a time, so a
    # minute often fits one request): still under half of the run timeout.
    settings = get_settings()
    assert settings.semantic_max_document_tokens == 400_000
    best = settings.semantic_max_document_tokens / settings.semantic_tokens_per_minute * 60
    assert 2 * best < settings.semantic_run_timeout_seconds / 2


@pytest.mark.asyncio
async def test_document_over_the_limit_is_embedded_up_to_it(client, owner, rig):
    asset_id = await create_note(client, _long_note())
    whole = await rig.index(asset_id)
    total = whole.chunks
    assert total > 6 and whole.truncated == 0
    # The same document under a limit of a few chunks.
    rig.conf = semantic_conf(semantic_max_document_tokens=90)
    other = await create_note(client, _long_note())

    result = await rig.index(other)

    assert result.outcome is Outcome.INDEXED
    assert 1 < result.chunks < total and result.chunks + result.truncated == total
    texts = await _texts(rig, other)
    # The card, then the start of the document in its order; the end is not there.
    assert len(texts) == result.chunks
    assert "section number 00" in " ".join(texts) and "section number 11" not in " ".join(texts)
    assert await rig.vector_count(other) == result.chunks
    # Nothing beyond the limit went to the provider.
    assert rig.embedded()[-1] == result.embedded == result.chunks
    assert (await rig.state(other)).status == "ready"
    assert await rig.due() == []


@pytest.mark.asyncio
async def test_document_under_the_limit_is_not_cut(client, owner, rig):
    asset_id = await create_note(client)

    result = await rig.index(asset_id)

    assert result.truncated == 0 and result.chunks == 5


@pytest.mark.asyncio
async def test_card_stays_even_when_no_text_fits(client, owner, rig):
    rig.conf = semantic_conf(semantic_max_document_tokens=1)
    asset_id = await create_note(client, _long_note())

    result = await rig.index(asset_id)

    assert result.outcome is Outcome.INDEXED and result.chunks == 1 and result.truncated > 5
    (card,) = await rig.chunks(asset_id)
    assert card.kind == "card"
    assert await rig.vector_count(asset_id) == 1


@pytest.mark.asyncio
async def test_edit_past_the_limit_costs_nothing(client, owner, rig):
    rig.conf = semantic_conf(semantic_max_document_tokens=90)
    asset_id = await create_note(client, _long_note())
    first = await rig.index(asset_id)
    assert first.truncated > 0
    spent = list(rig.embedded())

    await edit_note(client, asset_id, _long_note(S11="The last section was rewritten entirely."))
    assert await rig.due() == [asset_id]
    result = await rig.index(asset_id)

    # The document changed, but not the part that is embedded: the stored
    # vectors are reused, so nothing is sent to the provider.
    assert result.outcome is Outcome.INDEXED and result.embedded == 0
    assert rig.embedded() == spent
    assert (await rig.state(asset_id)).indexed_version == 2


@pytest.mark.asyncio
async def test_run_report_counts_the_documents_that_were_cut(client, owner, rig):
    rig.conf = semantic_conf(semantic_max_document_tokens=90)
    await create_note(client, _long_note())
    await create_note(client, note())

    report = await rig.run()

    assert report == {"status": "idle", "indexed": 2, "truncated": 1}
