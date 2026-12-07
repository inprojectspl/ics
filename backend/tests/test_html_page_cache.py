"""Cache of the Markdown of an HTML page (`app/services/page_cache.py`; ADR-0006, ADR-0036).

A page's Markdown costs a child process, seconds on a loaded host, and the bytes
of a version never change. A write stores the text of the entry page, the first
read stores that of any other page, and a read finds it there. What these tests
pin down is when a stored text may be served (never for other bytes, another
version, another asset or another converter) and that a fault of the cache or a
conversion that failed never changes what a reader gets.
"""

from __future__ import annotations

import importlib
import re
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app import html_markdown
from app.config import get_settings
from app.models import ShareLink
from app.redis_client import get_cache_redis
from app.services import bundle_backfill, html_pages, page_cache
from app.slug import generate_token
from tests.conftest import login_as, mk_asset, mk_user, put_blob
from tests.test_html_read_limits import _PAGES
from tests.test_search_html_text import (
    _CREATE,
    _create_form,
    _login,
    _new_version,
    _page,
    _word,
)

_ROUTES = ["file-mcp", "resolve", "agent-view"]
_BACKEND = Path(__file__).resolve().parents[1]


def _count_children(monkeypatch) -> list[bytes]:
    """The pages a read hands to a child process, in order; the real child runs."""
    pages: list[bytes] = []
    run_child = html_pages.run_child

    async def spy(module, args, data, timeout):
        pages.append(data)
        return await run_child(module, args, data, timeout)

    monkeypatch.setattr(html_pages, "run_child", spy)
    return pages


async def _publish(session, html: str, *, path: str = "index.html"):
    """A stored page that no write has seen, so its first read has to convert it."""
    owner = await mk_user(session)
    asset = await mk_asset(session, owner, kind="html_bundle", entry_path=path)
    await put_blob(asset, path, html.encode())
    share = ShareLink(asset_id=asset.id, token=generate_token(), mode="public")
    session.add(share)
    await session.commit()
    return owner, asset, share


async def _get(client, route: str, asset, share, **params):
    """The `format=markdown` read of a page through one of the three routes."""
    params = {"format": "markdown", **params}
    if route == "resolve":
        return await client.post(f"/api/share/{share.token}/resolve", json=params)
    return await client.get(f"/api/assets/by-slug/{asset.slug}/{route}", params=params)


async def _text(client, route: str, asset, share, **params) -> str:
    r = await _get(client, route, asset, share, **params)
    assert r.status_code == 200, r.text
    return r.json()["content"]


async def _stored() -> list[str]:
    """The keys the page cache holds."""
    return sorted(await get_cache_redis().keys("pmd:*"))


async def _forget() -> None:
    """Empty the page cache only: the login of the client lives in the same Redis."""
    keys = await _stored()
    if keys:
        await get_cache_redis().delete(*keys)


class _Broken:
    """A Redis that is down."""

    async def get(self, *_args, **_kwargs):
        raise ConnectionError("cache down")

    async def set(self, *_args, **_kwargs):
        raise ConnectionError("cache down")


# --- a read finds what an earlier read stored ------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("route", _ROUTES)
async def test_second_read_of_a_page_starts_no_child_process(
    client, session, fs_storage, monkeypatch, route
):
    owner, asset, share = await _publish(session, "<h1>Report</h1><p>words</p>")
    await login_as(client, owner)
    children = _count_children(monkeypatch)

    first = await _text(client, route, asset, share)
    second = await _text(client, route, asset, share)

    assert first == second == "# Report\n\nwords"
    assert len(children) == 1


@pytest.mark.asyncio
async def test_a_page_read_by_one_route_is_served_to_the_other_two(
    client, session, fs_storage, monkeypatch
):
    """file-mcp, the share link and the owner's preview read through one function."""
    owner, asset, share = await _publish(session, _page("<p>shared text</p>"))
    await login_as(client, owner)
    children = _count_children(monkeypatch)

    texts = [await _text(client, route, asset, share) for route in _ROUTES]

    assert texts == ["shared text"] * 3
    assert len(children) == 1


@pytest.mark.asyncio
async def test_lines_slice_a_cached_page_like_a_converted_one(client, session, fs_storage):
    owner, asset, share = await _publish(session, "<p>one</p><p>two</p><p>three</p>")
    await login_as(client, owner)

    await _text(client, "file-mcp", asset, share)
    cached = await _text(client, "file-mcp", asset, share, lines="1-3")

    assert cached == "one\n\ntwo"


