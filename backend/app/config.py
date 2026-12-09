from functools import lru_cache
from urllib.parse import urlsplit

from pydantic import Field, NonNegativeInt, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Settings refuses this value outside debug.
_DEFAULT_SECRET_KEY = "dev-secret-change-me"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ICS_", case_sensitive=False)

    database_url: str = "postgresql+asyncpg://ics:ics@host.docker.internal:5432/ics"
    redis_url: str = "redis://redis:6379/0"
    # Rendered Markdown (ADR-0006) in a Redis of its own, bounded and evicting,
    # so the cache cannot take the memory of sessions and queues. Empty keeps
    # it in `redis_url`.
    render_cache_redis_url: str = ""
    storage_url: str = "fs:///data/storage"

    base_url: str = "http://ics.localhost"
    # Single subdomain used for serving html_bundle assets in an isolated
    # origin. Owner/share landing on the main domain redirects here via a
    # short-lived signed grant URL.
    html_viewer_base: str = "http://html.ics.localhost"
    # Inject share_context.js into HTML bundle and micro-application pages, so
    # copied addresses keep the share link (docs/copyable-addresses.md).
    # Off stops the injection only: addresses that already carry `ics_share`
    # keep working.
    share_context_enabled: bool = True

    # CSV of allowed CORS origins for the API. In dev defaults to the
    # Vite dev server + local host; production must override with
    # ICS_CORS_ORIGINS=https://ics.example.com,...
    cors_origins: str = "http://localhost:5173,http://ics.localhost"

    # CSV of e-mail domains treated as the organisation (SSO login, invites,
    # org-only links). Empty by default: every deployment names its own.
    allowed_domains: str = ""

    secret_key: str = _DEFAULT_SECRET_KEY
    google_oidc_client_id: str = ""
    google_oidc_client_secret: str = ""
    # Empty: {base_url}/api/auth/google/callback. Set when Google cannot reach
    # base_url directly, e.g. a loopback redirect of a Desktop client locally.
    google_oidc_redirect_uri: str = ""
    # Google Sheets links of micro-applications (ADR-0031): a separate OAuth
    # client, since it asks for the Sheets scope and keeps a refresh token.
    # Empty id: the feature is off. Empty redirect: {base_url}/api/integrations/google/callback.
    google_sheets_client_id: str = ""
    google_sheets_client_secret: str = ""
    google_sheets_redirect_uri: str = ""
    # Hard cap on rows per link whatever a user's limit says: a preview keeps
    # the whole plan in one row and the broker holds the records in memory.
    google_sheets_max_rows: int = 50000
    # Automatic syncs (ADR-0032): how often the sheet is read for edits typed
    # into it while the app is awake, and while people have it open. App
    # changes go out within seconds; a sleeping app's sheet is not read.
    google_sheets_poll_seconds: int = 120
    google_sheets_active_poll_seconds: int = 30
    # Sync jobs have their own Arq queue and worker
    # (`arq app.jobs.sheets_worker.WorkerSettings`), so a backlog of
    # syncs never delays publications or notifications.
    google_sheets_queue_name: str = "arq:sheets"
    google_sheets_max_jobs: int = 4

    dev_stub_sso: bool = False
    allow_self_register: bool = False
    debug: bool = False
    # Level of the structured logs: debug, info, warning, error or critical.
    log_level: str = "info"

    # Bootstrap admin: if both are set, startup creates or syncs this admin account.
    bootstrap_admin_email: str = ""
    bootstrap_admin_password: str = ""

    lockout_threshold: int = 10
    lockout_minutes: int = 15

    # Container image of the ics-sync CLI shown in the GitLab CI snippet of a
    # new binding. Empty means the UI asks the user to fill in their own.
    sync_image: str = ""

    max_asset_bytes: int = 100 * 1024 * 1024
    # Hard cap on any request body; leaves room for multipart framing around
    # a max-size asset upload.
    max_request_bytes: int = 110 * 1024 * 1024
    max_files_per_bundle: int = 500
    # Days a deleted asset stays in the trash before it is purged for good
    # (ADR-0029). Applies to assets deleted after a change.
    trash_retention_days: int = 30

    # PDF assets (ADR-0013). The cap is per file; text extraction runs in a
    # child process that is killed after the timeout.
    pdf_max_bytes: int = 50 * 1024 * 1024
    pdf_extract_timeout_seconds: float = 60.0
    pdf_extract_max_pages: int = 2000
    pdf_extract_max_chars: int = 5_000_000
    pdf_extract_memory_bytes: int = 2 * 1024 * 1024 * 1024

    # Semantic index (ADR-0036). A document's text is cut into chunks of
    # about this many tokens, by the estimate ICS reports to agents.
    semantic_chunk_tokens: int = 700
    # Input limit of the embedding model. The model drops what is over it
    # without an error, so the chunker holds every chunk under it by a count
    # of its own.
    semantic_embedding_max_tokens: int = 2048

    # OCR of scanned PDF pages (ADR-0021). Runs in its own Arq queue, served
    # by the `ocr-worker` service, one child process per document.
    ocr_enabled: bool = True
    # Queue OCR on every upload or new version that has pages without text.
    ocr_auto: bool = True
    # Engine for automatic runs; a name from `services.ocr.providers`.
    ocr_provider: str = "local"
    # Engines a reader may pick on request. A cloud engine sends the document
    # to its operator and takes the reader's API key with the request.
    ocr_providers: list[str] = ["local", "mistral"]
    # Mistral OCR (`mistral` provider): model, endpoint, pages per request.
    ocr_mistral_model: str = "mistral-ocr-4-0"
    ocr_mistral_url: str = "https://api.mistral.ai/v1/ocr"
    ocr_mistral_chunk_pages: int = 20
    ocr_queue_name: str = "ics:ocr"
    # Documents recognized at once by one OCR worker (CPU bound).
    ocr_concurrency: int = 1
    # Whole-document budget, and the longest wait for the next page.
    ocr_timeout_seconds: int = 3600
    ocr_page_timeout_seconds: int = 120
    ocr_max_pages: int = 1000
    # Interrupted runs (worker restart, OOM kill) are queued again this often.
    ocr_max_attempts: int = 3
    # Local engine: render resolution, cap on the rendered page size, threads
    # of the ONNX runtime, and the child's address-space limit.
    ocr_dpi: int = 200
    ocr_max_page_pixels: int = 40_000_000
    ocr_threads: int = 2
    ocr_memory_bytes: int = 3 * 1024 * 1024 * 1024

    # Word/ODF documents (ADR-0014). `office_max_unzipped_bytes` caps what a
    # .docx/.odt may declare when unpacked (zip bomb guard).
    office_max_bytes: int = 50 * 1024 * 1024
    office_max_unzipped_bytes: int = 300 * 1024 * 1024
    office_convert_timeout_seconds: float = 60.0
    office_convert_max_chars: int = 5_000_000
    office_convert_memory_bytes: int = 2 * 1024 * 1024 * 1024

    # HTML pages (ADR-0036): the entry page of a bundle becomes Markdown for
    # search and for the read size, and `format=markdown` reads a page as
    # Markdown. Each conversion runs in a child process killed after its
    # timeout: `html_convert_timeout_seconds` for a write (a page past either
    # limit is stored without text), `html_read_timeout_seconds` for a read
    # (the read then fails). At most `html_convert_max_parallel` run at once
    # per API process, so a burst of pages cannot take all the memory; the
    # others wait up to `html_convert_queue_seconds` for a free place. A
    # conversion of a whole bundle (below) takes one of those places too.
    html_convert_timeout_seconds: float = 60.0
    html_read_timeout_seconds: float = 20.0
    html_convert_memory_bytes: int = 2 * 1024 * 1024 * 1024
    html_convert_max_parallel: int = 2
    html_convert_queue_seconds: float = 20.0
    # The word-index text of a whole bundle (every page, `.md` and `.txt`):
    # all pages go through ONE child process, so a bundle of hundreds of pages
    # costs one start-up. `max_input_bytes` bounds what is read and converted
    # (larger files are skipped, in listing order; the entry page is always
    # read), `timeout_seconds` is the budget of the whole conversion (pages
    # after it stay out), `page_timeout_seconds` bounds one page (the entry
    # page gets `html_convert_timeout_seconds`), and `max_chars` caps the
    # stored text of the bundle (the entry page first, then the rest).
    html_bundle_text_max_chars: int = 1_000_000
    html_bundle_text_max_input_bytes: int = 16 * 1024 * 1024
    html_bundle_text_timeout_seconds: float = 60.0
    html_bundle_page_timeout_seconds: float = 30.0

    # S3-compatible storage, used when `storage_url` is `s3://<bucket>`. Credentials
    # stay out of the URL, which leaks into logs and traces (examples in .env.example).
    s3_endpoint_url: str = ""
    s3_access_key_id: str = ""
    s3_secret_access_key: str = ""
    s3_region: str = "auto"

    # HTML bundle policy: `permissive` keeps only clearly dangerous patterns critical;
    # `strict` makes every external script and most active content critical.
    security_policy: str = "permissive"

    # Baseline trusted CDN hosts; admins extend it at runtime (`app.cdn_allowlist`).
    trusted_cdn_hosts: str = (
        "cdn.jsdelivr.net,cdnjs.cloudflare.com,unpkg.com,esm.sh,"
        "cdn.skypack.dev,fonts.googleapis.com,fonts.gstatic.com,"
        "ajax.googleapis.com,cdn.tailwindcss.com,d3js.org,cdn.plot.ly"
    )

    # OAuth 2.1 authorization and resource server for MCP. `mcp_resource_uri` is the
    # RFC 8707 audience clients must request. Key: `openssl genrsa 2048` as PEM.
    oauth_issuer: str = ""
    oauth_private_key_pem: str = ""
    oauth_private_key_pem_path: str = ""
    oauth_kid: str = "ics-2026-05"
    oauth_access_token_ttl: int = 3600
    oauth_refresh_token_ttl: int = 30 * 24 * 3600
    oauth_authcode_ttl: int = 600
    mcp_resource_uri: str = ""

    # Arq async job queue (reuses redis_url by default).
    arq_redis_url: str = ""
    arq_max_jobs: int = 10
    arq_job_timeout: int = 120

    # Optional SMTP relay (MailPit in dev); empty `smtp_host` keeps only the DB outbox.
    smtp_host: str = ""
    smtp_port: int = 1025
    smtp_from: str = "ICS <no-reply@ics.localhost>"
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_use_tls: bool = False

    # Notifications (ADR-0023).
    notifications_inbox_max: int = 150
    notifications_retention_days: int = 30
    # Writes to one asset within this window collapse into one fan-out.
    notifications_update_debounce_seconds: int = 20
    notifications_email_batch_seconds: int = 600
    notifications_chat_batch_seconds: int = 60
    notifications_digest_hour: int = 8
    notifications_timezone: str = "Europe/Warsaw"
    # Web Push (VAPID, RFC 8292). Without the private key the channel is off.
    # Generate a pair with `python -m app.cli vapid-keygen`.
    vapid_private_key: str = ""
    vapid_subject: str = ""

    # Semantic search (ADR-0036). Off by default: without a key there is no
    # feature and no outbound call. Vectors come from an OpenAI-compatible
    # endpoint (`POST {base_url}/embeddings`); the base URL is the one the
    # OpenAI SDKs take, e.g. https://gateway.example.com/v1. The key goes to
    # the backend and the indexing job only (compose.yaml).
    semantic_enabled: bool = False
    semantic_base_url: str = ""
    semantic_api_key: SecretStr = SecretStr("")
    semantic_model: str = ""
    # Vector length asked from the model. It is part of the index profile, so
    # changing it re-indexes every document.
    semantic_dimensions: int = Field(768, ge=1, le=4096)
    # Tell the model whether a text is a document or a query (`task_type`).
    # Turn off for a server that rejects request fields it does not know.
    semantic_task_types: bool = True
    # Budget shared by indexing and queries, set below the provider's own
    # quota: tokens per minute and per UTC day (0 = no cap).
    semantic_tokens_per_minute: NonNegativeInt = 20_000
    semantic_daily_tokens: NonNegativeInt = 0
    # The index job (ADR-0036, section 3), which runs in its own worker. A claim
    # on a document lasts `lease_seconds` and is renewed while the job works. A
    # failed attempt waits `retry_base_seconds`, doubling per failure up to
    # `retry_max_seconds`: nothing stays failed for good. A rate limit or a
    # spent budget pauses the whole job for `pause_seconds`. One run of the job
    # works for at most `sweep_seconds` (a cron starts the next each minute) and
    # then finishes the document in hand; Arq stops a run that is still going
    # after `run_timeout_seconds`, which a large document behind a tight token
    # budget can take (its claim runs out and the document starts over).
    semantic_lease_seconds: int = Field(300, ge=1)
    semantic_retry_base_seconds: int = Field(60, ge=1)
    semantic_retry_max_seconds: int = Field(21_600, ge=1)
    semantic_pause_seconds: int = Field(120, ge=1)
    semantic_sweep_seconds: int = Field(240, ge=1)
    semantic_run_timeout_seconds: int = Field(7_200, ge=60)
    # The most tokens of one document that are embedded: its card, then its
    # chunks in order up to this many tokens. The rest of a larger document is
    # not searched by meaning (the word search still has all of it): embedding
    # millions of tokens takes hours under the token budget and would hold the
    # job on one document.
    semantic_max_document_tokens: int = Field(400_000, ge=1)
    semantic_queue_name: str = "ics:semantic"
    # Hybrid queries (`mode=hybrid` of `search-mcp`, ADR-0036, "Query"). The
    # vector of a question is cached for `query_cache_seconds` (0 = no cache).
    # Each channel offers at most `fusion_depth` documents to the fused list, so
    # a hybrid result holds at most twice as many. A chunk farther from the
    # question than `max_distance` (cosine, 0 = no cap) is no match; a value
    # holds for one model and dimension only, ADR-0036 has the measured one.
    # A document with hundreds of chunks is likelier to have one near any
    # question, so with `size_penalty` above 0 the channel orders documents by
    # the distance plus the penalty times log10 of their number of chunks
    # (0 = by the distance alone). The cap and the `distance` of a passage stay
    # the raw distance; a value holds for one model and dimension, like the cap.
    # Indexing may spend at most `100 - query_reserve_percent` percent of each
    # token budget window: the rest is left for the questions of people.
    semantic_query_cache_seconds: NonNegativeInt = 3_600
    semantic_fusion_depth: int = Field(100, ge=10, le=500)
    semantic_max_distance: float = Field(0.0, ge=0.0, le=2.0)
    semantic_size_penalty: float = Field(0.0, ge=0.0, le=1.0)
    semantic_query_reserve_percent: int = Field(10, ge=0, le=90)

    # Micro-applications (PoC). The shared Node.js broker serves every app on
    # its own origin `<scheme>://<name>.<app_host_suffix>`, `name` being a random
    # 8-character label reserved for good (the long `a-<asset hex>-prod` host
    # of earlier releases keeps working).
    microapps_enabled: bool = False
    # Trusted provisioner of per-asset schemas and roles in the separate
    # `ics_apps` database; used by the worker only, never by request code.
    microapps_apps_database_url: str = ""
    # Optional existing role that may read (never write) every app's data in
    # `ics_apps`, for database tools and reports. Empty: no such grants.
    microapps_reader_role: str = ""
    # Host and port the broker uses to reach `ics_apps` with runtime roles.
    microapps_runtime_db_host: str = "postgres"
    microapps_runtime_db_port: int = 5432
    microapps_app_host_suffix: str = "ics-apps.localhost"
    microapps_app_scheme: str = "https"
    # Shared secret of the private broker <-> ICS API (header X-ICS-Service-Token).
    microapps_service_token: str = ""
    microapps_broker_admin_url: str = "http://broker:8081"
    # Public aliases of app origins, e.g. a tunnel to the local profile:
    # "public.host=<asset hex>,...". The alias replaces the derived app URL.
    microapps_public_aliases: str = ""
    # Base of share-link URLs when they must point elsewhere than base_url
    # (e.g. a tunnel to the local profile). Empty: base_url.
    share_base_url: str = ""
    # Test-only publication fault hooks (local profile); off everywhere else.
    microapps_fault_injection: bool = False

    @property
    def microapps_alias_map(self) -> dict[str, str]:
        """Public alias host -> asset hex."""
        out: dict[str, str] = {}
        for item in self.microapps_public_aliases.split(","):
            host, _, hex_ = item.strip().lower().partition("=")
            if host and len(hex_) == 32:
                out[host] = hex_
        return out

    @property
    def semantic_active(self) -> bool:
        """The semantic channel may call a provider: switched on and configured."""
        return self.semantic_enabled and bool(
            self.semantic_base_url
            and self.semantic_model
            and self.semantic_api_key.get_secret_value()
        )

    @property
    def allowed_domain_list(self) -> list[str]:
        return [d.strip().lower() for d in self.allowed_domains.split(",") if d.strip()]

    @property
    def html_viewer_origin(self) -> str:
        parts = urlsplit(self.html_viewer_base)
        return f"{parts.scheme}://{parts.netloc}".lower()

    @property
    def cors_origins_list(self) -> list[str]:
        """Configured CORS origins minus the HTML bundle viewer, whose same-site
        user pages would otherwise read the API as their viewer."""
        origins = [o.strip() for o in self.cors_origins.split(",") if o.strip()]
        return [o for o in origins if o.rstrip("/").lower() != self.html_viewer_origin]

    @property
    def trusted_cdn_hosts_set(self) -> frozenset[str]:
        """Comma-separated env -> lowercase set."""
        return frozenset(h.strip().lower() for h in self.trusted_cdn_hosts.split(",") if h.strip())

    @model_validator(mode="after")
    def _refuse_default_secret_in_prod(self) -> "Settings":
        """Outside debug, the public default key would make sessions and grants forgeable."""
        if not self.debug and self.secret_key == _DEFAULT_SECRET_KEY:
            raise ValueError(
                "ICS_SECRET_KEY must be set to a unique value in production "
                "(debug=0). Generate one with: openssl rand -hex 32"
            )
        return self

    @model_validator(mode="after")
    def _refuse_stub_sso_in_prod(self) -> "Settings":
        """The dev SSO stub trusts the `x-dev-user` header, so outside debug
        mode it would let any caller sign in as any allowed user."""
        if self.dev_stub_sso and not self.debug:
            raise ValueError("ICS_DEV_STUB_SSO requires ICS_DEBUG=1; never enable it in production")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
