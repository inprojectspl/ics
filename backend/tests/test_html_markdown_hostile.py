"""`html_to_markdown` on pages written to cost time or to slip file data
past the converter. The page of a bundle is whatever its author uploads."""

from __future__ import annotations

import pytest
from bs4.element import Tag

from app import html_markdown
from app.html_markdown import html_to_markdown


@pytest.fixture
def scanned(monkeypatch) -> list[int]:
    """Children bs4 passed to find a node in its parent, one number per
    lookup. `Tag.index` scans from the first child on every removal and
    insertion, so the sum is the work a conversion spends on changing the
    tree, whatever the machine."""
    seen: list[int] = []
    index = Tag.index

    def counting(self, element):
        position = index(self, element)
        seen.append(position + 1)
        return position

    monkeypatch.setattr(Tag, "index", counting)
    return seen


def test_page_without_head_end_tag_is_converted_without_moving_its_body(scanned):
    """The head is ended while the tree is built. Moving the body out of it
    afterwards, node by node, took 23 s for a 344 KB page."""
    paragraphs = "".join(f"<p>Paragraph {n}.</p>\n" for n in range(300))
    page = f"<!doctype html><html><head><meta charset=utf-8><title>Report</title>{paragraphs}"

    text = html_to_markdown(page)

    assert text.split("\n\n") == [f"Paragraph {n}." for n in range(300)]
    assert sum(scanned) <= 2 * 610


@pytest.mark.parametrize(
    ("page", "expected"),
    [
        ("<ul>" + "<li hidden>gone" * 200 + "<li>kept</ul>", "- kept"),
        ("<head>" * 200 + "<p>kept", "kept"),
        ("<p hidden>gone" * 200 + "<p>kept", "kept"),
        ("<select>" + "<option hidden>gone" * 200 + "</select><p>kept", "kept"),
        ("<table>" + "<tr hidden><td>gone" * 200 + "</table><p>kept", "kept"),
    ],
    ids=["items", "heads", "paragraphs", "options", "rows"],
)
def test_run_of_unclosed_dropped_elements_is_not_a_chain(scanned, page, expected):
    """Each start tag ends the dropped element before it, so they are
    siblings, not a chain that is taken apart link by link."""
    assert html_to_markdown(page) == expected
    assert sum(scanned) <= 2 * 210


@pytest.mark.parametrize(
    ("page", "words"),
    [
        ("<p>" + '<img src="data:image/png;base64,QUJD" alt="pic">' * 300, ["pic"] * 300),
        ("<div>" + "<i hidden>gone</i><b>kept</b>" * 300 + "</div>", ["**kept**" * 300]),
        ("<i hidden></i>kept " * 300, ["kept"] * 300),
        ("<script>x()</script>kept " * 300, ["kept"] * 300),
    ],
    ids=["embedded-images", "hidden-between-visible", "hidden-between-text", "scripts"],
)
def test_many_removals_under_one_parent_cost_one_pass_over_its_children(scanned, page, words):
    """Taking k of n children out one by one scans the parent k times: 40 s
    for 16,000 embedded images. The parent is rebuilt in one pass instead."""
    assert html_to_markdown(page).split() == words
    assert sum(scanned) <= 2 * 610


def test_start_tags_inside_a_nested_list_are_not_asked_about_the_outer_item(monkeypatch):
    """A hidden item is removed with the list nested in it: the items of
    that list do not end it, and are not even looked at for it."""
    asked: list[str] = []
    ends, scopes = html_markdown._IMPLIED_END["li"]

    def recording(name: str) -> bool:
        asked.append(name)
        return ends(name)

    monkeypatch.setitem(html_markdown._IMPLIED_END, "li", (recording, scopes))
    page = "<ul><li hidden>gone<span>x</span><ul>" + "<li>inner" * 50 + "</ul></ul><p>end</p>"

    assert html_to_markdown(page) == "end"
    assert asked == ["span", "ul"]


def test_comment_or_doctype_in_an_unclosed_head_does_not_end_it():
    page = "<head><!-- note --><title>T</title><!doctype html><meta charset=utf-8><p>Body."

    assert html_to_markdown(page) == "Body."


@pytest.mark.parametrize(
    "html",
    [
        '<p>a<img src="da&#10;ta:image/png;base64,QUJD" alt="pic">b</p>',
        '<p>a<img src=" D&#9;A&#13;TA:image/png;base64,QUJD" alt="pic">b</p>',
        '<p>a <a href="d&#10;ata:text/html;base64,QUJD">pic</a> b</p>',
        '<p>a<img src="&#1;&#31;data:image/png;base64,QUJD" alt="pic">b</p>',
    ],
    ids=["line-break", "tab-and-case", "link", "leading-control"],
)
def test_data_uri_a_browser_would_still_read_as_one_is_dropped(html):
    """A browser drops control characters before a URL and tabs and line
    breaks inside it, so `da\\nta:` is a data URI there and must be one here."""
    text = html_to_markdown(html)

    assert "QUJD" not in text and "base64" not in text
    assert text.split() == ["a", "pic", "b"]
