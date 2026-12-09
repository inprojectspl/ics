"""Provider for any OpenAI-compatible `POST {base_url}/embeddings` endpoint (ADR-0036).

ICS needs no vendor client: a base URL, a key and a model name are enough, and a
gateway in front of the model may be anything that speaks this protocol.
Documents and queries are told apart with the retrieval task types some models
need (`task_type`); that field never leaves this class.

There are two policies. Indexing is patient: a request may take 30 s, a rate
limit, a server error or a timeout is retried with a growing pause, and a spent
per-minute budget is waited out. A query sits inside a search request and gives
up fast (5 s, one retry, no waiting), so the caller can return the word results
instead. Every failure ends as an `EmbeddingError`. Logs carry counts and codes,
never texts and never the key.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

import httpx
import structlog

from app.config import Settings
from app.services.semantic.base import EmbeddingError, estimate_tokens, normalize
from app.services.semantic.budget import Reservation, TokenBudget

log = structlog.get_logger(__name__)

# Task types of the models that take the task as a request field.
_DOCUMENT = "RETRIEVAL_DOCUMENT"
_QUERY = "RETRIEVAL_QUERY"
# Texts per request.
_BATCH_SIZE = 16
# Failures after which the provider did no work for the request, so its tokens
# go back to the budget. A malformed answer is not one of them: the work was done.
_NOT_PROCESSED = frozenset(
    {"embedding_auth", "embedding_rejected", "embedding_rate_limited", "embedding_unavailable"}
)


@dataclass(frozen=True)
class _Policy:
    timeout: float  # seconds one request may take
    attempts: int  # tries on a rate limit, a server error or a timeout
    max_wait: float  # longest pause between tries, whatever Retry-After asks for
    budget_wait: float  # total seconds a spent per-minute budget may be waited out
    headroom: int = 0  # percent of each budget window that is left to others


_INDEXING = _Policy(timeout=30.0, attempts=3, max_wait=30.0, budget_wait=300.0)
_QUERYING = _Policy(timeout=5.0, attempts=2, max_wait=2.0, budget_wait=0.0)


class OpenAICompatibleProvider:
    name = "openai"
    batch_size = _BATCH_SIZE
    # Tests replace the network with an `httpx.MockTransport`.
    transport: httpx.AsyncBaseTransport | None = None

    def __init__(self, settings: Settings, budget: TokenBudget) -> None:
        self.model = settings.semantic_model
        self.dimensions = settings.semantic_dimensions
        self._url = settings.semantic_base_url.rstrip("/") + "/embeddings"
        self._headers = {"Authorization": f"Bearer {settings.semantic_api_key.get_secret_value()}"}
        self._task_types = settings.semantic_task_types
        self._budget = budget
        # Indexing leaves a share of each budget window for the questions of people.
        self._indexing = replace(_INDEXING, headroom=settings.semantic_query_reserve_percent)

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        if not texts:
            return vectors
        async with self._client(self._indexing) as client:
            for start in range(0, len(texts), self.batch_size):
                batch = texts[start : start + self.batch_size]
                vectors.extend(await self._embed(client, batch, _DOCUMENT, self._indexing))
        return vectors

    async def embed_query(self, text: str) -> list[float]:
        async with self._client(_QUERYING) as client:
            [vector] = await self._embed(client, [text], _QUERY, _QUERYING)
        return vector

    def _client(self, policy: _Policy) -> httpx.AsyncClient:
        timeout = httpx.Timeout(policy.timeout, connect=min(10.0, policy.timeout))
        return httpx.AsyncClient(timeout=timeout, transport=self.transport, headers=self._headers)

    async def _embed(
        self, client: httpx.AsyncClient, batch: Sequence[str], task: str, policy: _Policy
    ) -> list[list[float]]:
        tokens = sum(estimate_tokens(text) for text in batch)
        payload: dict[str, Any] = {
            "model": self.model,
            "input": list(batch),
            "dimensions": self.dimensions,
        }
        if self._task_types:
            payload["task_type"] = task
        reservation: Reservation | None = None
        try:
            reservation = await self._reserve(tokens, policy)
            return await self._send(client, payload, len(batch), policy)
        except EmbeddingError as error:
            if reservation is not None and error.code in _NOT_PROCESSED:
                await self._budget.refund(reservation)
            log.warning(
                "semantic.embed_failed",
                code=error.code,
                status=error.status,
                texts=len(batch),
                tokens=tokens,
            )
            raise

    async def _reserve(self, tokens: int, policy: _Policy) -> Reservation:
        """Take the tokens from the budget, waiting out the minute window as long
        as the policy allows. The day window is never waited for."""
        waited = 0.0
        while True:
            try:
                return await self._budget.reserve(tokens, headroom_percent=policy.headroom)
            except EmbeddingError as spent:
                pause = spent.retry_after or 1.0
                if spent.code != "embedding_budget_minute" or waited + pause > policy.budget_wait:
                    raise
                log.info("semantic.budget_wait", wait=pause, tokens=tokens)
                await asyncio.sleep(pause)
                waited += pause

    async def _send(
        self, client: httpx.AsyncClient, payload: dict[str, Any], count: int, policy: _Policy
    ) -> list[list[float]]:
        for attempt in range(1, policy.attempts + 1):
            try:
                return await self._request(client, payload, count)
            except EmbeddingError as error:
                if not error.retryable or attempt == policy.attempts:
                    raise
                grown = 2.0 ** (attempt - 1)
                wait = min(
                    grown if error.retry_after is None else error.retry_after, policy.max_wait
                )
                log.info(
                    "semantic.embed_retry",
                    code=error.code,
                    status=error.status,
                    attempt=attempt,
                    wait=wait,
                    texts=count,
                )
                await asyncio.sleep(wait)
        raise AssertionError("unreachable")  # pragma: no cover - the loop returns or raises

    async def _request(
        self, client: httpx.AsyncClient, payload: dict[str, Any], count: int
    ) -> list[list[float]]:
        """One request: the vectors, or an `EmbeddingError` for what went wrong."""
        try:
            response = await client.post(self._url, json=payload)
        except (httpx.HTTPError, httpx.InvalidURL):
            raise EmbeddingError(
                "embedding_unavailable", "the embedding endpoint is unreachable"
            ) from None
        if response.status_code != 200:
            raise _refusal(response)
        return self._vectors(response, count)

    def _vectors(self, response: httpx.Response, count: int) -> list[list[float]]:
        """The unit-length vectors of an answer, checked against what was asked."""
        try:
            items = response.json()["data"]
            pairs = [
                (int(item.get("index", position)), item["embedding"])
                for position, item in enumerate(items)
            ]
        except (ValueError, KeyError, TypeError, AttributeError):
            raise _bad_response("the embedding answer has an unexpected shape") from None
        pairs.sort(key=lambda pair: pair[0])
        if [index for index, _ in pairs] != list(range(count)):
            raise _bad_response("the embedding answer does not hold one vector per text")
        vectors: list[list[float]] = []
        for _, raw in pairs:
            if not isinstance(raw, list) or len(raw) != self.dimensions:
                raise _bad_response("the embedding answer has vectors of the wrong length")
            try:
                vectors.append(normalize([float(x) for x in raw]))
            except (ValueError, TypeError):
                raise _bad_response("the embedding answer has an unusable vector") from None
        return vectors


def _bad_response(detail: str) -> EmbeddingError:
    return EmbeddingError("embedding_bad_response", detail, status=200)


def _refusal(response: httpx.Response) -> EmbeddingError:
    """The error for an HTTP answer that is not a success. The message is ours:
    what the provider wrote may quote the input, so none of it is passed on."""
    status = response.status_code
    if status in (401, 403):
        return EmbeddingError(
            "embedding_auth", "the embedding endpoint refused the key", status=status
        )
    if status == 429:
        return EmbeddingError(
            "embedding_rate_limited",
            "the embedding endpoint rate-limited the request",
            status=status,
            retry_after=_retry_after(response),
        )
    if status == 408 or status >= 500:
        return EmbeddingError(
            "embedding_unavailable",
            "the embedding endpoint failed",
            status=status,
            retry_after=_retry_after(response),
        )
    return EmbeddingError(
        "embedding_rejected", "the embedding endpoint rejected the request", status=status
    )


def _retry_after(response: httpx.Response) -> float | None:
    try:
        return max(0.0, float(response.headers.get("retry-after", "")))
    except ValueError:
        return None
