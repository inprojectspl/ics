"""What an agent reads from a file of an asset, before line slicing.

Shared by `file-mcp` (the MCP read) and `agent-view` (the owner's preview of
that read), so the preview cannot drift from what the agent actually gets.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from fastapi import status
from sqlalchemy.ext.asyncio import AsyncSession

from app import permissions
from app.agent_markdown import markdown_converter
from app.collections_io import decode_text, normalize_collection_path, read_bytes_at_version
from app.config import Settings
from app.errors import ApiError
from app.html_bundle import is_allowed_path
from app.models import Asset
from app.services import documents, html_pages, ocr, page_cache
from app.services.versions import entry_path_at_version

from ._shared import _MCP_FILE_KINDS


def ensure_mcp_file_kind(asset: Asset, endpoint: str) -> None:
    """400 for a kind the per-file MCP reads do not cover."""
    if asset.kind not in _MCP_FILE_KINDS:
        raise ApiError(
            status.HTTP_400_BAD_REQUEST,
            "unsupported_kind",
            f"{endpoint} supports {'/'.join(sorted(_MCP_FILE_KINDS))} only",
        )


def gate_held_document(asset: Asset, role: permissions.EffectiveRole) -> None:
    """410 `bundle_withheld` for a read-only role on a document held for
    review: withheld on every path that carries its content (ADR-0014), the
    converted text and its headings like `/doc`, `/download` and `/pdf`.
    Bundle files are read as source, never rendered, so bundles pass."""
    if documents.is_document(asset.kind) and permissions.is_read_only(role):
        from app.routes.assets import assert_bundle_renderable_for_visitors

        assert_bundle_renderable_for_visitors(asset)


async def resolve_target_path(
    asset: Asset, path: str | None, version: int, settings: Settings
) -> str:
    """Resolve and validate the file to read within the asset.

    Single-file kinds ignore `path`; without one the version's own entry is
    used. Bundle paths pass the same allowlist as `serve_bundle_file`, so
    file-mcp cannot reach anything the static route wouldn't serve.
    """
    target = None if asset.kind == "md_single" or documents.is_document(asset.kind) else path
    if target is None:
        target = await entry_path_at_version(asset, version, settings)
    if target is None and asset.kind == "md_single":
        target = "index.md"
    if target is None:
        raise ApiError(status.HTTP_400_BAD_REQUEST, "path_required", "path required for collection")
    target = normalize_collection_path(target)  # 400 on traversal/absolute/empty
    if asset.kind == "html_bundle" and not is_allowed_path(target):
        # Mirror serve_bundle_file: disallowed extensions read as absent.
        raise ApiError(status.HTTP_404_NOT_FOUND, "file_not_found", "file not found")
    return target


@dataclass(frozen=True)
class AgentText:
    """The whole text `file-mcp` slices into `content`.

    `text` is None for a binary file; `blob` then holds its bytes. `extra`
    carries the response fields that depend on the content (`format`, and
    for a document its summary such as `page_count`)."""

    text: str | None
    blob: bytes = b""
    extra: dict[str, Any] = field(default_factory=dict)


async def load_agent_text(
    asset: Asset,
    version: int,
    target: str,
    *,
    format: str | None,
    encoding: str | None,
    settings: Settings,
    session: AsyncSession,
) -> AgentText:
    """Read `target` the way `file-mcp` does for the given `format`/`encoding`.
    A document reads as converted Markdown, with its OCR state in `extra`."""
    if documents.is_document(asset.kind) and format != "raw" and encoding != "base64":
        # Sequential: after a lost derived file the first call rebuilds both.
        meta = await documents.load_meta(asset, version, settings)
        text = await documents.markdown(asset, version, settings)
        extra = {"format": "markdown", **documents.summary_of(asset.kind, meta)}
        block = await ocr.ocr_block(session, asset, version, settings, meta=meta)
        if block is not None:
            extra["ocr"] = block
        return AgentText(text, extra=extra)

    convert = markdown_converter(target) if format == "markdown" else None
    try:
        blob = await read_bytes_at_version(asset, version, target, settings)
    except FileNotFoundError as e:
        raise ApiError(status.HTTP_404_NOT_FOUND, "file_not_found", "file not found") from e

    if asset.kind == "html_bundle" or documents.is_document(asset.kind):
        # Strict decode tells text from binary; a document is always binary.
        decoded = None if documents.is_document(asset.kind) else decode_text(blob)
        if decoded is None:
            return AgentText(None, blob)
        text = decoded
    else:
        text = blob.decode("utf-8", errors="replace")

    if convert is None:
        return AgentText(text)
    # A page's Markdown is a function of its bytes: one already converted is
    # not converted again, so no child process is started for it.
    key = (
        page_cache.cache_key(asset.id, version, target, blob)
        if html_pages.is_html_path(target)
        else None
    )
    markdown = None if key is None else await page_cache.get(key)
    if markdown is None:
        # Both parsers are pure Python and a file can be megabytes: the converter
        # keeps them off the event loop, a page even out of this process.
        markdown = await convert(text, settings)
        if key is not None:
            await page_cache.put(key, markdown)
    return AgentText(markdown, extra={"format": "markdown"})
