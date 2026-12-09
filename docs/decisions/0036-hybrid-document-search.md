# Hybrid document search: bundle text in the word index, a semantic channel in PostgreSQL

Status: accepted; implemented, with the `ics-mcp` mode. The distance cap is measured (see "Query"); the default mode and
the web app are separate decisions
(amends [ADR-0026](0026-unified-document-search.md))

Scope: `backend/app/search.py`, `backend/app/services/document_search.py`,
`backend/app/routes/mcp_assets/search.py`, the two HTML bundle creation
routes, a new `backend/app/services/search_index/` package with its background
job, new tables for index state, chunks and vectors, the `ICS_SEMANTIC_*`
settings and the `ics-mcp` tool `ics_assets_search`.

## Context

ADR-0026 gave every discovery endpoint one PostgreSQL full-text query. It
also set three limits on purpose: HTML bundles are found by metadata only,
every accepted word is used, and there is no vector storage until measured
scale or requirements such as morphology or semantic retrieval justify it.

Measurements on the production instance in November 2026, through the
account of an ordinary user (194 visible documents, about 3.2 million tokens
counting the entry page of each bundle):

- About four fifths of that text is in HTML bundles, which the index does not
  see. For four test topics, 47 to 89% of the documents that mention the
  topic at least five times are bundles.
- Even with several word variants per topic, search returns 14 to 55% of
  such documents. Finding the rest means opening documents: 0.65 to 1.75
  million tokens per topic for an agent.
- Six questions in natural language return 0 to 5 documents with the default
  all-words matching and 69 to 137 with `match=any`, mostly noise, because
  function words are prefixes too (`do` matches 127 of 191 documents).
- The inflected form decides the result (`uprawnienie` 2 documents,
  `uprawnień` 14), and so does the language (`permissions` 0, `uprawnienia`
  10).
- What works and has to stay: a full title ranks first (30 of 30),
  identifiers and accent-insensitive matching work, and results follow
  permissions at once.

"Mentions" are keyword counts, not human judgment, and the corpus is one
account's view. [ADR-0016](0016-asset-relation-graph.md) expects up to 20
thousand documents, so the cost of reading instead of finding grows with the
corpus.

## Problem

1. Which text of an HTML bundle is searchable, and what that does to
   duplicate suggestions and the advisory scans.
2. How a question in natural language, an inflected form or a synonym finds a
   document without losing exact titles, identifiers, the immediate
   consistency of the word index and live permissions.
3. Where vectors live, who computes them, what leaves the instance, and how
   an installation that wants none of it stays unaffected.

## Decision

### Options for finding documents by meaning

| Option | Rough cost | Verdict |
|---|---|---|
| 1. Words only: a Polish stemmer and a synonym table | 1 to 2 weeks | Deferred. A stemmer conflicts with accent-insensitive matching (`ics_search` runs `unaccent` before `simple`), with prefix matching while typing and with exact quoted phrases. A Hunspell dictionary must exist on every database host and in every test image, or migrations fail. PostgreSQL 19 ships a Polish Snowball stemmer, which removes only the file problem. |
| 2. Vectors in the same PostgreSQL (`pgvector`), embeddings from an external model | 3 to 5 weeks | **Chosen.** One database, one visibility predicate, no second copy of the access model. |
| 3. A separate search service or vector database | 4 to 8 weeks plus operations | Rejected. Another service to run and back up, permissions evaluated outside PostgreSQL, a second consistency model. Nothing in the measured scale needs it. |
| 4. A local embedding model | as 2, plus compute | Not now: the hosts have no spare CPU or GPU for it. The provider interface keeps it possible. |

The word channel stays and stays synchronous. The semantic channel is
derived, asynchronous and optional: its delay or failure never breaks search.
Until each step below ships, the code follows ADR-0026.

### 1. Text of HTML bundles in the word index

- `search_content` of an `html_bundle` is its pages converted to Markdown
  (`html_to_markdown`): first the entry page, then every other `.html` and
  `.htm` page and the `.md` and `.txt` files of the bundle, in listing order.
  Data files (`.csv`, `.json`) are not text. Micro-applications stay
  metadata-only.
- The text is computed on every write, by the two creation routes as well as
  `commit_new_version`, from the conversion `read_size` already does.
