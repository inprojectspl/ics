"""Unit tests for `app.agent_markdown`: HTML comments leave the Markdown an
agent reads, comments in code stay, and no line changes its number."""

from __future__ import annotations

import pytest

from app import agent_markdown
from app.agent_markdown import markdown_converter, strip_comments
from app.config import get_settings
from app.errors import ApiError

TRANSCRIPT = """# Meeting

<!-- generator v1 -->
- Date: Jan 5, 2026

<!-- t: 1700000000.25 0.5 -->
**[10:00:00] Anna:** Hi.
"""


def test_drops_comment_lines_and_keeps_line_numbers():
    out = strip_comments(TRANSCRIPT)
    assert "<!--" not in out
    assert out.split("\n") == [
        "# Meeting",
        "",
        "",
        "- Date: Jan 5, 2026",
        "",
        "",
        "**[10:00:00] Anna:** Hi.",
        "",
    ]


def test_multiline_comment_leaves_its_lines_empty():
    assert strip_comments("a\n\n<!--\nnote\n-->\nb") == "a\n\n\n\n\nb"


def test_inline_comment_in_a_paragraph_and_a_list():
    assert strip_comments("**x** <!-- y --> z\n- item <!-- l -->") == "**x**  z\n- item "


def test_comment_inside_code_stays():
    text = "```html\n<!-- fenced -->\n```\n\n    <!-- indented -->\n\nsee `<!-- span -->` <!-- gone -->"
    assert strip_comments(text) == (
        "```html\n<!-- fenced -->\n```\n\n    <!-- indented -->\n\nsee `<!-- span -->` "
    )


def test_text_without_comments_is_unchanged():
    text = "# T\n\nplain `code` and <b>html</b>\r\n"
    assert strip_comments(text) == text


@pytest.mark.asyncio
async def test_converter_by_path(monkeypatch):
    settings = get_settings()
    text = "a <!-- note --> b"
    for path in ("notes/a.MD", "b.markdown"):
        assert await markdown_converter(path)(text, settings) == strip_comments(text)

    async def converted(page, settings):
        return f"converted {page}"

    # A page goes to the child process, whatever the case of its extension.
    monkeypatch.setattr(agent_markdown.html_pages, "read_markdown", converted)
    assert await markdown_converter("index.HTM")("<p>x</p>", settings) == "converted <p>x</p>"
    with pytest.raises(ApiError) as exc:
        markdown_converter("app.css")
    assert exc.value.code == "format_unsupported"
