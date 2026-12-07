"""Creating a new asset version: the only code that bumps `asset.version`.

`commit_new_version` locks the asset row so concurrent writers cannot both
claim v{n+1}. A failure before the commit removes the new tree only while the
lock is certainly still held; otherwise the next writer clears it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from typing import Any
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app import audit, permissions, quota, search
from app.bundle_extract import extract_to_storage
from app.bundle_scan import prompt_injection
from app.collections_io import derive_entry_path, read_markdown_files
from app.config import Settings
from app.constants import MICRO_APPLICATION
from app.domain_errors import ConflictError, InvalidInputError, NotFoundError
from app.models import Asset, AssetVersion, PublicationReceipt, User
from app.services import (
    asset_security,
    binding_publications,
    bundle_text,
    documents,
    ocr,
    publications,
    read_size,
    relation_extraction,
)
from app.services.notifications import events as notification_events
from app.services.upload import ByteBudget, ReadableFile, one_chunk, put_all
from app.storage import Storage, delete_prefixes, storage_from_url
from app.util import now as utc_now

# Author's note on a version (the equivalent of a commit message).
CHANGE_NOTE_MAX_CHARS = 1000


@dataclass(frozen=True)
class VersionDraft:
    """What a stage gets: the locked asset (still at the current version) and
    the storage holding its current tree and the empty tree it must fill."""

    asset: Asset
    storage: Storage

    @property
    def version(self) -> int:
        return self.asset.version + 1

    @property
    def base_prefix(self) -> str:
        return f"{self.asset.storage_prefix}/v{self.asset.version}"

    @property
    def prefix(self) -> str:
        return f"{self.asset.storage_prefix}/v{self.version}"


@dataclass(frozen=True)
class StagedTree:
    """What a stage wrote. `size_bytes` of `None` keeps the recorded size
    (legacy rows without one); `entry_path` of `None` keeps the current entry."""

    size_bytes: int | None
    entry_path: str | None = None
    file_count: int | None = None


@dataclass(frozen=True)
class NewVersion:
    version: int
    size_bytes: int | None
    entry_path: str | None
    file_count: int | None
    security: dict | None
    # Exact committed HTTP result. Replay does not rescan or read current asset
    # metadata into this result; `security` is only the scan of this execution.
    publication_result: dict | None = None


Stage = Callable[[VersionDraft], Awaitable[StagedTree]]
AuditPayload = Callable[[NewVersion], dict[str, Any]]
# Runs after the version row is added, before the commit: whatever it adds to
# the session commits atomically with the new version.
BeforeCommit = Callable[[AssetVersion], Awaitable[None]]


async def commit_new_version(
    session: AsyncSession,
    asset: Asset,
    settings: Settings,
    *,
    stage: Stage,
    actor: User | str,
    audit_action: str,
    audit_payload: AuditPayload,
    created_by: UUID | None = None,
    change_note: str | None = None,
    expected_version: int | None = None,
    publication: publications.VersionPublication | None = None,
    binding_publication: binding_publications.BindingPublication | None = None,
    before_commit: BeforeCommit | None = None,
) -> NewVersion:
    """Write a new version of `asset` with `stage` and commit the session.

    `created_by` defaults to the acting user. The commit also saves whatever
    else the caller changed in the session (the CI sync relies on it).
    `expected_version` compares against the locked row before touching storage;
    omitting it preserves the existing serialized-write behavior.

    A `micro_application` package version is only history: activation,
    migrations and the "updated" notification belong to its publication
    operation (`services.micro_applications.publish`), which links itself to
    the version through `before_commit` in this same commit.
    """
    user = actor if isinstance(actor, User) else None
    if binding_publication is not None and (
        publication is not None or actor != f"binding:{binding_publication.binding_id}"
    ):
        raise ConflictError("publication_conflict", "binding publication principal mismatch")
    payload_hash = None
    if publication is not None:
        if user is None or publication.scope.principal_id != user.id:
            raise ConflictError(
                "publication_conflict", "publication principal does not match actor"
            )
        payload_hash = publications.canonical_hash(
            {
                "schema_version": publications.SCHEMA_VERSION,
                "operation": "new_version",
                "asset_id": str(asset.id),
                "expected_version": expected_version,
                "change_note": (change_note or "").strip() or None,
                "payload": publication.payload_hash,
            }
        )
        receipt = await publications.lock_and_replay(session, publication.scope, user, payload_hash)
        if receipt is not None:
            await permissions.get_owned_asset_by_id(session, asset.id, user)
            saved = receipt.result
            return NewVersion(
                version=receipt.version,
                size_bytes=saved["size_bytes"],
                entry_path=saved["entry_path"],
                file_count=saved["file_count"],
                security=None,
                publication_result=saved,
            )
    await session.refresh(asset, with_for_update=True)
    micro_app = asset.kind == MICRO_APPLICATION
    if publication is not None:
        if expected_version is None:
            raise InvalidInputError("invalid_version", "publication requires expected_version")
        if asset.project_id != publication.scope.project_id:
            raise ConflictError("publication_conflict", "publication project changed while waiting")
        assert user is not None
        if asset.project_id is not None:
            await permissions.assert_project_contributor(
                session, user, asset.project_id, refresh=True
            )
        await permissions.get_owned_asset_by_id(session, asset.id, user)
    if expected_version is not None and expected_version != asset.version:
        raise ConflictError(
            "version_conflict",
            "the asset version changed; reload it before retrying the write",
            field="expected_version",
        )
    if created_by is None and user is not None:
        created_by = user.id
    draft = VersionDraft(asset=asset, storage=storage_from_url(settings.storage_url))
    version, prefix = draft.version, draft.prefix
    # Read before anything can expire the row: a rollback does.
    derived = (
        documents.derived_prefix(asset.storage_prefix, version)
        if documents.is_document(asset.kind)
        else None
    )
    # Leftovers of an earlier attempt at this version that could not clean up.
    await _clear_version_files(draft.storage, prefix, derived)
    try:
        staged = await stage(draft)
        grows = await _enforce_limits(session, asset, staged, settings)
        converted = None
        ocr_run = None
        if documents.is_document(asset.kind):
            converted = await documents.ingest(
                draft.storage,
                kind=asset.kind,
                storage_prefix=asset.storage_prefix,
                version=version,
                entry_path=staged.entry_path or asset.entry_path or "",
                settings=settings,
            )

        asset.version = version
        asset.content_updated_at = utc_now()
        asset.content_updated_by = created_by
        # The cached outline describes the previous version; the sweeper
        # only rebuilds rows that are not `fresh`.
        asset.outline_status = "stale"
        if staged.size_bytes is not None:
            asset.size_bytes = staged.size_bytes
        if staged.entry_path is not None:
            asset.entry_path = staged.entry_path
        version_row = AssetVersion(
            asset_id=asset.id,
            version=version,
            storage_prefix=prefix,
            size_bytes=asset.size_bytes,
            created_by=created_by,
            change_note=(change_note or "").strip() or None,
        )
        session.add(version_row)
        if micro_app:
            # No scan, search text, read size or relations from package files:
            # handlers and author notes must not surface as snippets, outlines
            # or agent context for someone who may only use the app.
            result = NewVersion(
                version=version,
                size_bytes=asset.size_bytes,
                entry_path=asset.entry_path,
                file_count=staged.file_count,
                security=None,
            )
            await session.flush()
            if before_commit is not None:
                await before_commit(version_row)
            await audit.record(
                session,
                actor=actor,
                action=audit_action,
                target=f"asset:{asset.id}",
                payload=audit_payload(result),
            )
        else:
            if asset.kind == "html_bundle":
                # Scan, search text and read size, from one conversion of the bundle's pages.
                security = await bundle_text.refresh(asset, settings, session, actor=user)
            else:
                # Markdown is read once for the prompt-injection scan and the search blob.
                sources = (
                    await read_markdown_files(asset, settings)
                    if prompt_injection.is_markdown_kind(asset.kind)
                    else None
                )
                security = await asset_security.scan_and_apply(
                    asset, settings, session, actor=user, markdown_sources=sources
                )
                if converted is not None:
                    # The text is at hand; re-reading it would cost a derived-file
                    # round trip for nothing.
                    asset.search_content = documents.search_content_of(asset.kind, converted)
                    ocr_run = ocr.queue_after_write(
                        session, asset, version, converted, settings, requested_by=created_by
                    )
                else:
                    await search.refresh_search_content(asset, settings, sources=sources)
                await read_size.refresh_read_tokens(
                    asset, settings, sources=sources, converted=converted
                )
            await relation_extraction.extract_from_content(
                session, asset, settings, user.id if user else created_by, converted=converted
            )
            result = NewVersion(
                version=version,
                size_bytes=asset.size_bytes,
                entry_path=asset.entry_path,
                file_count=staged.file_count,
                security=security,
                publication_result=(
                    {
                        "id": str(asset.id),
                        "version": version,
                        "entry_path": asset.entry_path,
                        "file_count": staged.file_count,
                        "size_bytes": asset.size_bytes,
                        "security_status": asset.security_status,
                    }
                    if publication is not None
                    else None
                ),
            )
            await audit.record(
                session,
                actor=actor,
                action=audit_action,
                target=f"asset:{asset.id}",
                payload=audit_payload(result),
            )
            if publication is not None:
                assert payload_hash is not None and result.publication_result is not None
                session.add(
                    PublicationReceipt(
                        **asdict(publication.scope),
                        schema_version=publications.SCHEMA_VERSION,
                        payload_hash=payload_hash,
                        asset_id=asset.id,
                        version=version,
                        result=result.publication_result,
                    )
                )
            if binding_publication is not None:
                result = replace(
                    result,
                    publication_result=binding_publications.record_result(
                        session, binding_publication, asset, result
                    ),
                )
        if grows is not None:
            # Last, so the owner's row is locked only for the commit.
            await quota.assert_within_quota(session, grows.id, grows.storage_quota_bytes)
    except Exception as exc:
        # A database error may already have rolled the transaction back and
        # released the row lock (a failed flush does), so another writer can
        # own this prefix by now. Leave the files then: the next writer clears
        # its prefixes before staging, under the lock.
        if not isinstance(exc, SQLAlchemyError) and session.is_active:
            await _clear_version_files(draft.storage, prefix, derived)
        raise
    # No cleanup after a failed commit either, for the same reason.
    await session.commit()
    if micro_app:
        return result
    await ocr.enqueue(ocr_run, settings)
    # A CI sync has no user actor: its versions notify everyone watching.
    await notification_events.emit_updated(asset, version, user, settings)
    return result


async def _clear_version_files(storage: Storage, prefix: str, derived: str | None) -> None:
    await delete_prefixes(storage, [p for p in (prefix, derived) if p is not None])


async def _enforce_limits(
    session: AsyncSession, asset: Asset, staged: StagedTree, settings: Settings
) -> User | None:
    """The owner pays for the asset, whoever edits it, so both limits are the
    owner's. Only growth is checked: shrinking an asset is always allowed,
    even for an owner who is already over quota. Returns the owner when the
    asset grows, for the locked check before the commit."""
    if staged.size_bytes is None:
        return None
    owner = await session.get(User, asset.owner_id)
    if owner is None:
        return None
    if documents.is_document(asset.kind):
        documents.assert_size(asset.kind, staged.size_bytes, settings)
    if asset.kind == "html_bundle":
        quota.assert_bundle_fits(
            total_bytes=staged.size_bytes, bundle_max_bytes=owner.bundle_max_bytes
        )
    growth = staged.size_bytes - (asset.size_bytes or 0)
    if growth <= 0:
        return None
    await quota.assert_can_grow(
        session,
        owner.id,
        incoming_bytes=growth,
        quota_bytes=owner.storage_quota_bytes,
        lock=False,
    )
    return owner


# Stages


def edit_files(
    *,
    put: Mapping[str, bytes] | None = None,
    delete: Collection[str] = (),
    entry_path: str | None = None,
    carry_over: bool = True,
) -> Stage:
    """Per-file edit: carry the current tree over, then delete and write the
    given paths. Measure the staged tree while the version lock is held;
    caller-side deltas may describe a version another writer has replaced.
    `carry_over=False` skips the copy when the write replaces the whole tree."""

    async def _stage(draft: VersionDraft) -> StagedTree:
        if carry_over:
            await draft.storage.copy_prefix(draft.base_prefix, draft.prefix)
        for rel in delete:
            await draft.storage.delete(f"{draft.prefix}/{rel}")
        for rel, data in (put or {}).items():
            await draft.storage.put(f"{draft.prefix}/{rel}", one_chunk(data))
        size = sum(n for _, n in await draft.storage.list_prefix_stats(f"{draft.prefix}/"))
        return StagedTree(size_bytes=size, entry_path=entry_path)

    return _stage


def write_uploads(
    pairs: Sequence[tuple[ReadableFile, str]], *, max_bytes: int, entry_path: str | None = None
) -> Stage:
    """Full replacement from uploaded `(file, rel_path)` pairs; `entry_path`
    (already checked against them) overrides the derived entry file."""

    async def _stage(draft: VersionDraft) -> StagedTree:
        results = await put_all(
            draft.storage, draft.prefix, pairs, ByteBudget(max_bytes, "too large")
        )
        written = [rel for rel, _ in results]
        return StagedTree(
            size_bytes=sum(size for _, size in results),
            entry_path=entry_path or derive_entry_path(draft.asset.kind, written),
            file_count=len(written),
        )

    return _stage


def copy_version(source_prefix: str) -> Stage:
    """Restore: copy an older version's tree forward as the new version."""

    async def _stage(draft: VersionDraft) -> StagedTree:
        try:
            total = await draft.storage.copy_prefix(source_prefix, draft.prefix)
        except FileNotFoundError:
            raise NotFoundError("version_files_missing", "version files are gone") from None
        keys = await draft.storage.list_prefix(f"{draft.prefix}/")
        rel_paths = [k.removeprefix(f"{draft.prefix}/") for k in keys]
        return StagedTree(
            size_bytes=total,
            entry_path=derive_entry_path(draft.asset.kind, rel_paths),
            file_count=len(rel_paths),
        )

    return _stage


def extract_bundle(bundle_bytes: bytes, settings: Settings) -> Stage:
    """CI sync: unpack a signed tar.gz as the new version. The content must
    match the asset's kind, so a vault cannot be replaced with an HTML bundle."""

    async def _stage(draft: VersionDraft) -> StagedTree:
        written, total = await extract_to_storage(
            bundle_bytes=bundle_bytes,
            storage=draft.storage,
            dest_prefix=draft.prefix,
            max_files=settings.max_files_per_bundle,
            max_total_bytes=settings.max_asset_bytes,
        )
        if not written:
            raise InvalidInputError("no_files", "the bundle contains no files")
        return StagedTree(
            size_bytes=total,
            entry_path=derive_entry_path(draft.asset.kind, written),
            file_count=len(written),
        )

    return _stage
