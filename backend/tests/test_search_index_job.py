"""The index job against a provider that refuses or fails (ADR-0036, section 3):
a rate limit pauses it without charging a document, an outage backs off and
heals, the key and the codes never leak, and an operator can see where it
stands."""

# Fixtures come from `search_index_rig` and are used as parameters.
# ruff: noqa: F811
from __future__ import annotations

import pytest
from structlog.testing import capture_logs

from app.redis_client import get_redis
from app.services.search_index import indexer, job, pipeline
from app.services.search_index.pipeline import Outcome
from app.services.semantic import get_provider
from app.services.semantic.base import EmbeddingError
from app.util import now
from tests.search_index_rig import (  # noqa: F401
    CHUNKS,
    create_note,
    edit_note,
    note,
    owner,
    rig,
    semantic_conf,
)
from tests.semantic_helpers import ECHOED_SNIPPET
from tests.semantic_helpers import settings as semantic_settings

UNAVAILABLE = EmbeddingError("embedding_unavailable", "the gateway is down", status=503)


def _slow_down(retry_after: float | None = 45.0, code: str = "embedding_rate_limited"):
    return EmbeddingError(code, "slow down", status=429, retry_after=retry_after)


async def _notes(client, count: int) -> list:
    return [
        await create_note(client, note(Alpha=f"The alpha text number {n} of this document."))
        for n in range(count)
    ]


async def _seconds_until_retry(rig, asset_id) -> float:
    state = await rig.state(asset_id)
    assert state.next_attempt_at is not None
    return (state.next_attempt_at - now()).total_seconds()


# ---------- the provider is down: back off, and heal ----------


@pytest.mark.asyncio
async def test_outage_does_not_leave_documents_out_for_good(client, owner, rig):
    ids = await _notes(client, 3)
    rig.provider.down = UNAVAILABLE

    # A few documents in a row failing the same way stop the run: the next
    # document would fail too.
    assert await rig.run() == {"status": "provider", "failed": 3}
    for asset_id in ids:
        state = await rig.state(asset_id)
        assert (state.status, state.attempts) == ("failed", 1)
        assert state.error_code == "embedding_unavailable" and state.lease_token is None
        assert 0 < await _seconds_until_retry(rig, asset_id) <= rig.conf.semantic_retry_base_seconds
    code, left = await job.paused(get_redis())
    assert code == "embedding_unavailable" and 0 < left <= rig.conf.semantic_pause_seconds
    # Nothing is tried while it is paused, and nothing is due before its time.
    calls = len(rig.provider.calls)
    assert await rig.run() == {"status": "paused"}
    assert len(rig.provider.calls) == calls and await rig.due() == []

    # Time passes and the outage goes on: more failures, and longer waits.
    waits = []
    for _ in range(4):
        await rig.skip_the_wait()
        assert (await rig.run())["status"] == "provider"
        waits.append(await _seconds_until_retry(rig, ids[0]))
    assert waits == sorted(waits) and waits[-1] > 4 * waits[0] / 2
    assert (await rig.state(ids[0])).attempts == 5
    for asset_id in ids:
        assert await rig.chunks(asset_id) == []

    # The provider is back: the index fills itself without anyone's help.
    rig.provider.down = None
    await rig.skip_the_wait()
    assert sorted(await rig.due()) == sorted(ids)
    assert await rig.run() == {"status": "idle", "indexed": 3}
    for asset_id in ids:
        state = await rig.state(asset_id)
        assert (state.status, state.attempts, state.error_code) == ("ready", 0, None)
        assert len(await rig.chunks(asset_id)) == CHUNKS
        assert await rig.vector_count(asset_id) == CHUNKS


@pytest.mark.asyncio
async def test_retry_delay_doubles_and_is_capped(client, owner, rig):
    rig.conf = semantic_conf(semantic_retry_base_seconds=10, semantic_retry_max_seconds=50)
    (asset_id,) = await _notes(client, 1)
    delays = []
    for expected in (1, 2, 3, 4, 5):
        async with rig.factory() as session:
            token = await indexer.claim(session, asset_id, rig.conf)
            await session.commit()
        assert token is not None
        async with rig.factory() as session:
            assert (
                await indexer.fail(session, asset_id, token, "embedding_unavailable", rig.conf)
                == expected
            )
            await session.commit()
        delays.append(round(await _seconds_until_retry(rig, asset_id)))

    assert delays == [10, 20, 40, 50, 50]


