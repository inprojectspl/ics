"""Markdown text for `Asset.search_content`, recomputed on every content write.

Document conversion and OCR fill the field themselves, and an HTML bundle
gets the text of its pages from `services.bundle_text`; ranking is in
`services.document_search`. No incremental index: rereading on write is cheap
next to the upload.
"""

from __future__ import annotations

from app.collections_io import MarkdownSources, read_markdown_files
from app.config import Settings
from app.models import Asset
from app.services import bundle_text


async def compute_search_content(
    asset: Asset, settings: Settings, *, sources: MarkdownSources | None = None
) -> str | None:
    """Every .md file of the current version concatenated, or an html_bundle's
    pages and text files as Markdown; None when there is no text. `sources`
    saves a reread when the caller has the Markdown files."""
    # An app's content is data: found by title, summary and tags, which the
    # index covers on its own.
    if asset.kind == "micro_application":
        return None
    if asset.kind == "html_bundle":
        # The pages and text files as Markdown (ADR-0036); empty text is no
        # text. A write goes through `bundle_text.refresh`, which converts
        # once for the scan, this field and the read size.
        return (await bundle_text.collect(asset, settings)).text
    if sources is None:
        sources = await read_markdown_files(asset, settings)
    # Listing order keeps the blob deterministic.
    parts = [text for rel, text in sources if rel.lower().endswith(".md")]
    if not parts:
        return None
    return "\n\n".join(parts)


async def refresh_search_content(
    asset: Asset, settings: Settings, *, sources: MarkdownSources | None = None
) -> None:
    """Compute and write back the search blob. Caller still drives the
    commit; this just mutates the asset row."""
    asset.search_content = await compute_search_content(asset, settings, sources=sources)
