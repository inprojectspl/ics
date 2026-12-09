"""The parts of `search-mcp` that both modes share (ADR-0036): the request, the
word search of a page, and how the rows of a page become hits."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, Row, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import permissions
from app.models import Asset, User
from app.services import asset_security, documents, graph_signals
from app.services.asset_projection import preview_summary
from app.services.document_search import (
    SearchMatch,
    build_tsquery,
    query_expression,
    search_filter,
    search_score,
)
from app.services.freshness import freshness as freshness_of
from app.services.read_size import estimated_tokens
from app.services.search_scope import scope_filters
from app.util import now as utc_now

from ._models import FoundBy, Passage, SearchHit, SearchPage, SearchSnippet
from ._snippets import snippet_columns, snippet_positions


@dataclass(frozen=True)
class SearchRequest:
    """What a search asks for, with the filters already built (they are the
    same for both channels of a hybrid search)."""

    q: str
    match: SearchMatch
    kind: list[str] | None
    project_id: UUID | None
    filters: list[Any]
    limit: int
    offset: int

    def scope(self, user: User) -> list[ColumnElement[bool]]:
        return scope_filters(user, kind=self.kind, project_id=self.project_id, filters=self.filters)


async def withheld_hits(session: AsyncSession, user: User, rows: Sequence[Row[Any]]) -> set[UUID]:
    """Hits whose text the user may not see: documents held for review, for
    read-only roles (ADR-0014). Such a hit keeps its metadata and gets no
    snippet and no passage. Held documents are rare, so only they cost a role
    lookup."""
    held = [
        row.id
        for row in rows
        if documents.is_document(row.kind)
        and asset_security.held_for_review(row.security_status, row.security_bypass)
    ]
    if not held:
        return set()
    assets = (await session.scalars(select(Asset).where(Asset.id.in_(held)))).all()
    return {asset.id for asset in assets if not await permissions.can_edit(session, user, asset)}


def hit_columns(user: User, asset_id: Any) -> list[Any]:
    """The columns of a hit that come from the document itself, for a page whose
    ids are `asset_id`."""
    return [
        Asset.summary,
        Asset.doc_type,
        Asset.review_due_at,
        Asset.entry_path,
        Asset.read_tokens,
        Asset.size_bytes,
        Asset.archived_at,
        Asset.security_status,
        Asset.security_bypass,
        graph_signals.visible_successor_exists(user, asset_id).label("superseded"),
    ]


async def build_hits(
    session: AsyncSession,
    user: User,
    rows: Sequence[Row[Any]],
    passages: Mapping[UUID, list[Passage]] | None = None,
    found_by: Mapping[UUID, FoundBy] | None = None,
) -> list[SearchHit]:
    """The hits of a page, in the order of `rows`. A row carries the columns of
    `hit_columns` and the snippet columns, which are NULL for a document the
    word channel did not return; `passages` are the ones found by meaning and
    `found_by` names the channel of each hit (`mode=hybrid` only)."""
    superseded = {row.id for row in rows if row.superseded}
    successors = await graph_signals.latest_successors(session, user, superseded)
    ends = await graph_signals.chain_ends(session, user, successors)
    withheld = await withheld_hits(session, user, rows)
    positions = await snippet_positions(session, rows, withheld)

    hits = []
    now = utc_now()
    for row in rows:
        snippet_text = "" if row.id in withheld else (row.snippet or "")
        snippet_page = positions.get(row.id) if row.kind == "pdf_doc" else None
        snippet_line = positions.get(row.id) if row.kind == "md_single" else None
        snippets = (
            # The form feed only separates PDF pages in the blob; a snippet
            # across a page break shows it as the blank line around it.
            [
                SearchSnippet(
                    path=row.entry_path if snippet_line is not None else None,
                    line=snippet_line,
                    text=snippet_text.replace("\f", ""),
                    page=snippet_page,
                )
            ]
            if snippet_text.strip()
            else []
        )
        hits.append(
            SearchHit(
                id=row.id,
                slug=row.slug,
                title=row.title,
                kind=row.kind,
                score=float(row.score or 0.0),
                summary=preview_summary(row.summary),
                doc_type=row.doc_type,
                freshness=freshness_of(row, now, superseded=bool(row.superseded)),
                latest=ends[row.id].slug if row.id in ends else None,
                estimated_tokens=estimated_tokens(row),
                archived=row.archived_at is not None,
                snippets=snippets,
                passages=[] if row.id in withheld else list((passages or {}).get(row.id, [])),
                found_by=(found_by or {}).get(row.id),
            )
        )
    return hits


def _matching_assets_select(user: User, req: SearchRequest):
    """SELECT of visible assets matching the tsquery: the shared base for the
    result page and the overshoot COUNT (one definition, so the filters
    can't drift apart)."""
    return select(
        Asset.id,
        Asset.slug,
        Asset.title,
        Asset.kind,
        func.coalesce(Asset.content_updated_at, Asset.updated_at).label("changed_at"),
        search_score(req.q, user, req.match).label("score"),
    ).where(*req.scope(user), search_filter(req.q, req.match))


async def keyword_page(session: AsyncSession, user: User, req: SearchRequest) -> SearchPage:
    """The word search: shared document matching and relevance, with page-local
    snippets. Stable order: relevance, content change time, id; concurrent edits
    can still reorder offset pages."""
    q = req.q
    rows: Sequence[Row[Any]] = []
    total = 0
    tsq = build_tsquery(q, req.match)
    if tsq is not None:
        tsquery = query_expression(q, req.match)
        matching = _matching_assets_select(user, req)
        visible = matching.cte("visible")

        score = visible.c.score
        page = (
            select(
                visible.c.id,
                visible.c.slug,
                visible.c.title,
                visible.c.kind,
                visible.c.changed_at,
                score,
                func.count().over().label("total_count"),
            )
            .order_by(score.desc(), visible.c.changed_at.desc(), visible.c.id.asc())
            .limit(req.limit)
            .offset(req.offset)
        ).cte("page")

        snippets_of, snippet_cols = snippet_columns(page, q, tsquery)
        stmt = (
            select(
                page.c.id,
                page.c.slug,
                page.c.title,
                page.c.kind,
                page.c.score,
                page.c.total_count,
                *snippet_cols,
                *hit_columns(user, page.c.id),
            )
            .join_from(page, Asset, Asset.id == page.c.id)
            .join(snippets_of, snippets_of.c.id == page.c.id)
            .order_by(page.c.score.desc(), page.c.changed_at.desc(), page.c.id.asc())
        )
        rows = (await session.execute(stmt)).all()

        if rows:
            total = int(rows[0].total_count)
        elif req.offset:
            # Past the last page there is no window count to read the total from.
            count_stmt = select(func.count()).select_from(matching.subquery())
            total = int((await session.execute(count_stmt)).scalar() or 0)

    items = await build_hits(session, user, rows)
    return SearchPage(
        items=items,
        total=total,
        offset=req.offset,
        limit=req.limit,
        has_more=req.offset + len(items) < total,
    )
