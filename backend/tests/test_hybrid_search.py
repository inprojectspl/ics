"""Hybrid search, `mode=hybrid` of `search-mcp` (ADR-0036, "Query"): the word
channel and the semantic channel fused, the passages found by meaning, the
documents the semantic channel leaves out, and the word result that stands in
when it cannot run. Vectors come from `ConceptProvider`: words of one concept
share a direction, so where a question lands is known."""

# Fixtures come from `search_index_rig` and are used as parameters.
# ruff: noqa: F811
from __future__ import annotations

import io
import json
import re
from uuid import UUID

import pytest
from redis.exceptions import RedisError
from sqlalchemy import text, update
from structlog.testing import capture_logs

from app import ratelimit
from app.config import get_settings
from app.models import Asset, AssetRelation
from app.routes.mcp_assets import search_hybrid
from app.services.search_index import query
from app.services.semantic.base import EmbeddingError
from tests.conftest import mk_asset, mk_user
from tests.search_index_rig import (  # noqa: F401
    DIMENSIONS,
    MemoryCache,
    create_note,
    edit_note,
    hybrid,
    note,
    owner,
    rig,
)

# A note's title is its file name, so each note is named after its heading.
INVOICES = (
    "Obieg dokumentow",
    "## Faktury\n\nKażda faktura zakupowa jest zatwierdzana przez dział finansów w ciągu pięciu dni.\n",
)
HOLIDAYS = ("Regulamin pracy", "## Urlopy\n\nPracownik składa wniosek urlopowy w systemie.\n")
PARKING = ("Budynek glowny", "## Parking\n\nMiejsca postojowe przydziela administracja.\n")


def _purchase(title: str) -> tuple[str, str]:
    return title, "## Kupno\n\nZamówienia i kupno materiałów biurowych.\n"


async def _note(client, title: str, body: str) -> UUID:
    return await create_note(client, f"# {title}\n\n{body}", f"{title}.md")


async def _search(client, q: str, **params) -> dict:
    r = await client.get("/api/assets/search-mcp", params={"q": q, **params})
    assert r.status_code == 200, r.text
    return r.json()


async def _hybrid(client, q: str, **params) -> dict:
    return await _search(client, q, mode="hybrid", **params)


def _ids(body: dict) -> list[str]:
    return [item["id"] for item in body["items"]]


def _as_word_hits(keyword: dict) -> list[dict]:
    """The hits of a word search as `mode=hybrid` gives them when the semantic
    channel did not run: no passage, and each says the words found it."""
    return [{**item, "passages": [], "found_by": "words"} for item in keyword["items"]]


# ---------- what it finds ----------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "question",
    [
        # No word of the question is in the document: a synonym.
        "kto akceptuje rachunki",
        # An inflected form, which a prefix of the word cannot reach.
        "fakturze",
        "jak wygląda zatwierdzanie faktur",
    ],
)
async def test_a_question_finds_the_document_the_words_do_not(client, owner, hybrid, question):
    invoices = await _note(client, *INVOICES)
    await _note(client, *HOLIDAYS)
    await _note(client, *PARKING)
    await hybrid.run()

    assert (await _search(client, question))["items"] == []
    body = await _hybrid(client, question)

    assert body["semantic"] == "ready"
    first = body["items"][0]
    assert first["id"] == str(invoices) and first["title"] == "Obieg dokumentow"
    # The best chunk, where to read it, and the version it belongs to.
    [passage] = first["passages"]
    assert "faktur" in passage["text"].lower() and passage["version"] == 1
    assert re.fullmatch(r"\d+-\d+", passage["locator"]["lines"])
    assert passage["locator"]["page"] is None and passage["locator"]["format"] is None
    # The document is not found by its words, so it has no snippet.
    assert first["snippets"] == []


