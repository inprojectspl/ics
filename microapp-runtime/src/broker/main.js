// ics-microapp-runtime broker: one shared gateway and data broker for every
// micro-application, plus a private admin port for ICS.
import crypto from "node:crypto";
import http from "node:http";
import { adminHandler } from "./admin.js";
import { AppRegistry } from "./apps.js";
import { PoolRegistry } from "./db.js";
import { Gateway } from "./gateway.js";
import { IcsClient } from "./ics.js";
import { RateLimiter } from "./ratelimit.js";
import { Realtime, RedisBus, limitsFromEnv } from "./realtime.js";
import { RunnerPool } from "./runners.js";

function required(name) {
  const value = process.env[name];
  if (!value) {
    process.stderr.write(`missing ${name}\n`);
    process.exit(2);
  }
  return value;
}

const config = {
  icsInternalUrl: required("ICS_INTERNAL_URL"),
  icsPublicBaseUrl: required("ICS_PUBLIC_BASE_URL"),
  serviceToken: required("ICS_MICROAPPS_SERVICE_TOKEN"),
  sessionSecret: required("ICS_MICROAPPS_SESSION_SECRET"),
  hostSuffix: required("ICS_MICROAPPS_APP_HOST_SUFFIX").toLowerCase(),
  // Public aliases of app origins (e.g. a tunnel): "public.host=<asset hex>,...".
  // Requests on an alias sign in through ICS_MICROAPPS_PUBLIC_ICS_URL.
  aliases: new Map(
    (process.env.ICS_MICROAPPS_PUBLIC_ALIASES ?? "")
      .split(",")
      .map((x) => x.trim().toLowerCase().split("="))
      .filter(([h, hex]) => h && /^[0-9a-f]{32}$/.test(hex ?? "")),
  ),
  publicIcsUrl: process.env.ICS_MICROAPPS_PUBLIC_ICS_URL || null,
  // Hosts app pages may load styles, fonts and exact script URLs from; ICS
  // HTML bundles trust the same CDNs (ICS_TRUSTED_CDN_HOSTS).
  // Bytes of release files kept in memory (map tiles, images, scripts).
  staticCacheBytes: Number(process.env.ICS_MICROAPPS_STATIC_CACHE_BYTES ?? 64 * 1024 * 1024),
  trustedCdnHosts: (process.env.ICS_MICROAPPS_TRUSTED_CDN_HOSTS ?? "").split(",").map((h) => h.trim().toLowerCase()).filter(Boolean),
  runnerSockets: required("ICS_MICROAPPS_RUNNER_SOCKETS").split(",").filter(Boolean),
  maxConnections: Number(process.env.ICS_MICROAPPS_DB_MAX_CONNECTIONS ?? 24),
  idleSeconds: Number(process.env.ICS_MICROAPPS_IDLE_SECONDS ?? 600),
  // Shared token buckets: refill per second, burst twice that; without Redis
  // each process counts alone.
  redisUrl: process.env.ICS_MICROAPPS_REDIS_URL || null,
  rateLimits: {
    userPerSecond: Number(process.env.ICS_MICROAPPS_RATE_USER_PER_SECOND ?? 20),
    linkPerSecond: Number(process.env.ICS_MICROAPPS_RATE_LINK_PER_SECOND ?? 100),
  },
  // Realtime sockets of app pages (ADR-0032); fan-out through the same Redis.
  realtime: limitsFromEnv(process.env),
  port: Number(process.env.PORT ?? 8080),
  adminPort: Number(process.env.ADMIN_PORT ?? 8081),
};

const incarnation = crypto.randomUUID();
const ics = new IcsClient({ baseUrl: config.icsInternalUrl, serviceToken: config.serviceToken });
const pools = new PoolRegistry({ maxConnections: config.maxConnections });
const runners = new RunnerPool({ sockets: config.runnerSockets });
const apps = new AppRegistry({ ics, pools, runners, idleSeconds: config.idleSeconds });
const limiter = new RateLimiter({ redisUrl: config.redisUrl });
const gateway = new Gateway({ config, ics, apps, pools, runners, limiter });

const server = http.createServer({ requestTimeout: 15000, headersTimeout: 10000 }, (req, res) => {
  gateway.handle(req, res).catch(() => {
    if (!res.headersSent) res.writeHead(500);
    res.end();
  });
});
const realtime = new Realtime({ gateway, incarnation, limits: config.realtime, bus: limiter.redis ? new RedisBus(limiter.redis) : null });
apps.realtime = realtime;
realtime.attach(server);
server.listen(config.port, "0.0.0.0");
const admin = http.createServer(adminHandler({ config, apps, runners, gateway, incarnation }));
admin.listen(config.adminPort, "0.0.0.0");

setInterval(() => apps.sweepIdle().catch(() => {}), 15000).unref();
setInterval(async () => {
  const logs = apps.drainLogs();
  const changed = apps.drainChanged();
  try {
    await ics.report({ incarnation, sampled_at: new Date().toISOString(), apps: apps.snapshot(changed), slots: runners.snapshot(), logs });
  } catch {
    // ICS down: keep the logs and changes for the next report instead of dropping them
    apps.logs.unshift(...logs.slice(-200));
    apps.restoreChanged(changed);
  }
}, 10000).unref();

process.stderr.write(`${JSON.stringify({ event: "broker_started", incarnation, port: config.port, adminPort: config.adminPort, slots: config.runnerSockets.length })}\n`);
for (const signal of ["SIGTERM", "SIGINT"]) {
  process.on(signal, () => {
    server.close();
    admin.close();
    // The bus publishes through the limiter's client: close it last.
    realtime
      .shutdown()
      .catch(() => {})
      .finally(() => limiter.close());
    setTimeout(() => process.exit(0), 2000).unref();
  });
}
