"""Query language rules of ADR-0036 on the four discovery paths.

Function words are ignored unless quoted, a word of two characters is an
exact term, and `match=any` wants a share of the significant words.
"""

from __future__ import annotations

import pytest

from app.services.document_search import (
    MIN_PREFIX_CHARS,
    STOP_WORDS,
    build_tsquery,
    required_matches,
)
from tests.conftest import login_as, mk_asset, mk_user
from tests.test_unified_search import PATHS, hits

# `/index` has one match mode.
_PATHS_WITH_MATCH = PATHS[:3]


async def _documents(client, session, **texts: str) -> dict[str, str]:
    """One signed-in user and a document per keyword; returns name -> slug."""
    user = await mk_user(session)
    slugs = {}
    for name, text in texts.items():
        asset = await mk_asset(session, user, title=f"Document {name}")
        asset.search_content = text
        slugs[name] = asset.slug
    await session.commit()
    await login_as(client, user)
    return slugs


async def _found(client, path: str, slugs: dict[str, str], q: str, **params) -> set[str]:
    names = {slug: name for name, slug in slugs.items()}
    return {names[r["slug"]] for r in await hits(client, path, q, **params)}


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("q", ["do", "jak to jest", "how does this", "Że SĄ który", "the of and"])
async def test_query_of_stop_words_only_matches_nothing(client, session, path, q):
    slugs = await _documents(
        client,
        session,
        polish="jak to jest do zrobienia, że są rzeczy, który je zrobi",
        english="how does this work and what is the plan of the team",
    )

    assert await _found(client, path, slugs, q) == set()


@pytest.mark.parametrize("path", PATHS)
async def test_stop_word_is_ignored_next_to_a_real_word_and_counts_when_quoted(
    client, session, path
):
    slugs = await _documents(
        client,
        session,
        both="jak zmniejszyć koszt zapytań",
        without="zmniejszyć koszt zapytań",
        other="jak to działa",
    )

    assert await _found(client, path, slugs, "jak koszt") == {"both", "without"}
    assert await _found(client, path, slugs, '"jak" koszt') == {"both"}
    assert await _found(client, path, slugs, '"jak"') == {"both", "other"}


def test_stop_words_are_folded_and_leave_abbreviations_alone():
    assert all(word == word.lower() and word.isascii() for word in STOP_WORDS)
    # IT, UM and OP are abbreviations people search for.
    assert not {"it", "um", "op"} & STOP_WORDS
    assert build_tsquery("ŻE Są") is None
    assert build_tsquery("IT") == "'IT'"


@pytest.mark.parametrize("path", PATHS)
async def test_word_of_two_characters_is_exact_and_three_is_a_prefix(client, session, path):
    slugs = await _documents(
        client,
        session,
        office="UM Szczecin przyjmuje wnioski",
        contract="umowa najmu lokalu",
        tracker="zadanie w OP czeka",
        opinion="opinia prawna",
    )

    assert MIN_PREFIX_CHARS == 3
    assert await _found(client, path, slugs, "um") == {"office"}
    assert await _found(client, path, slugs, "op") == {"tracker"}
    assert await _found(client, path, slugs, "umo") == {"contract"}
    assert await _found(client, path, slugs, "opi") == {"opinion"}
    # Accents and case are still folded for the exact word.
    assert await _found(client, path, slugs, "Um") == {"office"}


@pytest.mark.parametrize(
    ("significant", "needed"), [(1, 1), (2, 2), (3, 2), (4, 2), (5, 3), (6, 3), (7, 4), (10, 5)]
)
def test_any_wants_two_words_or_half_of_them(significant, needed):
    assert required_matches(significant) == needed


@pytest.mark.parametrize("path", _PATHS_WITH_MATCH)
async def test_match_any_wants_a_share_of_the_significant_words(client, session, path):
    slugs = await _documents(
        client,
        session,
        three="alpha beta gamma",
        two="alpha beta",
        one="alpha",
        phrase="release notes for delta",
    )

    async def found(q: str) -> set[str]:
        return await _found(client, path, slugs, q, match="any")

    # Four significant words: two are enough, one is not.
    assert await found("alpha beta gamma epsilon") == {"three", "two"}
    # Stop words do not count: one significant word, and it must match.
    assert await found("jak the alpha") == {"three", "two", "one"}
    # Two significant words: both.
    assert await found("alpha gamma") == {"three"}
    # Five: three. A quoted phrase is one of them.
    assert await found('alpha beta gamma "release notes" zeta') == {"three"}
    assert await found('"release notes" delta omega') == {"phrase"}
    # `all` is unchanged.
    assert await _found(client, path, slugs, "alpha beta") == {"three", "two"}


async def test_title_bonus_follows_the_same_rule_for_any(client, session):
    """A title with one of four words is no title match; with two it is."""
    user = await mk_user(session)
    weak = await mk_asset(session, user, title="Alpha only")
    weak.search_content = "alpha beta gamma epsilon " * 50
    strong = await mk_asset(session, user, title="Alpha beta")
    strong.search_content = "alpha beta"
    await session.commit()
    await login_as(client, user)

    found = await hits(client, "/api/assets/search-mcp", "alpha beta gamma epsilon", match="any")

    assert [r["slug"] for r in found] == [strong.slug, weak.slug]


# The same cases as `canSearchDocuments` in
# frontend/src/lib/useDocumentSearch.test.tsx: the browser asks only when
# the backend would search.
@pytest.mark.parametrize(
    ("q", "searchable"),
    [
        ("", False),
        ("  ", False),
        ("a", False),
        ("a b", False),
        ("%", False),
        ("7", True),
        ("a 7", True),
        ("um", True),
        ("ab", True),
        ("a.b", True),
        ("ICS", True),
        ('"a b"', True),
        ('"a"', True),
        ('""', False),
        ("źr", True),
    ],
)
def test_browser_and_backend_agree_on_what_is_a_query(q, searchable):
    assert (build_tsquery(q) is not None) is searchable