@pytest.mark.asyncio
async def test_the_locator_of_a_passage_opens_it_with_the_versioned_read(client, owner, hybrid):
    invoices = await _note(client, *INVOICES)
    await hybrid.run()

    hit = (await _hybrid(client, "kto akceptuje rachunki"))["items"][0]
    locator = hit["passages"][0]["locator"]
    # A single note is one file, and the locator names it.
    assert locator["path"] == "Obieg dokumentow.md"
    r = await client.get(
        f"/api/assets/by-slug/{hit['slug']}/file-mcp",
        params={
            "path": locator["path"],
            "lines": locator["lines"],
            "version": hit["passages"][0]["version"],
        },
    )

    assert r.status_code == 200, r.text
    assert "zatwierdzana" in r.json()["content"] and hit["id"] == str(invoices)


@pytest.mark.asyncio
async def test_a_passage_of_a_converted_page_asks_for_markdown(client, owner, hybrid):
    from tests.test_search_html_text import _create_form, _page

    page = _page("<h1>Faktury</h1><p>Każda faktura zakupowa jest zatwierdzana przez finanse.</p>")
    created = await _create_form(client, page)
    await hybrid.run()

    body = await _hybrid(client, "kto akceptuje rachunki")

    hit = next(item for item in body["items"] if item["id"] == created["id"])
    passage = hit["passages"][0]
    locator = passage["locator"]
    assert locator["path"] == "index.html" and locator["format"] == "markdown"
    assert re.fullmatch(r"\d+-\d+", locator["lines"])
    # The lines are those of the Markdown the read converts the page to.
    r = await client.get(
        f"/api/assets/by-slug/{hit['slug']}/file-mcp",
        params={**locator, "version": passage["version"]},
    )
    assert r.status_code == 200, r.text
    assert "zatwierdzana" in r.json()["content"]


@pytest.mark.asyncio
async def test_a_passage_of_a_pdf_names_its_page(client, owner, hybrid):
    from tests.pdf_factory import make_pdf, pdf_file

    pages = [
        "Pierwsza strona opisuje parking przy budynku.",
        # The test PDFs are Latin-1: no Polish letters here.
        "Druga strona: kazda faktura zakupowa jest zatwierdzana przez dzial finansow.",
    ]
    r = await client.post("/api/assets/pdf", files=pdf_file("zasady.pdf", make_pdf(pages)))
    assert r.status_code == 201, r.text
    await hybrid.run()

    body = await _hybrid(client, "kto akceptuje rachunki")

    hit = next(item for item in body["items"] if item["id"] == r.json()["id"])
    locator = hit["passages"][0]["locator"]
    assert locator["page"] == 2 and locator["format"] is None


@pytest.mark.asyncio
async def test_a_passage_is_an_excerpt_not_the_whole_chunk(client, owner, hybrid):
    paragraph = " ".join(["faktury rachunki zatwierdzana"] * 10)
    await _note(client, "Dlugi opis", "\n\n".join([paragraph] * 12))
    hybrid.conf = hybrid.conf.model_copy(update={"semantic_chunk_tokens": 700})
    await hybrid.run()

    [passage] = (await _hybrid(client, "rachunki"))["items"][0]["passages"]

    assert len(passage["text"]) <= search_hybrid.PASSAGE_CHARS + 1
    assert passage["text"].endswith("…")


# ---------- the order ----------


@pytest.mark.asyncio
async def test_a_hit_found_by_words_and_by_meaning_comes_first(client, owner, hybrid):
    both = await _note(client, *INVOICES)
    await _note(client, *_purchase("Zakupy A"))
    await _note(client, *HOLIDAYS)
    await hybrid.run()
    hybrid.provider.query_as = "faktury rachunki zatwierdzana"

    body = await _hybrid(client, "faktury")

    assert _ids(body)[0] == str(both)
    first = body["items"][0]
    # Found by its words too: a snippet with the word marked, and a passage.
    assert "<em>" in first["snippets"][0]["text"] and first["passages"]


