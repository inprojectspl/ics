"""HTML page -> Markdown in a child process (`python -m app.html_extract`).

The page comes on stdin as UTF-8; stdout gets one JSON object, its Markdown
and the text of the elements it hides from readers (`markdown`, `hidden`).
Uploaded HTML is untrusted and the parser is pure Python, slow on a
page of megabytes and recursive on deep nesting, so the parent runs this
under a timeout and this process under a memory limit
(`app/child_process.py`). A page it cannot convert (not UTF-8, too deep, too
large for the limit) ends the process with an error, which the parent reads
as "no text".
"""

from __future__ import annotations

import json
import sys

from app.html_markdown import convert_page
from app.pdf_extract import limit_resources

# The converter recurses once per nesting level. This process is expendable
# and memory-limited, so generated pages may nest far deeper than the default.
_RECURSION_LIMIT = 10_000


def main(argv: list[str]) -> int:
    (memory_bytes,) = (int(a) for a in argv)
    limit_resources(memory_bytes)
    sys.setrecursionlimit(_RECURSION_LIMIT)
    html = sys.stdin.buffer.read().decode("utf-8")
    markdown, hidden = convert_page(html)
    sys.stdout.write(json.dumps({"markdown": markdown, "hidden": hidden}))
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through the subprocess
    raise SystemExit(main(sys.argv[1:]))
