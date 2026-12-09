"""Full-text snippet search over `Asset.search_tsv`, and with `mode=hybrid` the
same search fused with the semantic channel (ADR-0036). Visibility uses
`permissions.visible_assets_filter` for both, like `/index` (see
`test_visibility_parity.py`)."""

from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app import search_log
from app.auth import CurrentUser
from app.config import Settings, get_settings
from app.db import get_session
from app.json_response import ORJSONResponse
from app.services import doc_types
from app.services.asset_lifecycle import ArchiveView, listed
from app.services.document_search import SearchMatch
from app.services.freshness import FilterableFreshness
from app.util import now as utc_now

from ._models import SearchPage
from ._router import router
from ._search_common import SearchRequest, keyword_page
from ._shared import metadata_filters
from .search_hybrid import hybrid_page

SearchMode = Literal["keyword", "hybrid"]


@router.get("/search-mcp", response_model=SearchPage)
async def search_with_snippets(
    user: CurrentUser,
    session: Annotated[AsyncSession, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_settings)],
    q: Annotated[str, Query(min_length=1, max_length=200)],
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    match: SearchMatch = "all",
    kind: Annotated[list[str] | None, Query()] = None,
    project_id: UUID | None = None,
    tag: Annotated[list[str] | None, Query()] = None,
    doc_type: Annotated[list[str] | None, Query()] = None,
    freshness: Annotated[list[FilterableFreshness] | None, Query()] = None,
    maintainer: UUID | None = None,
    archive: ArchiveView = "active",
    mode: Annotated[
        SearchMode,
        Query(
            description=(
                "`keyword` (the default): the word search. `hybrid`: the word search fused "
                "with a search by meaning, with `passages` on the hits it found, `found_by` on "
                "every hit and `semantic` on the page; the word search alone when the semantic "
                "channel cannot run. "
                "`match` belongs to `keyword`: the word search of `hybrid` always asks for "
                "every word, and `match=any` is answered as `all`."
            )
        ),
    ] = "keyword",
) -> ORJSONResponse:
    """Shared document matching and relevance, with page-local snippets.

    Stable order: relevance, content change time, id; concurrent edits can
    still reorder offset pages. A `hybrid` result holds the best documents of
    both channels (at most twice `ICS_SEMANTIC_FUSION_DEPTH`), not every match;
    each hit says in `found_by` which channel returned it (`words`, `meaning`,
    `both`), and its passage carries the `distance` from the question.
    """
    started = search_log.start()
    if doc_type:
        await doc_types.check_filter_keys(session, doc_type)
    filters = metadata_filters(
        doc_type=doc_type,
        freshness=freshness,
        tag=tag,
        maintainer=maintainer,
        now=utc_now(),
        viewer=user,
    )
    req = SearchRequest(
        q=q,
        match=match,
        kind=kind,
        project_id=project_id,
        filters=[*filters, *listed(archive)],
        limit=limit,
        offset=offset,
    )
    if mode == "hybrid":
        page = await hybrid_page(session, user, req, settings)
        body = page.model_dump(mode="json")
    else:
        page = await keyword_page(session, user, req)
        # The word search answers as it always did: nothing of the hybrid mode.
        body = page.model_dump(
            mode="json",
            exclude={"semantic": True, "items": {"__all__": {"passages", "found_by"}}},
        )
    search_log.record(
        "search-mcp",
        started,
        q=q,
        match=match,
        limit=limit,
        offset=offset,
        hits=len(page.items),
        total=page.total,
        # The line of the word mode is as it always was.
        **({"mode": mode, "semantic": page.semantic} if mode == "hybrid" else {}),
    )
    return ORJSONResponse(body)
