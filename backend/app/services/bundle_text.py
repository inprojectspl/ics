"""Text of an HTML bundle: its pages and text files as Markdown (ADR-0036).

`search_content` of a bundle is the entry page, then every other `.html` and
`.htm` page and every `.md` and `.txt` file, one after the other. Data files
(`.csv`, `.json`) and everything a script, a style or an image holds are not
text. A block that many pages repeat (navigation, a footer) is kept once, and
no file name is added: a name would make every bundle match "index" and
"html". The total is capped, and the entry page comes first so it survives
the cap.

Uploaded HTML is untrusted, so all pages go through one child process with a
time and a memory limit, like the document converters: hundreds of pages cost
one start-up, and a page that fails or runs long gives no text without
costing the others. The conversion has a budget for the whole run (the child
is killed a little after it), the entry page keeps the limit it had as a
single page, and putting the texts together has a budget of its own. The child
runs in one of the few places `html_pages` gives to conversions, and a write
never fails on a page that cannot be converted: the bundle is stored without
that text. One conversion per write feeds the advisory prompt-injection scan,
the search text and the read size; the text a page hides from its readers
(`hidden`) is no part of the stored text, only of the scan.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace

import orjson
import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.child_process import run_child
from app.collections_io import (
    decode_text,
    list_version_files_with_sizes,
    read_bytes_at_version,
)
from app.config import Settings
from app.html_extract import frame_pages
from app.models import Asset, User
from app.services import asset_security, html_pages, page_cache
from app.token_estimate import tokens_for_text

log = structlog.get_logger(__name__)

_MODULE = "app.html_extract"
_PAGES = (".html", ".htm")


def is_converted_page(path: str | None) -> bool:
    """Whether the versioned read serves this file of a bundle as converted
    Markdown (`format=markdown`): a page, not a `.md` or `.txt` file."""
    return path is not None and path.lower().endswith(_PAGES)


_TEXTS = (".md", ".txt")
# The child stops itself at its budget; the parent kills it a little later,
# for a child that cannot.
_KILL_GRACE_SECONDS = 15.0
# Putting the texts together is pure Python over megabytes; past this it keeps
# what it has, the way a full cap does.
_MERGE_SECONDS = 15.0
# Bounded so a bundle of hundreds of files cannot open hundreds of storage
# connections at once.
_READ_CONCURRENCY = 16


# Why a whole conversion gave nothing: no free place in time, the child was
# killed, or it died. A page that fails alone is no such thing.
_UNAVAILABLE = frozenset({"busy", "killed", "failed"})


class ConversionUnavailable(Exception):
    """The child process that converts the pages of a bundle could not do its
    work at all. A write stores the bundle without page text then; the index
    must not take a bundle without its pages for a bundle without text."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class PageText:
    """The text of one file of a bundle."""

    path: str
    text: str
    # A converted page: the versioned read needs `format=markdown` to return
    # this text. A `.md` or `.txt` file is read as it is.
    converted: bool
    # What the page hides from its readers, one element per line; for the scan.
    hidden: str = ""


@dataclass(frozen=True)
class BundleText:
    """What a bundle's write derives from its files."""

    # The stored text: pages and files without repeated blocks, capped; None
    # when there is no text.
    text: str | None
    # The texts that `text` is made of, per file.
    pages: tuple[PageText, ...]
    # The entry page as Markdown, which the default read returns; None when
    # the entry is not a page or could not be converted.
    entry_text: str | None
    truncated: bool = False
    # `(path, text)` of every converted page that hides some text, whether or
    # not the page's own text made it into `text`: the scan reads it all.
    hidden: tuple[tuple[str, str], ...] = ()


async def page_text(page: bytes, settings: Settings) -> html_pages.PageText | None:
    """A page (UTF-8 bytes) as Markdown and hidden text, converted in a child
    process. None when the page is not text, or the conversion failed, ran
    past its time or memory limit, or found no free place in time: a write
    never fails on it."""
    try:
        return await html_pages.convert(
            page, settings, timeout=settings.html_convert_timeout_seconds
        )
    except html_pages.NotConverted:
        return None