@pytest.mark.asyncio
async def test_a_hit_found_by_meaning_alone_has_no_snippet_beside_a_word_hit(client, owner, hybrid):
    by_words = await _note(client, *INVOICES)
    by_meaning = await _note(client, *HOLIDAYS)
    await hybrid.run()
    hybrid.provider.query_as = "faktury rachunki zatwierdzana"

    items = {item["id"]: item for item in (await _hybrid(client, "faktury"))["items"]}

    # One page holds both. The word hit keeps its snippet; the other gets none,
    # not the start of its text, which marks no word of the question.
    assert "<em>" in items[str(by_words)]["snippets"][0]["text"]
    assert items[str(by_meaning)]["passages"] and items[str(by_meaning)]["snippets"] == []


@pytest.mark.asyncio
async def test_a_query_that_is_an_exact_title_keeps_the_word_result_first(client, owner, hybrid):
    named = await _note(client, "Procedura zakupowa", PARKING[1])
    by_words = await _note(
        client,
        "Zasady zamowien",
        "## Zakupy\n\nProcedura zakupowa obejmuje zamówienia i kupno towarów.\n",
    )
    decoys = [await _note(client, *_purchase(f"Zamowienia {n}")) for n in "ABC"]
    await hybrid.run()
    # The question lands on the second word hit: by meaning it is first, and the
    # document the query names is the fifth.
    hybrid.provider.query_as = "Procedura zakupowa obejmuje zamówienia i kupno towarów"

    keyword = await _search(client, "Procedura zakupowa")
    body = await _hybrid(client, "Procedura zakupowa")

    assert _ids(keyword)[:2] == [str(named), str(by_words)]
    assert _ids(body)[:2] == _ids(keyword)[:2]
    assert set(_ids(body)[2:]) == {str(d) for d in decoys}
    assert body["semantic"] == "ready"


@pytest.mark.asyncio
async def test_a_query_that_is_an_identifier_keeps_every_word_hit_before_the_rest(
    client, owner, hybrid
):
    titled = await _note(client, "Faktura INV-2024-117", "## Status\n\nOpłacona.\n")
    mentioned = await _note(
        client,
        "Rozliczenia",
        "## Ksiegi\n\nPozycja INV-2024-117 została zaksięgowana. Zamówienia i kupno.\n",
    )
    decoys = [await _note(client, *_purchase(f"Zamowienia {n}")) for n in "ABC"]
    await hybrid.run()
    hybrid.provider.query_as = "zamówienia kupno materiałów biurowych"

    keyword = await _search(client, "INV-2024-117")
    body = await _hybrid(client, "INV-2024-117")

    # Whatever order the word search puts the two in is the order they keep.
    assert set(_ids(keyword)) == {str(titled), str(mentioned)}
    assert _ids(body)[:2] == _ids(keyword)
    assert set(_ids(body)[2:]) == {str(d) for d in decoys}


@pytest.mark.asyncio
async def test_pages_slice_one_fused_list(client, owner, hybrid):
    for n in "ABCDE":
        await _note(client, *_purchase(f"Zamowienia {n}"))
    await hybrid.run()

    whole = await _hybrid(client, "zamówienia kupno", limit=50)
    pages = [await _hybrid(client, "zamówienia kupno", limit=2, offset=o) for o in (0, 2, 4)]

    assert whole["total"] == len(whole["items"]) == 5 and not whole["has_more"]
    assert [i for page in pages for i in _ids(page)] == _ids(whole)
    assert [page["has_more"] for page in pages] == [True, True, False]
    assert {page["total"] for page in pages} == {5}
    assert (await _hybrid(client, "zamówienia kupno", offset=9))["items"] == []


@pytest.mark.asyncio
async def test_filters_apply_to_the_semantic_channel_too(client, session, owner, hybrid):
    kept = await _note(client, *INVOICES)
    other = await _note(client, "Inny obieg", INVOICES[1])
    await session.execute(update(Asset).where(Asset.id == kept).values(tags=["finance"]))
    await session.commit()
    await hybrid.run()

    everything = await _hybrid(client, "rachunki")
    only_tagged = await _hybrid(client, "rachunki", tag="finance")

    assert set(_ids(everything)) == {str(kept), str(other)}
    assert _ids(only_tagged) == [str(kept)]
    assert (await _hybrid(client, "rachunki", kind="pdf_doc"))["items"] == []


