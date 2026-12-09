# Deploying ICS

This guide describes the reference production setup: one Linux host running
Docker Compose, PostgreSQL installed on the host, and a reverse proxy in a
separate Compose stack that terminates TLS. Other layouts work too (managed
PostgreSQL, S3 storage, a different proxy); the settings involved are listed
in [`.env.example`](https://github.com/inprojectspl/ics/blob/main/.env.example).

You build the backend and frontend images, push them to a container registry
and start the stack with the production Compose overlay ([step 4](#step-4-first-deployment)).
A CI pipeline can run the same commands on every push to `main`.

## Prerequisites on the target host

- Linux with at least 2 GiB RAM and 20 GiB disk.
- Docker Engine with the Compose v2 plugin.
- **PostgreSQL 18** installed on the host (see [step 2](#step-2-postgresql)),
  or a database elsewhere reachable through `ICS_DATABASE_URL`.
- **A reverse proxy** (for example nginx in its own Compose stack):
  - a Docker network named by `ICS_EDGE_NETWORK` (default `edge`) exists and
    the proxy container is attached to it;
  - the `ics_static` volume exists and is mounted into the proxy, read-only,
    at the web root (for nginx `/usr/share/nginx/html:ro`);
  - two host names point at it: the main app (`ics.example.com`) and the
    isolated HTML bundle origin (`html-ics.example.com`), both with TLS.
  [`docs/deploy/nginx.example.conf`](./deploy/nginx.example.conf) is a working
  server configuration; copy it to the proxy stack (for example
  `/etc/nginx/conf.d/ics.conf`) and replace the host names.

## Step 1: shared resources

Once, by hand, on the host:

```bash
docker volume create ics_static
docker network create edge   # or reuse the proxy's network and set ICS_EDGE_NETWORK=<name>
```

## Step 2: PostgreSQL

Once, as root on the host.

### Create the role and the database

```bash
sudo -u postgres psql
```

In psql (use the same password you will put into `ICS_PG_PASSWORD`):

```sql
CREATE ROLE ics WITH LOGIN PASSWORD '<password>';
CREATE DATABASE ics OWNER ics;
\q
```

### pgvector (optional, for search by meaning)

Search by meaning (ADR-0036) keeps its vectors in the
[pgvector](https://github.com/pgvector/pgvector) extension, version 0.8 or
newer. ICS starts and works without it; the extension is needed only where
that search is switched on. Creating it takes a superuser, so the `ics` role
cannot do it and no migration does. As root on the host, with the package from
the PostgreSQL APT repository:

```bash
sudo apt install postgresql-18-pgvector
sudo -u postgres psql -d ics -c 'CREATE EXTENSION IF NOT EXISTS vector'
```

Order: the host first, then the deployment that switches the feature on. The
`ics` role then creates its own tables and indexes with the vector types;
`backend/tests/test_pg_image.py` covers exactly this split of roles.

### Accept connections from the Docker bridge

The backend reaches the host through `host.docker.internal`.

`/etc/postgresql/18/main/postgresql.conf`:

```
listen_addresses = '*'
```

`/etc/postgresql/18/main/pg_hba.conf` (add before the `# IPv4 local
connections` section):

```
host    ics    ics    172.16.0.0/12    scram-sha-256
```

Restart and check:

```bash
sudo systemctl restart postgresql

# From the host, over TCP (tests listen_addresses):
psql -h 127.0.0.1 -U ics -d ics

# From a container on the Docker bridge:
docker run --rm --add-host=host.docker.internal:host-gateway postgres:18.3-alpine \
  psql -h host.docker.internal -U ics -d ics -c '\conninfo'
```

Make sure a firewall keeps port 5432 closed to the outside.

## Step 3: configuration

Copy [`.env.example`](https://github.com/inprojectspl/ics/blob/main/.env.example) and fill it in. At minimum:

| Variable | Value |
|---|---|
| `ICS_SECRET_KEY` | `openssl rand -hex 32` |
| `ICS_PG_PASSWORD` | the password from step 2 (`openssl rand -hex 24`: it goes into the database URL unescaped, so no `/`, `+`, `@` or `:`) |
| `ICS_BASE_URL` | `https://ics.example.com` |
| `ICS_HTML_VIEWER_BASE` | `https://html-ics.example.com` (must differ from `ICS_BASE_URL`) |
| `ICS_CORS_ORIGINS` | `https://ics.example.com` |
| `ICS_ALLOWED_DOMAINS` | your organisation's e-mail domains, CSV |
| `ICS_BOOTSTRAP_ADMIN_EMAIL` / `ICS_BOOTSTRAP_ADMIN_PASSWORD` | the first administrator |
| `ICS_EDGE_NETWORK` | the proxy network from step 1 |
| `ICS_FORWARDED_ALLOW_IPS` | optional: the proxy's network (`docker network inspect <edge>`); the default trusts every private range |
| `ICS_SMTP_*` | your mail relay |
| `ICS_SYNC_IMAGE` | an `ics-sync` image, if you use GitLab bindings (see the [README](https://github.com/inprojectspl/ics/blob/main/README.md#gitlab-repository-bindings)) |

Never commit the filled-in `.env`. When a CI pipeline deploys, keep the
secrets (`ICS_SECRET_KEY`, `ICS_PG_PASSWORD`, `ICS_GOOGLE_OIDC_CLIENT_SECRET`,
`ICS_OAUTH_PRIVATE_KEY_PEM`) in its secret store and pass them only to the
deploy job.

## Step 4: first deployment

Build the images and push them to your registry:

```bash
export ICS_IMAGE_REGISTRY=registry.example.com/ics   # where the images live
export IMAGE_TAG=$(git rev-parse --short HEAD)       # default: latest
docker build --target prod -t $ICS_IMAGE_REGISTRY/backend:$IMAGE_TAG backend
docker build --target prod -t $ICS_IMAGE_REGISTRY/frontend:$IMAGE_TAG frontend
docker push $ICS_IMAGE_REGISTRY/backend:$IMAGE_TAG
docker push $ICS_IMAGE_REGISTRY/frontend:$IMAGE_TAG
```

Then start the stack on the host, next to the filled-in `.env`:

```bash
docker compose -p ics -f compose.yaml -f compose.prod.yaml up -d --pull always
```

The host does not need the repository: `docker compose -f compose.yaml -f
compose.prod.yaml config` renders one self-contained file that you can copy
there (or stream over SSH) and start with `docker compose -p ics -f - up -d`.

Then check on the host:

```bash
docker compose -p ics ps
# backend:    Up (healthy)
# arq-worker: Up
# index-worker: Up
# ocr-worker: Up
# redis:      Up (healthy)
# redis-cache: Up
# frontend:   Exited (0)   <- one-shot copier, expected

# Static files in the volume:
docker run --rm -v ics_static:/static alpine ls /static
# index.html, assets/, ...

# Backend health through the proxy:
curl -fsS https://ics.example.com/healthz
```

Sign in as the bootstrap administrator. Afterwards change the password in the
app and remove `ICS_BOOTSTRAP_ADMIN_PASSWORD` from the configuration.

## Step 5: Google sign-in (optional)

1. In the Google Cloud Console, open *APIs & Services, Credentials* and
   create an *OAuth 2.0 Client ID* of type *Web application*.
2. Authorised redirect URI: `https://ics.example.com/api/auth/google/callback`
   (that is, `{ICS_BASE_URL}/api/auth/google/callback`).
3. Set `ICS_GOOGLE_OIDC_CLIENT_ID` and `ICS_GOOGLE_OIDC_CLIENT_SECRET`
   (`ICS_GOOGLE_OIDC_REDIRECT_URI` only when the redirect differs from the
   one above).
4. Recreate the backend, for example
   `docker compose -p ics -f compose.yaml -f compose.prod.yaml up -d --force-recreate backend`.
5. The login screen now shows the Google button. Only addresses in
   `ICS_ALLOWED_DOMAINS` can sign in.

## Step 5a: Google Sheets links of micro-applications (optional)

Apps can sync their collections with the tabs of a Google spreadsheet
([ADR-0031](decisions/0031-google-sheets-links.md),
[ADR-0033](decisions/0033-google-sheets-file-links.md); what users get is in
the [Google Sheets guide](guide/google-sheets.md)). It needs its own OAuth
client, since it asks for the Sheets scope and keeps a refresh token:

1. In the Google Cloud project, enable the *Google Sheets API*.
2. Create an *OAuth 2.0 Client ID* of type *Web application* with the
   redirect URI `{ICS_BASE_URL}/api/integrations/google/callback`. On the
   consent screen add the scope `.../auth/spreadsheets` (a sensitive scope:
   an *Internal* app of a Workspace organisation needs no Google review).
3. Set `ICS_GOOGLE_SHEETS_CLIENT_ID` and `ICS_GOOGLE_SHEETS_CLIENT_SECRET`
   and recreate the backend. `ICS_GOOGLE_SHEETS_REDIRECT_URI` overrides the
   redirect URI when the public address differs.

Refresh tokens are encrypted with a key derived from `ICS_SECRET_KEY`;
rotating that key disconnects every Google account.

A sync handles at most the app owner's `sheet_max_rows` rows, all linked tabs
of the file together (5000 by default, changed in the admin user settings),
capped for everyone by
`ICS_GOOGLE_SHEETS_MAX_ROWS` (50000): a preview is stored in one row and the
runtime holds the records in memory.

Links with automatic sync are run by `sheets-worker`, an arq worker on its own
queue (`ICS_GOOGLE_SHEETS_QUEUE_NAME`, `arq:sheets`; `ICS_GOOGLE_SHEETS_MAX_JOBS`
at once, 4), so syncs never delay publications or notifications. It follows
the apps' activity from the broker's reports (ADR-0032) and asks the broker
and Google nothing for an app nobody uses: a change in the app syncs at once,
the sheet is read every `ICS_GOOGLE_SHEETS_ACTIVE_POLL_SECONDS` (30) while
someone has the app open and every `ICS_GOOGLE_SHEETS_POLL_SECONDS` (120)
while it is only awake; a sleeping app does not sync and syncs when it wakes
up. A read of the file is three Sheets API requests on the owner's account,
however many tabs are linked: the tab list, the header rows, the linked
columns (Google's default quota: 300 a minute per project, 60 per user). A
run that finds nothing to do writes nothing.

## Step 6: MCP clients (optional)

Set `ICS_OAUTH_PRIVATE_KEY_PEM` (or `ICS_OAUTH_PRIVATE_KEY_PEM_PATH`; generate
with `openssl genrsa -out priv.pem 2048`) and `ICS_MCP_RESOURCE_URI`.
Set `ICS_OAUTH_ISSUER` to the externally reachable ICS origin (for example
`https://ics.example.com`) and use the same MCP resource URI in ICS and `ics-mcp`.
The reverse proxy must forward `/api/` and these exact root paths to the backend:

- `/.well-known/oauth-protected-resource`
- `/.well-known/oauth-authorization-server`
- `/.well-known/openid-configuration`

The example nginx config (`docs/deploy/nginx.example.conf`) includes all three.
After updating the backend, update and reload the edge config too. Check that each
path returns JSON, not the SPA's HTML with a misleading `200` status. The older
discovery URLs under `/api/auth/oauth/.well-known/` remain available.

An MCP connection can start without an existing ICS session. Sign in with Google
or a password, then return to the original OAuth consent request. Google sign-in
uses the callback from Step 5; a ChatGPT callback belongs to the MCP OAuth client,
not the Google Cloud client. ICS supports dynamic client registration, so the
connector can register its own callback without changing the built-in Claude client.
Test both a fresh browser session and a previously signed-in session before rollout.

## Step 7: notifications

Design: `docs/decisions/0023-notifications.md`. In-app notifications work
without configuration; the rest needs:

- **Browser notifications (Web Push).** Generate a key pair once and put it
  in `.env`; changing it later invalidates every registered device.

  ```bash
  docker compose run --rm backend python -m app.cli vapid-keygen
  # ICS_VAPID_PRIVATE_KEY=...   ICS_VAPID_SUBJECT=mailto:ops@example.com
  ```

  The worker contacts the push services of the browsers
  (`fcm.googleapis.com`, `updates.push.services.mozilla.com`,
  `web.push.apple.com`, `*.notify.windows.com`) over HTTPS; allow that egress.
- **E-mail.** The worker sends the notification e-mails, so it needs the
  same `ICS_SMTP_*` as the backend (already passed in `compose.yaml`).
- **Proxy.** The live stream `/api/notifications/stream` must not be
  buffered and needs a long read timeout; `/sw.js` and
  `/manifest.webmanifest` must not be cached. The example nginx config has
  all three locations; with your own proxy, copy them.
- **Redis.** Inboxes are kept in Redis (about 50 KB per active user at most).
  The production limit is 512 MB. To keep inboxes, sessions and queued jobs
  across a Redis restart, enable AOF on the running instance first, then
  make it permanent; turning `appendonly` on only in the command line of an
  instance that has an RDB snapshot but no AOF starts it empty:

  ```bash
  docker compose exec redis redis-cli CONFIG SET appendonly yes
  # wait until `INFO persistence` shows aof_rewrite_in_progress:0, then add
  # `--appendonly yes` to the redis command in your compose override
  ```

  Rendered Markdown, and the Markdown that agents read from converted HTML
  pages (`pmd:` keys, ADR-0036), go to the separate `redis-cache` service,
  capped at `ICS_RENDER_CACHE_MAXMEMORY` (128mb) with LRU eviction and no
  persistence, so a full cache drops old entries instead of taking the main
  Redis's memory; a dropped page is converted again at its next read.

## Step 8: semantic search (optional)

Design: `docs/decisions/0036-hybrid-document-search.md`. Semantic search finds
documents by meaning as well as by words. A fresh installation has it off and
an existing one is unchanged: with no key there is no feature and no outbound
call. Switch it on with `ICS_SEMANTIC_ENABLED=1` once the endpoint, the model
and the key are set. This step covers the embedding provider and the indexing
job; the query mode comes with its own step.

- **What leaves the instance.** With the feature on, the text of every indexed
  chunk, every document card and every hybrid query goes to the endpoint in
  `ICS_SEMANTIC_BASE_URL` and on to its model provider. No user identity and no
  permissions are sent. Before enabling it, check the provider's terms for the
  plan in use and whether a gateway in front of it stores request content.
- **Endpoint.** Any server that speaks the OpenAI embeddings protocol: ICS
  posts to `{ICS_SEMANTIC_BASE_URL}/embeddings` with `Authorization: Bearer
  <key>`, so give the base URL the way an OpenAI SDK takes it (usually ending
  in `/v1`). `backend` and `index-worker` both reach it, over outbound HTTPS or,
  for a gateway that runs as a container in the proxy's network
  (`ICS_EDGE_NETWORK`), by its service name, for example
  `http://litellm:4000/v1`. Both services are attached to that network, and
  Docker resolves a service name only for containers in the same network:
  anywhere else the lookup falls through to the host's DNS, where a `search`
  domain can turn the bare name into a public address with the port closed.
  After a deploy, `docker compose -p ics exec index-worker getent ahosts litellm`
  must print the same address as the same command in `backend`.
  `ICS_SEMANTIC_MODEL` is the model name that server expects and `ICS_SEMANTIC_DIMENSIONS` (768) is
  the vector length ICS asks for; changing either re-indexes every document.
  Keep `ICS_SEMANTIC_TASK_TYPES` on for models that take a document-or-query
  hint (Gemini embeddings behind a LiteLLM gateway do) and set it to 0 for a
  server that rejects request fields it does not know.
- **The key.** Create a key for ICS alone, with its own budget and rate limits
  on the gateway, and keep it with the other secrets of step 3 as
  `ICS_SEMANTIC_API_KEY`. `compose.yaml` passes the `ICS_SEMANTIC_*` block to
  the `backend` and `index-worker` services only. The other workers copy
  `arq-worker`'s environment, so never add the key to a block they share. ICS also withholds every `ICS_*`
  variable from the child processes that parse uploads, so the key (and the
  database password) stays out of their environment. That is hygiene, not a
  sandbox: a child running as the same user could still read its parent's
  environment through `/proc`.
- **Budget.** `ICS_SEMANTIC_TOKENS_PER_MINUTE` (20000) and
  `ICS_SEMANTIC_DAILY_TOKENS` (0, no cap) limit what indexing and queries
  spend together, counted with the token estimate ICS reports to agents (about
  4 characters per token, 2.7 for Polish). Set them below the provider's
  quota, which other applications may share (Google, for one, counts quota per
  project, not per key). Indexing waits out a spent per-minute budget (up to
  five minutes per request) and stops at a spent daily budget; a query does
  not wait, so a search returns its word results at once. Indexing is held to
  all but `ICS_SEMANTIC_QUERY_RESERVE_PERCENT` (10) of each window, which only
  questions may use, so they are not refused while the first run is going.
  A request that fails without the provider doing any work gives its tokens
  back. The counters live
  in Redis in fixed windows, so a burst across a boundary can pass up to twice
  the limit, and a request larger than a whole window goes through alone.
- **Requests and retries.** Texts go out 16 per request. Indexing gives a
  request 30 seconds and retries a rate limit (429), a server error or a
  timeout up to three times with a growing pause that follows `Retry-After`
  up to 30 seconds. A query gives a request 5 seconds and tries twice. Logs
  carry counts and codes, never document or query text and never the key.
- **The vector table.** The vectors live in `chunk_embeddings`, which no
  migration makes: `pgvector` is optional, so an installation without it
  migrates and runs as before. Before switching the feature on, a database
  administrator creates the extension once, as a superuser, in the ICS
  database (pgvector 0.8 or newer): `CREATE EXTENSION vector;`. The application
  role is not expected to be able to. Then run `python -m app.cli
  semantic-init` in the `backend` container. It makes the table with
  `ICS_SEMANTIC_DIMENSIONS` dimensions, can be run again at any time, and
  without the extension says what the administrator has to do. A new dimension
  is refused until `--recreate` drops the table. A table that is made again
  holds no vectors, so the command also forgets the chunks that pointed at them
  and every document that is not switched off is embedded again by the index
  job (it prints how many). The table is left out of the migration comparison, so
  `alembic check` and an autogenerated revision never touch it.
- **The indexing job.** `index-worker` is an Arq worker on its own queue
  (`ICS_SEMANTIC_QUEUE_NAME`, `ics:semantic`), the second service that holds
  the key; it is idle while the feature is off, and the production overlay
  limits it to 1 GB: it converts the pages of HTML bundles as the backend does
  at a write. A run starts every minute. There is
  no change stream: the job reads from data what needs work, comparing the
  state row of each document (indexed version, hash of the text, fingerprint of
  the card, model, dimension, chunker version) with the live document, so an
  edit, a rename, a restored version, finished OCR or a new model all show up
  by themselves. A document that has changed re-embeds only the chunks whose
  text changed: a rename pays for the card alone. Embedding happens outside any
  database transaction and never while a connection is held, then one short
  transaction replaces the chunks, the vectors and the state together; if the
  document changed meanwhile the result is dropped and the document is taken
  again. A document is claimed with a lease of `ICS_SEMANTIC_LEASE_SECONDS` that
  the job renews while it works, so a stopped worker frees its documents by
  itself and two workers never write the same one. A run works for up to
  `ICS_SEMANTIC_SWEEP_SECONDS` (240) and then ends after the document in hand.
  A rate limit (429) or a spent budget pauses the whole job for the wait the
  provider asked for, at least `ICS_SEMANTIC_PAUSE_SECONDS` (120), and costs the
  document no attempt. Any other failure is retried after
  `ICS_SEMANTIC_RETRY_BASE_SECONDS` (60), doubling per failure up to
  `ICS_SEMANTIC_RETRY_MAX_SECONDS` (6 hours); nothing stays failed for good, and
  after a few failures in a row that blame the provider (the key refused, the
  gateway down) the job pauses instead of failing the whole backlog. When a
  manager switches a document off or another process takes it, the job notices
  within about 15 seconds and stops sending its text to the provider. A bundle
  whose page converter could not run at all (no free conversion place, killed or
  died: no memory, say) is failed with the code `conversion_unavailable` and
  tried again later, never stored as a bundle with no pages; a page that cannot
  be converted by itself is left out as it is at a write. Logs carry counts and
  codes only (with `ICS_DEBUG=1` SQLAlchemy echoes the parameters of its queries,
  chunk text included, so keep it 0 in production).
- **Very large documents.** At 20000 tokens a minute a document of millions of
  tokens (one real bundle has about 3.8 million) takes hours to embed, which
  would hold the job on it. `ICS_SEMANTIC_MAX_DOCUMENT_TOKENS` (400000, 25 to
  40 minutes at that rate: the provider asks for the tokens of 16 chunks at a
  time, so a minute often fits one request) therefore limits what is embedded
  of one document:
  its card, then its chunks in order up to that many tokens. The rest is not
  searched by meaning, the word search still has all of it, and the log names
  the document (`semantic_index.truncated`, with the counts). A run that stops
  in the middle of a document (Arq ends it after
  `ICS_SEMANTIC_RUN_TIMEOUT_SECONDS`, 7200; a deploy restarts the worker; the
  budget of the minute or of the day is spent) loses the one request it was
  waiting for, at most 16 chunks: the vectors of the requests answered before
  are stored, and the next run embeds the rest. A document that costs more than
  `ICS_SEMANTIC_DAILY_TOKENS` is therefore finished over several days. Raising the limit later does not re-embed the
  documents that were cut: run `semantic-reindex --asset <id>` for them. An edit
  past the limit costs nothing: the chunks are the same, so their stored
  vectors are reused.
- **Seeing it, and nudging it.** `python -m app.cli semantic-status` in any
  ICS container prints, as JSON, the documents per state (`ready`, `pending`,
  `running`, `failed`, `disabled`), how many are due, the codes the failed ones
  failed with, whether the job is paused and why, and whether the vector table
  fits the configuration (`vector_table`: `ok`, `vector_table_missing` or
  `vector_table_dimension`; the job claims nothing until it is `ok`). Admins
  get the same at `GET /api/admin/semantic-index`, and monitoring inside the
  network at `GET /health/semantic-index`, which needs no login like
  `/health/jobs` and must stay off the public proxy (the example nginx
  configuration publishes `/healthz` and `/readyz` only; a test pins that); it
  scans the documents, so the answer is kept for 10 seconds. The report also
  says when the job last ran (`last_run`): a worker that died looks idle
  otherwise. `semantic-reindex --failed`
  ends the wait of every failed document after you fixed its cause;
  `--asset <id>` and `--all` drop what is stored for those documents and embed
  them again from scratch.
- **Leaving a document out.** The people who manage a document (its owner, the
  owner of its project, an administrator) can switch it out of the index with
  `PUT /api/assets/{id}/semantic-index` and `{"enabled": false}`. Its chunks and
  vectors are deleted, nothing more of it goes to the provider, the word search
  is unchanged, and the change is audited. `{"enabled": true}` takes it back.

- **Searching by meaning.** `GET /api/assets/search-mcp?mode=hybrid` (the
  default, `keyword`, is the word search and answers as before) embeds the
  question once, reads the nearest chunks of the documents the caller may see
  whose index is current, and fuses them with the word results. The word
  search of this mode asks for every word: `match` belongs to the default mode,
  and `match=any` sent with `mode=hybrid` is answered as `all`. Each channel
  offers `ICS_SEMANTIC_FUSION_DEPTH` (100) documents, so `total` counts at most
  twice that many (so past that depth a page shows what the semantic channel
  found, not the remaining word matches) and a complete listing is the word
  mode's job. A document superseded for the caller is demoted as in the word
  search. A hit gains
  `passages` (an excerpt of 600 characters with its locator and version) and the
  page `semantic`: `ready`, `partial` (some documents in scope are not indexed
  yet or any more, and are found by words only), `off` (not enabled, or no
  vector table of the configured dimension) or `error` (the question could not
  be embedded, or the scan failed). Whatever goes wrong in the semantic channel,
  a provider that is down, a rate limit, a spent budget, an unreachable counter,
  the result is the word result, so it costs recall and never the search. A
  failure that holds for every question is remembered for 15 seconds (up to a
  minute when the provider says how long), so an outage costs one slow request
  (up to 11 seconds) and not every search; the cache Redis holds that memory too,
  and turning the vector cache off does not turn it off. An account may send 60
  questions a minute that are not cached; more get the word result. The vector
  of a question is cached for
  `ICS_SEMANTIC_QUERY_CACHE_SECONDS` (3600; 0 turns the cache off); the key holds
  a digest, never the question. `ICS_SEMANTIC_MAX_DISTANCE` (0, no cap) drops
  chunks farther than that cosine distance; without it a question with no good
  match still gets its nearest documents, with passages. A value holds only for
  the model, the dimension and the distance it was measured with, because
  another model's distances are on another scale. For `gemini-embedding-001` at
  768 dimensions (cosine), measured on 161 questions over 189 documents, 0.40 is
  the smallest cap, of the values tried in steps of 0.01, that loses at most one
  right document in a hundred questions from the semantic channel: no question
  loses its right document from the first ten of the fused result, and the
  semantic list of the questions that are far from everything (5 of 30 that the
  corpus does not answer) is empty, so such a question gets the word result
  alone. The others still get their nearest documents, since the distances of a
  right document (0.20 to 0.46) and of the nearest document of a question
  nothing answers (0.27 to 0.42) overlap, and a cap of 0.35 or less loses
  right documents (15 of 161 at 0.35). Check the value on the index you serve
  before you set it (the gain shrinks as the corpus grows), and again whenever
  the model or the dimension changes; the figures are in ADR-0036.
  `ICS_SEMANTIC_SIZE_PENALTY` (0, off) corrects the order of the semantic list
  for the size of a document: a document with hundreds of chunks is likelier to
  have one near any question, so it comes first more often than its text earns.
  With a value above 0 the list is ordered by the distance plus the value times
  log10 of the document's number of chunks; the cap above and the `distance` in
  the answer stay the raw distance. For `gemini-embedding-001` at 768 dimensions
  0.010 is the cautious value (in a simulation on 161 questions it gained 9
  right documents in the first ten and lost none; 0.020 began to lose), and like
  the cap it holds for one model and dimension only (ADR-0036). The scan is
  exact, and its time is proportional to
  the chunks of the documents the caller may see. **Measured** on synthetic
  documents of 10 chunks, 768 dimensions, PostgreSQL 18 with pgvector 0.8 on a
  Raspberry Pi 4 (4 cores, 4 GB, default database settings, other work running
  on it), without the call to the provider, which adds the time of the gateway
  on a cache miss. In the median a hybrid search takes 0.32 s for a caller who
  sees every document and 0.28 s for one who sees 30% of them at 10,000 chunks, and
  1.4 s and 0.70 s at 50,000; the word search alone takes 0.07 to 0.21 s on the
  same data. The scan is most of it (0.19 and 0.10 s at 10,000 chunks, 1.0 and
  0.35 s at 50,000); the rest is the word channel, the count that tells `ready`
  from `partial`, and the page.
  Beyond a few hundred thousand chunks add an HNSW index (ADR-0036).
  The `search_request` log line of a hybrid search carries `mode` and `semantic`.

## Micro-applications (optional)

Small apps with their own data (`micro_application` assets), run by a shared
broker and two runner supervisors from the `microapp-runtime` image. Every
app gets its own origin `https://<name>.<suffix>`, `name` being 8 random
characters reserved for that app for good (the long
`https://a-<asset id hex>-prod.<suffix>` of earlier releases keeps working). Off unless
`compose.microapps.yaml` is part of the deployment (`ICS_MICROAPPS_ENABLED`
defaults to false). A lighter ICS leaves the overlay out and needs none of
this section: no broker or runners, no `ics_apps` database, no second domain;
the micro-application API, an app's version history and app links answer
`microapps_disabled`, publications wait, and the UI shows no micro-application
settings. Existing app assets stay listed (title and summary); opening one
says that micro-applications are off.

### A domain of their own

Apps run code that people and agents write, so they live on a separate
registrable domain, not under the ICS domain: `example.net` for an ICS on
`ics.example.com`. Under the ICS domain an app would be the same site as
ICS: its script could set cookies for ICS hosts, and same-site requests to
ICS would carry the visitor's cookies. GitHub and Google keep user content
on separate domains for the same reason. `ICS_MICROAPPS_APP_HOST_SUFFIX` is
that domain; an app host is one label under it (`k7m2q9x4.example.net`, or
the long `a-<32 hex>-prod.example.net`).

### DNS and certificates with Cloudflare

The simplest setup, and no certbot with a DNS challenge:

1. Add the apps domain as a zone in Cloudflare (the Free plan is enough).
2. DNS: a proxied (orange cloud) record `*` to the address of the proxy.
3. Browser certificate: Universal SSL for `*.example.net`, issued and
   renewed by Cloudflare. It covers one level, which is all an app host has.
4. Origin certificate for nginx: a Cloudflare Origin CA certificate for
   `*.example.net` (made once in the dashboard, valid up to 15 years);
   SSL/TLS mode **Full (strict)**.
5. Optional: Authenticated Origin Pulls, so the apps server block accepts
   only Cloudflare (`ssl_verify_client`), and `real_ip_header
   CF-Connecting-IP` for real client addresses in the logs (both in the
   nginx example).

In the zone, turn off what rewrites pages: Rocket Loader, Email Obfuscation
and automatic Web Analytics injection (the apps' CSP allows only their own
scripts), and keep bot challenges off for it (an API call would get a
challenge page instead of JSON). Apps send `no-store` for HTML and API
answers and `private` for their files, so Cloudflare caches none of them;
do not add a "cache everything" rule. Cloudflare terminates TLS and sees
the apps' traffic: check that this fits your data policy.

Without Cloudflare: a wildcard DNS record and a wildcard certificate for
`*.example.net` from any CA (Let's Encrypt needs a DNS-01 challenge for a
wildcard).

### Proxy

Add the apps server blocks and the `ics_broker`
upstream from [`deploy/nginx.example.conf`](deploy/nginx.example.conf), and
check the two changes in the main `ics.example.com` block:

- `location ^~ /api/internal/ { return 404; }`: the broker's API to ICS must
  stay on the private network;
- `proxy_set_header X-ICS-Service-Token "";` in `/api/`: a client must not be
  able to send the broker's credential.

The broker sees the app from the `Host` header, so pass it unchanged. The
broker's admin port 8081 is never routed. `nginx -t && nginx -s reload`.

A short app host (`k7m2q9x4.example.net`) the broker has not seen yet costs
one internal lookup in ICS; known names are cached and unknown ones answer
404. The broker sets no budget for these lookups (a shared one would let
made-up names lock real visitors out), so limit requests per client on the
apps server block, with the real client address when behind Cloudflare:

```nginx
# http {}
limit_req_zone $binary_remote_addr zone=microapps:10m rate=50r/s;
# the apps server block on 8443
limit_req zone=microapps burst=100 nodelay;
```

Raise the rate when many people reach the apps from one address (an office
behind NAT).

Open app pages keep one WebSocket each at `/__ics/realtime` on their app
origin (live change signals and the apps' own channels, ADR-0032). The apps
server block must pass the upgrade: `proxy_http_version 1.1`, the `Upgrade`
and `Connection` headers (the `$connection_upgrade` map) and a read timeout
longer than the broker's 30-second ping, as in the example's
`location = /__ics/realtime`. Behind Cloudflare, WebSockets are on by default
(Network settings). Without the upgrade apps still work; pages just do not
hear about changes until they reload. A socket opens only from the app's own
origin with its session cookie, and counts against the same per-person
request budget as one request.

The broker limits the sockets in its environment (defaults in
`compose.microapps.yaml`); apps may ask for less in their manifest:

| Variable | Default | Meaning |
|---|---|---|
| `ICS_MICROAPPS_RT_MAX_MESSAGE_BYTES` | `131072` | largest frame a page may send; an app's channels default to 64 KiB under it |
| `ICS_MICROAPPS_RT_MESSAGES_PER_SECOND` | `30` | frames one socket may send a second (burst twice that) |
| `ICS_MICROAPPS_RT_MAX_SOCKETS_PER_APP` | `2000` | open sockets of one app on one broker |
| `ICS_MICROAPPS_RT_MAX_SOCKETS_PER_PERSON` | `20` | open sockets of one person in one app on one broker |
| `ICS_MICROAPPS_RT_MAX_SUBSCRIPTIONS` | `50` | channels and watched collections of one socket |

Several broker processes share rooms, presence and change signals through
`ICS_MICROAPPS_REDIS_URL`; with one broker Redis is optional.

### PostgreSQL

Apps keep their data in a separate database, `ics_apps`, one schema and one
runtime role per app. ICS creates them through a provisioner role that can
create roles but owns nothing in the ICS database. As `postgres` on the host:

```sql
CREATE ROLE ics_apps_provisioner LOGIN CREATEROLE PASSWORD '<ICS_APPS_PROVISIONER_PASSWORD>';
-- Ends the sessions of an app's runtime role before dropping it, when the app
-- is deleted for good (its owner or the asset row removed; the trash keeps it).
GRANT pg_signal_backend TO ics_apps_provisioner;
CREATE DATABASE ics_apps OWNER ics_apps_provisioner TEMPLATE template0;
REVOKE ALL ON DATABASE ics_apps FROM PUBLIC;
\c ics_apps
REVOKE ALL ON SCHEMA public FROM PUBLIC;
ALTER SCHEMA public OWNER TO ics_apps_provisioner;
```

`pg_hba.conf`, above the line for `ics` (order matters: the `reject` keeps
app roles out of every other database):

```
host    ics_apps    /^ma_[0-9a-f]{32}(_pv)?_run$    172.16.0.0/12    scram-sha-256
host    all         /^ma_                           all              reject
host    ics_apps    ics_apps_provisioner            172.16.0.0/12    scram-sha-256
```

Optionally, a read-only login for database tools (DBeast, DBeaver, psql)
and reports. ICS grants it `SELECT` on every app's tables, also on tables
later releases add, and the publication check fails if it can write:

```sql
CREATE ROLE ics_apps_reader LOGIN NOINHERIT PASSWORD '<password>';
GRANT CONNECT ON DATABASE ics_apps TO ics_apps_reader;
```

```
host    ics_apps    ics_apps_reader    <your admin network>    scram-sha-256
```

Set `ICS_MICROAPPS_READER_ROLE=ics_apps_reader` and, once, for apps that
already exist: `docker compose exec backend python -m app.cli
microapps-grant-reader`. The role sees every record of every app,
regardless of the apps' roles and row scopes: give it to administrators
only.

`max_connections` must leave room for the broker's pool
(`ICS_MICROAPPS_DB_MAX_CONNECTIONS`, default 24) on top of ICS. Reload
(`sudo systemctl reload postgresql`) and include `ics_apps` in the backups.

### Image

Build `microapp-runtime/` and push it next to the backend image, with the
same tag:

```bash
docker build -t "$ICS_IMAGE_REGISTRY/microapp-runtime:$IMAGE_TAG" microapp-runtime
docker push "$ICS_IMAGE_REGISTRY/microapp-runtime:$IMAGE_TAG"
```

### Configuration

In `.env` (see `.env.example`):

| Variable | Value |
|---|---|
| `ICS_MICROAPPS_APP_HOST_SUFFIX` | the apps domain, e.g. `example.net` |
| `ICS_APPS_PROVISIONER_PASSWORD` | the provisioner password above (`openssl rand -hex 24`: it goes into the database URL unescaped, so no `/`, `+`, `@` or `:`) |
| `ICS_MICROAPPS_SERVICE_TOKEN` | `openssl rand -hex 32` |
| `ICS_MICROAPPS_SESSION_SECRET` | `openssl rand -hex 32`, different from the token |

Keep the three secrets with the others in the CI secret store.

### Deploy and check

```bash
docker compose -p ics -f compose.yaml -f compose.prod.yaml -f compose.microapps.yaml up -d --pull always
docker compose -p ics -f compose.yaml -f compose.prod.yaml -f compose.microapps.yaml ps
# broker, runner-1, runner-2: Up
```

The migrations run with the backend as usual. Then publish the template app
through MCP (`ics_microapp_contract(section="template")`, `ics_microapp_plan`,
`ics_microapp_apply`), give yourself a role with `ics_microapp_access_set`
and open its `app_url`. Each user's total app data is limited
(`users.microapp_data_max_bytes`, 100 MiB by default, changed in the admin
panel).

To turn the feature off again, deploy without the overlay: the app API
answers `microapps_disabled`, their data stays in `ics_apps`, and a rollback
or a later deploy must keep `-f compose.microapps.yaml` to keep them on.

## Logs and search timing

The API and the workers write structured logs to stdout, one JSON object per
line (a readable line with `ICS_DEBUG=1`). `ICS_LOG_LEVEL` sets the level:
`debug`, `info` (default), `warning`, `error` or `critical`. There is no
metrics endpoint; collect the lines with the log agent of the host.

Every search request writes one line:

```json
{"event": "search_request", "endpoint": "search-mcp", "duration_ms": 41.3,
 "hits": 10, "total": 37, "limit": 10, "offset": 0, "match": "all",
 "query_chars": 18, "query_words": 2, "level": "info",
 "timestamp": "2026-12-02T08:30:00.000000Z"}
```

`endpoint` is `search` (`/api/assets/search`), `list` (`/api/assets?q=`),
`index` (`/api/assets/index?q=`) or `search-mcp`. `duration_ms` is the time
in the handler, `hits` the size of the returned page, `total` the number of
matching documents (`null` for `index`, which pages by cursor). The text of
the query is not in this line, only its length. A `mode=hybrid` request of
`search-mcp` adds `mode` and `semantic` (`ready`, `partial`, `off` or `error`);
its `duration_ms` includes the wait for the provider when the question's vector
is not cached, and a question that could not be embedded writes a
`semantic_query.embed_failed` line with its code, never its text.

**The access log does contain it.** uvicorn logs the request line of every
call, and a search carries its words in the address (`?q=...`). Treat the
access log as holding what people searched for: keep its retention short, or
start the backend with `--no-access-log` and rely on the proxy's log without
query strings.

### Timing on the database side

Two PostgreSQL settings show where search time goes. Both are set on the
host, as `postgres`.

`pg_stat_statements` counts calls and time per statement shape, without
parameter values:

```
# /etc/postgresql/18/main/postgresql.conf
shared_preload_libraries = 'pg_stat_statements'
```

```sql
-- after a restart, once, in the ics database
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;

SELECT calls, round(mean_exec_time::numeric, 1) AS mean_ms,
       round(total_exec_time::numeric) AS total_ms, left(query, 80) AS query
FROM pg_stat_statements ORDER BY total_exec_time DESC LIMIT 20;
```

`log_min_duration_statement` logs each statement slower than a threshold.
By default PostgreSQL logs the bound parameters with it, and for ICS those
are the words of a search and, on writes, the text of documents. Switch that
off in the same change:

```
log_min_duration_statement = 500ms
log_parameter_max_length = 0
log_parameter_max_length_on_error = 0
```

## Text and scan of HTML bundles stored earlier

Since [ADR-0036](decisions/0036-hybrid-document-search.md) search finds an
HTML bundle by the text of its pages and text files, and the security scan
reads that text too. A bundle stored before that release has no such text, so search
finds it by title, summary and tags only; one that the JSON upload stored while
its scan was skipped sits at `clean` and has never been looked at. Run the
backfill once, after the release that carries migration `0058` is deployed. That
migration drops `ix_assets_search_content_trgm`, a trigram index on the search
text that no query can use and that every write of the text would otherwise
maintain, so the backfill only feeds the word index:

```bash
docker compose exec backend python -m app.cli bundle-backfill --dry-run --limit 20
```

The dry run does the real conversion and scan of each bundle and rolls it back,
so it writes nothing. It prints how many bundles were looked at and how many
had no read size before (the ones stored without a scan are among them), then
every bundle whose scan status would change. A bundle with a critical finding
and no administrator approval is hidden from read-only roles and from the
recipients of share links until an administrator approves it in the security
review; the list marks those `(waits for an admin)`. Read it before the real
run, and tell the owners if it holds documents people rely on.

Then try a few bundles and run the rest outside peak hours:

```bash
docker compose exec backend python -m app.cli bundle-backfill --limit 5
docker compose exec backend python -m app.cli bundle-backfill --slug <slug>
docker compose exec backend python -m app.cli bundle-backfill --batch-size 10 --pause 2
```

Each bundle is converted in a child process and committed on its own;
`--batch-size` bundles (10) are followed by `--pause` seconds (1). Every bundle
is one row update, so the write-ahead log grows and the word index takes the
new text: keep the batch small on a busy database and give autovacuum time
afterwards. Ctrl-C is safe at any moment: what is committed stays, and the next
run takes what still has no text.

What a run leaves alone, and what it changes:

- `updated_at` and `content_updated_at` stay, so lists and "changed since" keep
  their order, and so does the version.
- An administrator's approval stays when the scan finds the same critical
  findings (rule and file) and nothing new. A new critical finding takes the
  approval away and the bundle goes back to the review queue.
- Each change of scan status, or of whether a bundle waits for an
  administrator, is written to the audit log as `bundle_rescanned` (actor
  `system:bundle-backfill`).
- Bundles in the trash are left out; the next run picks up one that was
  restored.
- A bundle with no page or text file that converts stays without text, so every
  plain run scans it again with the same result. `--all` converts every bundle
  again, also those with text, for use after the conversion itself changed (a
  bundle stored while only its entry page was indexed keeps that text until
  then); a bundle that cannot be converted that time loses its text until the
  next plain run.

To check the result, search for a word that occurs only in the body of a
bundle: it is found now, and the `search_request` line (see "Logs and search
timing") gives the time to compare with the one from before.

## Backups

PostgreSQL runs on the host, so database backups are the host's job
(`pg_dump` from cron, WAL archiving, volume snapshots). The repository does not
ship a backup script.

Document files:

- `fs://` (default): the `asset_storage` Docker volume. Back it up from the
  host, for example with `tar` over
  `/var/lib/docker/volumes/ics_asset_storage/_data`.
- `s3://`: use the provider's versioning and replication.

Deleted documents wait in the trash for `ICS_TRASH_RETENTION_DAYS` (30 by
default); the worker then deletes them with their files every hour
([ADR-0029](decisions/0029-asset-archive-and-trash.md)). After that only a
backup brings a document back, so keep backups at least that long.

## Updates

Every deployment pulls new images and recreates the containers. The
production backend image runs `alembic upgrade head` on start
(`backend/docker-entrypoint.sh`). To run migrations yourself instead, set
`ICS_SKIP_MIGRATIONS=1` in the backend service environment; `compose.yaml`
does not pass it through, so add it there first.

## Rollback

Redeploy the previous image tag with the same files as the deployment (add
`-f compose.microapps.yaml` when micro-applications are on, or the rollback
turns them off):

```bash
IMAGE_TAG=<previous-tag> ICS_IMAGE_REGISTRY=registry.example.com/ics \
  docker compose -p ics -f compose.yaml -f compose.prod.yaml up -d --pull always
```

With micro-applications, `ics` and `ics_apps` restore together from backups
of the same moment: an app's schema version is recorded in `ics`, its tables
and migration log in `ics_apps`.

If the newer version ran a migration you need to undo, restore the database
backup and deploy the version from before the migration. Treat migrations as
one-way: Alembic has `downgrade()`, but a dropped column does not come back
with its data.

## Troubleshooting

```bash
docker compose -p ics logs -f            # all services
docker compose -p ics logs -f backend
docker compose -p ics restart backend
docker compose -p ics exec backend bash
psql -h 127.0.0.1 -U ics -d ics          # host database
```

Common problems:

- **The backend refuses to start because of `ICS_SECRET_KEY`**: the default
  development key is rejected unless `ICS_DEBUG=1`. Generate a key, set it,
  recreate the container.
- **Missing certificate or 502 from the proxy**: check the proxy logs, that the
  backend container is on the `ICS_EDGE_NETWORK` network, and that
  `ics_static` contains a fresh `index.html`.
- **Google sign-in fails**: the redirect URI in the Google Console must match
  `{ICS_BASE_URL}/api/auth/google/callback` exactly (scheme, host, port,
  path).
- **Backend health check stays unhealthy**: read `docker compose -p ics logs
  backend`; the usual cause is a database password mismatch.
- **403 `csrf_origin_rejected`** on forms and uploads: the browser origin is
  not `ICS_BASE_URL` or one of `ICS_CORS_ORIGINS`.

## Security checklist before opening to users

- [ ] `ICS_SECRET_KEY` is a fresh `openssl rand -hex 32`, not the default.
- [ ] `ICS_PG_PASSWORD` is strong and unique.
- [ ] `ICS_DEBUG=0` and `ICS_DEV_STUB_SSO=false`.
- [ ] The bootstrap administrator password was changed after the first
      sign-in.
- [ ] Backups run daily and are monitored.
- [ ] HTTPS works for both host names.
- [ ] `ICS_HTML_VIEWER_BASE` is a different host from `ICS_BASE_URL`.
- [ ] `ICS_ALLOWED_DOMAINS` lists **only** your organisation's e-mail
      domains; they can sign in through SSO and open `org_sso` links.
