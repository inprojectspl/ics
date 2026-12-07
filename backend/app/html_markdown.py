"""HTML -> Markdown for token-efficient agent reads (e.g. `file-mcp` with
`format=markdown`) and for the search text of HTML bundles (ADR-0036),
keeping tables, headings, lists and links structured."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from typing import Any

from bs4 import BeautifulSoup, NavigableString, Tag
from markdownify import MarkdownConverter

# No content for the reader, pure token noise: removed entirely.
_NOISE_TAGS = frozenset({"script", "style", "noscript", "template", "svg", "head", "iframe"})

# Attributes the converter writes out as a link target.
_URL_ATTRS = ("src", "href", "poster")
_URL_TAGS = ("img", "a", "video", "source")

# Inline styles that take an element off the page. Classes are not resolved:
# that needs the stylesheets.
_HIDDEN_STYLE = re.compile(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b", re.I)

_BLANK_RUNS = re.compile(r"\n{3,}")

# HTML lets authors omit some end tags, and `html.parser` does not know which:
# it nests everything that follows inside the unclosed element, so removing
# that element (the head, a hidden paragraph) would remove the rest of the
# page with it. `_Soup` ends such an element where the standard does. Per
# element: the start tags that end it, and the containers that open a scope
# of their own (an item of a nested list does not end the outer item). From
# the tree construction rules of the HTML standard.
_HEAD_CONTENT = frozenset(
    {"base", "basefont", "bgsound", "link", "meta", "noframes", "noscript", "script"}
    | {"style", "template", "title"}
)
_ENDS_P = frozenset(
    {"address", "article", "aside", "blockquote", "center", "details", "dialog", "dir", "div"}
    | {"dl", "fieldset", "figcaption", "figure", "footer", "form", "header", "hgroup", "hr"}
    | {"main", "menu", "nav", "ol", "p", "pre", "search", "section", "summary", "table", "ul"}
    | {"h1", "h2", "h3", "h4", "h5", "h6", "li", "dd", "dt"}
)
_SECTIONS = frozenset({"tbody", "thead", "tfoot"})
_ROWS = _SECTIONS | {"tr"}
# The next cell, row or section of the table ends whatever its cell holds.
_CELLS = _ROWS | {"td", "th"}
_TABLE = frozenset({"table"})
_IMPLIED_END: dict[str, tuple[Callable[[str], bool], frozenset[str]]] = {
    "head": (
        lambda name: name not in _HEAD_CONTENT,
        frozenset({"noscript", "script", "style", "template", "title"}),
    ),
    "p": ((_ENDS_P | _CELLS).__contains__, frozenset({"button", "object"})),
    "li": (({"li"} | _CELLS).__contains__, frozenset({"ul", "ol", "menu"}) | _TABLE),
    "dt": (({"dt", "dd"} | _CELLS).__contains__, frozenset({"dl"}) | _TABLE),
    "dd": (({"dt", "dd"} | _CELLS).__contains__, frozenset({"dl"}) | _TABLE),
    "thead": (_SECTIONS.__contains__, _TABLE),
    "tbody": (_SECTIONS.__contains__, _TABLE),
    "tfoot": (_SECTIONS.__contains__, _TABLE),
    "tr": (_ROWS.__contains__, _TABLE),
    "td": (_CELLS.__contains__, _TABLE),
    "th": (_CELLS.__contains__, _TABLE),
    "option": ({"option", "optgroup"}.__contains__, frozenset({"select", "datalist"})),
}

# Browsers drop control characters and spaces before a URL, and tabs and
# line breaks inside it, before they read its scheme.
_DATA_URI = re.compile(r"[\x00-\x20]*" + r"[\t\n\r]*".join("data:"), re.I)


class _Converter(MarkdownConverter):
    """markdownify leaves `|` in table cells as is, which splits the cell
    and shifts every column after it."""

    def convert_td(self, el, text, parent_tags):
        return super().convert_td(el, text.replace("|", "\\|"), parent_tags)

    def convert_th(self, el, text, parent_tags):
        return super().convert_th(el, text.replace("|", "\\|"), parent_tags)


def _is_hidden(tag: Tag) -> bool:
    """Hidden by the `hidden` attribute or an inline style. `until-found`
    content is meant to be found, so it stays. A page that hides its whole
    body does so until its script shows it: the page is not hidden text."""
    if tag.name in ("html", "body"):
        return False
    hidden = tag.get("hidden")
    if hidden is not None and hidden != "until-found":
        return True
    style = tag.get("style")
    return isinstance(style, str) and _HIDDEN_STYLE.search(style) is not None


def _is_dropped(tag: Tag) -> bool:
    """Noise, or text the reader of the page cannot see: such text is not
    what the page says, so agents do not read it and search does not find it."""
    return tag.name in _NOISE_TAGS or _is_hidden(tag)


class _Soup(BeautifulSoup):
    """A soup that ends a dropped element where HTML implies its end tag.

    It does so while the tree is built, so no node is moved afterwards:
    moving the rest of a page out of an unclosed head node by node costs
    time with the square of the page."""

    def reset(self) -> None:
        # Open elements by name, and the open dropped elements that have a
        # rule, each with how many of its scope containers were open then.
        self._open_names: Counter[str] = Counter()
        self._open_dropped: list[tuple[Tag, int]] = []
        super().reset()

    def pushTag(self, tag: Tag) -> None:
        super().pushTag(tag)
        self._open_names[tag.name] += 1
        rule = _IMPLIED_END.get(tag.name)
        if rule is not None and _is_dropped(tag):
            self._open_dropped.append((tag, self._open(rule[1])))

    def popTag(self) -> Tag | None:
        if self.tagStack:
            tag = self.tagStack[-1]
            self._open_names[tag.name] -= 1
            if self._open_dropped and self._open_dropped[-1][0] is tag:
                self._open_dropped.pop()
        return super().popTag()

    def handle_starttag(self, name: str, *args: Any, **kwargs: Any) -> Tag | None:
        # Text before the tag first: it may end a head on its own.
        self.endData()
        self._end_dropped(name)
        return super().handle_starttag(name, *args, **kwargs)

    def endData(self, containerClass: type[NavigableString] | None = None) -> None:
        # Plain text, not a comment or a doctype, ends a head: a head holds
        # none of its own outside its title, styles and scripts.
        if containerClass is None and self._open_dropped:
            if any(piece.strip() for piece in self.current_data):
                self._end_dropped(None)
        super().endData(containerClass)

    def _open(self, names: frozenset[str]) -> int:
        return sum(self._open_names[name] for name in names)

    def _end_dropped(self, name: str | None) -> None:
        """Close the dropped elements that a start tag `name` ends, or text
        when `name` is None. An element inside a container that opens a
        scope of its own is not looked at, nor is anything outside it; with
        no such container, open dropped elements differ in name, so the
        loop is short however deep the page nests."""
        ended: Tag | None = None
        for tag, scopes_before in reversed(self._open_dropped):
            ends, scopes = _IMPLIED_END[tag.name]
            if self._open(scopes) > scopes_before:
                break
            if ends(name) if name is not None else tag.name == "head":
                ended = tag
        while ended is not None:
            closed = self.tagStack[-1]
            self.popTag()
            if closed is ended:
                break


def _is_data_uri(value: object) -> bool:
    # Only the scheme is looked at: the value can be megabytes long.
    return isinstance(value, str) and _DATA_URI.match(value) is not None


def _is_embedded_image(tag: Tag) -> bool:
    return tag.name == "img" and _is_data_uri(tag.get("src"))


def _leaves_the_tree(tag: Tag) -> bool:
    return _is_dropped(tag) or _is_embedded_image(tag)


def _rebuild(parent: Tag, hidden: list[str] | None) -> None:
    """Take the dropped children of `parent` out and put the alt text of an
    embedded image in its place, in one pass over the children. The text of a
    hidden child is added to `hidden` when the caller wants it.

    bs4 finds a node by scanning its parent from the first child, so taking
    k children out of n one by one costs k times n. Taken from the front,
    every child is the first one, and the ones that stay are appended."""
    children = list(parent.contents)
    parent.clear()
    for child in children:
        if not isinstance(child, Tag) or not _leaves_the_tree(child):
            parent.append(child)
            continue
        if not _is_dropped(child):
            alt = child.get("alt")
            if isinstance(alt, str) and alt.strip():
                # Spaced, so the words do not fuse with the text around them.
                parent.append(f" {alt.strip()} ")
        elif hidden is not None and child.name not in _NOISE_TAGS:
            # Dropped but not noise: words of the page that no reader sees.
            # The strings of scripts and styles inside are not text.
            text = child.get_text(" ", strip=True)
            if text:
                hidden.append(text)
        child.decompose()


def _drop(soup: BeautifulSoup, hidden: list[str] | None = None) -> None:
    """Remove what the reader of the page does not see, and file data. A
    `data:` URI is the file itself, megabytes of base64 for an image: such
    an image keeps its alt text and such a link its text, never the bytes."""
    for tag in soup.find_all(_leaves_the_tree):
        # A parent is rebuilt once, for all its children that leave; an
        # element removed with one of them took its descendants along, so
        # the text of a hidden element inside a hidden one is read once.
        if not tag.decomposed and tag.parent is not None:
            _rebuild(tag.parent, hidden)
    for tag in soup.find_all(_URL_TAGS):
        for attr in _URL_ATTRS:
            if _is_data_uri(tag.get(attr)):
                del tag[attr]


def _convert(html: str, infer_table_header: bool, hidden: list[str] | None) -> str:
    soup = _Soup(html, "html.parser")
    _drop(soup, hidden)
    md = _Converter(
        heading_style="ATX", bullets="-", table_infer_header=infer_table_header
    ).convert_soup(soup)
    # No NUL: PostgreSQL text cannot hold one, and it is no text to read.
    return _BLANK_RUNS.sub("\n\n", md.replace("\x00", "")).strip()


def html_to_markdown(html: str, *, infer_table_header: bool = False) -> str:
    """Convert HTML to Markdown, dropping non-content markup, hidden elements
    and embedded file data. Parse-only, so hostile HTML is inert.
    `infer_table_header` promotes the first row of a `<th>`-less table
    (converted Word/ODF) instead of emitting an empty header.
    """
    return _convert(html, infer_table_header, None)


def convert_page(html: str) -> tuple[str, str]:
    """The Markdown of a page, as `html_to_markdown` makes it, and the text of
    the elements it hides from its readers, one element per line. Hidden text
    is no part of what agents read or search finds, but an agent that reads
    the page source gets it, so a scan wants to see it."""
    hidden: list[str] = []
    markdown = _convert(html, False, hidden)
    return markdown, "\n".join(hidden).replace("\x00", "")