# ---------- documents the semantic channel leaves out ----------


@pytest.mark.asyncio
async def test_a_document_edited_since_it_was_indexed_is_not_cited_from_old_text(
    client, owner, hybrid
):
    invoices = await _note(client, *INVOICES)
    holidays = await _note(client, *HOLIDAYS)
    await hybrid.run()
    assert _ids(await _hybrid(client, "kto akceptuje rachunki"))[0] == str(invoices)

    await edit_note(client, invoices, f"# Obieg dokumentow\n\n{PARKING[1]}")

    # Not indexed any more, so absent from the channel; the answer says so.
    stale = await _hybrid(client, "kto akceptuje rachunki")
    assert _ids(stale) == [str(holidays)] and stale["semantic"] == "partial"
    # Still found by its words, with no passage from the old text.
    by_words = await _hybrid(client, "obieg")
    assert _ids(by_words)[0] == str(invoices) and by_words["items"][0]["passages"] == []

    await hybrid.run()

    fresh = await _hybrid(client, "miejsca postojowe")
    assert fresh["semantic"] == "ready" and _ids(fresh)[0] == str(invoices)
    assert fresh["items"][0]["passages"][0]["version"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["tags", "profile"])
async def test_a_changed_card_or_profile_takes_the_document_out_until_it_is_indexed_again(
    client, session, owner, hybrid, monkeypatch, change
):
    invoices = await _note(client, *INVOICES)
    await hybrid.run()
    ready = await _hybrid(client, "kto akceptuje rachunki")
    assert _ids(ready) == [str(invoices)] and ready["semantic"] == "ready"

    if change == "tags":
        # The tags are part of the card, which was embedded as it was.
        await session.execute(update(Asset).where(Asset.id == invoices).values(tags=["finance"]))
        await session.commit()
    else:
        # The vectors were made by another model: they are not comparable.
        monkeypatch.setattr(get_settings(), "semantic_model", "another-model")

    stale = await _hybrid(client, "kto akceptuje rachunki")
    assert stale["items"] == [] and stale["semantic"] == "partial"
    if change == "tags":
        await hybrid.run()
        assert _ids(await _hybrid(client, "kto akceptuje rachunki")) == [str(invoices)]


@pytest.mark.asyncio
async def test_a_document_that_is_not_indexed_yet_makes_the_answer_partial(client, owner, hybrid):
    indexed = await _note(client, *INVOICES)
    await hybrid.run()
    waiting = await _note(client, "Czekajacy", "## Faktury\n\nPracownik składa wniosek.\n")

    body = await _hybrid(client, "faktury")

    assert body["semantic"] == "partial"
    # Found by its words all the same, but without a passage.
    by_id = {item["id"]: item for item in body["items"]}
    assert by_id[str(waiting)]["passages"] == [] and by_id[str(indexed)]["passages"]


@pytest.mark.asyncio
async def test_a_document_left_out_of_the_index_is_found_by_words_and_does_not_count(
    client, owner, hybrid
):
    kept = await _note(client, *INVOICES)
    left_out = await _note(client, "Poza indeksem", INVOICES[1])
    await hybrid.run()
    r = await client.put(f"/api/assets/{left_out}/semantic-index", json={"enabled": False})
    assert r.status_code == 200, r.text

    by_meaning = await _hybrid(client, "kto akceptuje rachunki")
    by_words = await _hybrid(client, "faktury")

    assert by_meaning["semantic"] == "ready" and _ids(by_meaning) == [str(kept)]
    assert set(_ids(by_words)) == {str(kept), str(left_out)}
    assert next(i for i in by_words["items"] if i["id"] == str(left_out))["passages"] == []


