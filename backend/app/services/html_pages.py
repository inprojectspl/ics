"""HTML pages to Markdown in a child process, for writes and for reads (ADR-0036).

Uploaded HTML is untrusted and its parser is pure Python, slow on a page of
megabytes and recursive on deep nesting. A page is therefore converted only
in a child process (`app/html_extract.py`) that is killed after a timeout and
held to a memory limit, and only a few at once: the memory of the server is
shared by every child, and each may take up to its limit. A conversion that
finds no free place within `html_convert_queue_seconds` gives up, so a burst
of pages ends in refusals instead of an exhausted server.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal, NamedTuple

import orjson

from app.child_process import run_child
from app.config import Settings
from app.domain_errors import LimitExceededError, UnavailableError

_MODULE = "app.html_extract"


class PageText(NamedTuple):
    """What the child made of a page. `hidden` is the text of the elements the
    page hides from its readers, one element per line: no part of what agents
    read or search finds, but of interest to the advisory scan."""

    markdown: str
    hidden: str


class NotConverted(Exception):
    """The page gave no Markdown. `reason` is `failed` (not text, nested too
    deep, past the memory limit), `timeout` or `busy` (no free place in time)."""

    def __init__(self, reason: Literal["failed", "timeout", "busy"]) -> None:
        super().__init__(reason)
        self.reason = reason


# The places of the running loop. A semaphore belongs to the loop it first
# had to wait in, and a test runs on a loop of its own, so a new one is made
# when the loop or the configured size differs.
_places: tuple[asyncio.AbstractEventLoop, int, asyncio.Semaphore] | None = None


def _semaphore(size: int) -> asyncio.Semaphore:
    global _places
    loop = asyncio.get_running_loop()
    if _places is None or _places[0] is not loop or _places[1] != size:
        _places = (loop, size, asyncio.Semaphore(size))
    return _places[2]


@asynccontextmanager
async def place(settings: Settings) -> AsyncIterator[None]:
    """One of the few places a conversion child may run in, whether it
    converts a page or a whole bundle (`bundle_text`). Waits up to
    `html_convert_queue_seconds` for a free one and raises
    `NotConverted("busy")` when there is none."""
    places = _semaphore(max(1, settings.html_convert_max_parallel))
    try:
        async with asyncio.timeout(settings.html_convert_queue_seconds):
            await places.acquire()
    except TimeoutError:
        raise NotConverted("busy") from None
    try:
        yield
    finally:
        places.release()


def is_html_path(path: str) -> bool:
    """Whether `path` names an HTML page, the only file this module converts."""
    return path.lower().endswith((".html", ".htm"))


async def convert(page: bytes, settings: Settings, *, timeout: float) -> PageText:
    """A page (UTF-8 bytes) converted in a child process.
    `timeout` limits the conversion itself; the wait for a free place has its
    own limit and never uses it up. Raises `NotConverted`."""
    async with place(settings):
        try:
            out = await run_child(_MODULE, [str(settings.html_convert_memory_bytes)], page, timeout)
        except TimeoutError:
            raise NotConverted("timeout") from None
    if out is None:
        raise NotConverted("failed")
    data = orjson.loads(out)
    return PageText(data["markdown"], data["hidden"])


async def read_markdown(text: str, settings: Settings) -> str:
    """The Markdown of a page that a reader asked for with `format=markdown`:
    the same conversion with the shorter read timeout. A page that cannot be
    converted, or no free place in time, fails the read with a stable code
    instead of holding a thread of the API."""
    try:
        page = await convert(text.encode(), settings, timeout=settings.html_read_timeout_seconds)
        return page.markdown
    except NotConverted as e:
        if e.reason == "busy":
            raise UnavailableError(
                "markdown_conversion_busy",
                "Too many pages are being converted to Markdown right now; retry shortly.",
            ) from None
        raise LimitExceededError(
            "markdown_conversion_limit",
            "The page is too large or too deeply nested to convert to Markdown within the "
            "conversion limits; read the file without format=markdown.",
        ) from None
