"""Chunks of a document for the semantic index (ADR-0036, section 3).

The cut is deterministic and local, every chunk stays under the input limit
of the embedding model by a count of ICS's own, every document has a card,
and a chunk's locator opens its text through the versioned read.
"""

from __future__ import annotations

import math
import re

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.html_markdown import html_to_markdown
from app.models import Asset
from app.outline_parser import parse_md_outline, with_end_lines
from app.services import bundle_text
from app.services.search_index import chunker
from app.services.search_index.chunker import Card, Source, build_chunks
from app.services.search_index.sources import document_chunks
from app.token_estimate import tokens_for_text
from tests.conftest import (
    login_as,
    mk_asset,
    mk_html_bundle,
    mk_md_collection,
    mk_md_single,
    mk_user,
)
from tests.pdf_factory import make_pdf, pdf_file

_CARD = Card(title="Quarterly report")


def _words(prefix: str, count: int) -> str:
    return " ".join(f"{prefix}{n}" for n in range(count))


def _section(name: str, paragraphs: int = 3, words: int = 60) -> str:
    body = "\n\n".join(_words(f"{name}p{p}w", words) for p in range(paragraphs))
    return f"## {name}\n\n{body}"


def _document(names: str = "abcdef", **kw) -> str:
    return "# Report\n\nIntro line.\n\n" + "\n\n".join(_section(name, **kw) for name in names)


def _texts(text: str, *, target: int = 700, limit: int = 2048) -> list[str]:
    chunks = build_chunks(_CARD, [Source(text)], target_tokens=target, max_tokens=limit)
    return [c.text for c in chunks[1:]]


def _upper_count(text: str) -> int:
    """The count the limit is held against: a token per digit and symbol."""
    dense = len(re.findall(r"[\d_]|[^\w\s]", text))
    return dense + math.ceil((len(text) - dense) / 2.7)


def test_same_text_gives_the_same_chunks():
    text = _document()
    first = build_chunks(_CARD, [Source(text)], target_tokens=700, max_tokens=2048)

    assert first == build_chunks(_CARD, [Source(text)], target_tokens=700, max_tokens=2048)
    assert [c.ordinal for c in first] == list(range(len(first)))
    assert len(first) > 3


@pytest.mark.parametrize("replacement", ["changed words", _words("longer", 40)])
def test_edit_changes_only_the_chunk_that_holds_the_paragraph(replacement):
    """Sections are cut on their own, so an edit in one, of any size, leaves
    the chunks of the others as they were."""
    before = _document()
    paragraph = _words("cp1w", 60)
    after = before.replace(paragraph, replacement)

    old, new = _texts(before), _texts(after)

    assert len(old) == len(new)
    changed = [(a, b) for a, b in zip(old, new, strict=True) if a != b]
    assert len(changed) == 1
    assert paragraph in changed[0][0] and replacement in changed[0][1]


def test_edit_of_equal_size_in_a_long_section_changes_one_chunk():
    before = _document("a", paragraphs=30)
    after = before.replace("ap17w5 ", "ap17wX ")

    old, new = _texts(before), _texts(after)

    assert len(old) > 3
    assert sum(a != b for a, b in zip(old, new, strict=True)) == 1


def test_section_that_fits_is_one_chunk_with_its_subsections():
    text = "# Top\n\nIntro.\n\n## A\n\nFirst.\n\n### A1\n\nNested.\n\n## B\n\nSecond."

    assert _texts(text) == [text]
    # Too large as a whole: A keeps its subsection, B is on its own.
    assert _texts(text, target=8) == [
        "# Top\n\nIntro.",
        "## A\n\nFirst.\n\n### A1\n\nNested.",
        "## B\n\nSecond.",
    ]
    # Neighbours are packed while they fit.
    assert _texts(text, target=12) == [
        "# Top\n\nIntro.\n\n## A\n\nFirst.\n\n### A1\n\nNested.",
        "## B\n\nSecond.",
    ]


