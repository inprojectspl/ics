"""Backfill of HTML bundles stored before their page text was indexed (ADR-0036):
batches with a pause, a dry run that writes nothing, a limit, repeated runs, the
dates of the last change left alone, a scan for bundles stored without one, and an
admin's approval that survives a rescan which finds the same findings."""

from __future__ import annotations

import sys
from datetime import UTC, datetime

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import undefer

from app import cli
from app.config import get_settings
from app.models import Asset, AuditLog
from app.services import asset_security, bundle_backfill, bundle_text
from tests.conftest import mk_admin, mk_asset, mk_user, put_blob

PAGE = (
    "<!doctype html><html><head><title>Report</title></head>"
    "<body><h1>Quarterly zebra report</h1><p>The zebra numbers are up.</p></body></html>"
)
RISKY = "<!doctype html><body><p>words</p><script>eval(atob('YWxlcnQoMSk='))</script></body>"


@pytest.fixture
def factory(session, monkeypatch):
    """Sessions of the per-test engine, for the service and for the CLI, which
    opens its own (see `cli_sessions` in `test_cli.py`)."""
    sessions = async_sessionmaker(session.bind, expire_on_commit=False)
    monkeypatch.setattr(cli, "SessionLocal", sessions)
    return sessions


async def _bundle(session, owner, page: str = PAGE, *, entry: str = "index.html") -> Asset:
    """A bundle as stored before its page text was indexed: files, no text, no
    read size, status `clean`."""
    asset = await mk_asset(session, owner, kind="html_bundle", entry_path=entry)
    await put_blob(asset, entry, page.encode())
    await session.commit()
    return asset


async def _approved(session, owner, admin) -> Asset:
    """A critical bundle whose findings an admin approved, stored before its
    page text was indexed."""
    asset = await _bundle(session, owner, RISKY)
    await bundle_text.refresh(asset, get_settings(), session, actor=None)
    assert asset.security_status == "critical"
    asset.security_bypass = True
    asset.security_bypass_at = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    asset.security_bypass_by = admin.id
    asset.security_bypass_reason = "reviewed by hand"
    asset.search_content = None
    asset.read_tokens = None
    await session.commit()
    return asset


async def _row(factory, asset: Asset) -> Asset:
    async with factory() as s:
        row = await s.scalar(
            select(Asset).options(undefer(Asset.search_content)).where(Asset.id == asset.id)
        )
    assert row is not None
    return row


async def _audit(session, asset: Asset) -> list[AuditLog]:
    rows = await session.scalars(
        select(AuditLog).where(
            AuditLog.action == "bundle_rescanned", AuditLog.target == f"asset:{asset.id}"
        )
    )
    return list(rows.all())


async def _run(factory, bundles, **kwargs) -> bundle_backfill.Totals:
    """Backfill of these bundles only: the database also holds the bundles of
    other tests, which a run over everything would take."""
    kwargs.setdefault("pause", 0)
    return await bundle_backfill.backfill(
        factory, get_settings(), slugs=[b.slug for b in bundles], **kwargs
    )


@pytest.mark.asyncio
async def test_backfill_gives_text_and_read_size_and_leaves_the_dates(session, factory, fs_storage):
    owner = await mk_user(session)
    asset = await _bundle(session, owner)
    edited = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)
    content_changed = datetime(2026, 1, 4, 9, 0, tzinfo=UTC)
    asset.updated_at = edited
    asset.content_updated_at = content_changed
    await session.commit()

    totals = await _run(factory, [asset])

    row = await _row(factory, asset)
    assert "zebra" in (row.search_content or "")
    assert row.read_tokens
    assert (row.security_status, row.version) == ("clean", 1)
    # A backfill is no change to the document: lists and "changed since" keep their order.
    assert row.updated_at == edited
    assert row.content_updated_at == content_changed
    assert (totals.looked_at, totals.with_text, totals.without_size) == (1, 1, 1)
    assert totals.changes == []


@pytest.mark.asyncio
async def test_a_second_run_finds_nothing_to_do(session, factory, fs_storage):
    owner = await mk_user(session)
    bundles = [await _bundle(session, owner), await _bundle(session, owner, RISKY)]

    first = await _run(factory, bundles)
    after_first = [await _row(factory, b) for b in bundles]
    second = await _run(factory, bundles)
    after_second = [await _row(factory, b) for b in bundles]

    assert (first.looked_at, first.batches) == (2, 1)
    assert (second.looked_at, second.batches) == (0, 0)

    def state(row: Asset) -> tuple:
        return (row.search_content, row.read_tokens, row.security_status, row.security_report)

    assert [state(r) for r in after_first] == [state(r) for r in after_second]
    assert [r.updated_at for r in after_first] == [r.updated_at for r in after_second]


