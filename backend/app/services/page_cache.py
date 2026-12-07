"""Cache of the Markdown of an HTML page (ADR-0006, ADR-0036).

A conversion costs a child process, seconds on a loaded host, and the page
cannot change under it: the bytes of a version are immutable and the Markdown
is a function of the bytes and of the converter. The key holds both, next to
the asset, the version and the path: a hash of the page's own bytes, and a
fingerprint of the converter source and its library versions. An entry
therefore never goes stale, a write that is rolled back and frees its version
number for other bytes cannot serve its old text, and a cache entry written
before the commit is as good as one written after it.

Redis is optional, as for `render_cache`: any failure falls back to
converting, and only a conversion that succeeded is stored.
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import platform
from pathlib import Path
from uuid import UUID

import structlog

from app.redis_client import get_cache_redis
from app.util import short_sha256

log = structlog.get_logger(__name__)

# A week, as for rendered documents: a page read regularly stays warm, entries
# for versions nobody opens any more drain away.
_TTL_SECONDS = 7 * 24 * 3600

# Markdown above this length is served but not stored: such pages are rare and
# would crowd out the many small ones.
_MAX_CACHED_CHARS = 1024 * 1024

# The converter's own source and what its output depends on besides the page.
# The source is read, not imported: the API process stays free of the parser.
_CONVERTER_MODULES = ("app.html_markdown", "app.html_extract")
_CONVERTER_DEPS = ("beautifulsoup4", "soupsieve", "markdownify")


def _converter_fingerprint() -> str:
    """Short hash of the converter source, its library versions and the Python
    version (the standard `html.parser` is part of the output); a cosmetic edit
    also invalidates, costing one conversion per page after a deploy."""
    parts: list[bytes] = []
    for name in _CONVERTER_MODULES:
        spec = importlib.util.find_spec(name)
        try:
            parts.append(Path(spec.origin or "").read_bytes() if spec else b"")
        except OSError:
            # Frozen or byte-compiled deployment: coarser invalidation, the cache still works.
            log.warning("page_cache_source_unreadable", module=name)
    for dist in _CONVERTER_DEPS:
        try:
            parts.append(f"{dist}=={importlib.metadata.version(dist)}".encode())
        except importlib.metadata.PackageNotFoundError:
            parts.append(f"{dist}==?".encode())
    parts.append(f"python=={platform.python_version()}".encode())
    return short_sha256(b"\x00".join(parts), 12)


_CONVERTER_FINGERPRINT = _converter_fingerprint()


def cache_key(asset_id: UUID | str, version: int, path: str, page: bytes) -> str:
    """`pmd:{converter}:{asset}:v{version}:{path hash}:{page hash}`; the path is
    user input, hence hashed."""
    return (
        f"pmd:{_CONVERTER_FINGERPRINT}:{asset_id}:v{version}:"
        f"{short_sha256(path, 16)}:{short_sha256(page, 24)}"
    )


async def get(key: str) -> str | None:
    """The stored Markdown, or None: not stored, or the cache is out of order."""
    try:
        hit: str | None = await get_cache_redis().get(key)
    # Broad on purpose: a cache fault must never fail a read.
    except Exception as exc:
        log.warning("page_cache_read_failed", error=str(exc))
        return None
    return hit


async def put(key: str, markdown: str) -> None:
    """Store a Markdown that a conversion produced. Never raises."""
    if len(markdown) > _MAX_CACHED_CHARS:
        return
    try:
        await get_cache_redis().set(key, markdown, ex=_TTL_SECONDS)
    except Exception as exc:
        log.warning("page_cache_write_failed", error=str(exc))