@pytest.mark.asyncio
async def test_a_distance_limit_drops_far_documents(client, owner, hybrid, monkeypatch):
    near = await _note(client, *INVOICES)
    await _note(client, *HOLIDAYS)
    await hybrid.run()
    assert len((await _hybrid(client, "kto akceptuje rachunki"))["items"]) == 2

    monkeypatch.setattr(get_settings(), "semantic_max_distance", 0.4)

    assert _ids(await _hybrid(client, "kto akceptuje rachunki")) == [str(near)]


# ---------- when the semantic channel cannot run ----------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code",
    [
        "embedding_unavailable",
        "embedding_rate_limited",
        "embedding_budget_minute",
        "embedding_auth",
        "embedding_bad_response",
    ],
)
async def test_a_failing_provider_gives_the_word_result_and_says_error(client, owner, hybrid, code):
    await create_note(client, note())
    await hybrid.run()
    keyword = await _search(client, "invoices")
    assert keyword["items"]
    hybrid.provider.fail_next = EmbeddingError(code, "the provider said no")

    body = await _hybrid(client, "invoices")

    assert body["semantic"] == "error"
    assert body["items"] == _as_word_hits(keyword)
    assert (body["total"], body["has_more"]) == (keyword["total"], keyword["has_more"])


@pytest.mark.asyncio
async def test_no_provider_gives_the_word_result_and_says_off(client, owner, hybrid, monkeypatch):
    await create_note(client, note())
    await hybrid.run()
    keyword = await _search(client, "invoices")
    monkeypatch.setattr(search_hybrid, "get_provider", lambda _settings: None)

    body = await _hybrid(client, "invoices")

    assert body["semantic"] == "off"
    assert body["items"] == _as_word_hits(keyword)
    assert hybrid.provider.calls == [("documents", 5)]


@pytest.mark.asyncio
async def test_a_missing_vector_table_says_off_without_calling_the_provider(
    client, owner, hybrid, monkeypatch
):
    await create_note(client, note())
    await hybrid.run()
    calls = len(hybrid.provider.calls)
    # The table holds another dimension than the configuration asks for.
    monkeypatch.setattr(get_settings(), "semantic_dimensions", DIMENSIONS + 1)

    body = await _hybrid(client, "invoices")

    assert body["semantic"] == "off" and body["items"]
    assert len(hybrid.provider.calls) == calls


@pytest.mark.asyncio
async def test_the_word_mode_answers_as_it_always_did(client, owner, hybrid):
    await create_note(client, note())
    await hybrid.run()

    body = await _search(client, "invoices")

    assert body["items"] and "semantic" not in body
    assert all("passages" not in item and "found_by" not in item for item in body["items"])
    assert await _search(client, "invoices", mode="keyword") == body
    r = await client.get("/api/assets/search-mcp", params={"q": "invoices", "mode": "other"})
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_a_query_that_is_a_slug_keeps_that_document_on_top(client, owner, hybrid):
    named = await _note(client, "Procedura zakupowa", PARKING[1])
    slug = (await client.get(f"/api/assets/by-id/{named}/meta")).json()["slug"]
    by_words = await _note(
        client, "Zasady zamowien", f"## Zakupy\n\nZobacz {slug}: zamówienia i kupno towarów.\n"
    )
    for n in "ABC":
        await _note(client, *_purchase(f"Zamowienia {n}"))
    await hybrid.run()
    hybrid.provider.query_as = "Zobacz zamówienia i kupno towarów"

    body = await _hybrid(client, slug)

    # The two documents the words find come first, and the one named by the slug
    # leads them, whatever the semantic channel thinks of the other.
    assert _ids(body)[:2] == [str(named), str(by_words)]