- Converting uploaded HTML follows the rule for untrusted files: a child
  process with a time and a memory limit (`app/child_process.py`), not a
  thread inside the row lock. All pages of a bundle go through one child, so
  hundreds of pages cost one start-up: the whole run has a budget (60 seconds),
  a page has its own limit (30 seconds, the entry page keeps the 60 seconds it
  had as a single page) and a page that fails or runs long gives no text
  without costing the others (only a child that dies loses the whole run). At
  most 16 MiB of files are read and converted; a file that does not fit is
  left out and a smaller one after it still counts, except the entry page,
  which always counts. Putting the texts together has a budget of its own
  (15 seconds), after which it keeps what it has. So does a `format=markdown`
  read of a single page (`services/html_pages.py`), with a shorter time limit:
  a page past a limit, or nested too deep, fails the read with
  `markdown_conversion_limit` instead of holding a thread of the API. At most
  `html_convert_max_parallel` conversions run at once per API process, writes
  of a page or of a whole bundle and reads alike, because every child may take
  up to its memory limit. A conversion that finds no free place in time gives
  up: a write stores no text, a read answers `markdown_conversion_busy`. A
  conversion of a whole bundle takes one place for up to a minute, so two of
  them at once make single-page reads wait for a place as long as the queue
  limit. Every
  child also returns the text its pages hide from their readers; it is no part
  of the stored text, but the advisory scan reads it under its own rule.
- The text holds no embedded image data and no hidden elements: today's
  conversion keeps an `<img>` with a `data:` URI as megabytes of base64. A
  block repeated on many pages (navigation, a footer) is kept once: a block
  is a paragraph, and the lines of a list count one by one, so a menu that
  marks the current page still counts as one menu; the entry page is kept as
  it is. No file name is added to the text, so no bundle matches "index" and
  "html" for its file names. The stored text has no file boundaries; the
  semantic chunker reads the files itself (`search_index.sources`), so a
  chunk's locator opens in the file it came from.
- What the conversion drops stays unsearchable: labels inside inline SVG and
  text that a page's scripts render. The second is decided (study #2976,
  2026-12-02): ICS runs no browser on the server and indexes only the text
  that is in the stored files, because text that a script adds is not
  guaranteed to be the same on every run (dates, random or remote data, the
  state of the page). An author who wants such text found puts it in the page
  itself or in a `.md` or `.txt` file of the bundle.
- Length: the text of a bundle is capped at `ICS_HTML_BUNDLE_TEXT_MAX_CHARS`
  (1,000,000 characters), the entry page first. In the coverage measurement 2
  of the 123 bundles are longer before repeated blocks are removed (one has
  1.03 million characters, the longest 13.5 million in 30 pages; the longest
  entry page alone has 0.95 million): a text past the cap is cut, and a word
  only on a page that is cut off does not find the bundle. Words past the 1
  MiB vector limit are not candidates (migration 0054) whatever the cap, so a
  higher cap buys little for the word channel.
- Duplicates: `content_hash` is generated from `search_content` and drives
  the "certain duplicate" suggestion. Equal converted text does not prove
  equal bundles, because scripts, data and images are outside it. Bundles
  therefore never become certain duplicates on the hash alone; they remain
  candidates by title. An empty conversion is stored as no text, so empty
  bundles do not share a hash.
- The converted text passes the advisory prompt-injection rule
  (`prompt_injection_suspect`, a warning that never blocks) that Markdown and
  document text already pass, since agents find and read it the same way.
  Text that the page hides from its readers (a `hidden` element,
  `display:none`, `visibility:hidden`) is no part of the converted text, but
  an agent that reads the page source gets it. It passes the same phrases
  under its own rule (`prompt_injection_hidden`), also a warning that never
  blocks, and stays out of the search text, the read size and the Markdown
  an agent reads.