@pytest.mark.asyncio
async def test_failed_document_keeps_its_old_index_until_it_succeeds(client, owner, rig):
    asset_id = await create_note(client)
    await rig.index(asset_id)
    await edit_note(client, asset_id, note(Bravo="Bravo in version two, which fails to index."))
    rig.provider.down = UNAVAILABLE

    assert (await rig.index(asset_id)).outcome is Outcome.FAILED

    # The old chunks stay, and they say which version they describe.
    assert len(await rig.chunks(asset_id)) == CHUNKS
    state = await rig.state(asset_id)
    assert state.status == "failed" and state.indexed_version == 1
    async with rig.factory() as session:
        assert await indexer.retry_failed(session) == 1
        await session.commit()
    assert await rig.due() == [asset_id]
    rig.provider.down = None
    assert (await rig.index(asset_id)).outcome is Outcome.INDEXED
    assert (await rig.state(asset_id)).indexed_version == 2


@pytest.mark.asyncio
async def test_refusals_about_one_document_do_not_stop_the_run(client, owner, rig):
    ids = await _notes(client, 4)
    rig.provider.down = EmbeddingError("embedding_rejected", "this input is refused", status=400)

    assert await rig.run() == {"status": "idle", "failed": 4}

    assert await job.paused(get_redis()) is None
    assert {(await rig.state(i)).error_code for i in ids} == {"embedding_rejected"}


@pytest.mark.asyncio
async def test_answer_with_a_wrong_count_is_a_failure(client, owner, rig):
    asset_id = await create_note(client)

    async def short(texts):
        return [[1.0] + [0.0] * (rig.provider.dimensions - 1)]

    rig.provider.embed_documents = short

    result = await rig.index(asset_id)

    assert (result.outcome, result.code) == (Outcome.FAILED, "embedding_bad_response")
    assert await rig.chunks(asset_id) == []


# ---------- a rate limit is a pause, not a failed attempt ----------


@pytest.mark.asyncio
async def test_rate_limit_pauses_the_job_and_costs_no_attempt(client, owner, rig):
    ids = await _notes(client, 2)
    rig.provider.fail_next = _slow_down(retry_after=45)

    assert await rig.run() == {"status": "paused", "paused": 1}

    # One document met the refusal; it was given back, not failed.
    held = [s for s in [await rig.state(i) for i in ids] if s is not None]
    assert len(held) == 1
    (state,) = held
    assert (state.status, state.attempts, state.error_code) == ("pending", 0, None)
    assert state.lease_token is None
    # The wait is at least the configured interval, whatever the provider asked for.
    code, left = await job.paused(get_redis())
    assert code == "embedding_rate_limited"
    assert rig.conf.semantic_pause_seconds - 5 <= left <= rig.conf.semantic_pause_seconds
    assert await _seconds_until_retry(rig, state.asset_id) > rig.conf.semantic_pause_seconds - 5
    # While it lasts, nothing goes to the provider, for any document.
    calls = len(rig.provider.calls)
    assert await rig.run() == {"status": "paused"}
    assert len(rig.provider.calls) == calls

    await rig.skip_the_wait()
    assert await rig.run() == {"status": "idle", "indexed": 2}
    assert {(await rig.state(i)).attempts for i in ids} == {0}


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["embedding_rate_limited", "embedding_budget_day"])
async def test_a_longer_wait_asked_for_is_kept(client, owner, rig, code):
    (asset_id,) = await _notes(client, 1)
    rig.provider.fail_next = _slow_down(retry_after=3600, code=code)

    result = await rig.index(asset_id)

    assert (result.outcome, result.code, result.wait) == (Outcome.PAUSED, code, 3600)
    assert 3500 < await _seconds_until_retry(rig, asset_id) <= 3600
    assert (await rig.state(asset_id)).attempts == 0


@pytest.mark.asyncio
async def test_wait_is_capped_at_the_longest_retry_delay(client, owner, rig):
    rig.conf = semantic_conf(semantic_retry_max_seconds=900)
    (asset_id,) = await _notes(client, 1)
    rig.provider.fail_next = _slow_down(retry_after=10**6, code="embedding_budget_day")

    assert (await rig.index(asset_id)).wait == 900


