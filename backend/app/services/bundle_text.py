"""Text of an HTML bundle: its entry page converted to Markdown (ADR-0036).

One conversion per write feeds the advisory prompt-injection scan, the
search text and the read size. Uploaded HTML is untrusted, so the parser
runs in a child process with a time and a memory limit (`html_pages`), like
the document converters; a write never fails on a page that cannot be
converted: the bundle is stored without text.
"""

from __future__ import annotations

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.collections_io import read_bytes_at_version
from app.config import Settings
from app.models import Asset, User
from app.services import asset_security, html_pages
from app.token_estimate import tokens_for_text

log = structlog.get_logger(__name__)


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
    if asset.entry_path is None or not asset.entry_path.lower().endswith((".html", ".htm")):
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


async def refresh(
    asset: Asset, settings: Settings, session: AsyncSession, *, actor: User | None
) -> dict | None:
    """Everything a bundle write derives from its entry page, from one
    conversion: the scan result (with the advisory rule on the page text and
    on the text the page hides), `search_content` and `read_tokens`. Returns
    the scan summary; the caller commits."""
    page = await entry_page(asset, settings)
    markdown = None if page is None else page.markdown
    summary = await asset_security.scan_and_apply(
        asset,
        settings,
        session,
        actor=actor,
        page_text=markdown,
        hidden_text=None if page is None else page.hidden,
    )
    # An empty conversion is stored as no text.
    asset.search_content = markdown or None
    asset.read_tokens = None if markdown is None else tokens_for_text(markdown)
    return summary
