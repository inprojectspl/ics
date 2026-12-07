"""Operational CLI: bootstrap admin, list outbox, etc.

Usage (inside container):
    python -m app.cli seed-admin --email admin@example.com --password 'StrongPass123!'
    python -m app.cli seed-user --email alice@example.com --password-env SEED_PASSWORD
    python -m app.cli outbox-tail
    python -m app.cli relations-rescan [--kind html_bundle]
    python -m app.cli bundle-backfill [--dry-run] [--limit 50]
    python -m app.cli microapps-grant-reader
    python -m app.cli semantic-init [--recreate]
    python -m app.cli semantic-status
    python -m app.cli semantic-reindex (--failed | --asset ID [--asset ID ...] | --all)
"""

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from app import passwords
from app.db import SessionLocal
from app.models import EmailOutbox, User


async def seed_admin(email: str, password: str, display_name: str | None) -> None:
    passwords.validate_password(password)
    async with SessionLocal() as s:
        existing = (
            await s.execute(select(User).where(User.email == email.lower()))
        ).scalar_one_or_none()
        if existing is not None:
            existing.role = "admin"
            existing.auth_method = "password"
            existing.password_hash = passwords.hash_password(password)
            existing.email_verified_at = datetime.now(UTC)
            print(f"updated existing user -> admin: {email}")
        else:
            s.add(
                User(
                    email=email.lower(),
                    display_name=display_name or email.split("@")[0],
                    role="admin",
                    auth_method="password",
                    password_hash=passwords.hash_password(password),
                    email_verified_at=datetime.now(UTC),
                )
            )
            print(f"created admin: {email}")
        await s.commit()


async def seed_user(email: str, password: str) -> None:
    """Create a password user once; an existing account is left untouched, so
    re-seeding never resets a password someone changed."""
    passwords.validate_password(password)
    async with SessionLocal() as s:
        existing = await s.scalar(select(User).where(User.email == email.lower()))
        if existing is not None:
            print(f"user exists, unchanged: {email}")
            return
        s.add(
            User(
                email=email.lower(),
                display_name=email.split("@")[0].capitalize(),
                role="user",
                auth_method="password",
                password_hash=passwords.hash_password(password),
                email_verified_at=datetime.now(UTC),
            )
        )
        await s.commit()
        print(f"created user: {email}")


async def outbox_tail(limit: int) -> None:
    async with SessionLocal() as s:
        rows = (
            (
                await s.execute(
                    select(EmailOutbox).order_by(EmailOutbox.created_at.desc()).limit(limit)
                )
            )
            .scalars()
            .all()
        )
        for r in rows:
            print(f"[{r.created_at.isoformat()}] {r.purpose} -> {r.to_email}")
            print(f"  subject: {r.subject}")
            print(f"  body: {r.body}")
            print()


async def relations_rescan(kinds: list[str] | None) -> None:
    from app.config import get_settings
    from app.services.relation_extraction import rescan_all

    async with SessionLocal() as s:
        t = await rescan_all(s, get_settings(), kinds=kinds)
    print(
        f"rescanned {t.assets} assets ({t.failed} failed): "
        f"{t.added} relations added, {t.removed} removed"
    )


async def bundle_backfill(
    *,
    dry_run: bool,
    limit: int | None,
    batch_size: int,
    pause: float,
    rescan_all: bool,
    slugs: list[str] | None,
) -> None:
    """Give HTML bundles stored without page text their text and scan (ADR-0036)."""
    from app.config import get_settings
    from app.services import bundle_backfill as service

    def progress(totals: service.Totals) -> None:
        print(f"batch {totals.batches}: {totals.looked_at} bundles so far", flush=True)

    totals = await service.backfill(
        SessionLocal,
        get_settings(),
        dry_run=dry_run,
        limit=limit,
        batch_size=batch_size,
        pause=pause,
        rescan_all=rescan_all,
        slugs=slugs,
        progress=progress,
    )
    for line in service.report_lines(totals, dry_run=dry_run):
        print(line)


