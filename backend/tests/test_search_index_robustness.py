"""Paths of the index job that its other tests leave out (ADR-0036, section 3):
a document whose chunks already match, a write that fails, a document that is
gone at the write, the breaker, a pause that is never cut short, when the job
last ran, the contract with the real provider class, and a vector table that
was made again."""

# Fixtures come from `search_index_rig` and are used as parameters.
# ruff: noqa: F811
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy.exc import OperationalError

from app import cli
from app.config import get_settings
from app.redis_client import get_redis
from app.services.search_index import indexer, job, pipeline, vectors
from app.services.search_index.pipeline import Outcome
from app.services.semantic import get_provider, openai_compat
from app.services.semantic.base import EmbeddingError
from tests.search_index_rig import (  # noqa: F401
    CHUNKS,
    DIMENSIONS,
    create_note,
    edit_note,
    note,
    owner,
    rig,
    semantic_conf,
)
from tests.semantic_helpers import RATE_LIMIT_BODY, answer

UNAVAILABLE = EmbeddingError("embedding_unavailable", "the gateway is down", status=503)


# ---------- paths that no other test takes ----------


@pytest.mark.asyncio
async def test_chunks_that_already_match_are_settled_without_any_work(client, owner, rig):
    asset_id = await create_note(client)
    await rig.index(asset_id)
    calls = list(rig.provider.calls)
    # The bookkeeping says "waiting" for a document whose chunks are current (a
    # claim given back after the work was done, say).
    await rig.sql(
        "UPDATE asset_index_state SET status = 'pending' WHERE asset_id = :id", id=asset_id
    )

    result = await rig.index(asset_id)

    assert result.outcome is Outcome.UNCHANGED
    assert rig.provider.calls == calls
    state = await rig.state(asset_id)
    assert (state.status, state.lease_token, state.attempts) == ("ready", None, 0)
    assert await rig.due() == []


@pytest.mark.asyncio
async def test_failing_write_leaves_the_old_index_whole(client, owner, rig, monkeypatch):
    asset_id = await create_note(client)
    await rig.index(asset_id)
    before = [(c.ordinal, c.text) for c in await rig.chunks(asset_id)]
    await edit_note(client, asset_id, note(Bravo="Bravo, changed so that a new index is written."))

    async def broken(*_args, **_kwargs):
        raise OperationalError("INSERT", {}, Exception("the database went away"))

    monkeypatch.setattr(pipeline.vectors, "store_vectors", broken)
    result = await rig.index(asset_id)

    assert (result.outcome, result.code) == (Outcome.FAILED, "write_failed")
    # One transaction: the chunks and the vectors of the version before are all still there.
    assert [(c.ordinal, c.text) for c in await rig.chunks(asset_id)] == before
    assert await rig.vector_count(asset_id) == CHUNKS
    state = await rig.state(asset_id)
    assert (state.status, state.attempts, state.indexed_version) == ("failed", 1, 1)


@pytest.mark.asyncio
async def test_document_that_is_gone_or_trashed_at_the_write_is_not_written(
    client, owner, rig, monkeypatch
):
    real = indexer.signature
    asset_id = await create_note(client)

    async def trashed(session, asset_id, **kwargs):
        live = await real(session, asset_id, **kwargs)
        return live and indexer.Signature(live.version, live.content_hash, live.card, True)

    monkeypatch.setattr(pipeline.indexer, "signature", trashed)
    result = await rig.index(asset_id)

    assert result.outcome is Outcome.GONE
    assert await rig.chunks(asset_id) == []
    state = await rig.state(asset_id)
    assert (state.status, state.lease_token) == ("pending", None)

    async def purged(*_args, **_kwargs):
        return None

    monkeypatch.setattr(pipeline.indexer, "signature", purged)
    assert (await rig.index(asset_id)).outcome is Outcome.GONE
    assert await rig.chunks(asset_id) == []


# ---------- the breaker, the pause, the last run ----------


@pytest.mark.asyncio
async def test_breaker_stops_at_three_and_leaves_the_rest_untouched(client, owner, rig):
    ids = [
        await create_note(client, note(Alpha=f"The alpha text number {n} of this document."))
        for n in range(5)
    ]
    rig.provider.down = UNAVAILABLE

    report = await rig.run()

    assert report == {"status": "provider", "failed": 3}
    assert len(rig.provider.calls) == 3
    untouched = [i for i in ids if await rig.state(i) is None]
    assert len(untouched) == 2


@pytest.mark.asyncio
async def test_pause_is_never_cut_short_by_a_shorter_one(rig):
    redis = get_redis()

    await job.pause(redis, 3600, "embedding_budget_day")
    await job.pause(redis, 120, "embedding_rate_limited")

    code, left = await job.paused(redis)
    assert code == "embedding_budget_day" and left > 3500
    # A longer one does replace it.
    await job.pause(redis, 7200, "embedding_budget_day")
    assert (await job.paused(redis))[1] > 7000