def test_heading_stays_with_its_first_paragraph_and_a_fence_is_not_cut_at_blank_lines():
    fence = "```\ncode one\n\ncode two\n```"
    text = f"## Setup\n\n{_words('w', 30)}\n\n{fence}\n\n{_words('v', 30)}"

    assert _texts(text, target=40)[0].startswith("## Setup\n\nw0 ")
    # The fence fits on its own and nothing around it fits with it.
    assert fence in _texts(text, target=7)


def test_line_too_long_for_a_chunk_is_cut_into_pieces_located_at_that_line():
    line = _words("word", 400)
    chunks = build_chunks(
        _CARD, [Source(f"Short line.\n{line}\nLast line.")], target_tokens=40, max_tokens=2048
    )

    pieces = [c for c in chunks[1:] if c.locator.lines == (2, 2)]
    assert len(pieces) > 5
    assert all(piece.text in line and piece.tokens <= 40 for piece in pieces)
    assert " ".join(piece.text for piece in pieces) == line
    assert [c.text for c in chunks[1:] if c.locator.lines != (2, 2)] == [
        "Short line.",
        "Last line.",
    ]


@pytest.mark.parametrize(
    "text",
    [
        _words("word", 6000),
        "".join(str(n % 10) for n in range(30_000)),
        "\n".join(f"| {n} | {n * 7} | {n * 13} |" for n in range(3000)),
        "\n".join(_words(f"zażółć{n}gęślą", 12) for n in range(800)),
        "```\n" + "\n\n".join(f"line_{n} = {n}" for n in range(2000)) + "\n```",
        _document(paragraphs=12, words=200),
    ],
    ids=["one-line", "digits", "table", "accented", "fence", "sections"],
)
def test_no_chunk_is_over_the_target_or_the_model_limit_and_no_text_is_lost(text):
    chunks = build_chunks(_CARD, [Source(text)], target_tokens=700, max_tokens=2048)

    assert len(chunks) > 2
    for chunk in chunks:
        assert chunk.tokens == tokens_for_text(chunk.text) <= 700
        assert _upper_count(chunk.text) <= 2048
    assert "".join("".join(c.text.split()) for c in chunks[1:]) == "".join(text.split())


def test_target_never_exceeds_the_model_limit():
    chunks = build_chunks(_CARD, [Source(_words("word", 3000))], target_tokens=5000, max_tokens=300)

    assert all(_upper_count(c.text) <= 300 for c in chunks)


def test_size_of_a_range_of_lines_is_the_token_estimate_of_its_text():
    lines = ["plain ascii line", "", "zażółć gęślą jaźń", "x" * 37, "ąę"]
    doc = chunker._Lines("\n".join(lines))

    for start in range(len(lines)):
        for end in range(start + 1, len(lines) + 1):
            assert doc.tokens(start, end) == tokens_for_text("\n".join(lines[start:end]))


def test_every_document_has_a_card_also_without_text():
    """A micro-application or an empty document is found by its card."""
    bare = build_chunks(Card(title=None), [], target_tokens=700, max_tokens=2048)
    full = build_chunks(
        Card(title=" Booking sheet ", summary="Rooms by week.", tags=("rooms", "booking")),
        [Source("")],
        target_tokens=700,
        max_tokens=2048,
    )
    long = build_chunks(
        Card(title="T", summary=_words("s", 5000), tags=("a",)),
        [],
        target_tokens=700,
        max_tokens=2048,
    )

    assert [(c.ordinal, c.text, c.locator) for c in bare] == [(0, chunker.UNTITLED, None)]
    assert [c.text for c in full] == ["Booking sheet\n\nTags: rooms, booking\n\nRooms by week."]
    assert long[0].text.startswith("T\n\nTags: a\n\ns0 s1")
    assert long[0].tokens <= 700 and _upper_count(long[0].text) <= 2048


