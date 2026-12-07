"""One query language and ranking for browser and MCP document discovery."""

from __future__ import annotations

import re
import unicodedata
from typing import Literal

from sqlalchemy import ColumnElement, Text, and_, case, cast, false, func, literal, or_
from sqlalchemy.dialects.postgresql import REGCONFIG, TSQUERY

from app.models import Asset, User
from app.services import graph_signals

SearchMatch = Literal["all", "any"]
SEARCH_CONFIG = cast(literal("public.ics_search"), REGCONFIG)

# Keep identifiers such as v1.3, file.md and project-standard intact so the
# PostgreSQL parser tokenizes them exactly as it tokenizes the document.
_TERM = re.compile(r"[^\W_]+(?:[./@-][^\W_]+)*", re.UNICODE)
_PART = re.compile(r'"([^\"]*)"|([^\"]+)', re.UNICODE)
_START = r"(?<![[:alnum:]])(?<![[:alnum:]][./@-])"
_END = r"(?![[:alnum:]]|[./@-][[:alnum:]])"


# Function words of Polish and English, ignored unless quoted (ADR-0036).
# Folded: lower case, no accents. Kept short on purpose: every entry also
# hides a word of the other language or an abbreviation written the same
# way, which is why "it" (IT) is not here. A quoted word always counts.
STOP_WORDS = frozenset(
    # Polish
    "na do od po za ze we sie nie to ten ta te jest sa oraz lub albo ale czy "
    "jak jaki jaka jakie co gdy dla przy przez ile dlaczego gdzie kiedy "
    "ktory ktora ktore "
    # English
    "the an of in on at by is are was be and or for with from as this that "
    "how what why when where which does".split()
)
# A bare word shorter than this is an exact term, not a prefix, so that
# abbreviations work and two letters do not match half the vocabulary.
MIN_PREFIX_CHARS = 3


def _fold(term: str) -> str:
    """Lower case without accents, for the stop word list only."""
    decomposed = unicodedata.normalize("NFD", term.casefold())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _terms(q: str) -> list[tuple[str, list[str]]]:
    """The usable parts of a query, in order: `("phrase", words)` for quoted
    text, `("prefix", [word])` and `("exact", [word])` for bare words.
    Single letters and stop words are left out; a lone digit is exact."""
    parts: list[tuple[str, list[str]]] = []
    for part in _PART.finditer(unicodedata.normalize("NFC", q)):
        phrase, words = part.groups()
        if phrase is not None:
            terms = _TERM.findall(phrase)
            if terms:
                parts.append(("phrase", terms))
            continue
        for term in _TERM.findall(words):
            if _fold(term) in STOP_WORDS:
                continue
            if len(term) >= MIN_PREFIX_CHARS:
                parts.append(("prefix", [term]))
            elif len(term) == 2 or term.isdigit():
                parts.append(("exact", [term]))
    return parts


def _clauses(q: str) -> list[tuple[str, str | None]]:
    clauses: list[tuple[str, str | None]] = []
    for kind, terms in _terms(q):
        if kind == "phrase":
            # A non-positional GIN prefilter avoids tsvector's position
            # limits (16,383 tokens and 256 positions per lexeme).
            query = "(" + " & ".join(f"'{t}'" for t in terms) + ")"
            # Do not mistake v1.3.1 for v1.3 or enter prefix.alpha
            # halfway through an identifier preserved by _TERM.
            pattern = _START + "[^[:alnum:]]+".join(re.escape(t) for t in terms) + _END
            clauses.append((query, pattern))
        elif kind == "prefix":
            # PostgreSQL splits some identifiers (dates, URLs) into
            # several lexemes. They must still belong to one field,
            # with the literal identifier prefix intact.
            (term,) = terms
            prefix_pattern = _START + re.escape(term) if re.search(r"[./@-]", term) else None
            clauses.append((f"'{term}':*", prefix_pattern))
        else:
            clauses.append((f"'{terms[0]}'", None))
    return list(dict.fromkeys(clauses))