def test_token_limit_per_minute_comes_from_the_configuration(monkeypatch):
    monkeypatch.setenv("ICS_SEMANTIC_TOKENS_PER_MINUTE", "777")
    monkeypatch.setenv("ICS_SEMANTIC_DAILY_TOKENS", "5000")

    conf = semantic_settings()
    provider = get_provider(conf)

    assert conf.semantic_tokens_per_minute == 777 and conf.semantic_daily_tokens == 5000
    assert provider is not None
    assert (provider._budget._per_minute, provider._budget._per_day) == (777, 5000)


# ---------- the run: time, the vector table, the codes ----------


@pytest.mark.asyncio
async def test_run_stops_between_documents_when_its_time_is_up(client, owner, rig):
    await _notes(client, 5)
    clock = [0.0]
    original = rig.provider.embed_documents

    async def slow(texts):
        clock[0] += 10
        return await original(texts)

    rig.provider.embed_documents = slow

    report = await job.run(
        rig.factory, rig.conf, rig.provider, get_redis(), seconds=25, clock=lambda: clock[0]
    )

    # The document in hand is always finished, and no new one is begun.
    assert report == {"status": "time", "indexed": 3}
    assert len(await rig.due()) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("problem", "dimensions"), [("vector_table_missing", None), ("vector_table_dimension", 1024)]
)
async def test_nothing_is_claimed_while_the_vector_table_does_not_fit(
    client, owner, rig, problem, dimensions
):
    asset_id = await create_note(client)
    if dimensions is None:
        await rig.sql("DROP TABLE chunk_embeddings")
    else:
        rig.conf = semantic_conf(semantic_dimensions=dimensions)

    assert await rig.run() == {"status": problem}

    assert await rig.state(asset_id) is None and rig.provider.calls == []


@pytest.mark.asyncio
async def test_unreadable_document_fails_with_a_code_and_never_its_text(
    client, owner, rig, monkeypatch
):
    asset_id = await create_note(client)

    async def broken(*_args, **_kwargs):
        raise RuntimeError(ECHOED_SNIPPET)

    monkeypatch.setattr(pipeline, "document_chunks", broken)
    with capture_logs() as logs:
        result = await rig.index(asset_id)

    assert (result.outcome, result.code) == (Outcome.FAILED, "source_unreadable")
    assert (await rig.state(asset_id)).error_code == "source_unreadable"
    assert ECHOED_SNIPPET not in str(logs)


@pytest.mark.asyncio
async def test_provider_words_never_reach_the_state_or_the_log(client, owner, rig):
    asset_id = await create_note(client)
    rig.provider.down = EmbeddingError("embedding_unavailable", ECHOED_SNIPPET, status=503)

    with capture_logs() as logs:
        await rig.index(asset_id)

    state = await rig.state(asset_id)
    assert state.error_code == "embedding_unavailable"
    assert ECHOED_SNIPPET not in str(logs) and ECHOED_SNIPPET not in repr(vars(state))


@pytest.mark.asyncio
async def test_unexpected_error_fails_the_document_not_the_job(client, owner, rig, monkeypatch):
    asset_id = await create_note(client)

    async def boom(*_args, **_kwargs):
        raise ZeroDivisionError

    monkeypatch.setattr(pipeline.vectors, "store_vectors", boom)

    result = await rig.index(asset_id)

    # The write failed as a whole: no chunks without vectors are left behind.
    assert (result.outcome, result.code) == (Outcome.FAILED, "index_failed")
    assert await rig.chunks(asset_id) == []


# ---------- what the operator sees ----------


@pytest.mark.asyncio
async def test_overview_counts_documents_and_names_the_reasons(client, owner, rig):
    ok, failing, waiting = await _notes(client, 3)
    await rig.index(ok)
    rig.provider.down = UNAVAILABLE
    await rig.index(failing)
    rig.provider.down = None
    await job.pause(get_redis(), 60, "embedding_rate_limited")

    async with rig.factory() as db:
        report = await job.overview(db, rig.conf, get_redis())

    assert report["states"]["ready"] == 1 and report["states"]["failed"] == 1
    assert report["failed_for"] == {"embedding_unavailable": 1}
    assert report["due"] == 1 and await rig.due() == [waiting]
    assert report["paused"]["code"] == "embedding_rate_limited"
    assert 0 < report["paused"]["seconds"] <= 60
    assert report["vector_table"] == "ok" and report["documents"] >= 3
    # Counts and codes only.
    assert "Handbook" not in str(report)