async def page_markdown(page: bytes, settings: Settings) -> str | None:
    """`page_text`, only the Markdown."""
    text = await page_text(page, settings)
    return None if text is None else text.markdown


async def entry_page(asset: Asset, settings: Settings) -> html_pages.PageText | None:
    """The entry page of the bundle's current version, converted. None when
    there is no such page or it could not be converted: the bundle is then
    found by its title, summary and tags only."""
    # The JSON upload accepts any file as the entry; only a page has page text.
    if asset.entry_path is None or not asset.entry_path.lower().endswith(_PAGES):
        return None
    try:
        page = await read_bytes_at_version(asset, asset.version, asset.entry_path, settings)
    except FileNotFoundError:
        return None
    text = await page_text(page, settings)
    if text is None:
        # No page content in the log, only what an operator needs to find it.
        log.warning(
            "bundle_text_not_converted",
            asset_id=str(asset.id),
            version=asset.version,
            page_bytes=len(page),
        )
    return text


async def entry_markdown(asset: Asset, settings: Settings) -> str | None:
    """`entry_page`, only the Markdown."""
    page = await entry_page(asset, settings)
    return None if page is None else page.markdown


def _select(
    files: Sequence[tuple[str, int]], entry_path: str | None, budget: int
) -> tuple[list[str], int]:
    """The files whose text goes into the index: the entry first, then the
    rest in listing order. A file that does not fit in what is left of
    `budget` bytes is left out and a smaller one after it still counts; the
    entry page is the default read and always counts, whatever its size (the
    single-page conversion it had before had no size limit either). Returns
    the paths and the number left out."""
    wanted = [f for f in files if f[0].lower().endswith(_PAGES + _TEXTS)]
    # A stable sort: False (the entry) first, the listing order otherwise.
    wanted.sort(key=lambda f: f[0] != entry_path)
    chosen: list[str] = []
    left_out = 0
    for path, size in wanted:
        if size > budget and path != entry_path:
            left_out += 1
            continue
        chosen.append(path)
        budget -= size
    return chosen, left_out


async def _read_all(asset: Asset, paths: Sequence[str], settings: Settings) -> dict[str, bytes]:
    sem = asyncio.Semaphore(_READ_CONCURRENCY)

    async def read(path: str) -> tuple[str, bytes | None]:
        async with sem:
            try:
                return path, await read_bytes_at_version(asset, asset.version, path, settings)
            except FileNotFoundError:  # gone since the listing
                return path, None

    return {p: raw for p, raw in await asyncio.gather(*(read(p) for p in paths)) if raw is not None}


async def _convert(
    pages: Sequence[bytes], settings: Settings, *, entry_first: bool
) -> tuple[list[html_pages.PageText | None], str | None]:
    """The Markdown and the hidden text (or None) of each page, from one child
    process; and why the child stopped early, if it did. All None when the
    child failed, had to be killed or found no free place. The first page is
    the entry page when `entry_first`: it gets the limit of a single page,
    which is the whole budget of the run in the worst case."""
    none: list[html_pages.PageText | None] = [None] * len(pages)
    args = [
        str(settings.html_convert_memory_bytes),
        str(settings.html_bundle_text_timeout_seconds),
        str(settings.html_bundle_page_timeout_seconds),
    ]
    if entry_first:
        args.append(str(settings.html_convert_timeout_seconds))
    try:
        async with html_pages.place(settings):
            out = await run_child(
                _MODULE,
                args,
                frame_pages(pages),
                settings.html_bundle_text_timeout_seconds + _KILL_GRACE_SECONDS,
            )
    except html_pages.NotConverted:
        return none, "busy"
    except TimeoutError:
        return none, "killed"
    if out is None:
        return none, "failed"
    result = orjson.loads(out)
    if len(result["texts"]) != len(pages) or len(result["hidden"]) != len(pages):
        return none, "failed"
    converted = [
        None if text is None else html_pages.PageText(text, hidden or "")
        for text, hidden in zip(result["texts"], result["hidden"], strict=True)
    ]
    return converted, result["stopped"]


