"""Leaving a document out of the semantic index (ADR-0036, section 5): only the
people who manage it may decide, its chunks and vectors go, and the word
search is untouched. Also the operator commands that go with the job."""

# Fixtures come from `search_index_rig` and are used as parameters.
# ruff: noqa: F811
from __future__ import annotations

import json
from uuid import uuid4

import pytest
from sqlalchemy import select

from app import cli
from app.config import get_settings
from app.models import AssetShare, AuditLog
from app.redis_client import get_redis
from app.services.search_index import job
from tests.conftest import login_as, mk_admin, mk_user
from tests.search_index_rig import (  # noqa: F401
    CHUNKS,
    create_note,
    note,
    owner,
    rig,
)


def _switch(asset_id, enabled: bool):
    return {"url": f"/api/assets/{asset_id}/semantic-index", "json": {"enabled": enabled}}


async def _audit(session, asset_id) -> list[str]:
    rows = await session.scalars(
        select(AuditLog.action)
        .where(AuditLog.target == f"asset:{asset_id}", AuditLog.action.like("asset_semantic%"))
        .order_by(AuditLog.id)
    )
    return list(rows)


async def _found_by_words(client, asset_id) -> bool:
    r = await client.get("/api/assets/search-mcp", params={"q": "invoices"})
    assert r.status_code == 200, r.text
    return str(asset_id) in {item["id"] for item in r.json()["items"]}


@pytest.mark.asyncio
async def test_a_manager_switches_a_document_out_and_back(client, session, owner, rig):
    asset_id = await create_note(client)
    await rig.index(asset_id)
    assert await rig.vector_count(asset_id) == CHUNKS and await _found_by_words(client, asset_id)

    r = await client.put(**_switch(asset_id, False))

    assert r.status_code == 200, r.text
    assert (r.json()["semantic_index"], r.json()["noop"]) == ("disabled", False)
    # The chunks and the vectors are gone, and nothing is sent about it any more.
    assert await rig.chunks(asset_id) == [] and await rig.vector_count(asset_id) == 0
    state = await rig.state(asset_id)
    assert (state.status, state.indexed_version, state.lease_token) == ("disabled", None, None)
    assert await rig.due() == []
    calls = len(rig.provider.calls)
    assert await rig.run() == {"status": "idle"} and len(rig.provider.calls) == calls
    # The word search does not know the difference.
    assert await _found_by_words(client, asset_id)
    # Saying it again changes nothing, and is not audited twice.
    again = await client.put(**_switch(asset_id, False))
    assert again.json()["noop"] is True
    assert await _audit(session, asset_id) == ["asset_semantic_index_disabled"]

    r = await client.put(**_switch(asset_id, True))

    assert (r.json()["semantic_index"], r.json()["noop"]) == ("enabled", False)
    assert (await rig.state(asset_id)).status == "pending"
    assert await rig.due() == [asset_id]
    assert await rig.run() == {"status": "idle", "indexed": 1}
    assert len(await rig.chunks(asset_id)) == CHUNKS
    assert (await client.put(**_switch(asset_id, True))).json()["noop"] is True
    assert await _audit(session, asset_id) == [
        "asset_semantic_index_disabled",
        "asset_semantic_index_enabled",
    ]


@pytest.mark.asyncio
async def test_only_the_people_who_manage_a_document_may_switch_it(client, session, owner, rig):
    asset_id = await create_note(client)
    await rig.index(asset_id)
    stranger, viewer, editor = [await mk_user(session) for _ in range(3)]
    session.add_all(
        [
            AssetShare(asset_id=asset_id, user_id=viewer.id, role="viewer"),
            AssetShare(asset_id=asset_id, user_id=editor.id, role="editor"),
        ]
    )
    await session.commit()

    # Anyone who may not manage it is told it does not exist, whatever they may read.
    for other in (stranger, viewer, editor):
        await login_as(client, other)
        r = await client.put(**_switch(asset_id, False))
        assert r.status_code == 404 and r.json()["code"] == "asset_not_found"
        assert (await client.put(**_switch(asset_id, True))).status_code == 404
    assert len(await rig.chunks(asset_id)) == CHUNKS
    assert (await rig.state(asset_id)).status == "ready"

    client.cookies.clear()
    assert (await client.put(**_switch(asset_id, False))).status_code == 401

    # The owner, and an administrator, may, and the switch is theirs to take back.
    await login_as(client, owner)
    assert (await client.put(**_switch(asset_id, False))).status_code == 200
    await login_as(client, await mk_admin(session))
    assert (await client.put(**_switch(asset_id, True))).status_code == 200
    assert (await rig.state(asset_id)).status == "pending"
    assert await _audit(session, asset_id) == [
        "asset_semantic_index_disabled",
        "asset_semantic_index_enabled",
    ]