async def semantic_init(recreate: bool, engine: AsyncEngine | None = None) -> int:
    """Create the vector table of the semantic index (ADR-0036, section 4):
    idempotent, with the dimension of `ICS_SEMANTIC_DIMENSIONS`. The database
    administrator creates the `vector` extension first; without it this says
    what to do. Returns the exit code. `engine` defaults to the application's."""
    from app.config import get_settings
    from app.db import engine as app_engine
    from app.services.search_index import indexer, vectors

    dimensions = get_settings().semantic_dimensions
    forgotten = 0
    try:
        async with (engine or app_engine).begin() as conn:
            outcome = await vectors.ensure_vector_table(conn, dimensions, recreate=recreate)
            if outcome != "unchanged":
                # A table that was made (again) holds no vectors, so what is
                # stored about the documents points at none: the job embeds them anew.
                forgotten = await indexer.forget_stored_index(conn)
    except vectors.VectorSetupError as exc:
        print(f"semantic-init: {exc}", file=sys.stderr)
        return 1
    print(f"vector table {vectors.TABLE}: {outcome} ({dimensions} dimensions)")
    if forgotten:
        print(f"{forgotten} documents will be embedded again by the indexing job")
    return 0


async def semantic_status(engine: AsyncEngine | None = None) -> int:
    """Print where the semantic index stands (ADR-0036, section 3): documents
    per state, how many are due, why the failed ones failed, whether the job is
    paused, whether the vector table fits. Counts and codes, never text."""
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.config import get_settings
    from app.db import engine as app_engine
    from app.redis_client import get_redis
    from app.services.search_index import job

    async with AsyncSession(engine or app_engine) as session:
        report = await job.overview(session, get_settings(), get_redis())
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


