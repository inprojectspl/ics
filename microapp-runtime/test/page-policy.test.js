// Page CSP built from the page itself: inline scripts by hash, exact CDN
// script URLs, event handler attributes; static files with ETag and MIME.
import { test } from "node:test";
import assert from "node:assert/strict";
import crypto from "node:crypto";
import { Gateway } from "../src/broker/gateway.js";
import { MAX_PAGE_SOURCES, ReleaseFileCache, contentSecurityPolicy, pageSources } from "../src/broker/page-policy.js";
import { SESSION_COOKIE, issueSession } from "../src/broker/session.js";

const sha = (t) => `'sha256-${crypto.createHash("sha256").update(t).digest("base64")}'`;

test("inline scripts are allowed by hash, CDN scripts by exact URL, others not at all", () => {
  const html = `<html><head>
<script src="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.js?v=1"></script>
<script src="https://evil.example/x.js"></script>
<script src="app.js"></script>
<script>const a = 1;\r\nrun(a);</script>
<script type="application/json">{"k": 1}</script>
</head><body><button onclick="go(&quot;x&quot;)">Go</button></body></html>`;
  const s = pageSources(html);
  assert.deepEqual(s.cdn, ["https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.js"]);
  assert.deepEqual(s.scripts, [sha("const a = 1;\nrun(a);"), sha('{"k": 1}')]);
  assert.deepEqual(s.handlers, [sha('go("x")')]);
  const csp = contentSecurityPolicy({}, { sources: s });
  const script = csp.split("; ").find((d) => d.startsWith("script-src "));
  assert.ok(script.includes("'unsafe-hashes'") && script.includes(sha("const a = 1;\nrun(a);")));
  assert.ok(script.includes("https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.js"));
  assert.ok(!script.includes("evil.example") && !script.includes("'unsafe-inline'"));
  // A host the operator did not list is not trusted.
  assert.deepEqual(pageSources(html, ["unpkg.com"]).cdn, []);
});

test("protocol-relative CDN scripts and unquoted handlers are recognised", () => {
  const s = pageSources('<script src="//cdnjs.cloudflare.com/x/1.0/x.js"></script><b onclick=go()>x</b>');
  assert.deepEqual(s.cdn, ["https://cdnjs.cloudflare.com/x/1.0/x.js"]);
  assert.deepEqual(s.handlers, [sha("go()")]);
});

test("a page with too much inline code keeps the header within a proxy's buffer", () => {
  const buttons = Array.from({ length: 60 }, (_, i) => `<button onclick="f(${i})">b</button>`).join("");
  const s = pageSources(`<script>main()</script>${buttons}`);
  assert.equal(s.scripts.length + s.cdn.length + s.handlers.length, MAX_PAGE_SOURCES);
  assert.deepEqual(s.scripts, [sha("main()")]);
  assert.equal(s.dropped, 61 - MAX_PAGE_SOURCES);
  assert.ok(Buffer.byteLength(contentSecurityPolicy({}, { sources: s })) < 3500);
});

test("the file cache keeps the most recently used files within its budget", () => {
  const cache = new ReleaseFileCache({ maxBytes: 10, maxFileBytes: 6 });
  const f = (n) => ({ bytes: Buffer.alloc(n) });
  cache.set("r", "a", f(4));
  cache.set("r", "b", f(4));
  cache.get("r", "a");
  cache.set("r", "c", f(4));
  assert.ok(cache.get("r", "a") && cache.get("r", "c") && !cache.get("r", "b"));
  cache.set("r", "big", f(7));
  assert.equal(cache.get("r", "big"), null);
  assert.ok(cache.bytes <= 10);
});

test("a page without inline code keeps script-src to its own files", () => {
  const csp = contentSecurityPolicy({}, { sources: pageSources('<script src="app.js"></script>') });
  assert.match(csp, /script-src 'self';/);
});

const target = { host: "k7m2q9x4.apps.test", assetHex: "a".repeat(32), environment: "prod" };
const SECRET = "test-secret";
const PAGE = "<!doctype html><html><head><script>boot()</script></head><body></body></html>";

function gatewayWith(fetches) {
  const ics = {
    authorize: async () => ({ found: true, app_use: true, user: { id: "u" }, desired_state: "enabled", release: { id: "r1" }, permissions: [], share_context: false }),
    publicFile: async (_rid, path) => { fetches.push(path); return { bytes: Buffer.from(path.endsWith(".html") ? PAGE : "x") }; },
  };
  const apps = {
    get: () => ({ key: "k" }),
    sync: async () => {},
    model: async () => ({ bundle: { manifest: { frontend: { entry: "public/index.html" } }, public_files: ["public/index.html", "public/tiles/a.webp", "public/film.mp4", "public/font.ttf"] }, model: {} }),
  };
  return new Gateway({ config: { sessionSecret: SECRET, icsPublicBaseUrl: "https://ics.test" }, ics, apps, pools: null, runners: null, hosts: { resolve: async () => target } });
}

async function get(g, url, headers = {}) {
  const res = { status: 0, headers: {}, body: "", writeHead(s, h) { this.status = s; this.headers = h; }, end(b) { this.body = b === undefined ? "" : String(b); } };
  const cookie = `${SESSION_COOKIE}=${issueSession(SECRET, { ...target, userId: "u1" }).value}`;
  await g.handle({ method: "GET", url, headers: { host: target.host, cookie, ...headers } }, res);
  return res;
}

test("a page's own inline script is allowed in its CSP", async () => {
  const res = await get(gatewayWith([]), "/");
  assert.equal(res.status, 200);
  assert.ok(res.headers["content-security-policy"].includes(sha("boot()")));
});

test("static files carry their type and answer a known ETag without fetching", async () => {
  const fetches = [];
  const g = gatewayWith(fetches);
  const first = await get(g, "/tiles/a.webp");
  assert.equal(first.headers["content-type"], "image/webp");
  assert.equal(first.headers.etag, '"r1:public/tiles/a.webp"');
  assert.equal(first.headers["referrer-policy"], "strict-origin-when-cross-origin");
  const again = await get(g, "/tiles/a.webp", { "if-none-match": first.headers.etag });
  assert.equal(again.status, 304);
  // A second plain request is served from memory, not fetched from ICS again.
  assert.equal((await get(g, "/tiles/a.webp")).status, 200);
  assert.deepEqual(fetches, ["public/tiles/a.webp"]);
  assert.equal((await get(g, "/film.mp4")).headers["content-type"], "video/mp4");
  assert.equal((await get(g, "/font.ttf")).headers["content-type"], "font/ttf");
});
