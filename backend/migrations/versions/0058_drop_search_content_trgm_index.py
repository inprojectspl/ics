"""drop the trigram index on the search text

Revision ID: 0058
Revises: 0057
Create Date: 2026-12-03

Nothing can use it. The index covers the raw column, while every match on the
text goes through `unaccent(search_content)` (a regex check on the rows the
`search_tsv` index chose), so the planner never reaches for it. The trigram
index on titles, which serves similar-title suggestions, is another index and
stays. Meanwhile every write of the text maintains this one, and the text of
a bundle now holds every page, up to a million characters.

A plain DROP INDEX takes AccessExclusiveLock on `assets` for the moment it
needs, which is nothing at the current size. The downgrade rebuilds the index
as 0006 made it.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0058"
down_revision: str | None = "0057"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_assets_search_content_trgm")


def downgrade() -> None:
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_assets_search_content_trgm "
        "ON assets USING gin (search_content gin_trgm_ops) "
        "WHERE deleted_at IS NULL"
    )
