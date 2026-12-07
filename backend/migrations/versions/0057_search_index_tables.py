"""index state and chunk tables of the semantic search channel

Revision ID: 0057
Revises: 0056
Create Date: 2026-12-01

The first schema step of the semantic channel (ADR-0036). `asset_index_state`
holds one row per document: the index profile, the version, content hash and
card fingerprint its chunks were built from, and the status, retry time,
lease and heartbeat of the background job. `asset_chunks` holds the chunks of
the current version with the locator that opens each of them. Both cascade
from `assets`, so a purge and the deletion of an account remove their rows.

Nothing reads or writes these tables yet: the chunker and the indexing job
come next, and the vector table is created by a command when the feature is
switched on, since `pgvector` is optional. No vector type is used here, so
the migration runs on a database without the extension. `assets` gets no
column and is not rewritten: a change of content is read from its existing
`version` and `content_hash` (migration 0040).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0057"
down_revision: str | None = "0056"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    ts = postgresql.TIMESTAMP(timezone=True)
    # The primary key leads with the foreign key, so it serves the cascade.
    op.create_table(
        "asset_index_state",
        sa.Column(
            "asset_id",
            sa.Uuid(),
            sa.ForeignKey("assets.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("status", sa.String(16), server_default="pending", nullable=False),
        sa.Column("model", sa.String(128), nullable=True),
        sa.Column("dimension", sa.Integer(), nullable=True),
        sa.Column("chunker_version", sa.Integer(), nullable=True),
        sa.Column("indexed_version", sa.Integer(), nullable=True),
        sa.Column("content_hash", sa.Text(), nullable=True),
        sa.Column("card_fingerprint", sa.Text(), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("next_attempt_at", ts, nullable=True),
        sa.Column("lease_token", sa.String(64), nullable=True),
        sa.Column("lease_expires_at", ts, nullable=True),
        sa.Column("heartbeat_at", ts, nullable=True),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending','running','ready','failed','disabled')",
            name="ck_asset_index_state_status",
        ),
    )
    op.create_table(
        "asset_chunks",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "asset_id", sa.Uuid(), sa.ForeignKey("assets.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("path", sa.Text(), nullable=True),
        sa.Column("start_line", sa.Integer(), nullable=True),
        sa.Column("end_line", sa.Integer(), nullable=True),
        sa.Column("page", sa.Integer(), nullable=True),
        sa.Column("anchor", sa.Text(), nullable=True),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("token_estimate", sa.Integer(), nullable=False),
        # Leads with `asset_id`, so it also serves the cascade from `assets`.
        sa.UniqueConstraint("asset_id", "ordinal", name="uq_asset_chunks_asset_ordinal"),
        sa.CheckConstraint("kind IN ('card','text')", name="ck_asset_chunks_kind"),
    )


def downgrade() -> None:
    op.drop_table("asset_chunks")
    op.drop_table("asset_index_state")