@pytest.mark.asyncio
async def test_a_document_outside_the_scope_never_reaches_the_page(
    client, session, owner, hybrid, monkeypatch
):
    """The documents of a page are chosen by statements that ran before the one
    that reads them: a document unshared or trashed in between must not be
    returned, whatever a channel offered."""
    mine = await _note(client, *INVOICES)
    await hybrid.run()
    stranger = await mk_user(session)
    hidden = await mk_asset(session, stranger, title="Hidden document")
    await session.commit()
    real = query.nearest_documents

    async def offering_a_hidden_one(db, user, vector, scope, settings):
        found = await real(db, user, vector, scope, settings)
        secret = "SECRET-TEXT-OF-A-HIDDEN-DOCUMENT"
        offered = query.Candidate(
            hidden.id, "md_single", 1, None, 0.0, "text", None, 1, 2, None, None, secret, 1.0
        )
        return [offered, *found]

    monkeypatch.setattr(query, "nearest_documents", offering_a_hidden_one)

    body = await _hybrid(client, "kto akceptuje rachunki")

    assert _ids(body) == [str(mine)]
    assert "SECRET-TEXT" not in json.dumps(body) and "Hidden document" not in json.dumps(body)


@pytest.mark.asyncio
async def test_a_superseded_document_does_not_lead_its_successor(client, session, owner, hybrid):
    old = await _note(client, "Wersja pierwsza", "## Zasady\n\nfaktury rachunki zatwierdzana\n")
    new = await _note(client, "Wersja druga", "## Zasady\n\nfaktury zatwierdzana\n")
    session.add(
        AssetRelation(
            source_asset_id=new,
            target_asset_id=old,
            relation_type="supersedes",
            target_version=1,
            origin="manual",
            created_by=owner.id,
        )
    )
    await session.commit()
    await hybrid.run()
    # By meaning the old version is the nearer of the two.
    hybrid.provider.query_as = "faktury rachunki zatwierdzana"

    body = await _hybrid(client, "pytanie o dokument")

    ids = _ids(body)
    assert ids.index(str(new)) < ids.index(str(old))
    superseded = next(item for item in body["items"] if item["id"] == str(old))
    assert superseded["freshness"] == "superseded"


@pytest.mark.asyncio
async def test_a_passage_of_a_collection_names_its_file(client, owner, hybrid):
    files = [
        ("files", ("a.md", io.BytesIO(b"# A\n\nParking przy budynku.\n"), "text/markdown")),
        (
            "files",
            ("b.md", io.BytesIO(b"# B\n\nFaktura zakupowa jest zatwierdzana.\n"), "text/markdown"),
        ),
    ]
    r = await client.post("/api/assets/collection", files=files, data={"paths": ["a.md", "b.md"]})
    assert r.status_code == 201, r.text
    await hybrid.run()

    hit = next(
        item
        for item in (await _hybrid(client, "kto akceptuje rachunki"))["items"]
        if item["id"] == r.json()["id"]
    )

    passage = hit["passages"][0]
    assert passage["locator"]["path"] == "b.md"
    read = await client.get(
        f"/api/assets/by-slug/{hit['slug']}/file-mcp",
        params={
            "path": "b.md",
            "lines": passage["locator"]["lines"],
            "version": passage["version"],
        },
    )
    assert read.status_code == 200, read.text
    assert "zatwierdzana" in read.json()["content"]


# ---------- when the semantic channel breaks ----------


@pytest.mark.asyncio
async def test_a_failing_budget_counter_gives_the_word_result_and_says_error(client, owner, hybrid):
    await create_note(client, note())
    await hybrid.run()
    keyword = await _search(client, "invoices")

    async def down(_text: str) -> list[float]:
        raise RedisError("the budget counters are unreachable")

    hybrid.provider.embed_query = down

    body = await _hybrid(client, "invoices")

    assert body["semantic"] == "error"
    assert body["items"] == _as_word_hits(keyword)