- The Markdown of a page is kept for reads (`services/page_cache.py`, the
  pattern of ADR-0006): the bytes of a version never change, so the text is a
  function of the bytes and of the converter. The key holds the asset, the
  version, the path, a hash of the page's bytes and a fingerprint of the
  converter (the source of `html_markdown` and `html_extract`, the versions of
  beautifulsoup4, soupsieve and markdownify, the Python version), so an entry
  is never served for other bytes, another version, another asset or another
  converter, and a write that is rolled back and frees its version number for
  other bytes cannot serve its old text. The lifetime is seven days; Markdown
  above 1 MiB is served and not kept. A read stores what it converted; a write
  stores the entry page, which the default read returns, and no other page,
  because a bundle may have hundreds; the backfill of old bundles stores none.
  Redis is optional, as for rendered
  documents: a fault, a failed conversion and a page above the cap fall back to
  converting. A hit needs no conversion place, so reads of pages already
  converted do not queue behind a conversion of a whole bundle. The production
  image compiles the bytecode of the libraries, of the standard library and of
  `app/` when it is built: the container writes none (`PYTHONDONTWRITEBYTECODE`)
  and the base image ships none, so without it every conversion child spent
  seconds compiling the standard library, beautifulsoup4 and markdownify before
  it read the page.
- Existing bundles get their text from a one-off backfill that runs in
  batches and keeps `updated_at`, which would otherwise reorder lists and
  change "modified since" feeds. The same pass scans them again, since a
  bundle the JSON upload stored while its scan was skipped sits at `clean`
  unseen. An administrator's approval stays when the scan finds the same
  critical findings; a new one returns the bundle to the review queue.

### 2. Query language

ADR-0026 says "All accepted words are used". From now on:

- A short, explicit list of Polish and English function words is ignored
  unless quoted. A query of such words only matches nothing.
- A word shorter than three characters is an exact term, not a prefix (digits
  and quoted phrases as before), so abbreviations keep working.
- `match=any` requires at least two significant words, or half of them
  rounded up if that is more; a single significant word must match.

The rule is the same on all four discovery endpoints and in the browser,
which mirrors the minimum length. Prefixes are still not a stemmer and quotes
still mean exact adjacency.

### 3. Semantic channel

**Index.** `search_content` of each document is cut into chunks of about 700
tokens along headings, pages or files. Each chunk has a locator that the
existing versioned read can open: file and line range, page, or heading
anchor. Every document also gets a card chunk (title, summary, tags), so
micro-applications and documents without text are found by meaning too.
Chunks and vectors describe the current version only; earlier versions stay
readable through `?version=N` and are not indexed.

**Staying current.** ICS has no change stream to rely on, so staleness is
read from data, not from events. One state row per document stores the
indexed `version`, the existing `content_hash` (migration 0040) and a
fingerprint of the card. A periodic job compares them with the live row. OCR,
which changes text inside one version, is caught by the hash. Embeddings are
computed outside any transaction. One short transaction then replaces all
chunks and vectors of the document and writes the state, but only if version,
hash and card are still what was read; otherwise the result is dropped and
the document is picked up again. A failed attempt sets a next attempt time
with a growing delay; nothing stays failed for good. Purging a document or an
account removes state, chunks and vectors by foreign-key cascade.

**The job.** It runs in its own Arq worker (`index-worker`, own queue), the
only worker besides the backend that holds the key, and a cron starts a run
each minute. A run takes the documents that are due (no state row, a row that
differs from the live document, a row waiting for a retry that is over, a row
whose lease ran out) newest first, and works on them one at a time for up to a
few minutes. Two runs, in one container or two, meet only at the claim of a
document: a claim is an upsert of the state row with a random token and a
lease that a heartbeat renews, every later write is guarded by that token, and
the token is cleared when the claim ends, so a process that outlived its lease
finds its token gone and writes nothing. The write transaction takes the
document row first (a key-share lock: it waits for a writer of a new version
or a purge), then the state row, then the chunks, the order every other writer
of these rows uses. A writer of a new version in turn waits for this
transaction, which is short, because a lock timeout bounds how long it waits
for the state row. No connection is held while the files are read or the
provider is called, and a claim that is lost meanwhile (a manager switched the
document off, another process took it) stops the call within about 15 seconds,
so a document that is switched off is not sent on to the provider. Vectors of a chunk whose text
the document already has stored under the same profile are reused, and
identical chunk texts are embedded once, so an edit pays for the chunks that
changed and a rename or a tag change for the card only.

*Partial results.* A document that needs more than one request to the provider
(more than 16 new chunk texts) does not wait for the last request to store what
it was answered. After each request that another one follows, the vectors it
returned are written in one short transaction under the claim: the chunks they
belong to are kept in `asset_chunks` with negative ordinals, and their
vectors go to the vector table as any other. A run that ends in the middle (a
deploy restarts the worker, the run timeout, a spent budget, a provider that
fails) costs the request in hand and not the document: reuse is by text over
every stored chunk of the document under the current profile, so the next run
embeds only the texts that still have no vector. The vectors of the last
request go with the final write, so a document of one request is written once,
as before. What can still be lost is one request, at most 16 texts: the one in
hand when a run stops, or the last one when the final write is dropped because
the document changed meanwhile.

