"""Chunks of a document for the semantic index (ADR-0036, section 3).

A text is cut along its own structure. A section that fits the target size
is one chunk, with its subsections. One that does not is cut into its
paragraphs and its subsections, and neighbours are packed together while they
fit. So an edit changes the chunks of the smallest section around it that
needs more than one chunk, and nothing outside it.

Every chunk has a locator the versioned read (`file-mcp`) opens: file, line
range, the anchor of the heading above it and, in a PDF, the page. Pure: no
storage, no database.
"""

from __future__ import annotations

import bisect
import math
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from itertools import accumulate
from typing import Any

from app.outline_parser import parse_md_outline
from app.token_estimate import (
    ACCENTED_SHARE,
    CHARS_PER_TOKEN,
    CHARS_PER_TOKEN_ACCENTED,
    tokens_for_text,
)

# Part of the index profile: a change of the cut re-indexes every document.
CHUNKER_VERSION = 1

UNTITLED = "Untitled document"

# Digits and symbols: a tokenizer may spend a token on each of them, where
# letters share one between several.
_DENSE = re.compile(r"[\d_]|[^\w\s]")
_PAGE = re.compile(r"Page (\d+)$")
_FENCES = ("```", "~~~")


@dataclass(frozen=True)
class Source:
    """One text of a document, as the versioned read serves it."""

    text: str
    path: str | None = None
    # The read needs `format=markdown` to return this text (a converted page).
    format: str | None = None
    # Lines the read returns before `text` (the title line of a document).
    line_offset: int = 0
    # Level 2 headings `Page N` are the pages of the original (PDF).
    paged: bool = False


@dataclass(frozen=True)
class Card:
    """What a document says about itself outside its text."""

    title: str | None
    summary: str | None = None
    tags: Sequence[str] = ()


@dataclass(frozen=True)
class Locator:
    """Where a chunk is: `lines` are 1-based and inclusive, as in `lines=N-M`."""

    lines: tuple[int, int]
    path: str | None = None
    anchor: str | None = None
    page: int | None = None
    format: str | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"lines": list(self.lines)}
        for key in ("path", "anchor", "page", "format"):
            if getattr(self, key) is not None:
                out[key] = getattr(self, key)
        return out


@dataclass(frozen=True)
class Chunk:
    ordinal: int
    text: str
    # The estimate ICS reports to agents (`tokens_for_text`).
    tokens: int
    # None for the card.
    locator: Locator | None


@dataclass(frozen=True)
class _Budget:
    """`target` in estimated tokens. `limit` is the model's input limit, held
    against a count that takes every digit and symbol for a token of its own:
    the model drops what is over its limit without an error."""

    target: int
    limit: int

    @property
    def piece_chars(self) -> int:
        """Characters that fit both counts whatever they are."""
        return max(1, min(int(self.target * CHARS_PER_TOKEN_ACCENTED), self.limit))


@dataclass
class _Section:
    """Lines `[start, end)`: a heading with everything under it."""

    start: int
    end: int
    level: int
    children: list[_Section] = field(default_factory=list)


# Lines `[start, end)` of the text; `text` replaces them for a piece of a line.
_Span = tuple[int, int, str | None]


class _Lines:
    """The lines of one text with running totals, so the size of any range of
    lines, joined by newlines, costs no pass over its characters."""

    def __init__(self, text: str) -> None:
        # `splitlines`, as the read: the line numbers are the same.
        self.lines = text.splitlines()
        self._chars = [0, *accumulate(len(line) for line in self.lines)]
        self._extra = [0, *accumulate(len(line.encode()) - len(line) for line in self.lines)]
        self._dense = [0, *accumulate(len(_DENSE.findall(line)) for line in self.lines)]

    def _sizes(self, start: int, end: int) -> tuple[int, int, int]:
        chars = self._chars[end] - self._chars[start] + max(end - start - 1, 0)
        return chars, self._extra[end] - self._extra[start], self._dense[end] - self._dense[start]

    def tokens(self, start: int, end: int) -> int:
        """`tokens_for_text` of the range."""
        chars, extra, _ = self._sizes(start, end)
        accented = extra >= ACCENTED_SHARE * chars
        return math.ceil(chars / (CHARS_PER_TOKEN_ACCENTED if accented else CHARS_PER_TOKEN))

    def fits(self, start: int, end: int, budget: _Budget) -> bool:
        chars, _, dense = self._sizes(start, end)
        upper = dense + math.ceil((chars - dense) / CHARS_PER_TOKEN_ACCENTED)
        return self.tokens(start, end) <= budget.target and upper <= budget.limit

    def blank(self, index: int) -> bool:
        return not self.lines[index].strip()


def _tree(headings: list[dict], line_count: int) -> _Section:
    root = _Section(0, line_count, 0)
    open_ = [root]
    for heading in headings:
        start = heading["line"] - 1
        while open_[-1].level >= heading["level"]:
            open_.pop().end = start
        section = _Section(start, line_count, heading["level"])
        open_[-1].children.append(section)
        open_.append(section)
    return root