def required_matches(significant: int) -> int:
    """How many of the significant words `match=any` wants in a document:
    two, or half of them rounded up if that is more; the only one if there
    is one (ADR-0036)."""
    return min(significant, max(2, -(-significant // 2)))


def first_match_pattern(q: str) -> str | None:
    """A regex for the place in a text where `q` first matches: any of its
    words or phrases. It is looser than the query (any word, not all of
    them) and never decides a match; it chooses the part of a long text a
    snippet is cut from. Match it without case against `unaccent` of the
    text, with `unaccent` applied to it too."""
    found = [
        "[^[:alnum:]]+".join(re.escape(t) for t in terms) + ("" if kind == "prefix" else _END)
        for kind, terms in _terms(q)
    ]
    if not found:
        return None
    return "(?<![[:alnum:]])(?:" + "|".join(dict.fromkeys(found)) + ")"


def build_tsquery(q: str, match: SearchMatch = "all") -> str | None:
    """Safe, indexable candidates. Phrases and identifiers are verified per field.

    Input is API-bounded, never silently cut to the first N words.
    Bare words of three characters match prefixes, shorter ones exactly;
    single letters and stop words are ignored, a lone digit is exact.
    Only parser-produced terms enter tsquery syntax, never raw user input.
    """
    return (" | " if match == "any" else " & ").join(c[0] for c in _clauses(q)) or None


def _candidate_query(query: str):
    # to_tsquery also inserts adjacency for hyphenated words, dates and
    # URLs. Remove it from candidates, which must survive position limits;
    # the original identifier/phrase is verified against the full field.
    parsed = cast(func.to_tsquery(SEARCH_CONFIG, query), Text)
    return cast(func.replace(parsed, "<->", "&"), TSQUERY)


def query_expression(q: str, match: SearchMatch = "all"):
    return _candidate_query(build_tsquery(q, match) or "")


def _enough_words(vector, clauses: list[tuple[str, str | None]], field_match):
    """`match=any`: the document has `required_matches` of the clauses."""

    def has(query: str, pattern: str | None):
        lexemes = vector.bool_op("@@")(_candidate_query(query))
        return lexemes if pattern is None else and_(lexemes, field_match(pattern))

    found = [has(query, pattern) for query, pattern in clauses]
    needed = required_matches(len(clauses))
    if needed == 1:
        return or_(*found)
    count = sum((case((clause, 1), else_=0) for clause in found), start=literal(0))
    return count >= needed


def _match(vector, fields: list, q: str, match: SearchMatch):
    clauses = _clauses(q)
    if not clauses:
        return false()
    candidate = vector.bool_op("@@")(query_expression(q, match))
    verifications = [(query, pattern) for query, pattern in clauses if pattern is not None]
    if not verifications and (match == "all" or required_matches(len(clauses)) == 1):
        return candidate

    def field_match(pattern: str):
        # Verification sees the full original field, so it cannot cross
        # metadata boundaries or lose late/repeated phrase occurrences.
        return or_(
            *(func.unaccent(field).bool_op("~*")(func.unaccent(pattern)) for field in fields)
        )

    if match == "all":
        return and_(candidate, *(field_match(pattern) for _, pattern in verifications))
    return and_(candidate, _enough_words(vector, clauses, field_match))


def search_filter(q: str, match: SearchMatch = "all") -> ColumnElement[bool]:
    return _match(
        Asset.search_tsv,
        [
            Asset.title,
            Asset.slug,
            Asset.summary,
            func.ics_immutable_array_to_string(Asset.tags, " "),
            Asset.search_content,
        ],
        q,
        match,
    )


def exact_title_match(q: str) -> ColumnElement[bool]:
    """The title of the document (its slug, when it has none) is the query,
    ignoring case and accents."""
    title = func.coalesce(Asset.title, Asset.slug)
    return func.lower(func.unaccent(title)) == func.lower(func.unaccent(q.strip().strip('"')))


def exact_name_match(q: str) -> ColumnElement[bool]:
    """The document is named by the query: its exact title, or its slug (the
    identifier a link carries). A hybrid search keeps such a hit on top."""
    return or_(exact_title_match(q), func.lower(Asset.slug) == q.strip().strip('"').lower())


_IDENTIFIER_SHAPE = re.compile(r"\d|[./@-]")


def is_exact_query(q: str) -> bool:
    """A query that names a thing instead of asking about it: it has a quoted
    phrase, or at most two significant words one of which is an identifier, a
    number or a word joined by `.`, `/`, `@` or `-` (`v1.3`, `file.md`,
    `ISO 27001`). The words of such a query mean exactly what they say, so
    a hybrid search puts the word matches before anything found by meaning."""
    parts = _terms(q)
    if any(kind == "phrase" for kind, _ in parts):
        return True
    return 0 < len(parts) <= 2 and any(_IDENTIFIER_SHAPE.search(" ".join(w)) for _, w in parts)


def search_score(q: str, user: User, match: SearchMatch = "all"):
    """Exact titles, then title matches, then weighted text relevance.

    Normalization 32 bounds the text rank below one, so repetition in a
    long body cannot displace a matching title. Only visible successors
    affect freshness. Stable tie breakers are applied by the caller.
    """
    query = query_expression(q, match)
    title = func.coalesce(Asset.title, Asset.slug)
    title_match = _match(func.to_tsvector(SEARCH_CONFIG, title), [title], q, match)
    rank = case((exact_title_match(q), 2.0), (title_match, 1.0), else_=0.0) + func.ts_rank_cd(
        Asset.search_tsv, query, 32
    )
    return rank * graph_signals.rank_factor(user, Asset.id.__clause_element__())


def relevance_order(q: str, user: User, match: SearchMatch = "all") -> list:
    return [
        search_score(q, user, match).desc(),
        func.coalesce(Asset.content_updated_at, Asset.updated_at).desc(),
        Asset.id.asc(),
    ]
