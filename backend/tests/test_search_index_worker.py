"""The index job in its worker (ADR-0036, section 3): its own queue, a run each
minute, a task that does nothing without a key, and nothing of it in the
workers that do not hold the key."""

# Fixtures come from `search_index_rig` and are used as parameters.
# ruff: noqa: F811
from __future__ import annotations

import pytest

from app.config import get_settings
from app.jobs.index_worker import IndexWorkerSettings
from app.jobs.ocr_worker import OcrWorkerSettings
from app.jobs.sheets_worker import WorkerSettings as SheetsWorkerSettings
from app.jobs.tasks import semantic
from app.jobs.worker import WorkerSettings
from tests.search_index_rig import (  # noqa: F401
    CHUNKS,
    create_note,
    owner,
    rig,
)


def _names(settings) -> set[str]:
    return {getattr(f, "name", getattr(f, "__name__", "")) for f in settings.functions}


def test_the_index_worker_has_its_own_queue_and_a_run_each_minute():
    (run,) = IndexWorkerSettings.cron_jobs

    assert IndexWorkerSettings.queue_name == get_settings().semantic_queue_name
    assert IndexWorkerSettings.queue_name not in {
        getattr(OcrWorkerSettings, "queue_name", None),
        getattr(SheetsWorkerSettings, "queue_name", None),
        "arq:queue",
    }
    assert run.coroutine is semantic.semantic_index
    assert (run.second, run.minute, run.hour) == (0, None, None)
    assert run.timeout_s == get_settings().semantic_run_timeout_seconds
    # One run at a time per worker: a second run meets the first at the claim anyway.
    assert IndexWorkerSettings.max_jobs == 1 and IndexWorkerSettings.keep_result == 0


def test_no_other_worker_runs_the_job():
    for other in (WorkerSettings, OcrWorkerSettings, SheetsWorkerSettings):
        assert "semantic_index" not in _names(other)
        assert not any("semantic" in cron.name for cron in getattr(other, "cron_jobs", []))


@pytest.mark.asyncio
async def test_a_run_without_a_key_does_nothing(monkeypatch):
    monkeypatch.setattr(get_settings(), "semantic_enabled", False)

    assert await semantic.semantic_index({}) == {"status": "off"}


@pytest.mark.asyncio
async def test_the_task_runs_the_job_with_the_workers_session_and_provider(
    client, owner, rig, monkeypatch
):
    asset_id = await create_note(client)
    monkeypatch.setattr(semantic, "get_settings", lambda: rig.conf)
    monkeypatch.setattr(semantic, "get_provider", lambda _settings: rig.provider)
    monkeypatch.setattr(semantic, "SessionLocal", rig.factory)

    assert await semantic.semantic_index({}) == {"status": "idle", "indexed": 1}

    assert len(await rig.chunks(asset_id)) == CHUNKS
