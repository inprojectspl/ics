"""Snippets of search hits and where they are in the document.

`ts_headline` parses the text it is given, so its cost follows the length of
the document, not of the snippet. A long document is therefore cut to a
window around the place where the query first matches, found with one regex
pass, and the page or line of every snippet on the page comes from one query.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import CTE, ColumnElement, Row, and_, bindparam, case, func, or_, select, text
from sqlalchemy.dialects.postgresql import ARRAY, INTEGER, TEXT
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Asset
from app.pdf_markdown import snippet_probe
from app.services.document_search import SEARCH_CONFIG, first_match_pattern

START_SEL, STOP_SEL = "<em>", "</em>"
_HEADLINE_OPTS = (
    f"MaxFragments=3, MinWords=5, MaxWords=20, StartSel={START_SEL}, StopSel={STOP_SEL}"
)
# Characters of a long document a snippet is cut from, and how many of them
# lie before the first match. A document no longer than the window is read
# whole, as before.
WINDOW_CHARS = 20_000
_WINDOW_LEAD = 1_000
# Separator counted before a snippet: pages of a PDF, lines of a note.
_SEPARATORS = {"pdf_doc": "\f", "md_single": "\n"}

_POSITIONS = text(
    """
    SELECT hit.id,
           octet_length(before.txt) - octet_length(replace(before.txt, hit.sep, '')) + 1
    FROM unnest(:ids, :patterns, :words, :seps, :starts)
         AS hit(id, pattern, word, sep, start)
    JOIN assets ON assets.id = hit.id
    -- OFFSET 0 keeps each step computed once instead of inlined where used.
    CROSS JOIN LATERAL (
        SELECT CASE WHEN hit.start IS NULL THEN assets.search_content
                    ELSE substr(assets.search_content, hit.start, :window) END AS txt
        OFFSET 0
    ) AS region
    CROSS JOIN LATERAL (
        SELECT coalesce(nullif(regexp_instr(region.txt, hit.pattern), 0),
                        nullif(strpos(region.txt, hit.word), 0)) AS at
        OFFSET 0
    ) AS found
    CROSS JOIN LATERAL (
        SELECT left(assets.search_content, coalesce(hit.start, 1) + found.at - 2) AS txt
        OFFSET 0
    ) AS before
    WHERE found.at IS NOT NULL
    """
).bindparams(
    bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=True))),
    bindparam("patterns", type_=ARRAY(TEXT)),
    bindparam("words", type_=ARRAY(TEXT)),
    bindparam("seps", type_=ARRAY(TEXT)),
    bindparam("starts", type_=ARRAY(INTEGER)),
)


def _headline(document: Any, tsquery: Any) -> ColumnElement[str]:
    return func.ts_headline(
        SEARCH_CONFIG,
        func.concat_ws(
            " ",
            Asset.title,
            Asset.summary,
            func.ics_immutable_array_to_string(Asset.tags, " "),
            document,
        ),
        tsquery,
        _HEADLINE_OPTS,
    )


def snippet_columns(page: CTE, q: str, tsquery: Any) -> tuple[CTE, list[ColumnElement[Any]]]:
    """For the assets of `page`: a CTE to join on `id`, and the columns
    `snippet` and `snippet_start` to select from it and `Asset`.

    `snippet_start` is the first character of the window the snippet was cut
    from, or NULL when the whole text was read."""
    content = Asset.search_content
    # The size in bytes is in the row header; a text shorter than the window
    # in bytes is shorter in characters too.
    is_long = func.octet_length(content) > WINDOW_CHARS
    first = func.regexp_instr(
        func.unaccent(content), func.unaccent(first_match_pattern(q) or ""), 1, 1, 0, "i"
    )
    # Materialized, so the regex pass and the headline run once per row.
    located = (
        select(
            Asset.id.label("id"),
            is_long.label("is_long"),
            case((is_long, func.greatest(first - _WINDOW_LEAD, 1)), else_=1).label("start"),
        )
        .join_from(page, Asset, Asset.id == page.c.id)
        .cte("located")
        .prefix_with("MATERIALIZED")
    )
    window = case(
        (located.c.is_long, func.substr(content, located.c.start, WINDOW_CHARS)), else_=content
    )
    windowed = (
        select(
            located.c.id,
            located.c.is_long,
            located.c.start,
            _headline(window, tsquery).label("headline"),
        )
        .join_from(located, Asset, Asset.id == located.c.id)
        .cte("windowed")
        .prefix_with("MATERIALIZED")
    )
    marked = func.strpos(windowed.c.headline, START_SEL) > 0
    # The regex is looser than the query and `unaccent` can move positions,
    # so a window may miss the match: then the whole text is read after all.
    snippet = case(
        (or_(~windowed.c.is_long, marked), windowed.c.headline),
        else_=_headline(content, tsquery),
    ).label("snippet")
    start = case((and_(windowed.c.is_long, marked), windowed.c.start), else_=None).label(
        "snippet_start"
    )
    return windowed, [snippet, start]


async def snippet_positions(
    session: AsyncSession, rows: Sequence[Row[Any]], withheld: set[UUID]
) -> dict[UUID, int]:
    """1-based page (PDF) or line (note) of each hit's snippet, computed in
    the database so the text never leaves it, in one query for the page. A
    hit is absent when its snippet comes from the title or summary only."""
    hits = []
    for row in rows:
        separator = _SEPARATORS.get(row.kind)
        if separator is None or row.id in withheld or not row.snippet:
            continue
        probe = snippet_probe(row.snippet, start_sel=START_SEL, stop_sel=STOP_SEL)
        if probe is not None:
            hits.append((row.id, *probe, separator, row.snippet_start))
    if not hits:
        return {}
    ids, patterns, words, seps, starts = (list(column) for column in zip(*hits, strict=True))
    result = await session.execute(
        _POSITIONS,
        {
            "ids": ids,
            "patterns": patterns,
            "words": words,
            "seps": seps,
            "starts": starts,
            "window": WINDOW_CHARS,
        },
    )
    return {asset_id: int(position) for asset_id, position in result.all()}