@pytest.mark.asyncio
async def test_a_failing_scan_gives_the_word_result_and_leaves_the_request_usable(
    client, owner, hybrid, monkeypatch
):
    await create_note(client, note())
    await hybrid.run()
    keyword = await _search(client, "invoices")

    real = query.nearest_documents

    async def broken(db, user, vector, scope, settings):
        await db.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(query, "nearest_documents", broken)

    body = await _hybrid(client, "invoices")

    assert body["semantic"] == "error"
    assert body["items"] == _as_word_hits(keyword)
    monkeypatch.setattr(query, "nearest_documents", real)
    # The next request is a normal one.
    assert (await _hybrid(client, "invoices"))["semantic"] in ("ready", "partial")


@pytest.mark.asyncio
async def test_a_provider_that_just_failed_is_not_called_again_for_a_few_seconds(
    client, owner, hybrid
):
    await _note(client, *INVOICES)
    await hybrid.run()
    questions = lambda: [c for c in hybrid.provider.calls if c[0] == "query"]  # noqa: E731
    hybrid.provider.fail_next = EmbeddingError("embedding_unavailable", "down")

    first = await _hybrid(client, "kto akceptuje rachunki")
    second = await _hybrid(client, "inne pytanie o rachunki")

    assert (first["semantic"], second["semantic"]) == ("error", "error")
    # The second question was not sent: the outage was remembered.
    assert len(questions()) == 1
    assert hybrid.cache.expiry == {"ics:semantic:q-down": 15}

    hybrid.cache.data.clear()  # the memory runs out
    third = await _hybrid(client, "jeszcze jedno pytanie o rachunki")

    assert third["semantic"] == "ready" and len(questions()) == 2


@pytest.mark.asyncio
async def test_a_question_that_is_cached_is_answered_while_the_provider_is_down(
    client, owner, hybrid, monkeypatch
):
    monkeypatch.setattr(get_settings(), "semantic_query_cache_seconds", 60)
    await _note(client, *INVOICES)
    await hybrid.run()
    assert (await _hybrid(client, "kto akceptuje rachunki"))["semantic"] == "ready"
    hybrid.provider.fail_next = EmbeddingError("embedding_unavailable", "down")
    assert (await _hybrid(client, "zupelnie inne pytanie"))["semantic"] == "error"

    again = await _hybrid(client, "kto akceptuje rachunki")

    assert again["semantic"] == "ready" and again["items"][0]["passages"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "remembered"),
    [
        (EmbeddingError("embedding_unavailable", "x"), 15),
        (EmbeddingError("embedding_bad_response", "x"), 15),
        (EmbeddingError("embedding_auth", "x"), 15),
        (EmbeddingError("embedding_rate_limited", "x", retry_after=30), 30),
        (EmbeddingError("embedding_rate_limited", "x", retry_after=1), 5),
        (EmbeddingError("embedding_rate_limited", "x", retry_after=900), 60),
        # What says nothing about the next question is not remembered.
        (EmbeddingError("embedding_rejected", "x"), None),
        (EmbeddingError("embedding_budget_minute", "x", retry_after=20), None),
    ],
)
async def test_only_a_failure_that_holds_for_every_question_is_remembered(
    hybrid, error, remembered
):
    cache = MemoryCache()
    hybrid.provider.fail_next = error

    with pytest.raises(EmbeddingError):
        await query.embed_question(hybrid.provider, cache, get_settings(), "urlop")

    assert list(cache.expiry.values()) == ([] if remembered is None else [remembered])


@pytest.mark.asyncio
async def test_an_account_that_asks_too_often_gets_the_word_result(
    client, owner, hybrid, monkeypatch
):
    await _note(client, *INVOICES)
    await hybrid.run()
    monkeypatch.setattr(
        ratelimit, "SEMANTIC_QUERY", ratelimit.RateLimit("semantic_query", 2, window_seconds=60)
    )

    states = [(await _hybrid(client, f"pytanie {n} o rachunki"))["semantic"] for n in range(3)]

    assert states == ["ready", "ready", "error"]
    assert len([c for c in hybrid.provider.calls if c[0] == "query"]) == 2


