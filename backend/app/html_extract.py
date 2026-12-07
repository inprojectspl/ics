"""HTML page -> Markdown in a child process (`python -m app.html_extract`).

Uploaded HTML is untrusted and the parser is pure Python, slow on a page of
megabytes and recursive on deep nesting, so the parent runs this under a
timeout and this process under a memory limit (`app/child_process.py`). Every
page gives its Markdown and the text of the elements it hides from readers
(`convert_page`: no part of what agents read or search finds, but an agent that
reads the source gets it, so the scan wants it). Two modes, told apart by the
arguments:

* `<memory_bytes>`: one page. It comes on stdin as UTF-8; stdout gets one JSON
  object, `{"markdown": ..., "hidden": ...}`. A page it cannot convert (not
  UTF-8, too deep, too large for the limit) ends the process with an error,
  which the parent reads as "no text".
* `<memory_bytes> <total_seconds> <page_seconds> [<first_page_seconds>]`: every
  page of a bundle in one process, so hundreds of pages cost one start-up. On
  stdin each page is a frame (`frame_pages`); on stdout comes one JSON object,
  `{"texts": [...], "hidden": [...], "stopped": null | "deadline"}`, with a
  Markdown string and a hidden text per page in order, or null for a page that
  is not UTF-8, cannot be converted or runs past `page_seconds` (the first page
  gets `first_page_seconds` when it is given: the entry page). A page that fails
  does not cost the others: what it held is freed and the process goes on with
  the next one. Only a child that dies (the kernel, or the parent's kill) loses
  the whole run. Once `total_seconds` have passed the rest stay null and
  `stopped` says why.
"""

from __future__ import annotations

import gc
import json
import signal
import struct
import sys
import time
from collections.abc import Sequence

from app.html_markdown import convert_page
from app.pdf_extract import limit_resources

# The converter recurses once per nesting level. This process is expendable
# and memory-limited, so generated pages may nest far deeper than the default.
_RECURSION_LIMIT = 10_000
_FRAME = struct.Struct(">I")


def frame_pages(pages: Sequence[bytes]) -> bytes:
    """Pages for stdin: each is its length (4 bytes, big endian) and its bytes."""
    return b"".join(_FRAME.pack(len(page)) + page for page in pages)


def unframe_pages(data: bytes) -> list[bytes]:
    pages: list[bytes] = []
    pos = 0
    while pos < len(data):
        (size,) = _FRAME.unpack_from(data, pos)
        pos += _FRAME.size
        pages.append(data[pos : pos + size])
        pos += size
    return pages


class _PageTimeout(BaseException):
    """Raised by the alarm. A `BaseException`, so a broad `except Exception`
    inside the parser cannot swallow it and let the page run on."""


def _on_alarm(_signum: int, _frame: object) -> None:
    raise _PageTimeout


def _convert(raw: bytes, seconds: float) -> tuple[str, str] | None:
    """One page as Markdown and hidden text, or None when it cannot be
    converted in time."""
    try:
        # A zero would disarm the alarm: the page would run without a limit.
        signal.setitimer(signal.ITIMER_REAL, max(seconds, 0.001))
        try:
            return convert_page(raw.decode("utf-8"))
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
    except (_PageTimeout, Exception):  # one bad page gives no text, the rest go on
        # The half-built tree of the page is cyclic garbage that nothing else
        # frees: after a memory error every later page would fail the same way.
        gc.collect()
        return None


def convert_pages(
    pages: Sequence[bytes],
    *,
    total_seconds: float,
    page_seconds: float,
    first_page_seconds: float | None = None,
) -> dict[str, object]:
    """The batch result: a text and a hidden text (or None for both) per page,
    in order."""
    deadline = time.monotonic() + total_seconds
    converted: list[tuple[str, str] | None] = []
    stopped = None
    for index, raw in enumerate(pages):
        left = deadline - time.monotonic()
        if left <= 0:
            stopped = "deadline"
            converted.extend([None] * (len(pages) - len(converted)))
            break
        limit = page_seconds if index or first_page_seconds is None else first_page_seconds
        # The last page may not outlive the budget of the whole run.
        converted.append(_convert(raw, min(limit, left)))
    return {
        "texts": [None if page is None else page[0] for page in converted],
        "hidden": [None if page is None else page[1] for page in converted],
        "stopped": stopped,
    }


def main(argv: list[str]) -> int:
    limit_resources(int(argv[0]))
    sys.setrecursionlimit(_RECURSION_LIMIT)
    if len(argv) == 1:
        html = sys.stdin.buffer.read().decode("utf-8")
        markdown, hidden = convert_page(html)
        sys.stdout.write(json.dumps({"markdown": markdown, "hidden": hidden}))
        return 0
    _, total_seconds, page_seconds, *first = argv
    signal.signal(signal.SIGALRM, _on_alarm)
    result = convert_pages(
        unframe_pages(sys.stdin.buffer.read()),
        total_seconds=float(total_seconds),
        page_seconds=float(page_seconds),
        first_page_seconds=float(first[0]) if first else None,
    )
    # Not `ensure_ascii`: escaping makes accented text several times longer.
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8", "replace"))
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through the subprocess
    raise SystemExit(main(sys.argv[1:]))
