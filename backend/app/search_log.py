"""One log line per search request: how long it took and how much it
returned. The text of the query is never logged here; its length is."""

from __future__ import annotations

import time

import structlog

log = structlog.get_logger("ics.search")


def start() -> float:
    return time.perf_counter()


def record(
    endpoint: str,
    started: float,
    *,
    q: str,
    match: str,
    limit: int,
    hits: int,
    offset: int = 0,
    total: int | None = None,
) -> None:
    """`hits` is the size of the returned page, `total` the number of
    matching documents where the endpoint counts them."""
    log.info(
        "search_request",
        endpoint=endpoint,
        duration_ms=round((time.perf_counter() - started) * 1000, 1),
        hits=hits,
        total=total,
        limit=limit,
        offset=offset,
        match=match,
        query_chars=len(q),
        query_words=len(q.split()),
    )
