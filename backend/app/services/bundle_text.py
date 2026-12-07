"""Text of an HTML bundle: its entry page converted to Markdown (ADR-0036).

One conversion per write feeds the advisory prompt-injection scan, the
search text and the read size. Uploaded HTML is untrusted, so the parser
runs in a child process with a time and a memory limit, like the document
converters; a write never waits on a page longer than the timeout.
"""

from __future__ import annotations

import orjson
import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.child_process import run_child
from app.collections_io import read_bytes_at_version
from app.config import Settings
from app.models import Asset, User
from app.services import asset_security
from app.token_estimate import tokens_for_text

log = structlog.get_logger(__name__)

_MODULE = "app.html_extract"


async def page_markdown(page: bytes, settings: Settings) -> str | None:
    """A page (UTF-8 bytes) as Markdown, converted in a child process. None
    when the page is not text, or the conversion failed or ran past its time
    or memory limit."""
    try:
        out = await run_child(
            _MODULE,
            [str(settings.html_convert_memory_bytes)],
            page,
            settings.html_convert_timeout_seconds,
        )
    except TimeoutError:
        return None
    return None if out is None else orjson.loads(out)


async def entry_markdown(asset: Asset, settings: Settings) -> str | None:
    """The entry page of the bundle's current version as Markdown. None when
    there is no such page or it could not be converted: the bundle is then
    found by its title, summary and tags only."""
    # The JSON upload accepts any file as the entry; only a page has page text.
    if asset.entry_path is None or not asset.entry_path.lower().endswith((".html", ".htm")):
        return None
    try:
        page = await read_bytes_at_version(asset, asset.version, asset.entry_path, settings)
    except FileNotFoundError:
        return None
    text = await page_markdown(page, settings)
    if text is None:
        # No page content in the log, only what an operator needs to find it.
        log.warning(
            "bundle_text_not_converted",
            asset_id=str(asset.id),
            version=asset.version,
            page_bytes=len(page),
        )
    return text


async def refresh(
    asset: Asset, settings: Settings, session: AsyncSession, *, actor: User | None
) -> dict | None:
    """Everything a bundle write derives from its entry page, from one
    conversion: the scan result (with the advisory rule on the page text),
    `search_content` and `read_tokens`. Returns the scan summary; the caller
    commits."""
    text = await entry_markdown(asset, settings)
    summary = await asset_security.scan_and_apply(
        asset, settings, session, actor=actor, page_text=text
    )
    # An empty conversion is stored as no text.
    asset.search_content = text or None
    asset.read_tokens = None if text is None else tokens_for_text(text)
    return summary
