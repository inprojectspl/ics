// Content Security Policy of micro-application pages (ADR-0034, ADR-0035).
//
// A page runs only the scripts its release ships: its own files, the inline
// scripts written in its HTML (allowed by hash, so an injected script still
// does not run), and exact script URLs on the trusted CDN hosts. Styles and
// fonts may also come from those hosts; images and media from any https host.
// Requests the script reads go only to the hosts the release declares in
// `frontend.connect`.
import crypto from "node:crypto";

// The trusted CDN hosts of ICS HTML bundles (`ICS_TRUSTED_CDN_HOSTS`).
export const DEFAULT_TRUSTED_CDN_HOSTS = [
  "cdn.jsdelivr.net", "cdnjs.cloudflare.com", "unpkg.com", "esm.sh", "cdn.skypack.dev",
  "fonts.googleapis.com", "fonts.gstatic.com", "ajax.googleapis.com", "cdn.tailwindcss.com",
  "d3js.org", "cdn.plot.ly",
];

const SCRIPT_RE = /<script\b([^>]*)>([\s\S]*?)<\/script\s*>/gi;
const SRC_RE = /(?:^|\s)src\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))/i;
// Event handler attributes (onclick="...") outside script elements.
const HANDLER_RE = /<[a-z][^>]*?\son[a-z]+\s*=\s*(?:"([^"]*)"|'([^']*)')/gi;
const HANDLER_ATTR_RE = /\son[a-z]+\s*=\s*(?:"([^"]*)"|'([^']*)')/gi;

// The HTML parser turns CR LF and lone CR into LF before a browser hashes.
const hash = (text) => `'sha256-${crypto.createHash("sha256").update(text.replace(/\r\n?/g, "\n"), "utf8").digest("base64")}'`;

const ENTITIES = { amp: "&", lt: "<", gt: ">", quot: '"', apos: "'", "#39": "'" };
// Browsers hash an attribute's value after entity decoding.
const decodeAttr = (v) => v.replace(/&(amp|lt|gt|quot|apos|#39);/g, (_, e) => ENTITIES[e]);

/**
 * What an HTML page needs from the policy: hashes of its inline scripts and
 * event handler attributes, and the exact script URLs it loads from trusted
 * CDN hosts. Scripts elsewhere are left out and stay blocked.
 */
export function pageSources(html, trustedHosts = DEFAULT_TRUSTED_CDN_HOSTS) {
  const trusted = new Set(trustedHosts.map((h) => h.toLowerCase()));
  const scripts = new Set();
  const cdn = new Set();
  const handlers = new Set();
  const outside = html.replace(SCRIPT_RE, (_, attrs, body) => {
    const m = SRC_RE.exec(attrs);
    if (!m) {
      scripts.add(hash(body));
      return "";
    }
    const src = (m[1] ?? m[2] ?? m[3] ?? "").trim();
    let url;
    try {
      url = new URL(src);
    } catch {
      return ""; // relative: the app's own file
    }
    if (url.protocol === "https:" && trusted.has(url.hostname.toLowerCase())) {
      // A source expression with a path matches that file only; the query
      // does not take part in matching.
      cdn.add(`https://${url.hostname.toLowerCase()}${url.pathname}`.replace(/[;,\s]/g, ""));
    }
    return "";
  });
  for (const tag of outside.match(HANDLER_RE) ?? []) {
    for (const a of tag.matchAll(HANDLER_ATTR_RE)) handlers.add(hash(decodeAttr(a[1] ?? a[2] ?? "")));
  }
  return { scripts: [...scripts], cdn: [...cdn], handlers: [...handlers] };
}

/** The policy of a release's file; `sources` from `pageSources` for HTML. */
export function contentSecurityPolicy(manifest, { trustedHosts = DEFAULT_TRUSTED_CDN_HOSTS, sources = null } = {}) {
  const connect = (manifest?.frontend?.connect ?? []).map((h) => ` https://${h}`).join("");
  const hosts = trustedHosts.map((h) => ` https://${h}`).join("");
  const page = sources ?? { scripts: [], cdn: [], handlers: [] };
  const inline = [...page.scripts, ...page.handlers].join(" ");
  const script = ["'self'", inline, page.handlers.length ? "'unsafe-hashes'" : "", page.cdn.join(" ")].filter(Boolean).join(" ");
  return [
    "default-src 'none'",
    `script-src ${script}`,
    "worker-src 'self' blob:",
    `style-src 'self' 'unsafe-inline'${hosts}`,
    "img-src 'self' data: blob: https:",
    `font-src 'self' data:${hosts}`,
    "media-src 'self' data: blob: https:",
    `connect-src 'self'${connect}`,
    "form-action 'self'",
    "frame-ancestors 'none'",
    "base-uri 'none'",
  ].join("; ");
}

/** `pageSources` of release files, kept per release and path (files of a release never change). */
export class PagePolicyCache {
  constructor({ trustedHosts = DEFAULT_TRUSTED_CDN_HOSTS, max = 500 } = {}) {
    this.trustedHosts = trustedHosts;
    this.max = max;
    this.entries = new Map();
  }

  sources(releaseId, path, bytes) {
    const key = `${releaseId}\0${path}`;
    let hit = this.entries.get(key);
    if (!hit) {
      hit = pageSources(bytes.toString("utf8"), this.trustedHosts);
      if (this.entries.size >= this.max) this.entries.delete(this.entries.keys().next().value);
      this.entries.set(key, hit);
    }
    return hit;
  }
}