A kept row is not part of the index. Until a run finishes, the state row
does not say `ready` for the live document, so the semantic channel leaves the
document out, and the query reads ordinals from 0 only: a search sees the
complete index of a document or none of it, never a half. The final write
replaces every stored row of the document, so the kept rows of texts the
document no longer has, or of another index profile, go with it; switching a
document off, a request to index it again and a purge delete them with the
chunks. A partial write that fails (the database is down, the lock timeout)
ends the run as `write_failed` before another request is paid for.

The marker is the ordinal, and nothing else was added. A work table would hold
vectors, so `semantic-init` would have to create it beside the vector table and
keep its dimension in step, a second manual step on every installation; a
marker column would be a migration for what the ordinal already says, since a
kept text has no position in an indexed version. The vectors an installation
already has are untouched.

*Very large documents.* Production data has one bundle of about 3.8 million
tokens, half of all the text in the instance, which at the default 20,000
tokens a minute needs three to four hours and would hold the job (and the
shared budget) on one document for that long. A
limit on the tokens embedded per document (`ICS_SEMANTIC_MAX_DOCUMENT_TOKENS`,
400,000, 25 to 40 minutes at that rate: the provider asks for the tokens of 16
chunks at a time, so a minute often fits one request) keeps the card and the
chunks from the start of the document up to it; the rest is found by words only. In the
measured corpus exactly one document is over it. An edit past the limit is
free, because the chunks, and so the stored vectors, are the same.

*Pauses and failures.* A rate limit or a spent budget (`embedding_rate_limited`,
`embedding_budget_minute`, `embedding_budget_day`) pauses every run for the
wait the provider or the budget named, at least `ICS_SEMANTIC_PAUSE_SECONDS`
and at most the longest retry delay, through a Redis key every worker
honours, and gives the document back without an attempt. Any other failure
is a counted attempt with a stable code (`embedding_*`, `source_unreadable`,
`conversion_unavailable`, `write_failed`, `index_failed`) and a retry after 60 seconds doubling to 6
hours. The key refused, the gateway down or a wrong answer, three times in a
row, is a pause too: a backlog is not failed document by document. The state
row and the log carry codes, never a word of a document or of the provider.
Without the vector table (or with another dimension) a run claims nothing and
says so.

*Control.* A document's managers leave it out of the index and take it back
(`PUT /api/assets/{id}/semantic-index`, audited): the chunks and vectors go with
the switch, the document stays in the word channel, and the job never claims
it. Operators read the state with `python -m app.cli semantic-status` or
`GET /api/admin/semantic-index` (counts and codes), end the wait of failed
documents or re-embed chosen ones from scratch with `semantic-reindex`.
A document that the budget cannot embed within the run timeout, or within a
day's budget, is finished over several runs (partial results, above). The
same overview is at `GET /health/semantic-index` for monitoring inside the
network (no login, like `/health/jobs`; the example proxy configuration does
not publish it).

**Access.** Permissions, archive, trash and the hold on a document that
waits for an administrator are evaluated at query time against live rows,
with the predicate the word channel uses (`visible_assets_filter`). They are
never copied into the index. Passages follow the content rule of
[ADR-0014](0014-office-documents.md): text of a held document is not
returned to read-only roles.

**Query.** `GET /api/assets/search-mcp` gains `mode=keyword|hybrid`, default
`keyword`, which answers exactly as before (no new field). In `hybrid` mode:

- The question is embedded once. The vector is cached in the cache Redis
  (`ICS_SEMANTIC_QUERY_CACHE_SECONDS`, an hour; a key holds a digest of the
  question, never its text) and no database connection is held while the
  provider works: the request commits before it calls out.
- The nearest chunks are read by an exact scan from the documents in scope and
  reduced to the best chunk of each, so that one large bundle cannot fill the
  list. In scope is what the word channel's own predicates say
  (`services/search_scope`, evaluated against live rows: permissions, trash,
  archive, kind, project and the metadata filters) and a current index: a state
  row `ready` for the version, the text hash, the card and the profile the
  document has now, the inverse of what the job calls due. A document with a
  stale or missing index is absent from this channel only and is never cited
  from old text.