@pytest.mark.asyncio
async def test_dry_run_lists_what_would_be_held_and_writes_nothing(session, factory, fs_storage):
    owner = await mk_user(session)
    risky = await _bundle(session, owner, RISKY)

    totals = await _run(factory, [risky], dry_run=True)

    assert [(c.slug, c.before, c.after, c.held_after) for c in totals.changes] == [
        (risky.slug, "clean", "critical", True)
    ]
    assert totals.newly_held == 1
    row = await _row(factory, risky)
    assert (row.security_status, row.search_content, row.read_tokens) == ("clean", None, None)
    assert await _audit(session, risky) == []
    lines = bundle_backfill.report_lines(totals, dry_run=True)
    assert lines[0].startswith("DRY RUN")
    assert f"  {risky.slug}: clean -> critical (waits for an admin)" in lines


@pytest.mark.asyncio
async def test_run_gives_the_right_status_to_a_bundle_stored_without_a_scan(
    session, factory, fs_storage
):
    owner = await mk_user(session)
    risky = await _bundle(session, owner, RISKY)

    totals = await _run(factory, [risky])

    row = await _row(factory, risky)
    assert row.security_status == "critical"
    assert asset_security.publication_blocked(row)
    assert totals.newly_held == 1
    assert [(e.actor, e.payload) for e in await _audit(session, risky)] == [
        ("system:bundle-backfill", {"from": "clean", "to": "critical", "held": True})
    ]


@pytest.mark.asyncio
async def test_admin_approval_stays_when_the_rescan_finds_the_same_findings(
    session, factory, fs_storage
):
    owner = await mk_user(session)
    admin = await mk_admin(session)
    asset = await _approved(session, owner, admin)

    totals = await _run(factory, [asset])

    row = await _row(factory, asset)
    assert row.security_status == "critical"
    assert row.security_bypass is True
    assert row.security_bypass_by == admin.id
    assert row.security_bypass_reason == "reviewed by hand"
    assert row.security_bypass_at == datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    assert not asset_security.publication_blocked(row)
    assert "words" in (row.search_content or "")
    assert (totals.approvals_kept, totals.approvals_lost, totals.changes) == (1, 0, [])
    assert await _audit(session, asset) == []


@pytest.mark.asyncio
async def test_approval_is_lost_when_a_new_critical_finding_appears(session, factory, fs_storage):
    owner = await mk_user(session)
    admin = await mk_admin(session)
    asset = await _approved(session, owner, admin)
    # A finding the admin never saw.
    await put_blob(asset, "extra.html", RISKY.encode())

    totals = await _run(factory, [asset])

    row = await _row(factory, asset)
    assert (row.security_bypass, row.security_bypass_by) == (False, None)
    assert asset_security.publication_blocked(row)
    assert (totals.approvals_kept, totals.approvals_lost) == (0, 1)
    assert [(c.before, c.after, c.held_before, c.held_after) for c in totals.changes] == [
        ("critical", "critical", False, True)
    ]
    assert [e.payload for e in await _audit(session, asset)] == [
        {"from": "critical", "to": "critical", "held": True, "approval": "lost"}
    ]


@pytest.mark.asyncio
async def test_bundle_whose_entry_is_not_a_page_is_scanned_and_looked_at_again(
    session, factory, fs_storage
):
    owner = await mk_user(session)
    asset = await _bundle(session, owner, '{"a": 1}', entry="data.json")

    first = await _run(factory, [asset])
    after_first = await _row(factory, asset)
    second = await _run(factory, [asset])
    after_second = await _row(factory, asset)

    # No page, no text: it stays a candidate, and each pass gives the same result.
    assert (first.looked_at, first.without_text) == (1, 1)
    assert (second.looked_at, second.without_text) == (1, 1)
    assert after_first.search_content is None
    assert after_first.security_report == after_second.security_report


@pytest.mark.asyncio
async def test_rescan_all_also_takes_bundles_that_have_text(session, factory, fs_storage):
    owner = await mk_user(session)
    asset = await _bundle(session, owner)
    asset.search_content = "stale text from an older conversion"
    asset.read_tokens = 7
    await session.commit()

    assert (await _run(factory, [asset])).looked_at == 0
    totals = await _run(factory, [asset], rescan_all=True)

    row = await _row(factory, asset)
    assert totals.looked_at == 1
    assert "zebra" in (row.search_content or "")
    assert row.read_tokens != 7


@pytest.mark.asyncio
async def test_deleted_bundles_and_other_kinds_are_left_alone(session, factory, fs_storage):
    owner = await mk_user(session)
    gone = await _bundle(session, owner)
    gone.deleted_at = datetime.now(UTC)
    note = await mk_asset(session, owner)
    live = await _bundle(session, owner)
    await session.commit()

    totals = await _run(factory, [gone, note, live])

    assert totals.looked_at == 1
    assert (await _row(factory, gone)).search_content is None
    assert (await _row(factory, live)).search_content


