"""Which channel returned a hit of `mode=hybrid`, and how far its passage is
from the question (ADR-0036, "Query"): `found_by` on every hit and `distance`
on the passage, so a reader can tell a document the words confirm from one that
is only the nearest by meaning. Vectors come from `ConceptProvider`, as in
`test_hybrid_search`: words of one concept share a direction, so where a
question lands is known."""

# Fixtures come from `search_index_rig` and are used as parameters.
# ruff: noqa: F811
from __future__ import annotations

import pytest

from tests.search_index_rig import hybrid, owner, rig  # noqa: F401
from tests.test_hybrid_search import HOLIDAYS, INVOICES, _hybrid, _ids, _note

# The question as the semantic channel reads it: the concept of the note about
# invoices. Its one word, "faktury", is also in that note's text.
QUESTION = "faktury"
MEANING = "faktury rachunki zatwierdzana"


@pytest.mark.asyncio
async def test_each_hit_names_the_channel_that_returned_it(client, owner, hybrid):
    both = await _note(client, *INVOICES)
    meaning = await _note(client, *HOLIDAYS)
    await hybrid.run()
    # Written after the run, so in no index yet: only the words can find it.
    words = await _note(client, "Czekajacy", "## Faktury\n\nPracownik składa wniosek.\n")
    hybrid.provider.query_as = MEANING

    body = await _hybrid(client, QUESTION)

    assert {item["id"]: item["found_by"] for item in body["items"]} == {
        str(both): "both",
        str(meaning): "meaning",
        str(words): "words",
    }


@pytest.mark.asyncio
async def test_a_passage_says_how_far_it_is_from_the_question(client, owner, hybrid):
    near = await _note(client, *INVOICES)
    far = await _note(client, *HOLIDAYS)
    await hybrid.run()

    body = await _hybrid(client, "kto akceptuje rachunki")

    # No word of the question is in either note, and with no distance cap the
    # semantic channel offers both: only the distance tells them apart.
    assert _ids(body) == [str(near), str(far)]
    assert [item["found_by"] for item in body["items"]] == ["meaning", "meaning"]
    near_at, far_at = (item["passages"][0]["distance"] for item in body["items"])
    # A cosine distance, 0 to 2: the note about the question's concept against
    # one that shares none with it.
    assert 0 <= near_at <= 0.4 < far_at <= 2
