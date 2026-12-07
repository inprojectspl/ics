"""HTML page -> Markdown in a child process (`python -m app.html_extract`).

The page comes on stdin as UTF-8 and its Markdown goes to stdout as one JSON
string. Uploaded HTML is untrusted and the parser is pure Python, slow on a
page of megabytes and recursive on deep nesting, so the parent runs this
under a timeout and this process under a memory limit
(`app/child_process.py`). A page it cannot convert (not UTF-8, too deep, too
large for the limit) ends the process with an error, which the parent reads
as "no text".
"""

from __future__ import annotations

import json
import sys

from app.html_markdown import html_to_markdown
from app.pdf_extract import limit_resources

# The converter recurses once per nesting level. This process is expendable
# and memory-limited, so generated pages may nest far deeper than the default.
_RECURSION_LIMIT = 10_000


def main(argv: list[str]) -> int:
    (memory_bytes,) = (int(a) for a in argv)
    limit_resources(memory_bytes)
    sys.setrecursionlimit(_RECURSION_LIMIT)
    html = sys.stdin.buffer.read().decode("utf-8")
    sys.stdout.write(json.dumps(html_to_markdown(html)))
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through the subprocess
    raise SystemExit(main(sys.argv[1:]))
