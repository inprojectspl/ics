"""Timing log of search requests and the logging setup.

Each of the four search paths writes one `search_request` line with how long
it took and how much it returned. The text of the query is never in it. Logs
are JSON outside debug mode and `ICS_LOG_LEVEL` filters them.
"""

from __future__ import annotations

import json

import pytest
import structlog
from structlog.testing import capture_logs

from app.config import get_settings
from app.log_config import configure_logging
from app.slug import generate_slug
from tests.conftest import login_as, mk_asset, mk_user

_FIELDS = {
    "event",
    "log_level",
    "endpoint",
    "duration_ms",
    "hits",
    "total",
    "limit",
    "offset",
    "match",
    "query_chars",
    "query_words",
}


@pytest.fixture
def restore_logging():
    yield
    configure_logging(get_settings())


async def _searchable(client, session) -> str:
    """A signed-in user with one document found by the returned word."""
    word = f"telemetry{generate_slug(10)}"
    user = await mk_user(session)
    await mk_asset(session, user, title=f"Report {word}")
    await session.commit()
    await login_as(client, user)
    return word


def _search_lines(entries: list[dict]) -> list[dict]:
    return [entry for entry in entries if entry["event"] == "search_request"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "params", "expected"),
    [
        (
            "/api/assets/search",
            {"limit": 7},
            {"endpoint": "search", "hits": 1, "total": 1, "limit": 7, "offset": 0, "match": "all"},
        ),
        (
            "/api/assets",
            {"page": 2, "page_size": 5, "match": "any"},
            {"endpoint": "list", "hits": 0, "total": 1, "limit": 5, "offset": 5, "match": "any"},
        ),
        (
            "/api/assets/index",
            {"limit": 3},
            {
                "endpoint": "index",
                "hits": 1,
                "total": None,
                "limit": 3,
                "offset": 0,
                "match": "all",
            },
        ),
        (
            "/api/assets/search-mcp",
            {"match": "any"},
            {
                "endpoint": "search-mcp",
                "hits": 1,
                "total": 1,
                "limit": 20,
                "offset": 0,
                "match": "any",
            },
        ),
    ],
    ids=["search", "list", "index", "search-mcp"],
)
async def test_search_request_logs_time_and_size_but_not_the_query(
    client, session, path, params, expected
):
    word = await _searchable(client, session)
    query = f"{word} report"

    with capture_logs() as entries:
        r = await client.get(path, params={"q": query, **params})

    assert r.status_code == 200, r.text
    (line,) = _search_lines(entries)
    assert set(line) == _FIELDS
    assert {key: line[key] for key in expected} == expected
    assert line["log_level"] == "info"
    assert isinstance(line["duration_ms"], float) and line["duration_ms"] >= 0
    assert (line["query_chars"], line["query_words"]) == (len(query), 2)
    assert word not in json.dumps(entries, default=str)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api/assets", "/api/assets/index"])
async def test_listing_without_a_query_is_not_a_search(client, session, path):
    await _searchable(client, session)

    with capture_logs() as entries:
        r = await client.get(path)

    assert r.status_code == 200, r.text
    assert _search_lines(entries) == []


def test_logs_are_json_lines_outside_debug_mode(capsys, restore_logging):
    configure_logging(get_settings().model_copy(update={"debug": False, "log_level": "info"}))

    structlog.get_logger("ics.test").info("something_happened", count=3)

    line = json.loads(capsys.readouterr().out)
    assert line["event"] == "something_happened"
    assert (line["level"], line["count"]) == ("info", 3)
    assert line["timestamp"].endswith("Z")


def test_debug_mode_logs_a_readable_line(capsys, restore_logging):
    configure_logging(get_settings().model_copy(update={"debug": True, "log_level": "info"}))

    structlog.get_logger("ics.test").info("something_happened", count=3)

    out = capsys.readouterr().out
    assert "something_happened" in out and "count=3" in out
    with pytest.raises(json.JSONDecodeError):
        json.loads(out)


@pytest.mark.parametrize("level", ["warning", " WARNING "])
def test_log_level_setting_filters_lines(capsys, restore_logging, level):
    configure_logging(get_settings().model_copy(update={"debug": False, "log_level": level}))
    log = structlog.get_logger("ics.test")

    log.info("too_quiet")
    log.warning("loud_enough")

    events = [json.loads(line)["event"] for line in capsys.readouterr().out.splitlines()]
    assert events == ["loud_enough"]


def test_unknown_log_level_stops_the_start(restore_logging):
    with pytest.raises(ValueError, match="ICS_LOG_LEVEL"):
        configure_logging(get_settings().model_copy(update={"log_level": "chatty"}))
