"""One-off backfill for HTML bundles stored before their page text was indexed (ADR-0036).

A bundle written before its pages were converted has no `search_content`,
so the word index never saw its text, and one that went in through the JSON
upload while its scan was skipped sits at `clean` without ever having been
looked at. `backfill` gives each such bundle what a write gives it today
(`bundle_text.refresh`: page text, read size and scan), in small batches with a
pause, so the one-off load on the database stays modest.

The row is locked as `commit_new_version` locks it, so a version committed
meanwhile cannot receive the text of the one before it. The date of the last
change stays: `updated_at` orders lists and feeds the "changed since" filter,
and a backfill is no change to the document; `content_updated_at` is not
written at all. An admin's approval of a critical bundle stays when the rescan
finds the findings they approved and nothing else; a new critical finding sends
the bundle back to the review queue.

A bundle with no page or text file that converts keeps no text, so a plain run
looks at it again (its scan is the same each time).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal
from uuid import UUID

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm.attributes import flag_modified

from app import audit
from app.config import Settings
from app.models import Asset
from app.services import asset_security, bundle_text

log = structlog.get_logger(__name__)

ACTOR = "system:bundle-backfill"


@dataclass(frozen=True)
class StatusChange:
    """A bundle whose scan status, or whether it waits for an admin, changed."""

    slug: str
    before: str
    after: str
    held_before: bool
    held_after: bool


@dataclass
class Totals:
    batches: int = 0
    looked_at: int = 0
    with_text: int = 0
    without_text: int = 0
    # Without a read size before the run: stored without a scan (the JSON
    # upload used to skip it), or with no entry page text to measure.
    without_size: int = 0
    # Gone, deleted or already done when the lock came.
    skipped: int = 0
    failed: int = 0
    approvals_kept: int = 0
    approvals_lost: int = 0
    changes: list[StatusChange] = field(default_factory=list)

    @property
    def newly_held(self) -> int:
        return sum(c.held_after and not c.held_before for c in self.changes)


@dataclass(frozen=True)
class _Before:
    """What the rescan must not lose: the approval and what it covered."""

    status: str
    bypass: bool
    bypass_at: datetime | None
    bypass_by: UUID | None
    bypass_reason: str | None
    critical: frozenset[tuple[str, str]]
    read_tokens: int | None

    @classmethod
    def of(cls, asset: Asset) -> _Before:
        return cls(
            asset.security_status,
            asset.security_bypass,
            asset.security_bypass_at,
            asset.security_bypass_by,
            asset.security_bypass_reason,
            _critical(asset.security_report),
            asset.read_tokens,
        )


@dataclass(frozen=True)
class _Outcome:
    done: bool
    text: bool = False
    unsized: bool = False
    change: StatusChange | None = None
    approval: Literal["kept", "lost"] | None = None


def _critical(report: dict | None) -> frozenset[tuple[str, str]]:
    """Rule and file of each critical finding of a stored scan report."""
    findings = (report or {}).get("findings") or []
    return frozenset(
        (f.get("rule", ""), f.get("file", "")) for f in findings if f.get("severity") == "critical"
    )


def _keep_approval(asset: Asset, before: _Before) -> Literal["kept", "lost"] | None:
    """The scan resets the admin bypass because it approved a specific set of
    findings. Put it back when the new critical findings are within that set."""
    if not before.bypass or asset.security_status != "critical":
        return None
    if not _critical(asset.security_report) <= before.critical:
        return "lost"
    asset.security_bypass = True
    asset.security_bypass_at = before.bypass_at
    asset.security_bypass_by = before.bypass_by
    asset.security_bypass_reason = before.bypass_reason
    return "kept"


async def _next_ids(
    session: AsyncSession,
    after: UUID | None,
    size: int,
    *,
    rescan_all: bool,
    slugs: Collection[str] | None,
) -> list[UUID]:
    stmt = select(Asset.id).where(Asset.kind == "html_bundle", Asset.deleted_at.is_(None))
    if not rescan_all:
        stmt = stmt.where(Asset.search_content.is_(None))
    if slugs:
        stmt = stmt.where(Asset.slug.in_(slugs))
    if after is not None:
        stmt = stmt.where(Asset.id > after)
    return list((await session.scalars(stmt.order_by(Asset.id).limit(size))).all())


async def _process(
    session: AsyncSession, settings: Settings, asset_id: UUID, *, rescan_all: bool
) -> _Outcome:
    stmt = (
        select(Asset)
        .where(Asset.id == asset_id, Asset.kind == "html_bundle", Asset.deleted_at.is_(None))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not rescan_all:
        # A write may have given it text since the batch was chosen.
        stmt = stmt.where(Asset.search_content.is_(None))
    asset = await session.scalar(stmt)
    if asset is None:
        return _Outcome(done=False)
    before = _Before.of(asset)
    # Nobody is about to read these pages: they would only crowd out the pages
    # that are read from the shared cache.
    await bundle_text.refresh(asset, settings, session, actor=None, warm_cache=False)
    approval = _keep_approval(asset, before)
    # Named in the UPDATE with its own value, `updated_at` is not moved by its
    # `onupdate`. Set only now: the refresh reads (the CDN allow-list), and a
    # flush in the middle would write the flag alone and let the changes after
    # it move the date.
    flag_modified(asset, "updated_at")
    held_before = asset_security.held_for_review(before.status, before.bypass)
    held_after = asset_security.publication_blocked(asset)
    change = None
    if asset.security_status != before.status or held_before != held_after:
        change = StatusChange(
            asset.slug, before.status, asset.security_status, held_before, held_after
        )
        payload: dict[str, object] = {
            "from": before.status,
            "to": asset.security_status,
            "held": held_after,
        }
        if approval is not None:
            payload["approval"] = approval
        await audit.record(
            session,
            actor=ACTOR,
            action="bundle_rescanned",
            target=f"asset:{asset.id}",
            payload=payload,
        )
    # Written here, not at the commit, so a dry run meets the same database
    # errors a real one would.
    await session.flush()
    return _Outcome(
        done=True,
        text=bool(asset.search_content),
        unsized=before.read_tokens is None,
        change=change,
        approval=approval,
    )


async def backfill(
    factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    dry_run: bool = False,
    limit: int | None = None,
    batch_size: int = 10,
    pause: float = 1.0,
    rescan_all: bool = False,
    slugs: Collection[str] | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    progress: Callable[[Totals], None] | None = None,
) -> Totals:
    """Give the HTML bundles without page text what a write gives them now:
    text, read size and scan. `rescan_all` takes every bundle, not only those
    without text (after the conversion changed), and a bundle that cannot be
    converted this time loses its text until the next plain run. `slugs` limits
    the run to those bundles. `dry_run` does the same work and rolls each
    bundle back, so the totals say what a real run would change. A bundle is
    committed on its own; one that fails is logged and left as it was."""
    if batch_size < 1 or pause < 0 or (limit is not None and limit < 1):
        raise ValueError("batch_size and limit must be at least 1, pause at least 0")
    totals = Totals()
    after: UUID | None = None
    remaining = limit
    while remaining is None or remaining > 0:
        size = batch_size if remaining is None else min(batch_size, remaining)
        async with factory() as session:
            ids = await _next_ids(session, after, size, rescan_all=rescan_all, slugs=slugs)
        if not ids:
            break
        for asset_id in ids:
            await _one(factory, settings, asset_id, totals, dry_run=dry_run, rescan_all=rescan_all)
        after = ids[-1]
        totals.batches += 1
        if remaining is not None:
            remaining -= len(ids)
        if progress is not None:
            progress(totals)
        # A short batch was the last one: nothing to pause for.
        if len(ids) == size and (remaining is None or remaining > 0):
            await sleep(pause)
    log.info(
        "bundle_backfill_done",
        dry_run=dry_run,
        looked_at=totals.looked_at,
        failed=totals.failed,
        status_changes=len(totals.changes),
    )
    return totals


async def _one(
    factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    asset_id: UUID,
    totals: Totals,
    *,
    dry_run: bool,
    rescan_all: bool,
) -> None:
    async with factory() as session:
        try:
            outcome = await _process(session, settings, asset_id, rescan_all=rescan_all)
            if dry_run:
                await session.rollback()
            else:
                await session.commit()
        except Exception:
            await session.rollback()
            log.exception("bundle_backfill_failed", asset_id=str(asset_id))
            totals.failed += 1
            return
    if not outcome.done:
        totals.skipped += 1
        return
    totals.looked_at += 1
    if outcome.text:
        totals.with_text += 1
    else:
        totals.without_text += 1
    if outcome.unsized:
        totals.without_size += 1
    if outcome.change is not None:
        totals.changes.append(outcome.change)
    if outcome.approval == "kept":
        totals.approvals_kept += 1
    elif outcome.approval == "lost":
        totals.approvals_lost += 1


def report_lines(totals: Totals, *, dry_run: bool) -> list[str]:
    """What the operator reads after a run."""
    lines = ["DRY RUN: nothing was written." if dry_run else "Done."]
    lines.append(
        f"Bundles looked at: {totals.looked_at} in {totals.batches} batches "
        f"({totals.with_text} with page text, {totals.without_text} without)."
    )
    lines.append(f"Without a read size before the run: {totals.without_size}.")
    if totals.skipped or totals.failed:
        lines.append(
            f"Skipped (deleted, or done by a write meanwhile): {totals.skipped}. "
            f"Failed (see the log): {totals.failed}."
        )
    verb = "would change" if dry_run else "changed"
    lines.append(
        f"Scan status {verb} for {len(totals.changes)} bundles, "
        f"{totals.newly_held} of them {'would wait' if dry_run else 'now wait'} for an admin."
    )
    for change in totals.changes:
        held = " (waits for an admin)" if change.held_after else ""
        lines.append(f"  {change.slug}: {change.before} -> {change.after}{held}")
    if totals.approvals_kept or totals.approvals_lost:
        lines.append(
            f"Admin approvals kept: {totals.approvals_kept}. "
            f"Back in the review queue because of a new critical finding: {totals.approvals_lost}."
        )
    return lines
