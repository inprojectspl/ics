"""Embedding providers of the semantic channel (ADR-0036).

A provider turns texts into vectors and hides how its model is told whether a
text is a document or a query: callers ask for a "document vector" or a "query
vector" and never see a task parameter, so a later change of model stays inside
this package. Every failure is an `EmbeddingError` with a stable `code` and a
fixed message, never the provider's own words, so nothing a provider echoes
back (a snippet of the input, say) can reach a log.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Protocol

from app.token_estimate import tokens_for_text

# Codes for which waiting and trying again can help.
_RETRYABLE = frozenset(
    {
        "embedding_rate_limited",
        "embedding_unavailable",
        "embedding_budget_minute",
        "embedding_budget_day",
    }
)


class EmbeddingError(Exception):
    """A provider call that could not be completed, reported as a controlled result.

    Codes: `embedding_auth` (the key was refused), `embedding_rejected` (the
    request was refused as it is), `embedding_rate_limited` and
    `embedding_unavailable` (try again later), `embedding_bad_response` (the
    answer was not what was asked for) and `embedding_budget_minute` or
    `embedding_budget_day` (ICS's own token budget is spent, no request was
    sent)."""

    def __init__(
        self,
        code: str,
        detail: str,
        *,
        status: int = 0,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        # HTTP status of the provider's answer; 0 when there was none.
        self.status = status
        # Seconds to wait before the next try, when the provider or the budget said so.
        self.retry_after = retry_after

    @property
    def retryable(self) -> bool:
        return self.code in _RETRYABLE


class EmbeddingProvider(Protocol):
    name: str
    model: str
    dimensions: int
    # Texts per request to the model. A caller that wants to keep what is
    # answered so far cuts its texts into pieces of this size and calls once
    # for each (the index job does).
    batch_size: int

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        """One unit-length vector per text, in order, for texts that are stored
        and searched. Made for indexing, so it is patient: it retries and waits
        out a spent per-minute budget. One call is all or nothing: an error
        discards the vectors of the requests before it, so a caller with more
        than `batch_size` texts that must not lose them calls once per piece."""
        ...

    async def embed_query(self, text: str) -> list[float]:
        """The unit-length vector of a question, comparable with document
        vectors. Made to sit inside a search request, so it gives up fast and
        the caller can return the word results instead."""
        ...


def estimate_tokens(text: str) -> int:
    """What a text costs against the provider's budget, by the estimate ICS
    reports to agents (`app.token_estimate`, calibrated against cl100k, about
    2.7 characters per token for Polish). It is not the model's own count and it
    does not enforce the model's input limit: the chunker does that."""
    return max(1, tokens_for_text(text))


def normalize(vector: Sequence[float]) -> list[float]:
    """The vector scaled to unit length, so cosine distance and inner product
    agree. Raises `ValueError` for a vector that is zero or not finite."""
    norm = math.sqrt(math.sumprod(vector, vector))
    if not math.isfinite(norm) or norm == 0.0:
        raise ValueError("the vector has no direction")
    return [x / norm for x in vector]
