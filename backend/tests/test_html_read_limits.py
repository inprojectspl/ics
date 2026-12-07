"""Reads of an HTML page as Markdown (`format=markdown`) run in a child process.

The page is untrusted and its parser is pure Python, so a read converts it the
way a write does: in a child process under a time and a memory limit, and at
most a few at once. A page past a limit fails the read with a stable code
instead of holding a thread of the API (ADR-0036).
"""

from __future__ import annotations

import asyncio
import sys
import time

import orjson
import pytest

from app import html_markdown
from app.config import get_settings
from app.models import ShareLink
from app.services import html_pages
from app.slug import generate_token
from tests.conftest import login_as, mk_asset, mk_user, put_blob
from tests.test_search_html_text import _create_form, _login, _page, _stored

_ROUTES = ["file-mcp", "resolve"]

_PAGES = {
    "prose": (
        "<h1>Title</h1><p>Some <b>bold</b> and <a href='https://example.com/x'>a link</a>.</p>"
        "<ul><li>one</li><li>two<ul><li>nested</li></ul></li></ul>"
    ),
    "table": "<table><tr><th>A</th><th>B</th></tr><tr><td>x | y</td><td>2</td></tr></table>",
    "no-head-end": "<html><head><title>T</title><body><p>body text</p></body></html>",
    "hidden-and-data": (
        "<p>shown</p><p hidden>secret</p><div style='display:none'>gone</div>"
        "<img alt='chart' src='data:image/png;base64,AAAA'>"
    ),
    "entities": "<p>caf&eacute; &amp; cr&egrave;me &mdash; &#8364;5</p><pre>a  b\n c</pre>",
    "script-and-style": "<style>p{}</style><script>var x=1;</script><p>text</p><noscript>no</noscript>",
}


def _output(markdown: str, hidden: str = "") -> bytes:
    """What the child writes to stdout."""
    return orjson.dumps({"markdown": markdown, "hidden": hidden})


async def _read(client, session, route: str, html: str, **params):
    """The `format=markdown` read of a stored page through one of the two
    routes that offer it: an agent's `file-mcp` and a share link's resolve."""
    owner = await mk_user(session)
    asset = await mk_asset(session, owner, kind="html_bundle", entry_path="index.html")
    await put_blob(asset, "index.html", html.encode())
    share = ShareLink(asset_id=asset.id, token=generate_token(), mode="public")
    session.add(share)
    await session.commit()
    await login_as(client, owner)
    if route == "file-mcp":
        return await client.get(
            f"/api/assets/by-slug/{asset.slug}/file-mcp", params={"format": "markdown", **params}
        )
    return await client.post(
        f"/api/share/{share.token}/resolve", json={"format": "markdown", **params}
    )


def _hold_the_only_place(monkeypatch):
    """One place, a short wait for it, and a conversion that holds it until the
    returned event is set."""
    settings = get_settings()
    monkeypatch.setattr(settings, "html_convert_max_parallel", 1)
    monkeypatch.setattr(settings, "html_convert_queue_seconds", 0.05)
    release = asyncio.Event()

    async def held(module, args, data, timeout):
        await release.wait()
        return _output("# held")

    monkeypatch.setattr(html_pages, "run_child", held)
    return settings, release


@pytest.mark.asyncio
@pytest.mark.parametrize("route", _ROUTES)
async def test_read_converts_the_page_in_a_child_process(
    client, session, fs_storage, monkeypatch, route
):
    calls = []
    run_child = html_pages.run_child

    async def spy(module, args, data, timeout):
        calls.append((module, args, timeout))
        return await run_child(module, args, data, timeout)

    def refuse(*_args, **_kwargs):
        raise AssertionError("the page was parsed in the API process")

    monkeypatch.setattr(html_pages, "run_child", spy)
    # Only the child, a process of its own, may build the tree.
    monkeypatch.setattr(html_markdown, "_Soup", refuse)
    settings = get_settings()

    r = await _read(client, session, route, "<h1>Report</h1><p>words</p>")

    assert r.status_code == 200, r.text
    assert r.json()["content"] == "# Report\n\nwords"
    assert calls == [
        (
            "app.html_extract",
            [str(settings.html_convert_memory_bytes)],
            settings.html_read_timeout_seconds,
        )
    ]
    assert settings.html_read_timeout_seconds < settings.html_convert_timeout_seconds


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(_PAGES))
async def test_read_gives_the_markdown_the_converter_gives(client, session, fs_storage, name):
    """Moving the conversion into a child changes nothing a reader sees."""
    r = await _read(client, session, "file-mcp", _PAGES[name])

    assert r.status_code == 200, r.text
    assert r.json()["content"] == html_markdown.html_to_markdown(_PAGES[name])


@pytest.mark.asyncio
async def test_share_link_read_gives_the_same_markdown_and_lines_still_slice_it(
    client, session, fs_storage
):
    page = _PAGES["prose"]
    expected = html_markdown.html_to_markdown(page)

    shared = await _read(client, session, "resolve", page)
    sliced = await _read(client, session, "file-mcp", page, lines="1-2")

    assert shared.status_code == 200, shared.text
    assert shared.json()["content"] == expected
    assert sliced.status_code == 200, sliced.text
    assert sliced.json()["content"] == "\n".join(expected.split("\n")[:2])