@pytest.mark.asyncio
async def test_a_cached_page_is_served_while_every_conversion_place_is_taken(
    client, session, fs_storage, monkeypatch
):
    """A read that needs no child needs no place, so a burst of conversions
    leaves the pages already converted readable."""
    settings = get_settings()
    owner, asset, share = await _publish(session, "<p>warm</p>")
    await login_as(client, owner)
    await _text(client, "file-mcp", asset, share)
    monkeypatch.setattr(settings, "html_convert_max_parallel", 1)
    monkeypatch.setattr(settings, "html_convert_queue_seconds", 0.05)

    async with html_pages.place(settings):
        r = await _get(client, "file-mcp", asset, share)

    assert r.status_code == 200, r.text
    assert r.json()["content"] == "warm"


# --- a write stores the entry page -----------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["form", "json"])
async def test_first_read_after_a_new_bundle_starts_no_child_process(
    client, session, fs_storage, monkeypatch, route
):
    await _login(client, session)
    children = _count_children(monkeypatch)
    page = _page(f"<h1>Quarterly</h1><p>About {_word('entryword')}.</p>")

    created = await _CREATE[route](client, page)
    r = await client.get(
        f"/api/assets/by-slug/{created['slug']}/file-mcp", params={"format": "markdown"}
    )

    assert r.status_code == 200, r.text
    assert r.json()["content"] == html_markdown.html_to_markdown(page)
    assert children == []


@pytest.mark.asyncio
async def test_first_read_after_a_new_version_starts_no_child_process(
    client, session, fs_storage, monkeypatch
):
    await _login(client, session)
    children = _count_children(monkeypatch)
    old, new = _page(f"<p>{_word('oldtext')}</p>"), _page(f"<p>{_word('newtext')}</p>")
    created = await _create_form(client, old)
    await _new_version(client, created["id"], new)

    async def read(**params) -> str:
        r = await client.get(
            f"/api/assets/by-slug/{created['slug']}/file-mcp",
            params={"format": "markdown", **params},
        )
        assert r.status_code == 200, r.text
        return r.json()["content"]

    # Each version has its own text, and each was stored by its own write.
    assert await read() == html_markdown.html_to_markdown(new)
    assert await read(version=1) == html_markdown.html_to_markdown(old)
    assert children == []


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(_PAGES))
async def test_the_text_a_write_stores_is_the_text_a_read_converts(
    client, session, fs_storage, monkeypatch, name
):
    """A write converts with the batch of a whole bundle, a read with one page;
    the reader must get the same Markdown from either."""
    await _login(client, session)
    created = await _create_form(client, _PAGES[name])
    url = f"/api/assets/by-slug/{created['slug']}/file-mcp"
    children = _count_children(monkeypatch)

    stored = await client.get(url, params={"format": "markdown"})
    await _forget()
    converted = await client.get(url, params={"format": "markdown"})

    assert stored.status_code == converted.status_code == 200
    assert stored.json()["content"] == converted.json()["content"]
    assert converted.json()["content"] == html_markdown.html_to_markdown(_PAGES[name])
    assert len(children) == 1


@pytest.mark.asyncio
async def test_a_write_stores_only_the_entry_page(client, session, fs_storage, monkeypatch):
    """A bundle may hold hundreds of pages: the write stores the one that the
    default read returns, the others are stored by their first read."""
    await _login(client, session)
    r = await client.post(
        "/api/assets/html",
        files=[
            ("files", ("index.html", _page("<p>entry</p>").encode(), "text/html")),
            ("files", ("other.html", _page("<p>other</p>").encode(), "text/html")),
        ],
        data={"paths": ["index.html", "other.html"]},
    )
    assert r.status_code == 201, r.text
    slug = r.json()["slug"]
    children = _count_children(monkeypatch)
    assert len(await _stored()) == 1

    async def other() -> str:
        read = await client.get(
            f"/api/assets/by-slug/{slug}/file-mcp",
            params={"format": "markdown", "path": "other.html"},
        )
        assert read.status_code == 200, read.text
        return read.json()["content"]

    assert await other() == "other"
    assert await other() == "other"
    assert len(children) == 1
    assert len(await _stored()) == 2


