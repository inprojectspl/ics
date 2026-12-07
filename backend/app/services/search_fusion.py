"""Fusing the two channels of a hybrid search (ADR-0036, "Query").

The word channel and the semantic channel each rank documents, and their
scores share no scale (text relevance against cosine distance), so only the
ranks count. Reciprocal rank fusion gives a document the sum of
`1 / (RRF_K + rank)` over the channels that returned it: a document both
channels like comes first, and neither channel can bury the best of the other.

One thing is kept out of the fusion. A hit the word channel is sure of stays
where the word channel put it, before everything the fusion orders: the
document the query names (its exact title or its slug), and, when the query
names a thing instead of asking about it (an identifier, a quoted phrase),
every word match. A question about a number or a file name must not get noise
from the channel that works by meaning.

Pure functions over ids and ranks, so the rule is tested without a database.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from uuid import UUID

# The usual constant of reciprocal rank fusion: a large one keeps the sum from
# being decided by the first place alone.
RRF_K = 60

# Where the word channel kept a hit on top: above any sum of two ranks.
_PINNED = 1.0


@dataclass(frozen=True)
class Ranked:
    """A document of the fused list. The ranks are 1-based, None for a channel
    that did not return it. `score` falls along the list; only its order is
    meant to be read."""

    id: UUID
    score: float
    word_rank: int | None
    semantic_rank: int | None
    pinned: bool


def fuse(
    word: Sequence[UUID],
    semantic: Sequence[UUID],
    *,
    pinned: Collection[UUID] = (),
    semantic_weight: Mapping[UUID, float] | None = None,
) -> list[Ranked]:
    """The documents of both channels in one order. `word` and `semantic` list
    document ids best first; `pinned` names the word hits that stay on top in
    the word channel's own order (a pin on a document the word channel did not
    return does nothing). `semantic_weight` scales what the semantic channel adds
    for a document (1 when absent): the word channel demotes a superseded
    document in its own ranking, and this is how the other channel does it."""
    word_rank = {doc: rank for rank, doc in reversed(list(enumerate(word, 1)))}
    semantic_rank = {doc: rank for rank, doc in reversed(list(enumerate(semantic, 1)))}
    fused: list[Ranked] = []
    for doc in dict.fromkeys([*word, *semantic]):
        w, s = word_rank.get(doc), semantic_rank.get(doc)
        if w is not None and doc in pinned:
            fused.append(Ranked(doc, _PINNED + 1 / (RRF_K + w), w, s, True))
            continue
        weight = 1.0 if semantic_weight is None else semantic_weight.get(doc, 1.0)
        score = (0.0 if w is None else 1 / (RRF_K + w)) + (
            0.0 if s is None else weight / (RRF_K + s)
        )
        fused.append(Ranked(doc, score, w, s, False))

    def order(item: Ranked) -> tuple[float, int, int, str]:
        # Highest score first; ties go to the better word rank, then the better
        # semantic rank, then the id, so a page does not move between requests.
        return (
            -item.score,
            item.word_rank or len(word) + 1,
            item.semantic_rank or len(semantic) + 1,
            str(item.id),
        )

    return sorted(fused, key=order)
