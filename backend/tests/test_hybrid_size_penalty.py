"""The size correction of the semantic channel, `ICS_SEMANTIC_SIZE_PENALTY`
(ADR-0036, "Query"). A document is judged by its nearest chunk, and the best of
many chunks is nearer to any question than the best of few, so a very large
document comes first more often than its text earns. With the setting the
channel orders documents by the distance plus the penalty times log10 of their
number of chunks. Vectors come from `ConceptProvider`, as in
`test_hybrid_search`: words of one concept share a direction, so how far a
chunk is from a question is known."""

# Fixtures come from `search_index_rig` and are used as parameters.
# ruff: noqa: F811
from __future__ import annotations

from math import log10

import pytest
from sqlalchemy.dialects import postgresql

from app.config import Settings, get_settings
from app.services.search_index import query
from tests.search_index_rig import DIMENSIONS, hybrid, owner, rig  # noqa: F401
from tests.test_hybrid_search import _hybrid, _ids, _note

# No document has this word, so the word channel finds nothing and the answer is
# the semantic list in its own order. The question is embedded as `MEANING`.
QUESTION = "qwertz"
MEANING = "faktura"
PENALTY = 0.1

# Every section is long enough to be a chunk of its own (the rig's chunks hold
# about 30 tokens), and the padding has no word of a concept.
_PAD = "Ten akapit dotyczy wszystkich osób zatrudnionych w biurze od stycznia do grudnia."
# Two words about invoices and one about holidays: fairly near the question.
SMALL = ("Maly dokument", f"## Koszty\n\nFaktura oraz rachunek, a potem urlop. {_PAD}\n")
# Only half about invoices: far from the question.
SMALL_FAR = ("Maly dokument", f"## Koszty\n\nFaktura, a potem urlop. {_PAD}\n")
# Three words about invoices and one about holidays: a little nearer than `SMALL`.
_NEAR = f"## Koszty\n\nFaktura, faktury oraz rachunek, a potem urlop. {_PAD}\n"
# Nothing but invoices: as near as a chunk gets.
_EXACT = f"## Koszty\n\nFaktura, faktury oraz rachunek. {_PAD}\n"
_OTHER = "".join(
    f"\n## Sprawa {number}\n\nParking oraz postojowe stanowisko numer {number}. {_PAD}\n"
    for number in range(1, 13)
)
LARGE = ("Duzy dokument", _NEAR + _OTHER)
LARGE_EXACT = ("Duzy dokument", _EXACT + _OTHER)
# About something else altogether: at distance 1 from the question.
ELSEWHERE = ("Inny dokument", f"## Garaz\n\nParking oraz postojowe stanowisko. {_PAD}\n")


def _distances(body: dict) -> dict[str, float]:
    return {item["id"]: item["passages"][0]["distance"] for item in body["items"]}


async def _two(client, hybrid, small: tuple[str, str], large: tuple[str, str]):
    """The two documents indexed, the question placed, and the number of chunks
    each has in the index."""
    first = await _note(client, *small)
    second = await _note(client, *large)
    await hybrid.run()
    hybrid.provider.query_as = MEANING
    return first, second, len(await hybrid.chunks(first)), len(await hybrid.chunks(second))


def _corrected(distance: float, chunks: int) -> float:
    return distance + PENALTY * log10(chunks)


@pytest.mark.asyncio
async def test_a_small_document_passes_a_large_one_that_is_only_a_little_nearer(
    client, owner, hybrid, monkeypatch
):
    small, large, few, many = await _two(client, hybrid, SMALL, LARGE)

    plain = await _hybrid(client, QUESTION)
    monkeypatch.setattr(get_settings(), "semantic_size_penalty", PENALTY)
    corrected = await _hybrid(client, QUESTION)

    # What the test stands on: the large document has many more chunks and its
    # best chunk is nearer, but by less than the correction for its size.
    distance = _distances(plain)
    assert many >= 5 * few
    assert distance[str(large)] < distance[str(small)]
    assert _corrected(distance[str(small)], few) < _corrected(distance[str(large)], many)
    # By the distance alone the large document is first; corrected, the small one.
    assert _ids(plain) == [str(large), str(small)]
    assert _ids(corrected) == [str(small), str(large)]


@pytest.mark.asyncio
async def test_a_large_document_that_is_clearly_nearer_stays_first(
    client, owner, hybrid, monkeypatch
):
    small, large, few, many = await _two(client, hybrid, SMALL_FAR, LARGE_EXACT)

    plain = await _hybrid(client, QUESTION)
    monkeypatch.setattr(get_settings(), "semantic_size_penalty", PENALTY)
    corrected = await _hybrid(client, QUESTION)

    # The correction is smaller than the difference, so it changes nothing.
    distance = _distances(plain)
    assert _corrected(distance[str(large)], many) < _corrected(distance[str(small)], few)
    assert _ids(plain) == [str(large), str(small)]
    assert _ids(corrected) == [str(large), str(small)]


@pytest.mark.asyncio
async def test_the_cap_and_the_distance_of_a_passage_stay_raw(client, owner, hybrid, monkeypatch):
    small, large, _few, many = await _two(client, hybrid, SMALL, LARGE)
    elsewhere = await _note(client, *ELSEWHERE)
    await hybrid.run()
    plain = await _hybrid(client, QUESTION)
    assert set(_ids(plain)) == {str(small), str(large), str(elsewhere)}
    cap = 0.4
    settings = get_settings()

    # The largest penalty the setting takes: corrected, the large document is
    # beyond the cap, and raw it is well within it.
    monkeypatch.setattr(settings, "semantic_size_penalty", 1.0)
    monkeypatch.setattr(settings, "semantic_max_distance", cap)
    capped = await _hybrid(client, QUESTION)

    distance = _distances(plain)
    assert distance[str(large)] < cap < distance[str(large)] + 1.0 * log10(many)
    # The cap drops the document that is far and keeps the large one.
    assert _ids(capped) == [str(small), str(large)]
    # What the answer calls `distance` is the distance, not the corrected value.
    assert _distances(capped) == {key: distance[key] for key in (str(small), str(large))}


def _sql(user, penalty: float, monkeypatch) -> str:
    settings = get_settings()
    monkeypatch.setattr(settings, "semantic_size_penalty", penalty)
    statement = query.nearest_statement(user, [0.0] * DIMENSIONS, [], settings)
    return " ".join(str(statement.compile(dialect=postgresql.dialect())).split())


@pytest.mark.asyncio
async def test_without_a_penalty_the_statement_is_the_one_it_was(owner, hybrid, monkeypatch):
    # The correction is off unless an installation sets it.
    assert Settings.model_fields["semantic_size_penalty"].default == 0.0
    plain = _sql(owner, 0.0, monkeypatch)
    corrected = _sql(owner, PENALTY, monkeypatch)

    # No count of chunks and no logarithm: the lists are ordered by the distance.
    assert "OVER (PARTITION BY" not in plain and "log10" not in plain
    assert "ORDER BY best.distance, best.asset_id" in plain
    assert "ORDER BY top.distance, top.asset_id" in plain
    # With a penalty both lists are ordered by the corrected value.
    assert "count(*) OVER (PARTITION BY asset_chunks.asset_id) AS chunks" in corrected
    assert corrected.count("log10(CAST(") == 2