@pytest.mark.asyncio
@pytest.mark.parametrize("route", _ROUTES)
async def test_read_past_the_time_limit_fails_with_a_code_and_does_not_hang(
    client, session, fs_storage, monkeypatch, route
):
    monkeypatch.setattr(get_settings(), "html_read_timeout_seconds", 0.001)
    started = time.monotonic()

    r = await _read(client, session, route, "<p>word</p>" * 1000)

    assert r.status_code == 413, r.text
    assert r.json()["code"] == "markdown_conversion_limit"
    # The child is killed on the timeout; the read does not wait for the page.
    assert time.monotonic() - started < 10


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "darwin", reason="the address space limit is not enforced")
@pytest.mark.parametrize("route", _ROUTES)
async def test_read_past_the_memory_limit_fails_with_a_code(
    client, session, fs_storage, monkeypatch, route
):
    monkeypatch.setattr(get_settings(), "html_convert_memory_bytes", 64 * 1024 * 1024)

    r = await _read(client, session, route, _page("<p>big</p>" * 200_000))

    assert r.status_code == 413, r.text
    assert r.json()["code"] == "markdown_conversion_limit"


@pytest.mark.asyncio
@pytest.mark.parametrize("route", _ROUTES)
async def test_page_nested_deeper_than_the_parser_allows_fails_with_a_code(
    client, session, fs_storage, route
):
    """The converter recurses once per level; the child ends on the limit and
    the read answers with a code, not with a server error."""
    page = "<div>" * 20_000 + "deep" + "</div>" * 20_000

    r = await _read(client, session, route, page)

    assert r.status_code == 413, r.text
    assert r.json()["code"] == "markdown_conversion_limit"


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [1, 2])
async def test_conversions_running_at_once_never_exceed_the_limit(monkeypatch, size):
    settings = get_settings()
    monkeypatch.setattr(settings, "html_convert_max_parallel", size)
    running = peak = 0

    async def slow(module, args, data, timeout):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.02)
        running -= 1
        return _output("md")

    monkeypatch.setattr(html_pages, "run_child", slow)

    results = await asyncio.gather(
        *(html_pages.convert(b"<p>x</p>", settings, timeout=5) for _ in range(8))
    )

    assert [r.markdown for r in results] == ["md"] * 8
    assert peak == size


@pytest.mark.asyncio
async def test_waiting_for_a_place_does_not_use_up_the_conversion_limit(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "html_convert_max_parallel", 1)

    async def timed(module, args, data, timeout):
        # What `run_child` does with its own limit.
        await asyncio.wait_for(asyncio.sleep(0.3 if data == b"holder" else 0.01), timeout)
        return _output("md")

    monkeypatch.setattr(html_pages, "run_child", timed)
    holder = asyncio.create_task(html_pages.convert(b"holder", settings, timeout=5))
    await asyncio.sleep(0)

    # It waits about 0.3 s for the place, more than its whole limit of 0.2 s.
    assert (await html_pages.convert(b"waiter", settings, timeout=0.2)).markdown == "md"
    assert (await holder).markdown == "md"


@pytest.mark.asyncio
async def test_a_conversion_that_ends_badly_gives_its_place_back(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "html_convert_max_parallel", 1)
    monkeypatch.setattr(settings, "html_convert_queue_seconds", 0.05)
    outcomes = [TimeoutError(), None, _output("md")]

    async def scripted(module, args, data, timeout):
        outcome = outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(html_pages, "run_child", scripted)

    with pytest.raises(html_pages.NotConverted) as timed_out:
        await html_pages.convert(b"x", settings, timeout=1)
    with pytest.raises(html_pages.NotConverted) as failed:
        await html_pages.convert(b"x", settings, timeout=1)
    # A place that was not given back would make this wait, then give up.
    assert (await html_pages.convert(b"x", settings, timeout=1)).markdown == "md"

    assert (timed_out.value.reason, failed.value.reason) == ("timeout", "failed")


@pytest.mark.asyncio
async def test_read_that_finds_no_free_place_in_time_answers_busy(
    client, session, fs_storage, monkeypatch
):
    settings, release = _hold_the_only_place(monkeypatch)
    holder = asyncio.create_task(html_pages.convert(b"<p>x</p>", settings, timeout=5))
    await asyncio.sleep(0)
    try:
        r = await _read(client, session, "file-mcp", "<p>word</p>")
    finally:
        release.set()

    assert r.status_code == 503, r.text
    assert r.json()["code"] == "markdown_conversion_busy"
    assert (await holder).markdown == "# held"


@pytest.mark.asyncio
async def test_write_that_finds_no_free_place_is_saved_without_text(
    client, session, fs_storage, monkeypatch
):
    """The write never fails on the conversion: the bundle is saved and found
    by its title, summary and tags only."""
    settings, release = _hold_the_only_place(monkeypatch)
    holder = asyncio.create_task(html_pages.convert(b"<p>x</p>", settings, timeout=5))
    await asyncio.sleep(0)
    await _login(client, session)
    try:
        created = await _create_form(client, _page("<p>placeholder</p>"))
    finally:
        release.set()

    stored = await _stored(session, created["slug"])
    assert stored.search_content is None
    assert stored.read_tokens is None
    assert (await holder).markdown == "# held"