def _blocks(doc: _Lines, start: int, end: int, *, headed: bool) -> list[tuple[int, int]]:
    """Paragraphs of `[start, end)`: runs of lines between blank ones. A
    fenced block is one paragraph, and a heading stays with the one after it."""
    out: list[tuple[int, int]] = []
    first: int | None = None
    fenced = False
    for index in range(start, end):
        if doc.lines[index].strip().startswith(_FENCES):
            fenced = not fenced
        if doc.blank(index) and not fenced:
            if first is not None:
                out.append((first, index))
                first = None
        elif first is None:
            first = index
    if first is not None:
        out.append((first, end))
    if headed and len(out) > 1 and out[0] == (start, start + 1):
        out[:2] = [(start, out[1][1])]
    return out


def _line_pieces(line: str, size: int) -> Iterator[str]:
    """A line too long for one chunk, cut at spaces where there are any."""
    pos = 0
    while pos < len(line):
        end = min(len(line), pos + size)
        if end < len(line):
            space = line.rfind(" ", pos + size // 2, end)
            end = space + 1 if space > pos else end
        yield line[pos:end]
        pos = end


def _split_block(doc: _Lines, start: int, end: int, budget: _Budget) -> Iterator[_Span]:
    """A paragraph over the budget, cut into runs of whole lines."""
    first = start
    for index in range(start, end):
        if not doc.fits(index, index + 1, budget):
            if first < index:
                yield first, index, None
            for piece in _line_pieces(doc.lines[index], budget.piece_chars):
                yield index, index + 1, piece
            first = index + 1
        elif not doc.fits(first, index + 1, budget):
            yield first, index, None
            first = index
    if first < end:
        yield first, end, None


def _spans(doc: _Lines, section: _Section, budget: _Budget) -> Iterator[_Span]:
    if doc.fits(section.start, section.end, budget):
        yield section.start, section.end, None
        return
    body_end = section.children[0].start if section.children else section.end
    units: list[tuple[int, int, _Section | None]] = [
        (start, end, None)
        for start, end in _blocks(doc, section.start, body_end, headed=section.level > 0)
    ]
    units += [(child.start, child.end, child) for child in section.children]
    packed: tuple[int, int] | None = None
    for start, end, child in units:
        if packed is not None and doc.fits(packed[0], end, budget):
            packed = (packed[0], end)
            continue
        if packed is not None:
            yield *packed, None
        packed = None
        if doc.fits(start, end, budget):
            packed = (start, end)
        elif child is not None:
            yield from _spans(doc, child, budget)
        else:
            yield from _split_block(doc, start, end, budget)
    if packed is not None:
        yield *packed, None


def _source_chunks(source: Source, budget: _Budget) -> Iterator[tuple[str, Locator]]:
    doc = _Lines(source.text)
    headings = parse_md_outline(source.text)["headings"]
    heading_lines = [h["line"] for h in headings]
    pages = [
        (h["line"], int(match.group(1)))
        for h in headings
        if source.paged and h["level"] == 2 and (match := _PAGE.match(h["text"]))
    ]
    page_lines = [line for line, _ in pages]
    for start, end, piece in _spans(doc, _tree(headings, len(doc.lines)), budget):
        while start < end and doc.blank(start):
            start += 1
        while end > start and doc.blank(end - 1):
            end -= 1
        text = piece.strip() if piece is not None else "\n".join(doc.lines[start:end])
        if not text:
            continue
        above = bisect.bisect_right(heading_lines, start + 1)
        page = bisect.bisect_right(page_lines, start + 1)
        yield (
            text,
            Locator(
                lines=(start + 1 + source.line_offset, end + source.line_offset),
                path=source.path,
                anchor=headings[above - 1]["anchor"] if above else None,
                page=pages[page - 1][1] if page else None,
                format=source.format,
            ),
        )


def card_text(card: Card, max_chars: int) -> str:
    """Title, tags and summary; the end of a long summary is left out."""
    parts = [
        (card.title or "").strip(),
        "Tags: " + ", ".join(card.tags) if card.tags else "",
        (card.summary or "").strip(),
    ]
    text = "\n\n".join(part for part in parts if part) or UNTITLED
    return text[:max_chars].rstrip()


def build_chunks(
    card: Card, sources: Sequence[Source], *, target_tokens: int, max_tokens: int
) -> list[Chunk]:
    """The card of a document, then the chunks of its texts in order.

    `target_tokens` is the size a chunk aims for, `max_tokens` the input
    limit of the embedding model; no chunk is over either."""
    limit = max(1, max_tokens)
    budget = _Budget(target=max(1, min(target_tokens, limit)), limit=limit)
    texts: list[tuple[str, Locator | None]] = [(card_text(card, budget.piece_chars), None)]
    for source in sources:
        texts.extend(_source_chunks(source, budget))
    return [
        Chunk(ordinal=ordinal, text=text, tokens=tokens_for_text(text), locator=locator)
        for ordinal, (text, locator) in enumerate(texts)
    ]