@pytest.mark.asyncio
async def test_a_backfill_of_old_bundles_does_not_fill_the_cache(session, fs_storage):
    """Nobody is about to read the pages of bundles stored before their text was
    indexed: they would only crowd out the pages that are read."""
    owner = await mk_user(session)
    asset = await mk_asset(session, owner, kind="html_bundle", entry_path="index.html")
    await put_blob(asset, "index.html", b"<p>stored long ago</p>")
    await session.commit()
    sessions = async_sessionmaker(session.bind, expire_on_commit=False)

    totals = await bundle_backfill.backfill(sessions, get_settings(), slugs=[asset.slug], pause=0)

    assert totals.looked_at == 1
    assert await _stored() == []


# --- when a stored text may be served --------------------------------------------------


def test_the_key_holds_the_asset_the_version_the_path_the_bytes_and_the_converter(monkeypatch):
    asset = "11111111-1111-4111-8111-111111111111"
    base = page_cache.cache_key(asset, 1, "index.html", b"<p>a</p>")

    assert base == page_cache.cache_key(asset, 1, "index.html", b"<p>a</p>")
    others = {
        "asset": page_cache.cache_key(asset.replace("1", "2"), 1, "index.html", b"<p>a</p>"),
        "version": page_cache.cache_key(asset, 2, "index.html", b"<p>a</p>"),
        "path": page_cache.cache_key(asset, 1, "other.html", b"<p>a</p>"),
        "bytes": page_cache.cache_key(asset, 1, "index.html", b"<p>b</p>"),
    }
    monkeypatch.setattr(page_cache, "_CONVERTER_FINGERPRINT", "0" * 12)
    others["converter"] = page_cache.cache_key(asset, 1, "index.html", b"<p>a</p>")
    assert len({base, *others.values()}) == 1 + len(others), others
    # The path is user input: it is hashed, not put into the key.
    assert "index.html" not in base


def test_the_converter_fingerprint_follows_its_source_and_its_libraries(tmp_path, monkeypatch):
    module = tmp_path / "fake_converter.py"
    module.write_text("VERSION = 1\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    monkeypatch.setattr(page_cache, "_CONVERTER_MODULES", ("fake_converter",))
    before = page_cache._converter_fingerprint()

    assert before == page_cache._converter_fingerprint()
    module.write_text("VERSION = 2\n", encoding="utf-8")
    assert page_cache._converter_fingerprint() != before

    module.write_text("VERSION = 1\n", encoding="utf-8")
    assert page_cache._converter_fingerprint() == before
    real = importlib.metadata.version
    monkeypatch.setattr(
        importlib.metadata,
        "version",
        lambda name: "0.0.1" if name == "beautifulsoup4" else real(name),
    )
    assert page_cache._converter_fingerprint() != before


@pytest.mark.asyncio
async def test_other_bytes_under_the_same_version_and_path_are_not_served_from_the_cache(
    client, session, fs_storage, monkeypatch
):
    """A write that is rolled back frees its version number for other bytes."""
    owner, asset, share = await _publish(session, "<p>first bytes</p>")
    await login_as(client, owner)
    children = _count_children(monkeypatch)
    assert await _text(client, "file-mcp", asset, share) == "first bytes"

    await put_blob(asset, "index.html", b"<p>other bytes</p>")

    assert await _text(client, "file-mcp", asset, share) == "other bytes"
    assert len(children) == 2


@pytest.mark.asyncio
async def test_the_same_page_in_two_assets_and_two_versions_is_stored_for_each(
    client, session, fs_storage, monkeypatch
):
    owner, first, first_share = await _publish(session, "<p>same page</p>")
    second = await mk_asset(session, owner, kind="html_bundle", entry_path="index.html")
    await put_blob(second, "index.html", b"<p>same page</p>")
    await session.commit()
    await login_as(client, owner)
    children = _count_children(monkeypatch)

    assert await _text(client, "file-mcp", first, first_share) == "same page"
    assert await _text(client, "file-mcp", second, first_share) == "same page"

    assert len(children) == 2
    assert len(await _stored()) == 2


@pytest.mark.asyncio
async def test_another_converter_does_not_see_what_the_first_one_stored(
    client, session, fs_storage, monkeypatch
):
    owner, asset, share = await _publish(session, "<p>text</p>")
    await login_as(client, owner)
    children = _count_children(monkeypatch)
    await _text(client, "file-mcp", asset, share)

    monkeypatch.setattr(page_cache, "_CONVERTER_FINGERPRINT", "f" * 12)

    assert await _text(client, "file-mcp", asset, share) == "text"
    assert len(children) == 2
    assert len(await _stored()) == 2


# --- what is never stored, and a cache that is down ------------------------------------


@asynccontextmanager
async def _no_place(_settings):
    raise html_pages.NotConverted("busy")
    yield  # pragma: no cover - makes this a generator


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "status", "code"),
    [
        ("failed", 413, "markdown_conversion_limit"),
        ("timeout", 413, "markdown_conversion_limit"),
        ("busy", 503, "markdown_conversion_busy"),
    ],
)
async def test_a_read_that_cannot_convert_stores_nothing_and_fails_as_before(
    client, session, fs_storage, monkeypatch, outcome, status, code
):
    owner, asset, share = await _publish(session, "<p>page</p>")
    await login_as(client, owner)
    with monkeypatch.context() as broken:
        if outcome == "busy":
            broken.setattr(html_pages, "place", _no_place)
        else:

            async def child(module, args, data, timeout):
                if outcome == "timeout":
                    raise TimeoutError
                return None

            broken.setattr(html_pages, "run_child", child)
        r = await _get(client, "file-mcp", asset, share)

    assert (r.status_code, r.json()["code"]) == (status, code)
    assert await _stored() == []
    # Nothing is left behind to serve a later read the failure.
    assert await _text(client, "file-mcp", asset, share) == "page"