async def semantic_reindex(
    asset_ids: list[UUID] | None,
    failed: bool,
    engine: AsyncEngine | None = None,
) -> int:
    """Have documents indexed again (ADR-0036, section 3). `failed` ends the
    wait of every failed document and keeps what it has stored. Otherwise the
    given documents, or every document when `asset_ids` is None, forget their
    chunks and vectors and are embedded from scratch: a switched-off document
    stays off. The job picks them up on its next run."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.db import engine as app_engine
    from app.db import uuid_in
    from app.models import Asset
    from app.services.search_index import indexer

    factory = async_sessionmaker(engine or app_engine, expire_on_commit=False)
    async with factory() as session:
        if failed:
            count = await indexer.retry_failed(session)
        else:
            ids = asset_ids
            if ids is None:
                ids = list(
                    await session.scalars(select(Asset.id).where(Asset.deleted_at.is_(None)))
                )
            else:
                known = set(await session.scalars(select(Asset.id).where(uuid_in(Asset.id, ids))))
                if unknown := [str(asset_id) for asset_id in ids if asset_id not in known]:
                    print(
                        f"semantic-reindex: no such document: {', '.join(unknown)}", file=sys.stderr
                    )
                    return 1
            count = 0
            for start in range(0, len(ids), 500):
                count += await indexer.request_reindex(session, ids[start : start + 500])
                # One batch per transaction: the locks of a batch must not last
                # for the whole of a large instance.
                await session.commit()
        await session.commit()
    print(f"{count} documents will be indexed again")
    return 0


async def microapps_grant_reader() -> None:
    """Grants ICS_MICROAPPS_READER_ROLE read access to every provisioned app;
    new apps get it on publication."""
    from app.config import get_settings
    from app.models import MicroAppEnvironment, MicroAppSchemaBinding
    from app.services.micro_applications import provisioning

    settings = get_settings()
    reader = settings.microapps_reader_role
    if not reader:
        raise SystemExit("ICS_MICROAPPS_READER_ROLE is not set")
    async with SessionLocal() as s:
        rows = (
            await s.execute(
                select(MicroAppEnvironment.asset_hex, MicroAppEnvironment.environment)
                .join(
                    MicroAppSchemaBinding,
                    MicroAppSchemaBinding.environment_id == MicroAppEnvironment.id,
                )
                .where(MicroAppSchemaBinding.provisioned_at.is_not(None))
            )
        ).all()
    done = 0
    async with provisioning.provisioner(settings) as conn:
        for asset_hex, environment in rows:
            names = provisioning.Names.for_asset(
                asset_hex, environment, provisioning.apps_database(settings)
            )
            if not await conn.fetchval(
                "SELECT 1 FROM pg_namespace WHERE nspname = $1", names.schema
            ):
                continue
            if not await provisioning.grant_reader(conn, names, reader):
                raise SystemExit(f"role {reader} does not exist; create it first")
            done += 1
    print(f"{reader} can read {done} app schemas")


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _non_negative_float(value: str) -> float:
    number = float(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must not be negative")
    return number


def main() -> None:
    parser = argparse.ArgumentParser(prog="app.cli")
    sub = parser.add_subparsers(dest="cmd", required=True)

    s_admin = sub.add_parser("seed-admin")
    s_admin.add_argument("--email", required=True)
    s_admin.add_argument("--password", required=True)
    s_admin.add_argument("--display-name", default=None)

    s_user = sub.add_parser("seed-user", help="create a password user once (local profiles)")
    s_user.add_argument("--email", required=True)
    # The password comes from the environment so it stays out of `ps` and shell history.
    s_user.add_argument("--password-env", required=True)

    s_outbox = sub.add_parser("outbox-tail")
    s_outbox.add_argument("--limit", type=int, default=20)

    s_rescan = sub.add_parser(
        "relations-rescan", help="extract relations from current content again (ADR-0016)"
    )
    s_rescan.add_argument("--kind", action="append", default=None)

    s_backfill = sub.add_parser(
        "bundle-backfill",
        help="give HTML bundles without page text their text and scan (ADR-0036)",
    )
    s_backfill.add_argument(
        "--dry-run", action="store_true", help="do the work, roll it back and report"
    )
    s_backfill.add_argument(
        "--limit", type=_positive_int, default=None, help="stop after this many bundles"
    )
    s_backfill.add_argument("--batch-size", type=_positive_int, default=10)
    s_backfill.add_argument(
        "--pause", type=_non_negative_float, default=1.0, help="seconds between batches"
    )
    s_backfill.add_argument(
        "--all",
        action="store_true",
        dest="rescan_all",
        help="also bundles that already have text (after the conversion changed)",
    )
    s_backfill.add_argument(
        "--slug",
        action="append",
        dest="slugs",
        default=None,
        help="only this bundle (repeat for several), e.g. to try one before a full run",
    )

    s_semantic = sub.add_parser(
        "semantic-init",
        help="create the vector table of the semantic index; the extension is the DBA's step",
    )
    s_semantic.add_argument(
        "--recreate",
        action="store_true",
        help="drop the table when its dimension differs from ICS_SEMANTIC_DIMENSIONS",
    )

    sub.add_parser(
        "semantic-status", help="where the semantic index stands: counts per state, due, failed"
    )
    s_reindex = sub.add_parser(
        "semantic-reindex",
        help="index documents again: the failed ones now, chosen ones or all from scratch",
    )
    which = s_reindex.add_mutually_exclusive_group(required=True)
    which.add_argument("--failed", action="store_true", help="end the wait of failed documents")
    which.add_argument("--asset", action="append", type=UUID, help="a document id, repeatable")
    which.add_argument("--all", action="store_true", help="every document, from scratch")

    sub.add_parser("vapid-keygen", help="print a VAPID key pair for Web Push (ADR-0023)")
    sub.add_parser(
        "microapps-grant-reader", help="let ICS_MICROAPPS_READER_ROLE read every app's data"
    )

    args = parser.parse_args()
    if args.cmd == "seed-admin":
        asyncio.run(seed_admin(args.email, args.password, args.display_name))
    elif args.cmd == "seed-user":
        import os

        asyncio.run(seed_user(args.email, os.environ[args.password_env]))
    elif args.cmd == "outbox-tail":
        asyncio.run(outbox_tail(args.limit))
    elif args.cmd == "relations-rescan":
        asyncio.run(relations_rescan(args.kind))
    elif args.cmd == "bundle-backfill":
        asyncio.run(
            bundle_backfill(
                dry_run=args.dry_run,
                limit=args.limit,
                batch_size=args.batch_size,
                pause=args.pause,
                rescan_all=args.rescan_all,
                slugs=args.slugs,
            )
        )
    elif args.cmd == "microapps-grant-reader":
        asyncio.run(microapps_grant_reader())
    elif args.cmd == "semantic-init":
        raise SystemExit(asyncio.run(semantic_init(args.recreate)))
    elif args.cmd == "semantic-status":
        raise SystemExit(asyncio.run(semantic_status()))
    elif args.cmd == "semantic-reindex":
        raise SystemExit(asyncio.run(semantic_reindex(args.asset, args.failed)))
    elif args.cmd == "vapid-keygen":
        from app.services.notifications.channels import vapid

        private, public = vapid.generate()
        print(f"ICS_VAPID_PRIVATE_KEY={private}")
        print("ICS_VAPID_SUBJECT=mailto:ops@example.com")
        print(f"# public key (served to browsers): {public}")


if __name__ == "__main__":
    main()