def test_locator_names_the_heading_above_with_the_anchor_of_the_outline():
    text = "Preamble.\n\n## Setup\n\nOne.\n\n```\n# not a heading\n```\n\n## Setup\n\nTwo.\n\n### Deep dive\n\nThree."
    chunks = build_chunks(_CARD, [Source(text, path="a.md")], target_tokens=6, max_tokens=2048)

    anchors = {h["line"]: h["anchor"] for h in parse_md_outline(text)["headings"]}
    assert list(anchors.values()) == ["setup", "setup-1", "deep-dive"]
    located = [(c.locator.lines, c.locator.anchor) for c in chunks[1:]]
    assert located == [
        ((1, 1), None),
        ((3, 5), "setup"),
        ((7, 9), "setup"),
        ((11, 13), "setup-1"),
        ((15, 17), "deep-dive"),
    ]
    assert chunks[1].locator.as_dict() == {"lines": [1, 1], "path": "a.md"}


def test_paged_source_gives_the_page_and_counts_lines_after_the_title():
    body = "## Page 1\n\nFirst page.\n\n## Page 2\n\nSecond page.\n\n## Page 3\n\nThird page."
    chunks = build_chunks(
        _CARD, [Source(body, line_offset=2, paged=True)], target_tokens=8, max_tokens=2048
    )

    assert [(c.locator.page, c.locator.lines) for c in chunks[1:]] == [
        (1, (3, 5)),
        (2, (7, 9)),
        (3, (11, 13)),
    ]
    # The same headings in a text that has no pages are headings only.
    plain = build_chunks(_CARD, [Source(body)], target_tokens=8, max_tokens=2048)
    assert {c.locator.page for c in plain[1:]} == {None}


# ---------- the locator opens the chunk through the versioned read ----------


async def _chunks(session, asset: Asset, monkeypatch, *, target: int = 40) -> list:
    monkeypatch.setattr(get_settings(), "semantic_chunk_tokens", target)
    search_content = await session.scalar(select(Asset.search_content).where(Asset.id == asset.id))
    return await document_chunks(asset, get_settings(), summary=None, search_content=search_content)


async def _read(client, asset: Asset, locator) -> str:
    """What `file-mcp` returns for the locator, at the indexed version."""
    params = {"lines": "{}-{}".format(*locator.lines), "version": asset.version}
    if locator.path is not None:
        params["path"] = locator.path
    if locator.format is not None:
        params["format"] = locator.format
    r = await client.get(f"/api/assets/by-slug/{asset.slug}/file-mcp", params=params)
    assert r.status_code == 200, r.text
    return r.json()["content"]


async def _assert_located(client, asset: Asset, chunks: list) -> None:
    assert chunks[0].locator is None
    assert len(chunks) > 3
    for chunk in chunks[1:]:
        assert await _read(client, asset, chunk.locator) == chunk.text


@pytest.mark.asyncio
async def test_note_chunks_open_by_their_lines_and_anchor(client, session, fs_storage, monkeypatch):
    content = _document(words=6) + "\n"
    _, asset = await mk_md_single(client, session, content=content)

    chunks = await _chunks(session, asset, monkeypatch)

    await _assert_located(client, asset, chunks)
    # The anchor is the one the outline gives the heading above the chunk.
    outline = with_end_lines(parse_md_outline(content))
    sections = {h["anchor"]: h for h in outline["headings"]}
    assert {"report", "f"} <= {c.locator.anchor for c in chunks[1:]} <= set(sections)
    for chunk in chunks[1:]:
        section = sections[chunk.locator.anchor]
        assert section["line"] <= chunk.locator.lines[0] <= section["end_line"]


@pytest.mark.asyncio
async def test_collection_chunks_know_their_file(client, session, fs_storage, monkeypatch):
    files = {
        "README.md": _document("ab", words=20),
        "guides/setup.md": _document("cd", words=20),
        "notes.txt": "not Markdown, not indexed",
    }
    _, asset = await mk_md_collection(client, session, files)

    chunks = await _chunks(session, asset, monkeypatch)

    await _assert_located(client, asset, chunks)
    assert {c.locator.path for c in chunks[1:]} == {"README.md", "guides/setup.md"}
    for chunk in chunks[1:]:
        assert chunk.text in files[chunk.locator.path]