@pytest.mark.asyncio
async def test_a_page_above_the_cap_is_served_but_not_stored(
    client, session, fs_storage, monkeypatch
):
    owner, asset, share = await _publish(session, "<p>longer than the cap</p>")
    await login_as(client, owner)
    monkeypatch.setattr(page_cache, "_MAX_CACHED_CHARS", 5)

    assert await _text(client, "file-mcp", asset, share) == "longer than the cap"
    assert await _stored() == []


@pytest.mark.asyncio
async def test_a_failed_conversion_at_write_stores_nothing(
    client, session, fs_storage, monkeypatch
):
    await _login(client, session)

    async def failing(module, args, data, timeout):
        return None

    monkeypatch.setattr("app.services.bundle_text.run_child", failing)

    created = await _create_form(client, _page("<p>no text</p>"))

    assert created["slug"]
    assert await _stored() == []


@pytest.mark.asyncio
async def test_a_cache_that_is_down_fails_neither_a_read_nor_a_write(
    client, session, fs_storage, monkeypatch
):
    owner, asset, share = await _publish(session, "<p>cache down</p>")
    await login_as(client, owner)
    monkeypatch.setattr(page_cache, "get_cache_redis", lambda: _Broken())

    assert await _text(client, "file-mcp", asset, share) == "cache down"
    created = await _create_form(client, _page(f"<p>{_word('written')}</p>"))
    assert created["slug"]


# --- the image ------------------------------------------------------------------------


def _dockerfile() -> list[str]:
    """The instructions of `backend/Dockerfile`, continuation lines joined."""
    text = (_BACKEND / "Dockerfile").read_text(encoding="utf-8").replace("\\\n", " ")
    return [line.strip() for line in text.splitlines() if line.strip()]


def test_the_image_ships_compiled_bytecode_for_the_conversion_child():
    """The running container writes no bytecode (`PYTHONDONTWRITEBYTECODE`) and
    the base image ships none, not even for the standard library, so a conversion
    child compiles it, beautifulsoup4, markdownify and the converter at every
    start unless the image brings them compiled (measured in the image: 2.5 s
    against 0.9 s)."""
    lines = _dockerfile()
    stages = [i for i, line in enumerate(lines) if line.startswith("FROM ")]
    names = {line.rsplit(" AS ", 1)[-1]: i for i, line in enumerate(lines) if " AS " in line}
    base = lines[names["base"] : names["dev"]]
    prod = lines[names["prod"] :]
    assert names["base"] in stages and names["prod"] in stages

    # The libraries: compiled in the stage that installs them, the base of both images.
    sync = [line for line in base if re.match(r"RUN\b.*\buv sync\b.*--no-dev", line)]
    assert sync, "the production dependencies are no longer installed with uv sync"
    assert all("UV_COMPILE_BYTECODE=1" in line for line in sync), sync
    # The standard library: the interpreter's own directory, wherever the image keeps it.
    assert any(
        re.match(r"RUN python -m compileall -q .*sysconfig.*stdlib", line) for line in base
    ), "the standard library is not compiled"
    # The application: compiled once its source is in the image, in the production stage.
    copied = next(i for i, line in enumerate(prod) if re.match(r"COPY app/ \./app/?$", line))
    assert any(re.match(r"RUN python -m compileall -q app$", line) for line in prod[copied:])
    assert any("PYTHONDONTWRITEBYTECODE=1" in line for line in lines), (
        "bytecode writing at run time is off on purpose; the image has to bring it"
    )