async def page_texts(
    asset: Asset, settings: Settings, *, strict: bool = False, warm_cache: bool = False
) -> list[PageText]:
    """The text of every page and text file of the bundle's current version,
    entry first, as each file reads: the Markdown of a page, a text file as
    it is. Files past the input budget, pages that cannot be converted and
    files that are not UTF-8 text are left out. With `strict`, a conversion
    that gave nothing at all (`ConversionUnavailable`) is raised instead of
    left out. With `warm_cache`, the entry page's Markdown goes into the page
    cache (`page_cache`), so the first read after a write needs no child."""
    files = await list_version_files_with_sizes(asset, asset.version, settings)
    paths, left_out = _select(files, asset.entry_path, settings.html_bundle_text_max_input_bytes)
    raws = await _read_all(asset, paths, settings)
    page_paths = [p for p in paths if p in raws and p.lower().endswith(_PAGES)]
    converted, stopped = (
        await _convert(
            [raws[p] for p in page_paths],
            settings,
            entry_first=page_paths[0] == asset.entry_path,
        )
        if page_paths
        else ([], None)
    )
    if strict and stopped in _UNAVAILABLE:
        raise ConversionUnavailable(stopped)
    converted_by_path = dict(zip(page_paths, converted, strict=True))
    entry_path = asset.entry_path
    entry = converted_by_path.get(entry_path) if entry_path is not None else None
    if warm_cache and entry_path is not None and entry is not None:
        # The default read of the bundle is this page as Markdown, often by the
        # agent that has just published it. The key holds the page's own bytes,
        # so an entry for a write that is rolled back cannot serve other bytes.
        key = page_cache.cache_key(asset.id, asset.version, entry_path, raws[entry_path])
        await page_cache.put(key, entry.markdown)

    texts: list[PageText] = []
    for path in paths:
        if path not in raws:
            continue
        if path in converted_by_path:
            if (page := converted_by_path[path]) is not None:
                texts.append(PageText(path, page.markdown, True, page.hidden))
            continue
        decoded = decode_text(raws[path])
        if decoded is not None:
            # PostgreSQL text cannot hold NUL; a Windows file brings `\r\n`.
            texts.append(PageText(path, decoded.replace("\x00", "").replace("\r\n", "\n"), False))
    failed = sum(1 for page in converted_by_path.values() if page is None)
    if left_out or failed or stopped:
        # No page content in the log, only what an operator needs to find it.
        log.warning(
            "bundle_text_incomplete",
            asset_id=str(asset.id),
            version=asset.version,
            files=len(paths),
            left_out_over_input_budget=left_out,
            pages_without_text=failed,
            stopped=stopped,
        )
    return texts


_BLOCKS = re.compile(r"\n{2,}")
_LIST_LINE = re.compile(r"\s*(?:[*+-]|\d+[.)])\s")
# Emphasis marks the current page in many menus; it must not make two copies
# of the same line different.
_EMPHASIS = re.compile(r"[*_`]")
# A link target says where the link goes, not what the line says: a menu is
# the same on every page, with another relative target on each level of the
# tree.
_LINK_TARGET = re.compile(r"\]\([^)]*\)")
# How many blocks go by between two looks at the clock.
_CLOCK_EVERY = 1024


def _key(unit: str) -> str:
    return " ".join(_EMPHASIS.sub("", _LINK_TARGET.sub("]", unit)).split()).casefold()


def _blocks(text: str) -> Iterator[str]:
    """The blocks of a text, one at a time: megabytes of tiny blocks are not
    turned into a list of millions of strings."""
    start = 0
    for gap in _BLOCKS.finditer(text):
        yield text[start : gap.start()]
        start = gap.end()
    yield text[start:]


def _without_repeats(
    text: str, seen: set[str], *, room: int, deadline: float
) -> tuple[str, set[str], bool]:
    """`text` without the blocks already in `seen`, the keys of the blocks it
    read, and whether it stopped early. A list is taken line by line: a menu
    that marks the current page differs from the next page's by one line, not
    by all of them. It stops once what it keeps is longer than `room` (the
    rest would be cut) or `deadline` has passed (the clock is read every
    `_CLOCK_EVERY` blocks). A text that loses nothing is returned as it is."""
    kept_blocks: list[str] = []
    keys: set[str] = set()
    removed = stopped = False
    length = 0
    for n, block in enumerate(_blocks(text), 1):
        lines = block.split("\n")
        units = lines if len(lines) > 1 and all(_LIST_LINE.match(x) for x in lines) else [block]
        kept = []
        for unit in units:
            key = _key(unit)
            if not key:
                continue
            keys.add(key)
            if key in seen:
                removed = True
            else:
                kept.append(unit)
        if kept:
            joined = "\n".join(kept)
            length += len(joined) + (2 if kept_blocks else 0)
            kept_blocks.append(joined)
        if length > room or (n % _CLOCK_EVERY == 0 and time.monotonic() > deadline):
            stopped = removed = True
            break
    return ("\n\n".join(kept_blocks) if removed else text), keys, stopped


