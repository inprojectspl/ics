"""`mode=hybrid` of `search-mcp` (ADR-0036, "Query"): the word channel and the
semantic channel fused at the level of documents.

The question is embedded once (a vector that is cached), the nearest chunks
are read from the documents the person may see whose index is current, reduced
to the best chunk of each document, and fused with the best documents of the
word search by reciprocal rank. A hit keeps its shape and gains the passage
found by meaning. When the semantic channel cannot run, the answer is the word
search and `semantic` says why: nothing a person needs is lost to a provider
that is down, over its limit or not configured.

The word search of this mode asks for every word of the question, whatever
`match` says: widening the search is the semantic channel's job, and a word
channel that took any word would put the documents with one common word of the
question ahead of the one found by meaning. `match` belongs to the word mode.
"""

from __future__ import annotations

from dataclasses import replace
from functools import partial
from uuid import UUID

import structlog
from redis.exceptions import RedisError
from sqlalchemy import Float, Integer, Row, Text, Uuid, case, column, literal, select, values
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app import ratelimit
from app.config import Settings
from app.db import uuid_in
from app.models import Asset, User
from app.redis_client import get_cache_redis, get_redis
from app.services import bundle_text
from app.services.document_search import (
    build_tsquery,
    exact_name_match,
    is_exact_query,
    query_expression,
    relevance_order,
    search_filter,
)
from app.services.search_fusion import Ranked, fuse
from app.services.search_index import query
from app.services.semantic import EmbeddingError, get_provider

from ._models import FoundBy, Passage, PassageLocator, SearchPage, SemanticState
from ._search_common import SearchRequest, build_hits, hit_columns, keyword_page
from ._snippets import snippet_columns

log = structlog.get_logger("semantic_query")

# Characters of a chunk that a passage carries. A chunk is about 700 tokens; a
# hit with all of it would make a page cost an agent more to read than the
# documents it saves. The locator opens the whole place.
PASSAGE_CHARS = 600


def _excerpt(text: str) -> str:
    text = text.replace("\f", "").strip()
    if len(text) <= PASSAGE_CHARS:
        return text
    cut = text[:PASSAGE_CHARS]
    # End at a word, not in the middle of one.
    return cut[: cut.rfind(" ")].rstrip() + "…" if " " in cut else cut + "…"


def _passage(found: query.Candidate) -> Passage:
    lines = None
    if found.start_line is not None and found.end_line is not None:
        lines = f"{found.start_line}-{found.end_line}"
    # The chunk's lines are those of the Markdown the read converts a page to.
    converted = found.kind == "html_bundle" and bundle_text.is_converted_page(found.path)
    # A chunk of a single note has no file of its own, but a read of it needs one.
    path = found.path or (found.entry_path if found.kind == "md_single" else None)
    return Passage(
        text=_excerpt(found.text),
        locator=PassageLocator(
            path=path,
            lines=lines,
            page=found.page,
            anchor=found.anchor,
            format="markdown" if converted else None,
        ),
        version=found.version,
        # Three places: enough to tell a near passage from a far one.
        distance=round(found.distance, 3),
    )


def _found_by(item: Ranked) -> FoundBy:
    if item.word_rank is None:
        return "meaning"
    return "words" if item.semantic_rank is None else "both"


async def _words_only(
    session: AsyncSession, user: User, req: SearchRequest, semantic: SemanticState
) -> SearchPage:
    page = await keyword_page(session, user, req)
    page.semantic = semantic
    # The word search alone answered, so every hit says so.
    for hit in page.items:
        hit.found_by = "words"
    return page


async def _admit(user: User) -> bool:
    """The account may ask one more question that costs a call to the provider.
    A counter that cannot be reached does not refuse anyone."""
    try:
        return await ratelimit.check_and_incr(get_redis(), ratelimit.SEMANTIC_QUERY, str(user.id))
    except RedisError:
        return True


async def _word_channel(
    session: AsyncSession, user: User, req: SearchRequest, depth: int
) -> list[tuple[UUID, bool]]:
    """The best documents of the word search, best first, each with whether the
    query names it (its exact title or slug). The order is that of the word
    mode, so the best hit of both modes is the same document."""
    if build_tsquery(req.q, req.match) is None:
        return []
    stmt = (
        select(Asset.id, exact_name_match(req.q).label("exact"))
        .where(*req.scope(user), search_filter(req.q, req.match))
        .order_by(*relevance_order(req.q, user, req.match))
        .limit(depth)
    )
    return [(row.id, bool(row.exact)) for row in await session.execute(stmt)]


