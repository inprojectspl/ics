"""The word channel of a hybrid search asks for every word, whatever `match` says
(ADR-0036, "Query"). `match` belongs to the word mode: a hybrid request that
sends `match=any` is answered as with `all`, so a document that has some words of
the question never stands in front of the one found by meaning. Vectors come from
`ConceptProvider`, as in `test_hybrid_search`."""

# Fixtures come from `search_index_rig` and are used as parameters.
# ruff: noqa: F811
from __future__ import annotations

import pytest

from app.services.semantic.base import EmbeddingError
from tests.search_index_rig import hybrid, owner, rig  # noqa: F401
from tests.test_hybrid_search import INVOICES, PARKING, _hybrid, _ids, _note, _search

# A question about invoices that also names the office and the duty roster. Of its
# three words `match=any` asks for two.
QUESTION = "biuro dyżury rachunki"
# Where the question lands by meaning: next to the note about invoices.
MEANING = "faktury rachunki zatwierdzana"
# Two of the three words of the question, and nothing near it by meaning.
ROSTER = "## Dyzury\n\nBiuro otwiera rano dyżurny wyznaczony przez kierownika zmiany.\n"


async def _corpus(client, hybrid) -> tuple[str, set[str]]:
    """The note about invoices, near the question by meaning and with none of its
    words, and three notes that have two of its words: the word mode finds those
    three with `match=any` and nothing with `match=all`."""
    close = await _note(client, *INVOICES)
    decoys = {str(await _note(client, f"Dyzur {n}", ROSTER)) for n in "ABC"}
    await hybrid.run()
    hybrid.provider.query_as = MEANING
    return str(close), decoys


@pytest.mark.asyncio
async def test_the_word_mode_still_honours_match(client, owner, hybrid):
    _, decoys = await _corpus(client, hybrid)

    assert set(_ids(await _search(client, QUESTION, match="any"))) == decoys
    assert (await _search(client, QUESTION, match="all"))["items"] == []


@pytest.mark.asyncio
async def test_match_makes_no_difference_to_a_hybrid_search(client, owner, hybrid):
    await _corpus(client, hybrid)

    strict = await _hybrid(client, QUESTION, match="all")
    broad = await _hybrid(client, QUESTION, match="any")

    assert strict["items"] and strict["semantic"] == "ready"
    assert broad == strict


@pytest.mark.asyncio
@pytest.mark.parametrize("match", ["all", "any"])
async def test_documents_with_some_of_the_words_do_not_push_out_the_one_close_in_meaning(
    client, owner, hybrid, match
):
    close, _ = await _corpus(client, hybrid)

    body = await _hybrid(client, QUESTION, match=match)

    assert _ids(body)[0] == close


@pytest.mark.asyncio
@pytest.mark.parametrize("match", ["all", "any"])
async def test_a_query_that_is_an_exact_title_keeps_the_word_result_first(
    client, owner, hybrid, match
):
    title = "Procedura zakupu materialow"
    named = await _note(client, title, PARKING[1])
    # Two of the three words of the title: found by `any`, but not the document
    # the query names.
    await _note(client, "Zasady", "## Zakupy\n\nProcedura zakupu towarow wymaga zgody.\n")
    await hybrid.run()

    keyword = await _search(client, title)
    body = await _hybrid(client, title, match=match)

    assert _ids(keyword)[0] == str(named)
    assert _ids(body)[0] == _ids(keyword)[0]


@pytest.mark.asyncio
async def test_the_word_search_that_stands_in_for_the_semantic_channel_asks_for_every_word_too(
    client, owner, hybrid
):
    await _corpus(client, hybrid)
    hybrid.provider.fail_next = EmbeddingError("embedding_unavailable", "the provider said no")

    body = await _hybrid(client, QUESTION, match="any")

    assert body["semantic"] == "error" and body["items"] == []
