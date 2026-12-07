"""Index state and chunks of the semantic search channel (ADR-0036).

Derived data: the documents stay the source of truth. A state row says what
the stored chunks of a document were built from, so staleness is read by
comparing it with the live `assets` row, and both tables go with the document
by foreign-key cascade (a purge, the deletion of an account). The vectors
live in a table of their own, created by a command when the feature is
switched on, because `pgvector` is optional.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import TIMESTAMP
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models._helpers import sql_in_list

# The CHECK constraints mirror these sets.
INDEX_STATUSES: tuple[str, ...] = ("pending", "running", "ready", "failed", "disabled")
CHUNK_KINDS: tuple[str, ...] = ("card", "text")


class AssetIndexState(Base):
    """One row per document: what its chunks were built from and where the
    background job stands with it.

    `indexed_version`, `content_hash` and `card_fingerprint` name the version,
    the text and the card (title, summary, tags) the stored chunks describe;
    the job compares them, and the profile (`model`, `dimension`,
    `chunker_version`), with the live row. Change of content is read from the
    existing `assets.version` and `assets.content_hash`, so `assets` has no
    column of its own for it. `content_hash` is NULL when the document had no
    text (an app, an empty file): compare it with `IS NOT DISTINCT FROM`.
    `indexed_version` NULL means nothing is indexed yet, and the profile is
    NULL until then.

    `status`: `pending` waits for the job, `running` is held under a lease,
    `ready` has chunks that match the columns above, `failed` is retried at
    `next_attempt_at` (nothing stays failed for good), `disabled` was
    excluded by a manager and has no chunks. `attempts` counts failures in a
    row. `lease_token` is drawn per claim, so a process that outlived its
    lease matches no row; `lease_expires_at` frees an abandoned claim;
    `heartbeat_at` is the last sign of life of the running process.
    `error_code` is a stable code, never text of a document."""

    __tablename__ = "asset_index_state"
    __table_args__ = (
        CheckConstraint(
            f"status IN ({sql_in_list(INDEX_STATUSES)})", name="ck_asset_index_state_status"
        ),
    )

    # The primary key leads with the foreign key, so it serves the cascade.
    asset_id: Mapped[UUID] = mapped_column(
        ForeignKey("assets.id", ondelete="CASCADE"), primary_key=True
    )
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    model: Mapped[str | None] = mapped_column(String(128))
    dimension: Mapped[int | None] = mapped_column(Integer)
    chunker_version: Mapped[int | None] = mapped_column(Integer)
    indexed_version: Mapped[int | None] = mapped_column(Integer)
    content_hash: Mapped[str | None] = mapped_column(Text)
    card_fingerprint: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    next_attempt_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    lease_token: Mapped[str | None] = mapped_column(String(64))
    lease_expires_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    heartbeat_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(64))


class AssetChunk(Base):
    """A chunk of the current version of a document, in the order of its
    text (`ordinal`). Earlier versions are not indexed. `kind` `card` is the
    document card every document has, `text` a piece of its content.

    The locator opens the place with the versioned read: `path` is the file
    of a collection or bundle (NULL for a single file), `start_line` and
    `end_line` a 1-based inclusive range like `lines=N-M`, `page` a page of a
    PDF or an office document, `anchor` the heading anchor of the outline.
    `id` is what the vector table references. The rows of a document are
    replaced together with its state row, so they always describe its
    `indexed_version`."""

    __tablename__ = "asset_chunks"
    __table_args__ = (
        # Leads with `asset_id`, so it also serves the cascade from `assets`.
        UniqueConstraint("asset_id", "ordinal", name="uq_asset_chunks_asset_ordinal"),
        CheckConstraint(f"kind IN ({sql_in_list(CHUNK_KINDS)})", name="ck_asset_chunks_kind"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    asset_id: Mapped[UUID] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"))
    ordinal: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(16))
    path: Mapped[str | None] = mapped_column(Text)
    start_line: Mapped[int | None] = mapped_column(Integer)
    end_line: Mapped[int | None] = mapped_column(Integer)
    page: Mapped[int | None] = mapped_column(Integer)
    anchor: Mapped[str | None] = mapped_column(Text)
    text: Mapped[str] = mapped_column(Text)
    token_estimate: Mapped[int] = mapped_column(Integer)
