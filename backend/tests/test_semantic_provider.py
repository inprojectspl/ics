"""The embedding provider layer (ADR-0036): the OpenAI-compatible client against a mocked
endpoint, the two policies (indexing is patient, a query gives up fast), the offline provider
and what the logs may carry. The token budget has its own file."""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from functools import partial
from typing import Any

import httpx
import pytest
from structlog.testing import capture_logs

from app.config import Settings
from app.redis_client import get_redis
from app.services.semantic import get_provider, openai_compat
from app.services.semantic.base import EmbeddingError, estimate_tokens, normalize
from app.services.semantic.budget import TokenBudget
from app.services.semantic.openai_compat import OpenAICompatibleProvider
from app.token_estimate import tokens_for_text
from tests.semantic_helpers import (
    AUTH_BODY,
    BAD_REQUEST_BODY,
    ECHOED_SNIPPET,
    RATE_LIMIT_BODY,
    FakeProvider,
    answer,
    echo_handler,
    settings,
    unit_length,
)

_DOCUMENT_TEXT = "CONFIDENTIAL-PASSAGE-ABOUT-THE-MERGER"


class _Script:
    """A handler that plays one step per request and repeats the last one. A step is
    either a function that builds a response or an exception to raise."""

    def __init__(self, *steps: Callable[[], httpx.Response] | Exception) -> None:
        self._steps = list(steps)
        self.calls: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        step = self._steps.pop(0) if len(self._steps) > 1 else self._steps[0]
        if isinstance(step, Exception):
            raise step
        return step()


def _ok() -> Callable[[], httpx.Response]:
    return partial(httpx.Response, 200, json=answer([[1.0] + [0.0] * 7]))