@pytest.mark.asyncio
async def test_a_question_that_is_cached_does_not_count_against_the_limit(
    client, owner, hybrid, monkeypatch
):
    monkeypatch.setattr(get_settings(), "semantic_query_cache_seconds", 60)
    await _note(client, *INVOICES)
    await hybrid.run()
    monkeypatch.setattr(
        ratelimit, "SEMANTIC_QUERY", ratelimit.RateLimit("semantic_query", 1, window_seconds=60)
    )

    states = [(await _hybrid(client, "kto akceptuje rachunki"))["semantic"] for _ in range(3)]

    assert states == ["ready", "ready", "ready"]
    assert len([c for c in hybrid.provider.calls if c[0] == "query"]) == 1


# ---------- the connection, the cache and the log ----------


@pytest.mark.asyncio
async def test_no_database_connection_is_held_while_the_question_is_embedded(
    client, session, owner, hybrid
):
    await _note(client, *INVOICES)
    await hybrid.run()
    pool = session.bind.pool
    seen: list[int] = []
    embed = hybrid.provider.embed_query

    async def watched(text: str) -> list[float]:
        seen.append(pool.checkedout())
        return await embed(text)

    hybrid.provider.embed_query = watched

    body = await _hybrid(client, "kto akceptuje rachunki")

    assert body["items"] and seen == [0]


@pytest.mark.asyncio
async def test_a_hybrid_request_logs_its_mode_and_state_but_not_the_question(client, owner, hybrid):
    await _note(client, *INVOICES)
    await hybrid.run()

    with capture_logs() as entries:
        await _hybrid(client, "kto akceptuje rachunki")
        hybrid.provider.fail_next = EmbeddingError("embedding_unavailable", "SECRET-PROVIDER-WORDS")
        await _hybrid(client, "kto akceptuje rachunki")

    lines = [e for e in entries if e["event"] == "search_request"]
    assert [(e["mode"], e["semantic"]) for e in lines] == [("hybrid", "ready"), ("hybrid", "error")]
    failed = [e for e in entries if e["event"] == "semantic_query.embed_failed"]
    assert [e["code"] for e in failed] == ["embedding_unavailable"]
    logged = json.dumps(entries, default=str)
    assert "akceptuje" not in logged and "SECRET-PROVIDER-WORDS" not in logged


@pytest.mark.asyncio
async def test_the_vector_of_a_question_is_cached(hybrid):
    cache = MemoryCache()
    settings = get_settings()
    settings = settings.model_copy(update={"semantic_query_cache_seconds": 60})

    first = await query.embed_question(hybrid.provider, cache, settings, "kto akceptuje rachunki")
    again = await query.embed_question(
        hybrid.provider, cache, settings, "kto  akceptuje\trachunki "
    )
    other = await query.embed_question(hybrid.provider, cache, settings, "urlop")

    assert hybrid.provider.calls == [("query", 1), ("query", 1)]
    assert again == pytest.approx(first, abs=1e-6) and other != first
    # Only a digest of the question is in a key, and the entry expires.
    assert all("akceptuje" not in key for key in cache.data)
    assert set(cache.expiry.values()) == {60}


@pytest.mark.asyncio
async def test_a_cache_that_fails_is_skipped(hybrid):
    settings = get_settings().model_copy(update={"semantic_query_cache_seconds": 60})

    vector = await query.embed_question(
        hybrid.provider, MemoryCache(failing=True), settings, "kto akceptuje rachunki"
    )

    assert len(vector) == DIMENSIONS and hybrid.provider.calls == [("query", 1)]


@pytest.mark.asyncio
async def test_a_cached_vector_of_another_size_is_not_used(hybrid):
    cache = MemoryCache()
    settings = get_settings().model_copy(update={"semantic_query_cache_seconds": 60})
    await query.embed_question(hybrid.provider, cache, settings, "urlop")
    [key] = cache.data
    cache.data[key] = cache.data[key][:20]

    await query.embed_question(hybrid.provider, cache, settings, "urlop")

    assert hybrid.provider.calls == [("query", 1), ("query", 1)]
