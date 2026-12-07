"""The texts of a document that the semantic index cuts into chunks: the ones
the versioned read (`file-mcp`) serves, so a chunk's locator opens its text."""

from __future__ import annotations

import asyncio

from app.collections_io import read_markdown_files
from app.config import Settings
from app.models import Asset
from app.pdf_markdown import TITLE_LINES
from app.services import bundle_text, documents
from app.services.search_index.chunker import Card, Chunk, Source, build_chunks


async def load_sources(
    asset: Asset, settings: Settings, *, search_content: str | None
) -> list[Source]:
    """Texts of the current version. `search_content` is the asset's column
    (deferred on the row, so the caller reads it)."""
    if asset.kind in ("md_single", "md_collection"):
        # A collection's `search_content` has no file boundaries: read the files.
        files = await read_markdown_files(asset, settings)
        return [Source(text, path=rel) for rel, text in files]
    if documents.is_document(asset.kind):
        # The read puts the current title before the body. The title is on
        # the card, so renaming a document leaves its chunks as they are.
        body = await documents.body_markdown(asset, asset.version, settings)
        paged = documents.document_type(asset.kind).paged
        return [Source(body, line_offset=TITLE_LINES, paged=paged)]
    if asset.kind == "html_bundle":
        if not search_content:
            return []
        # Every page and text file as its own read serves it (a page as the
        # Markdown that `format=markdown` returns): the stored text has no
        # file boundaries, and a chunk's lines open in the file it came from.
        pages = await bundle_text.page_texts(asset, settings, strict=True)
        return [
            Source(p.text, path=p.path, format="markdown" if p.converted else None)
            for p in pages
            if p.text.strip()
        ]
    # A micro-application has data, not text: its card only.
    return []


async def document_chunks(
    asset: Asset, settings: Settings, *, summary: str | None, search_content: str | None
) -> list[Chunk]:
    """The card of the document and the chunks of its current version."""
    sources = await load_sources(asset, settings, search_content=search_content)
    card = Card(title=asset.title, summary=summary, tags=tuple(asset.tags or ()))
    # Pure Python over texts that can be megabytes: off the event loop.
    return await asyncio.to_thread(
        build_chunks,
        card,
        sources,
        target_tokens=settings.semantic_chunk_tokens,
        max_tokens=settings.semantic_embedding_max_tokens,
    )