@pytest.mark.asyncio
async def test_report_says_when_the_job_last_ran(client, owner, rig):
    await create_note(client)
    async with rig.factory() as db:
        assert (await job.overview(db, rig.conf, get_redis()))["last_run"] is None

    await rig.run()

    async with rig.factory() as db:
        last = (await job.overview(db, rig.conf, get_redis()))["last_run"]
    assert last["status"] == "idle" and last["counts"] == {"indexed": 1}
    assert abs(datetime.fromisoformat(last["at"]) - datetime.now(UTC)) < timedelta(minutes=1)


# ---------- the real provider class meets the job ----------


class _NoWaiting:
    """The `asyncio` module as the provider module sees it, with a `sleep` that
    does not wait: the pauses between its tries, and no other sleep of the
    process (the module object itself is shared, so patching it would also turn
    the heartbeat of the job into a busy loop)."""

    def __getattr__(self, name):
        return getattr(asyncio, name)

    async def sleep(self, _seconds: float) -> None:
        return None


def _provider(monkeypatch, handler):
    """The provider the settings describe, on a transport made here and without
    real waiting between its tries."""
    monkeypatch.setattr(openai_compat, "asyncio", _NoWaiting())
    monkeypatch.setattr(
        openai_compat.OpenAICompatibleProvider, "transport", httpx.MockTransport(handler)
    )
    provider = get_provider(semantic_conf(semantic_dimensions=DIMENSIONS))
    assert provider is not None
    return provider


@pytest.mark.asyncio
async def test_http_429_from_the_gateway_pauses_the_job_without_an_attempt(
    client, owner, rig, monkeypatch
):
    rig.provider = _provider(
        monkeypatch,
        lambda request: httpx.Response(429, json=RATE_LIMIT_BODY, headers={"Retry-After": "600"}),
    )
    asset_id = await create_note(client)

    report = await rig.run()

    assert report == {"status": "paused", "paused": 1}
    state = await rig.state(asset_id)
    assert (state.status, state.attempts, state.error_code) == ("pending", 0, None)
    code, left = await job.paused(get_redis())
    assert code == "embedding_rate_limited" and 500 < left <= 600


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "code"),
    [(503, "embedding_unavailable"), (401, "embedding_auth"), (400, "embedding_rejected")],
)
async def test_other_gateway_refusals_are_counted_failures_with_their_own_code(
    client, owner, rig, monkeypatch, status, code
):
    rig.provider = _provider(
        monkeypatch, lambda request: httpx.Response(status, json={"error": {"message": "no"}})
    )
    asset_id = await create_note(client)

    result = await rig.index(asset_id)

    assert (result.outcome, result.code) == (Outcome.FAILED, code)
    assert (await rig.state(asset_id)).attempts == 1


@pytest.mark.asyncio
async def test_answers_of_the_gateway_become_the_chunks_vectors(client, owner, rig, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        texts = json.loads(request.content)["input"]
        vectors_ = [[1.0] + [0.0] * (DIMENSIONS - 1) for _ in texts]
        return httpx.Response(200, json=answer(vectors_, "test-embedding"))

    rig.provider = _provider(monkeypatch, handler)
    asset_id = await create_note(client)

    result = await rig.index(asset_id)

    assert result.outcome is Outcome.INDEXED and result.embedded == CHUNKS
    assert await rig.vector_count(asset_id) == CHUNKS


# ---------- a vector table that was made again ----------


@pytest.mark.asyncio
async def test_new_vector_table_has_every_document_embedded_again(
    client, session, owner, rig, capsys, monkeypatch
):
    asset_id = await create_note(client)
    await rig.index(asset_id)
    assert await rig.vector_count(asset_id) == CHUNKS
    # The extension was dropped with CASCADE: the table is left without its vector column.
    await session.commit()
    await rig.sql("DROP EXTENSION vector CASCADE")
    await rig.sql("CREATE EXTENSION vector")
    assert await vectors.table_dimensions(session) is None
    monkeypatch.setattr(get_settings(), "semantic_dimensions", DIMENSIONS)
    capsys.readouterr()

    assert await cli.semantic_init(True, session.bind) == 0

    assert "1 documents will be embedded again" in capsys.readouterr().out
    # What was stored pointed at vectors that are gone: it is forgotten, and the job redoes it.
    assert await rig.chunks(asset_id) == []
    assert await rig.due() == [asset_id]
    assert await rig.run() == {"status": "idle", "indexed": 1}
    assert await rig.vector_count(asset_id) == CHUNKS
