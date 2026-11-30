"""Plan-time warnings about what the page CSP will block (ADR-0035).

The broker builds each HTML page's policy from the page itself; these
warnings tell the author before publishing which scripts will not run, so
an agent fixes the page instead of finding a blank screen.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from app.config import get_settings

if TYPE_CHECKING:
    from app.services.micro_applications.manifest import Package

# The broker's cap on hashes and URLs one page adds to script-src
# (`MAX_PAGE_SOURCES` in microapp-runtime/src/broker/page-policy.js).
MAX_PAGE_SOURCES = 40
_SCRIPT = re.compile(r"<script\b([^>]*)>", re.I)
_SRC = re.compile(r"(?:^|\s)src\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s\"'>]+))", re.I)
_HANDLER = re.compile(r"<[a-z][^>]*?\son[a-z]+\s*=", re.I)


def check(pkg: Package) -> None:
    trusted = get_settings().trusted_cdn_hosts_set
    for path, data in pkg.files.items():
        if not (path.startswith("public/") and path.endswith((".html", ".htm"))):
            continue
        html = data.decode("utf-8", errors="replace")
        sources = len(_HANDLER.findall(html))
        for attrs in _SCRIPT.findall(html):
            m = _SRC.search(attrs)
            sources += 1
            if not m:
                continue
            src = (m.group(1) or m.group(2) or m.group(3) or "").strip()
            host = urlsplit(f"https:{src}" if src.startswith("//") else src).hostname
            if host and host.lower() not in trusted:
                pkg.warn(
                    "page_script_blocked",
                    f"{src} is not on a trusted CDN and will not run; copy it into public/",
                    file=path,
                )
        if sources > MAX_PAGE_SOURCES:
            pkg.warn(
                "page_inline_code_large",
                f"more than {MAX_PAGE_SOURCES} inline scripts, on* attributes and CDN scripts; "
                "the rest will not run: attach handlers with addEventListener in a script",
                file=path,
            )
