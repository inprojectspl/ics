"""Work per result page of `/api/assets/search-mcp`.

The number of SQL statements does not follow the number of hits, and a hit
deep in a long document still gets a highlighted snippet with its line or
page: the snippet is cut from a window around the first match, not from the
whole text.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from sqlalchemy import event

from app.routes.mcp_assets._snippets import WINDOW_CHARS
from app.slug import generate_slug
from tests.conftest import login_as, mk_asset, mk_user

_FILLER = "Lorem ipsum dolor sit amet consectetur adipiscing elit sed do eiusmod.\n"


@contextmanager
def _count_queries(session) -> Iterator[list[str]]:
    statements: list[str] = []
    engine = session.bind.sync_engine

    def _on_execute(_conn, _cursor, statement, *_args):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", _on_execute)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", _on_execute)


def _word(prefix: str = "needle") -> str:
    return f"{prefix}{generate_slug(10)}"


async def _document(session, user, text: str, *, kind: str = "md_single"):
    asset = await mk_asset(session, user, kind=kind, title=f"Doc {generate_slug(6)}")
    asset.search_content = text
    return asset


async def _signed_in(client, session):
    user = await mk_user(session)
    await session.commit()
    await login_as(client, user)
    return user


async def _search(client, q: str, **params) -> dict:
    r = await client.get("/api/assets/search-mcp", params={"q": q, **params})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.asyncio
async def test_statement_count_does_not_follow_the_number_of_hits(client, session):
    """Every hit used to cost one more statement for its line number."""
    user = await _signed_in(client, session)
    one, many = _word("single"), _word("many")
    await _document(session, user, f"# Title\n\nfirst line\nthe {one} is here\n")
    for n in range(12):
        await _document(session, user, f"# Title {n}\n\nfirst line\nthe {many} is here\n")
    await session.commit()

    with _count_queries(session) as for_one:
        page = await _search(client, one)
    assert [hit["snippets"][0]["line"] for hit in page["items"]] == [4]
    with _count_queries(session) as for_many:
        page = await _search(client, many)
    assert [hit["snippets"][0]["line"] for hit in page["items"]] == [4] * 12

    assert len(for_many) == len(for_one)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("written", "asked"),
    [("needle", "needle"), ("Źródłowy", "zrodlowy"), ("budget.2026-q3", '"budget.2026-q3"')],
    ids=["word", "accents", "identifier-phrase"],
)
async def test_hit_deep_in_a_long_note_keeps_its_snippet_and_line(client, session, written, asked):
    user = await _signed_in(client, session)
    marker = _word("marker")
    lines_before = 9000
    text = _FILLER * lines_before + f"Here the {written} {marker} appears once.\n" + _FILLER * 500
    assert len(_FILLER) * lines_before > 500_000
    asset = await _document(session, user, text)
    await session.commit()

    page = await _search(client, f"{asked} {marker}")

    (hit,) = page["items"]
    (snippet,) = hit["snippets"]
    assert hit["slug"] == asset.slug
    assert f"<em>{marker}</em>" in snippet["text"]
    assert written in snippet["text"].replace("<em>", "").replace("</em>", "")
    assert snippet["line"] == lines_before + 1
    assert snippet["path"] == asset.entry_path


@pytest.mark.asyncio
async def test_hit_deep_in_a_long_pdf_keeps_its_snippet_and_page(client, session):
    user = await _signed_in(client, session)
    word = _word()
    page_text = _FILLER * 40
    text = "\f".join([page_text] * 200 + [f"On this page the {word} appears.\n", page_text])
    assert len(text) > 500_000
    await _document(session, user, text, kind="pdf_doc")
    await session.commit()

    page = await _search(client, word)

    (snippet,) = page["items"][0]["snippets"]
    assert f"<em>{word}</em>" in snippet["text"]
    assert snippet["page"] == 201
    assert snippet["line"] is None


@pytest.mark.asyncio
async def test_window_that_misses_the_match_falls_back_to_the_whole_text(client, session):
    """`unaccent` writes ß as ss, so positions in the unaccented text run
    ahead of the real ones; far enough ahead, the window starts after the
    match. The snippet and its line are still right."""
    user = await _signed_in(client, session)
    word = _word()
    lines_before = 12_000
    text = "Straße Maß Fuß Gruß daß muß\n" * lines_before + f"the {word} is here\n" + _FILLER * 2000
    await _document(session, user, text)
    await session.commit()

    page = await _search(client, word)

    (snippet,) = page["items"][0]["snippets"]
    assert f"<em>{word}</em>" in snippet["text"]
    assert snippet["line"] == lines_before + 1


@pytest.mark.asyncio
async def test_short_document_is_read_whole(client, session):
    """Up to the window size nothing changes: fragments from both ends."""
    user = await _signed_in(client, session)
    word = _word()
    middle = _FILLER * ((WINDOW_CHARS - 2000) // len(_FILLER))
    text = f"start {word} one\n{middle}end {word} two\n"
    assert len(text.encode()) <= WINDOW_CHARS
    await _document(session, user, text)
    await session.commit()

    page = await _search(client, word)

    (snippet,) = page["items"][0]["snippets"]
    assert snippet["text"].count(f"<em>{word}</em>") == 2
    assert snippet["line"] == 1


@pytest.mark.asyncio
async def test_long_document_matched_by_its_title_only_has_a_snippet_without_a_line(
    client, session
):
    user = await _signed_in(client, session)
    word = _word()
    asset = await mk_asset(session, user, title=f"Plan {word}")
    asset.search_content = _FILLER * 1000
    await session.commit()

    page = await _search(client, word)

    (snippet,) = page["items"][0]["snippets"]
    assert f"<em>{word}</em>" in snippet["text"]
    assert snippet["line"] is None and snippet["path"] is None