async def _page_rows(
    session: AsyncSession,
    user: User,
    req: SearchRequest,
    page: list[Ranked],
    matched: set[UUID],
) -> list[Row]:
    """The rows `build_hits` reads, for the documents of a page of the fused
    list, in its order. Only a document the word search returned gets a snippet:
    for any other it would be the start of its text, which says nothing."""
    listed = (
        select(
            values(
                column("id", Uuid),
                column("score", Float),
                column("pos", Integer),
                name="listed",
            ).data([(item.id, item.score, pos) for pos, item in enumerate(page)])
        )
    ).cte("page")
    # The scope is applied here too: the documents of the page were chosen by
    # statements that ran earlier, and a document trashed or unshared since then
    # must not come back with its title and its passage.
    stmt = (
        select(
            listed.c.id,
            Asset.slug,
            Asset.title,
            Asset.kind,
            listed.c.score,
            *hit_columns(user, listed.c.id),
        )
        .join_from(listed, Asset, Asset.id == listed.c.id)
        .where(*req.scope(user))
    )
    found = [item.id for item in page if item.id in matched]
    if found:
        words = select(listed.c.id).where(uuid_in(listed.c.id, found)).cte("matched")
        snippets_of, snippet_cols = snippet_columns(
            words, req.q, query_expression(req.q, req.match)
        )
        snippet, start = snippet_cols
        # Only for a row the join found: for any other the snippet would fall
        # back to a headline over the whole text of the document.
        snippet = case((snippets_of.c.id.is_not(None), snippet), else_=None).label("snippet")
        stmt = stmt.add_columns(snippet, start).outerjoin(
            snippets_of, snippets_of.c.id == listed.c.id
        )
    else:
        stmt = stmt.add_columns(
            literal(None, Text).label("snippet"), literal(None, Integer).label("snippet_start")
        )
    return list((await session.execute(stmt.order_by(listed.c.pos))).all())


async def hybrid_page(
    session: AsyncSession, user: User, req: SearchRequest, settings: Settings
) -> SearchPage:
    # Every word, also in the word search that stands in for a channel that
    # cannot run. A request that sends `match=any` is answered as with `all`,
    # not refused: clients written before this rule keep working.
    req = replace(req, match="all")
    provider = get_provider(settings)
    if provider is None or not await query.table_ready(session, settings):
        return await _words_only(session, user, req, "off")

    # Embedding waits for the provider for seconds: no connection is held then.
    await session.commit()
    try:
        vector = await query.embed_question(
            provider, get_cache_redis(), settings, req.q, admit=partial(_admit, user)
        )
    except (EmbeddingError, RedisError) as error:
        # The code only: never the question and never what the provider said.
        code = error.code if isinstance(error, EmbeddingError) else "redis_unavailable"
        log.warning("semantic_query.embed_failed", code=code)
        return await _words_only(session, user, req, "error")

    scope = req.scope(user)
    try:
        # In a savepoint: a failing scan costs this channel, not the transaction
        # the word channel still has to read in.
        async with session.begin_nested():
            found = await query.nearest_documents(session, user, vector, scope, settings)
            documents, current = await query.coverage(session, scope, settings)
    except SQLAlchemyError as error:
        log.warning("semantic_query.scan_failed", error=type(error).__name__)
        return await _words_only(session, user, req, "error")
    words = await _word_channel(session, user, req, settings.semantic_fusion_depth)

    word_ids = [doc for doc, _ in words]
    # A hit the word search is sure of stays where it put it: the document the
    # query names, and every word match when the query names a thing.
    pinned = set(word_ids) if is_exact_query(req.q) else {doc for doc, exact in words if exact}
    fused = fuse(
        word_ids,
        [item.asset_id for item in found],
        pinned=pinned,
        semantic_weight={item.asset_id: item.weight for item in found},
    )
    page = fused[req.offset : req.offset + req.limit]
    rows = await _page_rows(session, user, req, page, set(word_ids)) if page else []
    on_page = {item.id for item in page}
    passages = {item.asset_id: [_passage(item)] for item in found if item.asset_id in on_page}
    items = await build_hits(
        session, user, rows, passages, {item.id: _found_by(item) for item in page}
    )
    return SearchPage(
        items=items,
        total=len(fused),
        offset=req.offset,
        limit=req.limit,
        has_more=req.offset + len(items) < len(fused),
        semantic="ready" if current >= documents else "partial",
    )