- The word channel asks for every word, whatever `match` says. `match` belongs
  to the word mode alone: a hybrid request that sends `match=any` is not
  refused but answered as with `all`, also when the word search stands in for a
  semantic channel that cannot run. Widening a question is the semantic
  channel's job, and a word channel that took any word put the documents with
  one common word of the question ahead of the one found by meaning. On the
  pilot of 4 December 2026 (161 questions over 189 documents) the right
  document was among the first three results for 42.9% of the questions when the
  word channel took any word, for 67.1% when it took every word, and for 65.2%
  with the semantic channel alone; among the first ten, 73.3%, 83.2% and 82.6%.
- Each channel offers its best `ICS_SEMANTIC_FUSION_DEPTH` (100) documents and
  they are fused by reciprocal rank: a document scores the sum of
  `1 / (60 + rank)` over the channels that returned it. Hits the word channel
  is sure of stay on top, in its own order: the document the query names (its
  exact title or its slug) and, when the query names a thing instead of asking
  about it (a quoted phrase, or at most two significant words one of which is
  an identifier: a number, or a word joined by `.`, `/`, `@` or `-`), every
  word match among the best that channel offers. A question about a number or
  a file name therefore gets no noise from the semantic channel above its word
  matches, and the first hit is the word mode's first hit. The result is the
  best of two lists, not every match: `total` counts the fused documents and
  pages are cut from them, so past the depth a page shows what the semantic
  channel found and not the remaining word matches, and a complete listing is
  the word mode's job. A document superseded for the caller is demoted as the
  word channel demotes it: what the semantic channel adds for it is halved
  (`graph_signals.SUPERSEDED_RANK_FACTOR`), so an old version does not lead its
  successor only because its text is nearer.
- A hit keeps today's shape and adds `passages`. For a document the semantic
  channel returned, that is its best chunk as an excerpt of at most 600
  characters with a locator and the version. The locator is what the versioned
  read takes (`file-mcp`: `path`, `lines` as `N-M`, `format`, `version`; or
  `page` or `anchor`): a chunk of a converted HTML page carries
  `format: "markdown"`, derived from the file's extension and not stored, and a
  single note names its file. A hit the words found keeps its snippet; a hit
  only the semantic channel found has no snippet. Passages follow the content
  rule of [ADR-0014](0014-office-documents.md): text of a held document is not
  returned to read-only roles, as with snippets.
- A hit says which channel returned it, and a passage how far it is. `found_by`
  is `words` (the word search alone), `meaning` (the semantic channel alone) or
  `both`, read from the two ranks the fusion already holds; in `off` and `error`
  every hit is `words`. A passage carries `distance`, the cosine distance of the
  chunk from the question, rounded to three places. The semantic channel
  returns the nearest documents even when none is near (a cap cuts only the far
  end, see below), and `score` holds ranks only, so these two fields are how a
  reader tells a document the words confirm from one that is only the nearest:
  a page of `meaning` hits alone is a weak answer until a passage confirms it.
  The distances of right and wrong documents overlap (the measurement below),
  so a distance is read against the other hits of the same answer, not against
  a fixed value, and within one model and dimension only, as the cap. The word
  mode's response has neither field.
- The response adds `semantic`. `ready`: the channel ran and covers every
  document in scope that is to be indexed. `partial`: it ran, but some are not
  indexed yet or any more (new, edited since, waiting for a retry, indexed under
  another profile) and are found by words only; a document a manager left out is
  not counted. `off`: it did not run (the feature is off, or there is no vector
  table of the configured dimension). `error`: the question could not be
  embedded, or the scan failed (a database error is contained in a savepoint).
  In `off` and `error` the result is the word result, as it is for every
  failure of the channel: a provider that is down, a rate limit, a spent token
  budget and an unreachable counter cost recall, never the search.
- The provider is not asked more than it can answer. A failure that holds for
  every question (the endpoint down or answering wrongly, the key refused, the
  whole account limited) is remembered in the cache Redis for 15 seconds, or for
  as long as the provider asked up to a minute, so an outage costs one slow
  request (a question waits up to 11 seconds: two tries of 5 seconds) and not one
  for every search; a question whose vector is cached is still answered. Each
  account may send 60 questions a minute that are not cached
  (`ratelimit.SEMANTIC_QUERY`): they draw from the token budget that every user
  and the indexing job share, and the general limit of 600 requests a minute
  would let one runaway agent spend all of it. Over the limit the answer is the
  word result with `semantic: error`.