@pytest.mark.asyncio
async def test_batches_with_a_pause_between_them(session, factory, fs_storage):
    owner = await mk_user(session)
    bundles = [await _bundle(session, owner) for _ in range(3)]
    sleeps: list[float] = []
    seen: list[int] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    totals = await _run(
        factory,
        bundles,
        batch_size=2,
        pause=0.25,
        sleep=sleep,
        progress=lambda t: seen.append(t.looked_at),
    )

    assert (totals.looked_at, totals.batches) == (3, 2)
    # After the full batch only: the short one was the last.
    assert sleeps == [0.25]
    assert seen == [2, 3]


@pytest.mark.asyncio
async def test_limit_stops_after_that_many_bundles_in_id_order(session, factory, fs_storage):
    owner = await mk_user(session)
    bundles = sorted([await _bundle(session, owner) for _ in range(3)], key=lambda b: b.id)
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    first = await _run(factory, bundles, limit=2, batch_size=1, pause=0.5, sleep=sleep)
    done = [(await _row(factory, b)).search_content is not None for b in bundles]
    rest = await _run(factory, bundles)

    assert (first.looked_at, first.batches) == (2, 2)
    assert sleeps == [0.5]
    assert done == [True, True, False]
    assert rest.looked_at == 1


@pytest.mark.asyncio
async def test_a_bundle_that_fails_is_left_as_it_was_and_the_run_goes_on(
    session, factory, fs_storage, monkeypatch
):
    owner = await mk_user(session)
    bad = await _bundle(session, owner)
    good = await _bundle(session, owner)
    real = bundle_text.refresh

    async def refresh(asset, *args, **kwargs):
        if asset.id == bad.id:
            raise RuntimeError("storage is down")
        return await real(asset, *args, **kwargs)

    monkeypatch.setattr(bundle_text, "refresh", refresh)

    totals = await _run(factory, [bad, good])

    assert (totals.failed, totals.looked_at) == (1, 1)
    assert (await _row(factory, bad)).search_content is None
    assert (await _row(factory, good)).search_content


@pytest.mark.asyncio
async def test_a_bundle_that_got_its_text_meanwhile_is_skipped(
    session, factory, fs_storage, monkeypatch
):
    """A write between choosing the batch and locking the row has the newer
    text; the backfill must not convert over it."""
    owner = await mk_user(session)
    asset = await _bundle(session, owner)
    real = bundle_backfill._next_ids

    async def next_ids_then_write(db, after, size, **kwargs):
        ids = await real(db, after, size, **kwargs)
        async with factory() as other:
            await other.execute(
                update(Asset).where(Asset.id.in_(ids)).values(search_content="written meanwhile")
            )
            await other.commit()
        return ids

    monkeypatch.setattr(bundle_backfill, "_next_ids", next_ids_then_write)

    totals = await _run(factory, [asset])

    assert (totals.skipped, totals.looked_at) == (1, 0)
    assert (await _row(factory, asset)).search_content == "written meanwhile"


@pytest.mark.asyncio
@pytest.mark.parametrize("option", [{"batch_size": 0}, {"limit": 0}, {"pause": -1}])
async def test_options_out_of_range_are_refused(factory, option):
    with pytest.raises(ValueError, match="at least"):
        await bundle_backfill.backfill(factory, get_settings(), **option)


@pytest.mark.asyncio
async def test_cli_prints_the_report(session, factory, fs_storage, capsys):
    owner = await mk_user(session)
    risky = await _bundle(session, owner, RISKY)

    await cli.bundle_backfill(
        dry_run=True,
        limit=None,
        batch_size=10,
        pause=0.0,
        rescan_all=False,
        slugs=[risky.slug],
    )

    out = capsys.readouterr().out
    assert "DRY RUN: nothing was written." in out
    assert "Without a read size before the run: 1." in out
    assert f"{risky.slug}: clean -> critical (waits for an admin)" in out


def test_cli_main_passes_the_options(monkeypatch):
    calls: list[dict] = []

    async def fake(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(cli, "bundle_backfill", fake)
    argv = ["app.cli", "bundle-backfill", "--dry-run", "--limit", "5", "--batch-size", "3"]
    argv += ["--pause", "0.5", "--all", "--slug", "a", "--slug", "b"]
    monkeypatch.setattr(sys, "argv", argv)

    cli.main()

    assert calls == [
        {
            "dry_run": True,
            "limit": 5,
            "batch_size": 3,
            "pause": 0.5,
            "rescan_all": True,
            "slugs": ["a", "b"],
        }
    ]


@pytest.mark.parametrize(
    ("flag", "value"), [("--limit", "0"), ("--batch-size", "0"), ("--pause", "-1")]
)
def test_cli_main_refuses_a_number_out_of_range(monkeypatch, flag, value):
    monkeypatch.setattr(sys, "argv", ["app.cli", "bundle-backfill", flag, value])

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 2