def _provider(handler: Callable[[httpx.Request], httpx.Response], **overrides: Any):
    no_cap = TokenBudget(get_redis(), per_minute=0, per_day=0)
    provider = OpenAICompatibleProvider(settings(**overrides), no_cap)
    provider.transport = httpx.MockTransport(handler)
    return provider


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The pauses between attempts, recorded instead of slept."""
    seen: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        seen.append(seconds)

    monkeypatch.setattr(openai_compat.asyncio, "sleep", fake_sleep)
    return seen


# ---------- the request ----------


@pytest.mark.asyncio
async def test_documents_and_queries_are_sent_with_their_own_task_type():
    seen: list[dict[str, Any]] = []
    provider = _provider(echo_handler(seen))

    documents = await provider.embed_documents(["first", "second"])
    query = await provider.embed_query("a question")

    assert [call["url"] for call in seen] == ["https://gateway.example.com/v1/embeddings"] * 2
    assert seen[0]["headers"]["authorization"] == "Bearer sk-test-key"
    assert seen[0]["body"] == {
        "model": "test-embedding",
        "input": ["first", "second"],
        "dimensions": 8,
        "task_type": "RETRIEVAL_DOCUMENT",
    }
    assert seen[1]["body"] == {
        "model": "test-embedding",
        "input": ["a question"],
        "dimensions": 8,
        "task_type": "RETRIEVAL_QUERY",
    }
    assert len(documents) == 2
    assert len(query) == 8


@pytest.mark.asyncio
async def test_a_trailing_slash_in_the_base_url_is_not_doubled():
    seen: list[dict[str, Any]] = []
    provider = _provider(echo_handler(seen), semantic_base_url="https://gateway.example.com/v1/")

    await provider.embed_query("x")

    assert seen[0]["url"] == "https://gateway.example.com/v1/embeddings"


@pytest.mark.asyncio
async def test_task_types_can_be_turned_off_for_a_strict_server():
    seen: list[dict[str, Any]] = []
    provider = _provider(echo_handler(seen), semantic_task_types=False)

    await provider.embed_documents(["a"])
    await provider.embed_query("b")

    assert all("task_type" not in call["body"] for call in seen)


@pytest.mark.asyncio
async def test_texts_go_out_16_to_a_request_and_come_back_in_order():
    seen: list[dict[str, Any]] = []
    provider = _provider(echo_handler(seen))
    texts = ["x" * (i + 1) for i in range(40)]

    vectors = await provider.embed_documents(texts)

    assert [len(call["body"]["input"]) for call in seen] == [16, 16, 8]
    # The echo endpoint encodes len(text) + 1 as the ratio of the first two components.
    assert [v[0] / v[1] for v in vectors] == pytest.approx([len(t) + 1 for t in texts])


@pytest.mark.asyncio
async def test_no_texts_means_no_request():
    seen: list[dict[str, Any]] = []
    provider = _provider(echo_handler(seen))

    assert await provider.embed_documents([]) == []
    assert seen == []


@pytest.mark.asyncio
async def test_indexing_gives_a_request_30_seconds_and_a_query_5():
    read_timeouts: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        read_timeouts.append(request.extensions["timeout"]["read"])
        return httpx.Response(200, json=answer([[1.0] + [0.0] * 7]))

    provider = _provider(handler)
    await provider.embed_documents(["a"])
    await provider.embed_query("b")

    assert read_timeouts == [30.0, 5.0]


# ---------- the answer ----------


@pytest.mark.asyncio
async def test_vectors_have_unit_length_and_follow_the_index_of_the_answer():
    body = answer([[2.0] + [0.0] * 7, [0.0, 3.0, 4.0] + [0.0] * 5])
    body["data"].reverse()  # the endpoint may answer in any order; `index` says which is which
    provider = _provider(lambda request: httpx.Response(200, json=body))

    first, second = await provider.embed_documents(["a", "b"])

    assert first == pytest.approx([1.0] + [0.0] * 7)
    assert second == pytest.approx([0.0, 0.6, 0.8] + [0.0] * 5)
    assert unit_length(first) == pytest.approx(1.0)
    assert unit_length(second) == pytest.approx(1.0)


def test_a_vector_without_direction_cannot_be_normalised():
    with pytest.raises(ValueError):
        normalize([0.0, 0.0])
    with pytest.raises(ValueError):
        normalize([1.0, float("nan")])


def test_the_budget_counts_with_the_estimate_ics_reports_to_agents():
    english, polish = "abcd " * 40, "żółć " * 40

    assert estimate_tokens(english) == tokens_for_text(english) == 50
    # Polish text costs more tokens per character, and the estimate knows.
    assert estimate_tokens(polish) > estimate_tokens(english)
    assert estimate_tokens("") == 1


_BAD_ANSWERS = {
    "not json": lambda: httpx.Response(200, text="not json"),
    "no data": lambda: httpx.Response(200, json={"object": "list"}),
    "data is not a list": lambda: httpx.Response(200, json={"data": "oops"}),
    "data holds a null": lambda: httpx.Response(200, json={"data": [None]}),
    "root is a list": lambda: httpx.Response(200, json=[1, 2, 3]),
    "a vector is missing": lambda: httpx.Response(200, json={"data": []}),
    "wrong length": lambda: httpx.Response(200, json=answer([[1.0, 2.0]])),
    "not numbers": lambda: httpx.Response(200, json=answer([["a"] * 8])),
    "no direction": lambda: httpx.Response(200, json=answer([[0.0] * 8])),
    "wrong index": lambda: httpx.Response(
        200, json={"data": [{"index": 3, "embedding": [1.0] * 8}]}
    ),
    "not finite": lambda: httpx.Response(
        200, text='{"data": [{"index": 0, "embedding": [NaN, 0, 0, 0, 0, 0, 0, 0]}]}'
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("make", _BAD_ANSWERS.values(), ids=_BAD_ANSWERS.keys())
async def test_an_answer_that_is_not_what_was_asked_for_is_a_bad_response(make, waits):
    script = _Script(make)
    provider = _provider(script)

    with pytest.raises(EmbeddingError) as failed:
        await provider.embed_documents(["one text"])

    assert failed.value.code == "embedding_bad_response"
    assert not failed.value.retryable
    # A bad answer is not retried: asking again would give the same answer.
    assert len(script.calls) == 1
    assert waits == []


# ---------- failures: indexing ----------


@pytest.mark.asyncio
async def test_a_rate_limit_is_retried_after_the_pause_the_endpoint_asked_for(waits):
    script = _Script(
        partial(httpx.Response, 429, headers={"Retry-After": "3"}, json=RATE_LIMIT_BODY),
        _ok(),
    )
    provider = _provider(script)

    vectors = await provider.embed_documents(["text"])

    assert vectors == [pytest.approx([1.0] + [0.0] * 7)]
    assert len(script.calls) == 2
    assert waits == [3.0]


@pytest.mark.asyncio
async def test_a_rate_limit_that_never_clears_is_a_controlled_error_and_a_clean_log(waits):
    script = _Script(partial(httpx.Response, 429, json=RATE_LIMIT_BODY))
    provider = _provider(script)

    with capture_logs() as logs, pytest.raises(EmbeddingError) as failed:
        await provider.embed_documents([_DOCUMENT_TEXT])

    error = failed.value
    assert (error.code, error.status, error.retryable) == ("embedding_rate_limited", 429, True)
    assert len(script.calls) == 3
    assert waits == [1.0, 2.0]
    assert [event["event"] for event in logs] == [
        "semantic.embed_retry",
        "semantic.embed_retry",
        "semantic.embed_failed",
    ]
    assert logs[-1]["code"] == "embedding_rate_limited"
    assert logs[-1]["texts"] == 1
    written = json.dumps(logs, default=str)
    assert _DOCUMENT_TEXT not in written
    assert "sk-test-key" not in written


@pytest.mark.asyncio
async def test_the_pause_is_capped_but_the_error_keeps_what_the_endpoint_said(waits):
    script = _Script(partial(httpx.Response, 429, headers={"Retry-After": "600"}))
    provider = _provider(script)

    with pytest.raises(EmbeddingError) as failed:
        await provider.embed_documents(["text"])

    assert waits == [30.0, 30.0]
    assert failed.value.retry_after == 600.0


@pytest.mark.asyncio
async def test_server_errors_and_timeouts_are_retried(waits):
    script = _Script(partial(httpx.Response, 503), httpx.ReadTimeout("slow"), _ok())
    provider = _provider(script)

    await provider.embed_documents(["text"])

    assert len(script.calls) == 3
    assert waits == [1.0, 2.0]


@pytest.mark.asyncio
async def test_an_unreachable_endpoint_is_unavailable_after_the_attempts(waits):
    script = _Script(httpx.ConnectError("refused"))
    provider = _provider(script)

    with pytest.raises(EmbeddingError) as failed:
        await provider.embed_documents(["text"])

    assert (failed.value.code, failed.value.status, failed.value.retryable) == (
        "embedding_unavailable",
        0,
        True,
    )
    assert len(script.calls) == 3
    assert waits == [1.0, 2.0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "code"),
    [
        (401, AUTH_BODY, "embedding_auth"),
        (403, AUTH_BODY, "embedding_auth"),
        (400, BAD_REQUEST_BODY, "embedding_rejected"),
        (404, BAD_REQUEST_BODY, "embedding_rejected"),
    ],
)
async def test_a_refused_key_and_a_rejected_request_are_not_retried_and_not_echoed(
    status, body, code, waits
):
    script = _Script(partial(httpx.Response, status, json=body))
    provider = _provider(script)

    with capture_logs() as logs, pytest.raises(EmbeddingError) as failed:
        await provider.embed_documents([_DOCUMENT_TEXT])

    error = failed.value
    assert (error.code, error.status, error.retryable) == (code, status, False)
    assert len(script.calls) == 1
    assert waits == []
    # What the provider wrote may quote the input, so none of it is passed on.
    shown = " ".join([error.detail, str(error), json.dumps(logs, default=str)])
    assert ECHOED_SNIPPET not in shown
    assert _DOCUMENT_TEXT not in shown


# ---------- failures: a query ----------


@pytest.mark.asyncio
async def test_a_query_tries_twice_and_waits_little(waits):
    script = _Script(partial(httpx.Response, 429, headers={"Retry-After": "600"}))
    provider = _provider(script)

    with pytest.raises(EmbeddingError) as failed:
        await provider.embed_query("question")

    assert len(script.calls) == 2
    assert waits == [2.0]
    assert failed.value.retry_after == 600.0


# ---------- the offline provider ----------


@pytest.mark.asyncio
async def test_the_fake_provider_is_deterministic_and_unit_length():
    texts = ["annual leave policy", "żółć and zażółć", ""]
    first = await FakeProvider(dimensions=64).embed_documents(texts)
    again = await FakeProvider(dimensions=64).embed_documents(texts)

    assert first == again
    assert all(len(vector) == 64 and unit_length(vector) == pytest.approx(1.0) for vector in first)


@pytest.mark.asyncio
async def test_the_fake_provider_ranks_texts_that_share_words_higher():
    provider = FakeProvider(dimensions=768)
    documents = await provider.embed_documents(
        [
            "annual leave policy for employees",
            "server backup schedule and retention",
            "expense report template",
        ]
    )
    query = await provider.embed_query("leave policy")

    # Unit vectors: the inner product is the cosine.
    scores = [math.sumprod(query, vector) for vector in documents]

    assert scores[0] > 0.5
    assert max(scores[1:]) < 0.3


@pytest.mark.asyncio
async def test_the_fake_provider_records_calls_and_can_fail_once():
    provider = FakeProvider(dimensions=8)
    await provider.embed_documents(["a", "b"])
    await provider.embed_query("c")
    assert provider.calls == [("documents", 2), ("query", 1)]

    provider.fail_next = EmbeddingError("embedding_unavailable", "down")
    with pytest.raises(EmbeddingError):
        await provider.embed_query("d")
    assert len(await provider.embed_query("d")) == 8


# ---------- settings ----------


def test_the_feature_is_off_in_a_fresh_installation():
    config = Settings(debug=True)

    assert config.semantic_enabled is False
    assert config.semantic_active is False
    assert get_provider(config) is None


@pytest.mark.parametrize(
    ("overrides", "active"),
    [
        ({}, True),
        ({"semantic_enabled": False}, False),
        ({"semantic_api_key": ""}, False),
        ({"semantic_base_url": ""}, False),
        ({"semantic_model": ""}, False),
    ],
)
def test_the_feature_is_active_only_when_switched_on_and_configured(overrides, active):
    config = settings(**overrides)

    provider = get_provider(config)

    assert config.semantic_active is active
    assert (provider is not None) is active
    if provider is not None:
        assert isinstance(provider, OpenAICompatibleProvider)
        assert (provider.model, provider.dimensions) == ("test-embedding", 8)


@pytest.mark.parametrize(
    "overrides",
    [
        {"semantic_dimensions": 0},
        {"semantic_dimensions": 5000},
        {"semantic_tokens_per_minute": -1},
        {"semantic_daily_tokens": -5},
    ],
)
def test_settings_refuse_values_that_could_never_work(overrides):
    with pytest.raises(ValueError):
        settings(**overrides)


def test_the_key_stays_out_of_the_repr_of_the_settings():
    config = settings()

    assert config.semantic_api_key.get_secret_value() == "sk-test-key"
    assert "sk-test-key" not in repr(config)
    assert "sk-test-key" not in str(config.semantic_api_key)