def _cut(text: str, room: int) -> str:
    """The first `room` characters of `text`, back to the last blank line
    when that keeps most of them."""
    head = text[: max(room, 0)]
    block_end = head.rfind("\n\n")
    return (head[:block_end] if block_end > room // 2 else head).rstrip()


def merge(
    pages: Sequence[PageText],
    *,
    entry_path: str | None,
    max_chars: int,
    seconds: float = _MERGE_SECONDS,
) -> BundleText:
    """The stored text of a bundle from its files in order: blocks that an
    earlier file already has are dropped (never one of the file's own), and
    the text stops at `max_chars`, the last file cut where it no longer fits,
    or after `seconds`, keeping what it has by then. Pure Python over
    megabytes: callers run it off the event loop."""
    seen: set[str] = set()
    kept: list[PageText] = []
    used = 0
    truncated = False
    deadline = time.monotonic() + seconds
    for page in pages:
        room = max_chars - used - (2 if kept else 0)
        if room <= 0:
            # Nothing more fits: a page that has text is lost to the cap.
            truncated = truncated or bool(page.text.strip())
            if truncated:
                break
            continue
        text, keys, stopped = _without_repeats(page.text, seen, room=room, deadline=deadline)
        seen |= keys
        if len(text) > room:
            text, truncated = _cut(text, room), True
        elif stopped:
            truncated = True
        if text.strip():
            kept.append(PageText(page.path, text, page.converted))
            used += len(text) + (2 if len(kept) > 1 else 0)
        if truncated:
            break
    entry_text = next((p.text for p in pages if p.path == entry_path and p.converted), None)
    joined = "\n\n".join(p.text for p in kept)
    return BundleText(joined or None, tuple(kept), entry_text, truncated)


async def collect(asset: Asset, settings: Settings, *, warm_cache: bool = False) -> BundleText:
    """The pages and text files of the bundle's current version as one
    stored text, with the pieces a write needs."""
    pages = await page_texts(asset, settings, warm_cache=warm_cache)
    bundle = await asyncio.to_thread(
        merge, pages, entry_path=asset.entry_path, max_chars=settings.html_bundle_text_max_chars
    )
    bundle = replace(bundle, hidden=tuple((p.path, p.hidden) for p in pages if p.hidden))
    if bundle.truncated:
        log.warning(
            "bundle_text_truncated",
            asset_id=str(asset.id),
            version=asset.version,
            max_chars=settings.html_bundle_text_max_chars,
        )
    return bundle


async def refresh(
    asset: Asset,
    settings: Settings,
    session: AsyncSession,
    *,
    actor: User | None,
    warm_cache: bool = True,
) -> dict | None:
    """Everything a bundle write derives from its files, from one
    conversion: the scan result (with the advisory rule on the text and on
    the text the pages hide), `search_content` and `read_tokens`. Returns the
    scan summary; the caller commits. The entry page's Markdown also goes into
    the page cache (`warm_cache`), because a page that has just been written
    is about to be read; a run over old bundles has no such reader."""
    bundle = await collect(asset, settings, warm_cache=warm_cache)
    summary = await asset_security.scan_and_apply(
        asset,
        settings,
        session,
        actor=actor,
        page_texts=[(p.path, p.text) for p in bundle.pages],
        hidden_texts=list(bundle.hidden),
    )
    # An empty conversion is stored as no text. The read size is that of the
    # default read: the entry page.
    asset.search_content = bundle.text
    asset.read_tokens = None if bundle.entry_text is None else tokens_for_text(bundle.entry_text)
    return summary