@pytest.mark.asyncio
async def test_a_document_can_be_left_out_before_it_was_ever_indexed(client, owner, rig):
    asset_id = await create_note(client)

    r = await client.put(**_switch(asset_id, False))

    assert r.status_code == 200 and r.json()["noop"] is False
    assert (await rig.state(asset_id)).status == "disabled"
    assert await rig.run() == {"status": "idle"} and rig.provider.calls == []
    assert (await rig.index(asset_id)).outcome.value == "skipped"


@pytest.mark.asyncio
async def test_unknown_document_is_not_found(client, owner):
    r = await client.put(**_switch(uuid4(), False))

    assert r.status_code == 404 and r.json()["code"] == "asset_not_found"


# ---------- the operator's commands ----------


@pytest.mark.asyncio
async def test_status_command_prints_counts_and_codes(
    client, session, owner, rig, capsys, monkeypatch
):
    # The command reads the process's settings: the same profile as the rig's.
    monkeypatch.setattr(get_settings(), "semantic_model", rig.conf.semantic_model)
    done, waiting = (
        await create_note(client),
        await create_note(client, note(Alpha="Other text here.")),
    )
    await rig.index(done)
    await job.pause(get_redis(), 60, "embedding_rate_limited")

    capsys.readouterr()  # the job's own log lines
    assert await cli.semantic_status(session.bind) == 0

    report = json.loads(capsys.readouterr().out)
    assert report["states"]["ready"] == 1 and report["due"] == 1
    assert report["paused"]["code"] == "embedding_rate_limited"
    assert report["vector_table"] == "ok" and await rig.due() == [waiting]


@pytest.mark.asyncio
async def test_reindex_command_forgets_chosen_documents_and_ends_the_wait_of_failed_ones(
    client, session, owner, rig, capsys
):
    kept, redone = await create_note(client), await create_note(client, note(Alpha="Redone alpha."))
    await rig.run()
    assert await rig.due() == []

    assert await cli.semantic_reindex([redone], False, session.bind) == 0
    assert "1 documents" in capsys.readouterr().out
    assert await rig.chunks(redone) == [] and len(await rig.chunks(kept)) == CHUNKS
    assert await rig.due() == [redone]

    await rig.run()
    await rig.sql(
        "UPDATE asset_index_state SET status = 'failed', attempts = 3, "
        "next_attempt_at = now() + interval '5 hours' WHERE asset_id = :id",
        id=kept,
    )
    assert await rig.due() == []
    assert await cli.semantic_reindex(None, True, session.bind) == 0
    assert "1 documents" in capsys.readouterr().out
    state = await rig.state(kept)
    assert (state.attempts, state.next_attempt_at) == (0, None)
    assert len(await rig.chunks(kept)) == CHUNKS and await rig.due() == [kept]

    assert await cli.semantic_reindex(None, False, session.bind) == 0
    assert await rig.chunks(kept) == [] and sorted(await rig.due()) == sorted([kept, redone])


@pytest.mark.asyncio
async def test_admins_read_the_state_of_the_index_over_http(client, session, owner, rig):
    asset_id = await create_note(client)
    await rig.index(asset_id)

    # The owner of a document is no administrator.
    assert (await client.get("/api/admin/semantic-index")).status_code == 403
    await login_as(client, await mk_admin(session))
    r = await client.get("/api/admin/semantic-index")

    assert r.status_code == 200, r.text
    report = r.json()
    assert report["states"]["ready"] == 1 and report["vector_table"] == "ok"
    assert report["paused"] is None and report["failed_for"] == {}
    # Counts and codes: no title and no text of any document.
    assert "Handbook" not in r.text and "invoices" not in r.text


@pytest.mark.asyncio
async def test_reindex_command_refuses_a_document_that_does_not_exist(
    client, session, owner, rig, capsys
):
    asset_id = await create_note(client)
    await rig.index(asset_id)
    missing = uuid4()

    assert await cli.semantic_reindex([asset_id, missing], False, session.bind) == 1

    assert str(missing) in capsys.readouterr().err
    # Nothing was changed for the document that does exist.
    assert len(await rig.chunks(asset_id)) == CHUNKS and await rig.due() == []