- Indexing leaves room for questions: it is held to all but
  `ICS_SEMANTIC_QUERY_RESERVE_PERCENT` (10) of each token budget window, which
  questions may use.
- The distance cap, `ICS_SEMANTIC_MAX_DISTANCE`, is off by default (0): the
  channel then offers the nearest documents even when none is near, with
  passages, and `total` is not zero while any document in scope is indexed;
  fusion puts them below what both channels like. A cap holds only for the
  model, the dimension and the distance it was measured with (the distances of
  another model are on another scale), so the code ships none and an
  installation sets it for its own profile. The constant of the fusion and the
  depth are defaults, not results of a measurement. Measured on the pilot of 4
  December 2026 (161 questions with a known right document, 30 questions that
  nothing in the corpus answers, 189 documents, 5,783 chunks,
  `gemini-embedding-001` at 768 dimensions, the cosine distance of a
  document's nearest chunk):
  - The right document is at 0.20 to 0.46 (median 0.30, 95th percentile 0.38,
    99th 0.41). The nearest wrong document is as near (median 0.30, at most
    0.375), and the nearest document of a question nothing answers is at 0.27
    to 0.42 (median 0.36). The two overlap, a right document being nearer than
    that nearest document in 82% of the pairs, so no value says that an answer
    exists: a cap only cuts the far end.
  - Of the values tried, in steps of 0.01, 0.40 is the smallest that loses at
    most one right document in a hundred questions from the channel. It leaves
    out 3 of the 161 right documents, but 2 of them were beyond the channel's
    first 100 anyway, so the channel loses one (0.6%), and no question loses its
    right document from the first ten of the fused result. It empties the
    semantic list of 5 of the 30 questions that nothing answers, all of them
    general-knowledge or technology questions, and cuts the median list of such
    questions from 100 documents to 11; a question about the company or the
    product still gets its nearest documents.
  - A tighter cap costs more than it gains: 0.35 removes 15 of the 161 right
    documents from the channel (9%) and the first ten of the fused result lose
    4 questions (2.5%), for 18 empty lists out of 30; 0.30 removes about half of
    the right documents.

  The loss does not grow with the corpus (the distance of a right document
  depends on the question and the document only), but the gain shrinks: a
  larger corpus has a nearer document for more of the questions nothing
  answers. A value is therefore checked again on the index that is served
  before it is set (`docs/DEPLOY.md`), and again whenever the model or the
  dimension changes. Hybrid mode stays opt-in per request: `ics-mcp` offers it
  as the `mode` of `ics_assets_search`, and the default stays `keyword`.
- The size correction, `ICS_SEMANTIC_SIZE_PENALTY`, is off by default (0). A
  document is judged by its nearest chunk, and the best of many chunks is
  nearer to any question than the best of few, whatever the document is about.
  On the production index of 8 December 2026 (211 documents, the model and
  dimension above) the 13 documents with more than 230 chunks, 6% of the
  corpus, took 34% of the places in the first ten of the channel for the 161
  questions and 13 of the 30 first places for the questions that nothing
  answers. In a sample of 20 questions where such a document stood above the
  right one, its passage answered the question in 4 and in part in 3. On the
  pilot index the distance of a document's nearest chunk falls by 0.032 for
  every tenfold number of chunks, by 0.031 for the questions nothing answers.
  With the setting the channel orders documents by the distance plus the
  penalty times log10 of the number of chunks the document has in the index:
  nothing for one chunk, twice the penalty for a hundred. The cap and the
  `distance` of a passage stay the raw distance. Simulated on the lists read
  from production (the fusion rebuilt offline gives the served first ten for
  every question; the numbers of chunks are estimated from the sizes of the
  documents):
  - 0.010 puts the right document in the first ten of the fused result for 9
    more of the 161 questions and loses none; the large documents' share of
    those places falls from 36% to 21%, and the 8 questions that a large
    document answers keep it in the first ten.
  - 0.015 gains 12 and loses none; 0.020 gains 12 and loses 2, and 2 of the 8
    lose their large document; 0.030 is worse again.
  - Judging a document by the mean of its nearest few chunks instead of the
    nearest one was worse than no correction on the pilot (133 questions with
    the right document in the first ten, then 131 and 130).

  Like the cap, a value holds for one model and dimension only, so the code
  ships none; 0.010 is the cautious one for the profile above, and it is
  measured again on the served index after it is set.

Changing the default mode and adding the mode to the web app are separate
decisions after measurement.

*Measured* (synthetic documents of 10 chunks, 768 dimensions, PostgreSQL 18 with
pgvector 0.8 on a Raspberry Pi 4 with default settings and other work on it;
median of 15 runs, without the call to the provider): a hybrid search takes
0.32 s for a caller who sees every document and 0.28 s for one who sees 30% of
them at 10,000 chunks, and 1.4 s and 0.70 s at 50,000. The word search alone
takes 0.07 to 0.21 s on the same data. The exact scan is most of it: 0.19 and
0.10 s at 10,000 chunks, 1.0 and 0.35 s at 50,000. The vector of the question is
cast once per scan (a scalar subquery): as a bare expression over a parameter a
generic plan parses it again for every chunk, which cost 2.3 s at 10,000 chunks.

**Vectors.** `halfvec(768)` compared by cosine distance: about 1.5 KB per
chunk, stored in the row. 1,536 dimensions in full precision are 6 KB per
chunk, stored out of line and slower to scan. Exact scan to begin with. An
HNSW index is a later step for scale; filtered by permissions it needs
iterative scan, so `pgvector` 0.8 or newer. Model name, dimension and chunker
version form the index profile; a change of profile re-indexes in the
background.

### 4. `pgvector` is optional

| Option | Cost | Verdict |
|---|---|---|
| Hard requirement: a migration creates the vector table | lowest | Rejected. Every installation and every test image would need the extension before upgrading, also where semantic search is never enabled, and the dimension would be fixed in a migration although it is configuration. |
| Conditional migration: create the table if the extension is there | low | Rejected. An instance where the extension arrives after the migration never gets the table. |
| Created when the feature is enabled | 1 to 2 days more | **Chosen.** |

Ordinary migrations add the state and chunk tables, which use no vector type.
The vector table is created by an idempotent command run when the feature is
switched on, with the configured dimension (`python -m app.cli semantic-init`;
another dimension is refused until `--recreate` drops the table, and the
migration comparison leaves the table out). `CREATE EXTENSION vector` is the
database administrator's step: the application role is not expected to be a
superuser and existing migrations create trusted extensions only. Without
the extension ICS starts and works as before; with the feature enabled and
the extension missing, the command says what the administrator has to do.
The schema drift test leaves the vector table out explicitly. Test images
carry `pgvector`, so the semantic tests run everywhere.

### 5. Embedding provider and what leaves the instance

- Embeddings come from an external model behind an OpenAI-compatible
  endpoint (`POST /v1/embeddings`). ICS holds a base URL, a key and a model
  name and needs no vendor client. The first deployment calls Google's
  `gemini-embedding-001` through a LiteLLM gateway: text only, 2,048 input
  tokens, 3,072 dimensions reduced to 768 on request. Reduced vectors are not
  normalised, hence cosine distance. Documents and queries are embedded with
  the retrieval task types for documents and for queries.
- `gemini-embedding-2` was considered and not chosen now: it is multimodal,
  takes 8,192 input tokens and is the announced successor, but the gateway
  does not offer it. It takes the task as a prompt prefix instead of a
  parameter, and its vectors are not comparable with the older model's. The
  provider layer therefore exposes "document vector" and "query vector" and
  hides how a model is told which is which.
- The model cuts text over its input limit silently, so the chunker enforces
  the limit itself.
- With the feature on, the text of every chunk, every document card and every
  hybrid query goes to the gateway and on to the model provider. No user
  identity and no permissions are sent. Before enabling it, the operator
  checks the provider's terms for the plan in use and whether the gateway
  stores request content.
- Off by default: no key, no feature, no outbound call. A fresh installation
  behaves that way. A document's managers can exclude a single document: its
  chunks and vectors are deleted and it remains findable by words.
- The key is given to the backend and the indexing job only. It must not
  reach the shared environment of other workers or the child processes that
  parse uploads, which inherit their parent's environment.
- Indexing is paced by a tokens-per-minute limit and a daily budget set below
  the provider's quota, which indexing and queries share, and indexing keeps a
  share of each window free for queries. A rate-limit refusal means wait and
  retry, not a failed document. Logs carry counts and codes, never document or
  query text; enabling and disabling are audited.

### Not decided here

- Text inside the images of a bundle. With a text-only embedding model it can
  enter only as OCR text, which would extend
  [ADR-0021](0021-document-ocr.md) beyond PDF pages. That waits for the
  measurement of how much content images hold.
- Polish stemming and synonyms (option 1): after the hybrid measurement shows
  what the semantic channel does not recover.

## Reactivation trigger

- Exact scan exceeds the latency budget, or chunks pass a few hundred
  thousand: add HNSW. At 50,000 chunks a caller who sees every document waits
  1.4 s. Before HNSW, the cheaper step is to store the document's id in the
  vector table, so that the scan filters by a set of documents and needs neither
  the join to the chunks nor the sort of every chunk.
- The embedding model is withdrawn (the provider lists `gemini-embedding-001`
  for shutdown not before 2028-05-14), image embeddings are wanted, or the
  measurement favours another model: change the profile and embed everything
  again.
- The hybrid measurement still loses inflected forms or synonyms: revisit
  option 1.
- A deployment may not send text to an external model: add a local provider.

## Consequences

- ADR-0026 no longer holds in three places: bundles have content in the
  index, not every accepted word is used, and vectors are stored, though
  inside PostgreSQL and with no external cluster. Its ranking, phrase
  verification, visibility and pagination contract stand.
- The word index grows several times with bundle text: about four times on
  the measured account with entry pages alone, more with every page. Chunks
  and vectors add tens of megabytes at the measured size and several
  gigabytes at 20 thousand documents.
- The semantic channel lags by minutes and depends on a provider's quota and
  availability. The word channel does not.
- With the feature on, document text leaves the instance. That is the
  operator's choice per installation and a manager's choice per document.
- Bundles gain a `content_hash` but still never count as certain duplicates.
- A bundle whose text raises the advisory prompt-injection rule shows a
  warning it did not show before.

## Rollout and validation

Order: bundle text for new writes, then the backfill; the query language;
state and chunk tables; provider, chunker and indexing job; the hybrid query;
ICS-MCP. Every step is inert until used: without a key nothing calls out, and
`mode` defaults to `keyword`.

Tests use real PostgreSQL with `pgvector` and a stub provider with known
vectors: the document lifecycle (create, edit, edit during indexing, OCR
completion, version restore, title change, trash and restore, purge,
exclusion, profile change), two workers on one document, a provider outage
and a rate limit, and the visibility matrix of `test_visibility_parity.py`
extended to hybrid mode. A query for an exact title or identifier returns the
same first hit in both modes.

Before the default mode changes, an offline measurement on at least 120
questions with human relevance judgments compares words, vectors and hybrid
(Recall@10, nDCG@10, MRR, and the tokens an agent spends to reach 90% of the
relevant documents) and settles chunk size, dimension and fusion settings.

## References

- [ADR-0026](0026-unified-document-search.md) (amended here),
  [ADR-0014](0014-office-documents.md) (held documents),
  [ADR-0016](0016-asset-relation-graph.md) (expected scale),
  [ADR-0021](0021-document-ocr.md) (OCR and its worker).
- `backend/app/services/search_scope.py`, `backend/app/services/search_fusion.py`,
  `backend/app/services/search_index/query.py`,
  `backend/app/routes/mcp_assets/search_hybrid.py`.
- `backend/app/search.py`, `backend/app/html_markdown.py`,
  `backend/app/services/read_size.py`,
  `backend/app/services/asset_versions.py`,
  `backend/app/services/document_search.py`,
  `backend/app/services/duplicate_suggestions.py`,
  `backend/app/bundle_scan/prompt_injection.py`,
  `backend/app/child_process.py`, migrations 0040, 0044 and 0054.
- [pgvector](https://github.com/pgvector/pgvector): `halfvec`, HNSW and
  iterative index scans.
- [Gemini API embeddings](https://ai.google.dev/gemini-api/docs/embeddings).
- [PostgreSQL 19 release notes](https://www.postgresql.org/docs/19/release-19.html):
  Polish Snowball stemmer.
