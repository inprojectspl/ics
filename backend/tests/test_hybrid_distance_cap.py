"""The distance cap of the semantic channel, `ICS_SEMANTIC_MAX_DISTANCE`
(ADR-0036, "Query"): a question that lands far from every document gets nothing
from that channel, so the answer is the word result alone. Vectors come from
`ConceptProvider`, as in `test_hybrid_search`: words of one concept share a
direction, so where a question lands is known."""

# Fixtures come from `search_index_rig` and are used as parameters.
# ruff: noqa: F811
from __future__ import annotations

import pytest

from app.config import get_settings
from tests.search_index_rig import hybrid, owner, rig  # noqa: F401
from tests.test_hybrid_search import HOLIDAYS, INVOICES, PARKING, _hybrid, _ids, _note

# The value ADR-0036 recommends for `gemini-embedding-001` at 768 dimensions. The
# test needs only a cap below the distance of a question that shares no concept
# with any note, which is 1.0 here.
CAP = 0.4
# The question names the note about the parking in words and, by meaning, only a
# concept that none of the three notes is about.
QUESTION = "parking"
MEANING = "procedura"


@pytest.mark.asyncio
async def test_a_question_far_from_every_document_gets_the_word_result_alone(
    client, owner, hybrid, monkeypatch
):
    parking = await _note(client, *PARKING)
    others = {str(await _note(client, *note)) for note in (INVOICES, HOLIDAYS)}
    await hybrid.run()
    hybrid.provider.query_as = MEANING

    uncapped = await _hybrid(client, QUESTION)
    monkeypatch.setattr(get_settings(), "semantic_max_distance", CAP)
    capped = await _hybrid(client, QUESTION)

    # Without a cap the semantic channel offers every note, however far it is.
    assert set(_ids(uncapped)) == {str(parking), *others}
    # With it the channel offers none, and the answer is the word hit alone: the
    # channel still counts as ready, and the hit carries no passage.
    assert capped["semantic"] == "ready"
    assert _ids(capped) == [str(parking)]
    assert capped["items"][0]["passages"] == []
    assert capped["total"] == 1
