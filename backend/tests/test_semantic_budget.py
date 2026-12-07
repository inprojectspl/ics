"""Token budget of the embedding provider (ADR-0036): fixed minute and day windows in Redis,
shared by every process, and what the provider does when the budget is spent: indexing waits
out the minute window, a query and the daily window do not."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from structlog.testing import capture_logs

from app.redis_client import get_redis
from app.services.semantic import openai_compat
from app.services.semantic.base import EmbeddingError
from app.services.semantic.budget import Reservation, TokenBudget
from app.services.semantic.openai_compat import OpenAICompatibleProvider
from tests.semantic_helpers import AUTH_BODY, answer, echo_handler, settings

# Thirty seconds into a minute, so a refusal has a pause of 31 s to wait out.
_NOON = datetime(2026, 12, 1, 12, 0, 30, tzinfo=UTC)
_BEFORE_MIDNIGHT = datetime(2026, 12, 1, 23, 59, 30, tzinfo=UTC)
_MINUTE_KEY = f"ics:semantic:tpm:{int(_NOON.timestamp() // 60)}"
_DAY_KEY = "ics:semantic:tpd:20261201"
# Forty characters estimate to ten tokens.
_TEN_TOKENS = "a" * 40


class _Clock:
    def __init__(self, at: datetime) -> None:
        self.now = at.timestamp()

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _budget(clock: _Clock, *, per_minute: int = 0, per_day: int = 0) -> TokenBudget:
    return TokenBudget(get_redis(), per_minute=per_minute, per_day=per_day, clock=clock)


def _provider(budget: TokenBudget, handler) -> OpenAICompatibleProvider:
    provider = OpenAICompatibleProvider(settings(), budget)
    provider.transport = httpx.MockTransport(handler)
    return provider


def _patch_sleep(monkeypatch: pytest.MonkeyPatch, clock: _Clock | None = None) -> list[float]:
    """Record the pauses instead of sleeping; with a clock, let them pass on it."""
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        if clock is not None:
            clock.advance(seconds)

    monkeypatch.setattr(openai_compat.asyncio, "sleep", fake_sleep)
    return slept


# ---------- the windows ----------


@pytest.mark.asyncio
async def test_the_minute_window_refuses_what_does_not_fit_and_reopens():
    clock = _Clock(_NOON)
    budget = _budget(clock, per_minute=100)

    await budget.reserve(60)
    with pytest.raises(EmbeddingError) as spent:
        await budget.reserve(60)

    assert spent.value.code == "embedding_budget_minute"
    assert spent.value.retryable
    assert spent.value.retry_after == pytest.approx(31.0)
    clock.advance(31)
    await budget.reserve(60)


@pytest.mark.asyncio
async def test_the_day_window_reopens_at_midnight_utc():
    clock = _Clock(_BEFORE_MIDNIGHT)
    budget = _budget(clock, per_day=100)

    await budget.reserve(60)
    with pytest.raises(EmbeddingError) as spent:
        await budget.reserve(60)

    assert spent.value.code == "embedding_budget_day"
    assert spent.value.retry_after == pytest.approx(31.0)
    clock.advance(31)
    await budget.reserve(60)


@pytest.mark.asyncio
async def test_a_reservation_with_headroom_is_held_below_the_limit():
    budget = _budget(_Clock(_NOON), per_minute=100, per_day=1000)

    await budget.reserve(80, headroom_percent=10)
    with pytest.raises(EmbeddingError) as spent:
        await budget.reserve(20, headroom_percent=10)
    # The share kept back is for a caller that asks without headroom.
    await budget.reserve(20)

    assert spent.value.code == "embedding_budget_minute"
    with pytest.raises(EmbeddingError) as full:
        await budget.reserve(1)
    assert full.value.code == "embedding_budget_minute"


@pytest.mark.asyncio
async def test_headroom_never_turns_a_limit_into_no_limit():
    clock = _Clock(_NOON)
    one_token = _budget(clock, per_minute=1)

    await one_token.reserve(1, headroom_percent=90)
    with pytest.raises(EmbeddingError):
        await one_token.reserve(1, headroom_percent=90)
    # A window without a limit stays without one.
    unlimited = _budget(clock, per_day=0)
    await unlimited.reserve(10**9, headroom_percent=90)


@pytest.mark.asyncio
async def test_a_refused_request_takes_nothing_from_the_other_window():
    budget = _budget(_Clock(_NOON), per_minute=100, per_day=150)

    await budget.reserve(90)
    with pytest.raises(EmbeddingError):
        await budget.reserve(70)

    assert await get_redis().get(_DAY_KEY) == "90"


@pytest.mark.asyncio
async def test_a_request_larger_than_a_whole_window_goes_through_alone():
    budget = _budget(_Clock(_NOON), per_minute=50)

    await budget.reserve(500)
    with pytest.raises(EmbeddingError) as spent:
        await budget.reserve(1)

    assert spent.value.code == "embedding_budget_minute"


@pytest.mark.asyncio
async def test_a_window_without_a_limit_is_not_counted():
    budget = _budget(_Clock(_NOON), per_day=100)

    reservation = await budget.reserve(10)

    assert reservation.keys == (_DAY_KEY,)
    assert await get_redis().keys("ics:semantic:*") == [_DAY_KEY]


@pytest.mark.asyncio
async def test_no_limits_means_nothing_is_counted():
    budget = _budget(_Clock(_NOON))

    reservation = await budget.reserve(10_000_000)

    assert reservation == Reservation((), 10_000_000)
    assert await get_redis().keys("ics:semantic:*") == []


@pytest.mark.asyncio
async def test_a_refund_gives_the_tokens_back_and_never_goes_below_zero():
    budget = _budget(_Clock(_NOON), per_minute=100)

    reservation = await budget.reserve(60)
    await budget.refund(reservation)
    await budget.reserve(60)  # fits again: the first 60 went back
    assert await get_redis().get(_MINUTE_KEY) == "60"

    await budget.refund(Reservation(reservation.keys, 1_000))
    assert await get_redis().get(_MINUTE_KEY) == "0"


# ---------- the provider and a spent budget ----------


@pytest.mark.asyncio
async def test_a_spent_budget_refuses_a_query_before_any_request_is_sent(monkeypatch):
    slept = _patch_sleep(monkeypatch)
    budget = _budget(_Clock(_NOON), per_minute=10)
    seen: list[dict[str, Any]] = []
    provider = _provider(budget, echo_handler(seen))

    await provider.embed_documents([_TEN_TOKENS])  # fills the minute exactly
    with capture_logs() as logs, pytest.raises(EmbeddingError) as spent:
        await provider.embed_query("a question that no endpoint should see")

    assert spent.value.code == "embedding_budget_minute"
    assert spent.value.retryable
    # Queries and indexing draw from one pool, and a query does not wait for it.
    assert slept == []
    assert len(seen) == 1
    assert [event["event"] for event in logs] == ["semantic.embed_failed"]
    assert logs[0]["code"] == "embedding_budget_minute"
    assert "no endpoint should see" not in json.dumps(logs, default=str)


@pytest.mark.asyncio
async def test_indexing_leaves_a_share_of_the_budget_for_questions(monkeypatch):
    _patch_sleep(monkeypatch)  # time does not pass, so the window never reopens
    budget = _budget(_Clock(_NOON), per_minute=100)
    provider = OpenAICompatibleProvider(settings(semantic_query_reserve_percent=20), budget)
    provider.transport = httpx.MockTransport(echo_handler([]))

    await provider.embed_documents([_TEN_TOKENS] * 8)  # 80 tokens: all that indexing may take
    with pytest.raises(EmbeddingError) as spent:
        await provider.embed_documents([_TEN_TOKENS])
    question = await provider.embed_query(_TEN_TOKENS)

    assert spent.value.code == "embedding_budget_minute"
    assert len(question) == 8


@pytest.mark.asyncio
async def test_indexing_waits_out_the_minute_window_between_batches(monkeypatch):
    clock = _Clock(_NOON)
    slept = _patch_sleep(monkeypatch, clock)
    seen: list[dict[str, Any]] = []
    provider = _provider(_budget(clock, per_minute=10), echo_handler(seen))

    # 17 texts make two requests; the first fills the window, the second must wait for it.
    vectors = await provider.embed_documents([_TEN_TOKENS] * 17)

    assert len(vectors) == 17
    assert [len(call["body"]["input"]) for call in seen] == [16, 1]
    assert slept == [pytest.approx(31.0)]


@pytest.mark.asyncio
async def test_the_wait_for_the_minute_window_is_bounded(monkeypatch):
    slept = _patch_sleep(monkeypatch)  # time does not pass, so the window never reopens
    provider = _provider(_budget(_Clock(_NOON), per_minute=10), echo_handler([]))

    with pytest.raises(EmbeddingError) as spent:
        await provider.embed_documents([_TEN_TOKENS] * 17)

    assert spent.value.code == "embedding_budget_minute"
    # Waits of 31 s add up to at most five minutes: nine of them fit.
    assert len(slept) == 9


@pytest.mark.asyncio
async def test_the_daily_budget_is_not_waited_for(monkeypatch):
    slept = _patch_sleep(monkeypatch)
    provider = _provider(_budget(_Clock(_NOON), per_day=10), echo_handler([]))

    await provider.embed_documents([_TEN_TOKENS])
    with pytest.raises(EmbeddingError) as spent:
        await provider.embed_documents([_TEN_TOKENS])

    assert spent.value.code == "embedding_budget_day"
    assert slept == []


@pytest.mark.asyncio
async def test_a_failure_that_never_reached_the_model_gives_its_tokens_back():
    budget = _budget(_Clock(_NOON), per_minute=10)
    steps = iter(
        [httpx.Response(401, json=AUTH_BODY), httpx.Response(200, json=answer([[1.0] * 8]))]
    )
    provider = _provider(budget, lambda request: next(steps))

    with pytest.raises(EmbeddingError) as refused:
        await provider.embed_query(_TEN_TOKENS)
    assert refused.value.code == "embedding_auth"

    # Without the refund the ten tokens would still be taken and this would be refused.
    assert len(await provider.embed_query(_TEN_TOKENS)) == 8


@pytest.mark.asyncio
async def test_a_malformed_answer_keeps_its_tokens_because_the_work_was_done():
    budget = _budget(_Clock(_NOON), per_minute=10)
    provider = _provider(budget, lambda request: httpx.Response(200, json={"data": []}))

    with pytest.raises(EmbeddingError) as malformed:
        await provider.embed_query(_TEN_TOKENS)
    assert malformed.value.code == "embedding_bad_response"

    with pytest.raises(EmbeddingError) as spent:
        await provider.embed_query(_TEN_TOKENS)
    assert spent.value.code == "embedding_budget_minute"
