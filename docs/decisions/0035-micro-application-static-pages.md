# Micro-applications with fixed content, page scripts and larger pages

Status: accepted

## Context

Turning a page an agent generated (a Claude artifact, a report with a map)
into a micro-application hit the contract at every step, although the page
needs nothing ICS does not already allow HTML bundles:

- one file with an inline `<script>` and a library from a CDN, refused by
  `script-src 'self'`, so the page had to be split and the library copied;
- 86 map tiles (24 MB) against 50 files and 5 MiB per package;
- at least one collection and a document view handler, for a page without
  data;
- every person, the owner included, needing an app role before the page
  shows anything;
- tile servers refusing requests without `Referer`, fonts and stylesheets
  from Google Fonts or cdnjs blocked, video and font files served as
  `application/octet-stream`, and every file fetched again every minute.

## Decision

- **Inline scripts by hash.** The broker reads the HTML page it serves and
  adds the SHA-256 of each inline `<script>` and of each `on*` attribute
  (with `'unsafe-hashes'`) to that response's `script-src`. Only code
  written in the released page runs; a script injected at run time (an XSS
  in the app's own rendering) still does not, which `'unsafe-inline'` would
  allow. A page adds at most 40 hashes and URLs (script blocks first): each
  is about 55 bytes and a reverse proxy refuses response headers over its
  buffer (nginx: 4 KiB by default). The plan warns about a page past that
  (`page_inline_code_large`) and about scripts from other hosts
  (`page_script_blocked`).
- **CDN scripts by exact URL.** A `<script src>` on a trusted CDN host
  (`ICS_MICROAPPS_TRUSTED_CDN_HOSTS`, by default the hosts HTML bundles
  trust) is allowed as that path only, not the whole host, so another
  library on the same CDN cannot be loaded to bypass the policy. Styles and
  fonts may come from the trusted hosts as a whole.
- **Page files apart from code.** Up to 500 files; `public/` may hold
  64 MiB, everything else (manifest, handlers, seeds, sources) keeps 5 MiB.
  Page files count against the owner's storage quota like any file.
- **Apps without data.** `database.collections` may be empty, and the
  document view may be a Markdown file of `public/`
  (`"document": {"file": "public/report.md"}`) instead of an endpoint.
- **Default roles.** `defaultRoles` names roles every person who can open
  the app holds without a grant: ICS users with any role on the asset and
  visitors of its share links. Changes appear in `app_changes` (area
  `default_role`), because they change what every visitor may do.
- **Serving.** Pages send `Referer` as `strict-origin-when-cross-origin`
  (other sites see the app's origin, never a path or a share token in the
  query); static files carry an `ETag` from the release and the path and
  answer `304` without fetching the file from ICS; the broker keeps
  recently used release files in memory (`ICS_MICROAPPS_STATIC_CACHE_BYTES`,
  64 MiB), the person's right to the app still checked on every request;
  package files are written and read with bounded concurrency; more file types get
  their MIME type (fonts, audio, video, AVIF, GeoJSON, Markdown, PDF, wasm).

## Consequences

- A page generated as one file is published as it is: `public/index.html`
  plus its images, a manifest without collections and one default role.
- A page's policy depends on its own HTML. The hashes are computed once per
  release and path; the files of a release never change.
- Default roles widen access by manifest. They suit apps everyone uses the
  same way; an app with roles that must be granted keeps them out of
  `defaultRoles`.

## Options considered

- **`'unsafe-inline'` scripts, as in HTML bundles.** Simplest, but an app
  page carries a session with write rights on the app's data, so injected
  script would act as the user. Hashes give agent-generated pages the same
  convenience without that.
- **Whole CDN hosts in `script-src`.** cdnjs and jsDelivr serve libraries
  that are known CSP bypasses (script gadgets); exact URLs avoid them.
- **Allowing ICS to embed app pages (`frame-ancestors`).** Not done: the
  app session cookie is `SameSite=Lax` and bound to the app's host, so an
  embedded app would not be signed in; making it a third-party cookie
  weakens the CSRF protection of every app. Apps open in their own tab.