@pytest.mark.asyncio
async def test_pdf_chunks_open_by_lines_and_name_their_page(
    client, session, fs_storage, monkeypatch
):
    user = await mk_user(session)
    await session.commit()
    await login_as(client, user)
    pages = ["\n".join(_words(f"page{n}line{k}w", 8) for k in range(5)) for n in (1, 2, 3)]
    r = await client.post("/api/assets/pdf", files=pdf_file("report.pdf", make_pdf(pages)))
    assert r.status_code == 201, r.text
    asset = await session.scalar(select(Asset).where(Asset.slug == r.json()["slug"]))

    chunks = await _chunks(session, asset, monkeypatch)

    await _assert_located(client, asset, chunks)
    found = [c.locator.page for c in chunks[1:]]
    assert found == sorted(found) and set(found) == {1, 2, 3}
    for chunk in chunks[1:]:
        assert f"page{chunk.locator.page}line" in chunk.text
        # The title is on the card: renaming the document changes no chunk.
        assert asset.title not in chunk.text


@pytest.mark.asyncio
async def test_bundle_chunks_open_in_the_markdown_of_the_entry_page(
    client, session, fs_storage, monkeypatch
):
    sections = "".join(
        f"<h2>Part {n}</h2>" + "".join(f"<p>{_words(f'part{n}p{k}w', 8)}</p>" for k in range(5))
        for n in range(4)
    )
    page = f"<html><head><title>T</title></head><body><h1>Report</h1>{sections}</body></html>"
    _, asset = await mk_html_bundle(client, session, {"index.html": page.encode()})
    # The index text of a bundle is the Markdown of its entry page (ADR-0036).
    asset.search_content = html_to_markdown(page)
    await session.commit()

    chunks = await _chunks(session, asset, monkeypatch)

    await _assert_located(client, asset, chunks)
    assert {(c.locator.path, c.locator.format) for c in chunks[1:]} == {("index.html", "markdown")}


@pytest.mark.asyncio
async def test_bundle_chunks_of_every_page_and_text_file_open_in_their_own_file(
    client, session, fs_storage, monkeypatch
):
    """The stored text has no file boundaries, so the sources are the files
    themselves: a chunk of a sub-page or a note opens in that file."""

    def page(title: str) -> bytes:
        sections = "".join(
            f"<h2>Part {k}</h2>"
            + "".join(f"<p>{_words(f'{title}p{k}q{j}w', 8)}</p>" for j in range(4))
            for k in range(3)
        )
        html = f"<html><head><title>T</title></head><body><h1>{title}</h1>{sections}</body></html>"
        return html.encode()

    notes = "# Notes\n\n" + "\n\n".join(_words(f"notes{k}w", 12) for k in range(8)) + "\n"
    _, asset = await mk_html_bundle(
        client,
        session,
        {"index.html": page("Home"), "docs/guide.html": page("Guide"), "notes.md": notes.encode()},
    )
    await bundle_text.refresh(asset, get_settings(), session, actor=None)
    await session.commit()

    chunks = await _chunks(session, asset, monkeypatch)

    await _assert_located(client, asset, chunks)
    assert {(c.locator.path, c.locator.format) for c in chunks[1:]} == {
        ("index.html", "markdown"),
        ("docs/guide.html", "markdown"),
        ("notes.md", None),
    }


@pytest.mark.asyncio
async def test_micro_application_and_bundle_without_text_get_the_card_only(session, fs_storage):
    user = await mk_user(session)
    app = await mk_asset(session, user, kind="micro_application", title="Booking sheet")
    bundle = await mk_asset(session, user, kind="html_bundle", entry_path="index.html")
    await session.commit()

    for asset in (app, bundle):
        chunks = await document_chunks(asset, get_settings(), summary=None, search_content=None)
        assert [(c.ordinal, c.locator) for c in chunks] == [(0, None)]
    assert (await document_chunks(app, get_settings(), summary="Rooms.", search_content=None))[
        0
    ].text == "Booking sheet\n\nRooms."
