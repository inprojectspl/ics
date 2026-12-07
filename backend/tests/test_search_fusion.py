"""Fusing the word channel and the semantic channel of a hybrid search
(ADR-0036, "Query"): the rank rule, the hits that stay on top, and which
queries name a thing instead of asking about it. Pure functions, no database."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest

from app.services.document_search import is_exact_query
from app.services.search_fusion import RRF_K, fuse


def _ids(count: int) -> list[UUID]:
    return [uuid4() for _ in range(count)]


def test_a_document_both_channels_return_comes_before_one_channel_alone():
    a, b, c = _ids(3)

    fused = fuse([a, b], [c, b])

    assert [item.id for item in fused] == [b, a, c]
    assert fused[0].word_rank == 2 and fused[0].semantic_rank == 2
    assert fused[0].score == pytest.approx(2 / (RRF_K + 2))


def test_neither_channel_buries_the_best_hit_of_the_other():
    word, semantic = _ids(8), _ids(8)

    fused = fuse(word, semantic)

    # Both first places lead the list, the second places follow, and so on.
    assert [item.id for item in fused[:4]] == [word[0], semantic[0], word[1], semantic[1]]


def test_a_tie_goes_to_the_word_channel_then_to_the_semantic_rank_then_the_id():
    w, s = _ids(2)

    fused = fuse([w], [s])

    assert [item.id for item in fused] == [w, s]
    # The same input always gives the same order, so a page does not move.
    assert fuse([w], [s]) == fused
    x, y = sorted(_ids(2), key=str)
    assert [item.id for item in fuse([], [y, x])] == [y, x]


def test_pinned_hits_stay_on_top_in_the_word_channels_order():
    word = _ids(3)
    decoys = _ids(4)
    # The semantic channel likes the second word hit best and the first not at all.
    semantic = [word[1], *decoys, word[0]]

    unpinned = fuse(word, semantic)
    pinned = fuse(word, semantic, pinned={word[0]})

    assert unpinned[0].id == word[1]
    assert pinned[0].id == word[0] and pinned[0].pinned
    assert [item.id for item in pinned[:2]] == [word[0], word[1]]
    # Several pins keep the word channel's order, whatever the semantic ranks say.
    both = fuse(word, semantic, pinned={word[0], word[1]})
    assert [item.id for item in both[:2]] == [word[0], word[1]]
    assert [item.id for item in both if item.pinned] == [word[0], word[1]]


def test_a_pin_on_a_document_the_word_channel_did_not_return_does_nothing():
    word, semantic = _ids(2), _ids(2)

    fused = fuse(word, semantic, pinned={semantic[0]})

    assert not any(item.pinned for item in fused)
    assert fused == fuse(word, semantic)


def test_the_weight_of_a_superseded_document_lowers_only_what_the_semantic_channel_adds():
    old, new = _ids(2)

    # The semantic channel likes the old version a little better than its successor.
    plain = fuse([], [old, new])
    weighted = fuse([], [old, new], semantic_weight={old: 0.5})

    assert [item.id for item in plain] == [old, new]
    assert [item.id for item in weighted] == [new, old]
    assert weighted[1].score == pytest.approx(0.5 / (RRF_K + 1))
    # A hit of the word channel keeps its word rank in full.
    both = fuse([old], [old], semantic_weight={old: 0.5})
    assert both[0].score == pytest.approx(1 / (RRF_K + 1) + 0.5 / (RRF_K + 1))


def test_the_score_never_rises_along_the_list():
    word, semantic = _ids(30), _ids(30)
    shared = word[::3]
    semantic = [*shared, *semantic[len(shared) :]]

    for pinned in (set(), set(word[:2]), set(word)):
        scores = [item.score for item in fuse(word, semantic, pinned=pinned)]
        assert scores == sorted(scores, reverse=True)


def test_a_channel_may_be_empty():
    word = _ids(3)

    assert [item.id for item in fuse(word, [])] == word
    assert [item.id for item in fuse([], word)] == word
    assert fuse([], []) == []


@pytest.mark.parametrize(
    "q",
    [
        "ISO 27001",
        "v1.3",
        "raport.pdf",
        "INV-2024-117",
        "2024/05",
        "anna@example.com",
        "7",
        '"zasady urlopu"',
        'jak działa "obieg faktur"',
    ],
)
def test_a_query_that_names_a_thing_is_exact(q):
    assert is_exact_query(q)


@pytest.mark.parametrize(
    "q",
    [
        "jak zatwierdzić fakturę",
        "ile dni urlopu przysługuje",
        "faktury",
        "kto akceptuje rachunki",
        "zasady urlopu",
        # An identifier inside a long question: the question decides.
        "jak rozliczyć fakturę INV-2024-117 w systemie",
        # Only function words: nothing to be exact about.
        "jak to jest",
        "",
    ],
)
def test_a_question_or_a_plain_phrase_is_not_exact(q):
    assert not is_exact_query(q)
