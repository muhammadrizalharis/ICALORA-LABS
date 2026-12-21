// Log keamanan terpadu ICALORA (spesifikasi v1, 21 Des 2026) — sisi frontend Next.
//
// Dipakai oleh server.mjs (server HTTP kustom di depan Next) dan oleh proxy
// /api/backend (route.ts) untuk penolakan lokal. Satu objek JSON per baris (< 4 KB),
// ditambahkan dengan O_APPEND ke <SECURITY_LOG_DIR>/icalora-YYYY-MM-DD.jsonl (tanggal WITA,
// mode 0640) — berkas yang sama dengan backend FastAPI.
//
// Kepercayaan: IP/port/lokasi dari header (CF-Connecting-IP, X-Client-Port, CF-IPCountry,
// CF-IPCity) hanya dipakai bila soket berasal dari loopback (cloudflared lokal) DAN — bila
// ORIGIN_AUTH_SECRET diisi — header kunci asal Cloudflare (ORIGIN_AUTH_HEADER, bawaan
// X-Origin-Auth) cocok. Tanpa kunci asal yang cocok, header klien Cloudflare dibuang dan
// permintaan yang membawa header IP klien dicatat SPOOF_ATTEMPT (dibatasi per peer). Header
// kunci asal selalu dibuang sebelum diteruskan ke Next/backend. Header x-icalora-* &
// X-Request-ID dari klien selalu dibuang lalu diisi ulang oleh server ini.
//
// Tidak pernah dicatat: query string, badan permintaan/respons, kata sandi, OTP, token,
// cookie (kecuali nilai did), header Authorization. Mencatat tidak pernah menggagalkan
// permintaan: semua galat ditelan (peringatan ke stderr paling sering 1x/10 menit).

import { createHash, randomBytes, timingSafeEqual } from "node:crypto";
import { constants as FS, promises as fsp } from "node:fs";
import { isIP } from "node:net";
import path from "node:path";

export const APP = "icalora";
export const PROXY_PREFIX = "/api/backend";
export const DID_MAX_AGE = 34_560_000;
// Metode yang diekspor route.ts; metode lain dijawab Next tanpa menyentuh backend.
const PROXY_METHODS = new Set(["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"]);
const MAX_LINE_BYTES = 4000;
const RID = /^[0-9a-f]{16}$/;
const DID = /^[A-Za-z0-9_-]{22}$/;
const HEX16 = /^[0-9a-f]{16}$/;
const COUNTRY = /^[A-Z0-9]{2}$/;
const VIA = new Set(["cloudflare", "gateway", "lan", "tailscale", "local", "direct"]);
const FP_HEADERS = [
  "user-agent",
  "accept-language",
  "accept-encoding",
  "sec-ch-ua",
  "sec-ch-ua-platform",
  "sec-ch-ua-mobile",
];
// Header IP klien yang memicu SPOOF_ATTEMPT bila kunci asal tidak cocok.
const CLIENT_IP_HEADERS = ["cf-connecting-ip", "true-client-ip", "x-forwarded-for", "x-real-ip"];
// Header klien dari Cloudflare/proxy yang dibuang bila kunci asal tidak cocok (selain cf-*).
const UNTRUSTED_CLIENT_HEADERS = new Set([...CLIENT_IP_HEADERS, "x-client-port"]);
const SPOOF_WINDOW_MS = 10_000;
const SPOOF_MAX_PEERS = 10_000;
const ORDER = [
  "ts", "app", "event", "ip", "port", "via", "peer", "method", "path", "status", "dur_ms",
  "rid", "user", "uid", "role", "tried", "attempt", "risk", "reason", "detail", "ua", "ref",
  "did", "fp", "fpjs", "country", "city",
];

const STATIC_PREFIXES = ["/_next/", "/static/", "/assets/"];
const STATIC_FILES = new Set([
  "/favicon.ico", "/robots.txt", "/manifest.json", "/manifest.webmanifest", "/site.webmanifest",
]);
const STATIC_EXT = /\.(js|css|png|jpe?g|gif|svg|ico|webp|woff2?|map)$/;
const SCAN_RAW = ["%2e%2e", "%252e", "..%2f", "..%5c", "%c0%ae", "%00", "..\\"];
const SCAN_EXT =
  /\.(php5?|phtml|aspx?|jspa?|cgi|pl|sql|bak|old|orig|swp|tar|tgz|gz|zip|rar|7z|env|ini|log|ya?ml|conf)$/;
const SCAN_SUBSTR = [
  "/wp-", "/wordpress", "xmlrpc", "phpmyadmin", "/pma", "/myadmin", "phpinfo", "/cgi-bin",
  "/vendor/", "/actuator", "/server-status", "/solr", "/druid", "/telescope", "/_ignition",
  "/boaform", "/hnap1", "/owa/", "/ecp/", "/autodiscover", "/remote/login", "/geoserver",
  "/manager/html", "/jenkins", "/etc/passwd", "/proc/self", "win.ini", "boot.ini", "swagger",
  "openapi", "api-docs", "/graphql", "composer.json", "package.json", "/config.json",
  "/console", "/shell", "/eval",
];

// ------------------------------------------------------------------ nilai & validasi

/** Teks satu baris (karakter kontrol & pemisah baris jadi spasi), dipotong `limit`. */
export function clean(value, limit) {
  return String(value ?? "")
    .replace(/[\u0000-\u001f\u007f\u2028\u2029]/g, " ")
    .trim()
    .slice(0, limit);
}

/** `2026-12-21T18:15:32.418+08:00` (WITA, tanpa bergantung zona waktu kontainer). */
export function isoWita(ms = Date.now()) {
  return new Date(ms + 8 * 3_600_000).toISOString().replace("Z", "+08:00");
}

/** Alamat IP kanonis (IPv4-mapped IPv6 -> IPv4) atau null bila bukan IP. */
export function normIp(value) {
  if (!value) return null;
  let text = String(value).trim();
  if (text.startsWith("[") && text.endsWith("]")) text = text.slice(1, -1);
  const mapped = /^::ffff:(\d{1,3}(?:\.\d{1,3}){3})$/i.exec(text);
  if (mapped) text = mapped[1];
  const version = isIP(text);
  if (!version) return null;
  return version === 6 ? text.toLowerCase() : text;
}

export function isLoopback(ip) {
  return ip === "::1" || (typeof ip === "string" && /^127\./.test(ip));
}

/** Jenis jalur untuk klien yang terhubung langsung (tanpa proxy tepercaya). */
export function peerVia(ip) {
  if (!ip) return "direct";
  if (isLoopback(ip)) return "local";
  if (ip.includes(":")) {
    if (ip.startsWith("fd7a:115c:a1e0:")) return "tailscale";
    if (/^f[cd]/.test(ip) || /^fe[89ab]/.test(ip)) return "lan";
    return "direct";
  }
  const [a, b] = ip.split(".").map(Number);
  if (a === 100 && b >= 64 && b <= 127) return "tailscale";
  if (a === 10 || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168)) return "lan";
  if (a === 169 && b === 254) return "lan";
  return "direct";
}

function header(headers, name) {
  const value = headers[name];
  if (Array.isArray(value)) return value.join(", ");
  return typeof value === "string" ? value : "";
}

/** fp: 16 heks pertama sha256 atas header peramban (sama persis dengan backend). */
export function fingerprint(headers) {
  const raw = FP_HEADERS.map((name) => header(headers, name)).join("|");
  return createHash("sha256").update(raw, "utf8").digest("hex").slice(0, 16);
}

/** Jalur saja (tanpa query string/fragmen), maks. 300 karakter. */
export function cleanPath(raw) {
  const text = String(raw || "/").split("?", 1)[0].split("#", 1)[0];
  return clean(text, 300) || "/";
}

/** Referer -> origin + jalur (tanpa kredensial, query, fragmen), maks. 200 karakter. */
export function cleanRef(value) {
  if (!value) return null;
  try {
    const url = new URL(String(value).trim());
    if (url.protocol !== "http:" && url.protocol !== "https:") return null;
    return clean(`${url.protocol}//${url.host}${url.pathname || "/"}`, 200) || null;
  } catch {
    return null;
  }
}

export function newDid() {
  return randomBytes(16).toString("base64url");
}

export function newRid() {
  return randomBytes(8).toString("hex");
}

function toPort(value) {
  const n = Number(String(value ?? "").trim());
  return Number.isInteger(n) && n > 0 && n < 65536 ? n : null;
}

function decode(value) {
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
}

export function isStatic(p) {
  const low = p.toLowerCase();
  return (
    STATIC_PREFIXES.some((pre) => low.startsWith(pre)) ||
    STATIC_FILES.has(low) ||
    STATIC_EXT.test(low)
  );
}

export function isHealth(p) {
  const last = p.toLowerCase().replace(/\/+$/, "").split("/").pop();
  return last === "health" || last === "healthz";
}

/** Jalur khas pemindai: berkas dot (.env/.git/...), traversal, PHP/ASP/JSP, panel admin umum. */
export function isScanner(p) {
  const raw = p.toLowerCase();
  if (SCAN_RAW.some((tok) => raw.includes(tok))) return true;
  const decoded = decode(raw);
  for (const seg of decoded.split("/")) {
    if (!seg) continue;
    if (seg === ".." || (seg.startsWith(".") && seg !== ".well-known")) return true;
    if (SCAN_EXT.test(seg)) return true;
  }
  return SCAN_SUBSTR.some((tok) => decoded.includes(tok));
}

function isProxyPath(p) {
  return p === PROXY_PREFIX || p.startsWith(PROXY_PREFIX + "/");
}

/** Event bawaan dari status & jalur (selaras dengan backend). */
export function classify(method, p, status) {
  if (status >= 400 && isScanner(p)) {
    return { event: "SCANNER", reason: "scanner_path", risk: "HIGH" };
  }
  if (status === 404) return { event: "NOT_FOUND" };
  if (status === 401 || status === 403) return { event: "ACCESS_DENIED" };
  if (status === 429) return { event: "RATE_LIMITED", reason: "rate_limited" };
  if (status >= 500) return { event: "SERVER_ERROR" };
  if (status === 413 && isProxyPath(p)) {
    return { event: "UPLOAD", detail: "ditolak", reason: "too_large" };
  }
  if ((status === 400 || status === 422) && p.startsWith(PROXY_PREFIX + "/auth/")) {
    return { event: "BAD_REQUEST" };
  }
  if (isProxyPath(p)) return { event: "API_CALL" };
  return method === "GET" || method === "HEAD" ? { event: "PAGE_ACCESS" } : { event: "API_CALL" };
}

// ------------------------------------------------------------------ kunci asal Cloudflare

/** Konfigurasi kunci asal dari env: secret kosong = mati (perilaku lama). */
export function originAuthConfig(env = process.env) {
  const secret = String(env.ORIGIN_AUTH_SECRET ?? "").trim();
  const name = String(env.ORIGIN_AUTH_HEADER ?? "").trim().toLowerCase() || "x-origin-auth";
  return { secret, header: name };
}

function digest(value) {
  return createHash("sha256").update(String(value), "utf8").digest();
}

/**
 * Status kunci asal: "off" (secret kosong), "ok", "missing", atau "invalid".
 * Perbandingan constant-time atas sha256 kedua nilai (panjang selalu sama).
 */
export function checkOriginAuth(headers, config) {
  if (!config || !config.secret) return "off";
  const sent = header(headers, config.header).trim();
  if (!sent) return "missing";
  return timingSafeEqual(digest(sent), digest(config.secret)) ? "ok" : "invalid";
}

/** Nama header IP klien yang ada (tidak kosong) pada permintaan. */
export function clientIpHeadersPresent(headers) {
  return CLIENT_IP_HEADERS.filter((name) => header(headers, name).trim() !== "");
}

/** Pembatas SPOOF_ATTEMPT: paling banyak satu baris per peer per `windowMs`. */
export function createSpoofLimiter(windowMs = SPOOF_WINDOW_MS) {
  const last = new Map();
  return function allow(peer, now = Date.now()) {
    const key = String(peer || "?");
    const prev = last.get(key);
    if (prev !== undefined && now - prev < windowMs) return false;
    if (last.size >= SPOOF_MAX_PEERS) {
      for (const [k, t] of last) if (now - t >= windowMs) last.delete(k);
      if (last.size >= SPOOF_MAX_PEERS) last.clear();
    }
    last.set(key, now);
    return true;
  };
}

function deleteHeader(req, name) {
  delete req.headers[name];
  const raw = req.rawHeaders;
  if (!Array.isArray(raw)) return;
  for (let i = raw.length - 2; i >= 0; i -= 2) {
    if (String(raw[i]).toLowerCase() === name) raw.splice(i, 2);
  }
}

// ------------------------------------------------------------------ kepercayaan & konteks

/**
 * Info klien dari soket + header. Header turunan proxy hanya dipercaya dari loopback dan,
 * bila kunci asal aktif, hanya bila `trustHeaders` (kunci asal cocok).
 * @returns {{ip: string, via: string, port?: number, peer?: string, country?: string, city?: string}}
 */
export function resolveClient(headers, remoteAddress, remotePort, trustHeaders = true) {
  const peer = normIp(remoteAddress);
  const sockIp = peer || clean(remoteAddress || "?", 64) || "?";
  if (trustHeaders && isLoopback(peer)) {
    const cf = normIp(header(headers, "cf-connecting-ip"));
    if (cf) {
      const info = { ip: cf, via: "cloudflare", peer: sockIp };
      const port = toPort(header(headers, "x-client-port"));
      if (port) info.port = port;
      const country = header(headers, "cf-ipcountry").trim().toUpperCase();
      if (COUNTRY.test(country)) info.country = country;
      const city = clean(decode(header(headers, "cf-ipcity")), 64);
      if (city) info.city = city;
      return info;
    }
  }
  const info = { ip: sockIp, via: peerVia(peer) };
  const port = toPort(remotePort);
  if (port) info.port = port;
  return info;
}

/** Konteks permintaan dari header x-icalora-* yang disisipkan server.mjs (dipakai route.ts). */
export function contextFromHeaders(get) {
  const ip = normIp(get("x-icalora-client-ip"));
  if (!ip) return null;
  const ctx = { ip };
  const via = (get("x-icalora-via") || "").trim();
  if (VIA.has(via)) ctx.via = via;
  const port = toPort(get("x-icalora-client-port"));
  if (port) ctx.port = port;
  const peer = normIp(get("x-icalora-peer"));
  if (peer && peer !== ip) ctx.peer = peer;
  const rid = (get("x-request-id") || "").trim();
  if (RID.test(rid)) ctx.rid = rid;
  const did = (get("x-icalora-did") || "").trim();
  if (DID.test(did)) ctx.did = did;
  const fp = (get("x-icalora-fp") || "").trim();
  if (HEX16.test(fp)) ctx.fp = fp;
  const ref = cleanRef(get("x-icalora-ref"));
  if (ref) ctx.ref = ref;
  const country = (get("x-icalora-country") || "").trim().toUpperCase();
  if (COUNTRY.test(country)) ctx.country = country;
  const city = clean(decode(get("x-icalora-city") || ""), 64);
  if (city) ctx.city = city;
  const ts = Number(get("x-icalora-ts"));
  if (Number.isFinite(ts) && ts > 0) ctx.t0 = ts;
  const ua = clean(get("user-agent") || "", 200);
  if (ua) ctx.ua = ua;
  const fpjs = (get("x-device-fp") || "").trim();
  if (HEX16.test(fpjs)) ctx.fpjs = fpjs;
  return ctx;
}

// ------------------------------------------------------------------ penulisan berkas

let lastWarn = -Infinity;

function warn(message) {
  const now = Date.now();
  if (now - lastWarn < 600_000) return;
  lastWarn = now;
  console.warn(`[log-keamanan] ${message}`);
}

export function logDir() {
  const dir = process.env.SECURITY_LOG_DIR;
  return dir === undefined ? "/var/log/keamanan" : dir.trim();
}

/** Objek baris: kunci berurutan, tanpa null/kosong. */
export function buildLine(fields) {
  const out = {};
  for (const key of ORDER) {
    const value = fields[key];
    if (value === undefined || value === null || value === "") continue;
    out[key] = value;
  }
  return out;
}

function encode(obj) {
  const data = Buffer.from(JSON.stringify(obj) + "\n", "utf8");
  if (data.length <= MAX_LINE_BYTES) return data;
  const slim = { ...obj, path: String(obj.path || "/").slice(0, 120) };
  for (const key of ["ua", "ref", "detail", "city"]) delete slim[key];
  return Buffer.from(JSON.stringify(slim) + "\n", "utf8");
}

/** Tambahkan satu baris (O_APPEND, satu write). Tidak pernah melempar. */
export async function writeLine(obj, dir = logDir()) {
  if (!dir) return false;
  let handle;
  try {
    const file = path.join(dir, `${APP}-${String(obj.ts).slice(0, 10)}.jsonl`);
    handle = await fsp.open(
      file,
      FS.O_WRONLY | FS.O_APPEND | FS.O_CREAT | FS.O_NOFOLLOW | (FS.O_CLOEXEC ?? 0),
      0o640,
    );
    await handle.write(encode(obj));
    return true;
  } catch (err) {
    warn(`tidak bisa menulis ke ${dir} (${err && err.code ? err.code : "galat"})`);
    return false;
  } finally {
    if (handle) await handle.close().catch(() => {});
  }
}

/** Baris untuk penolakan lokal proxy /api/backend (permintaan tidak sampai ke backend). */
export function proxyRejectLine(ctx, method, pathname, status, extra = {}) {
  const t0 = ctx.t0 || Date.now();
  const { t0: _ignored, ...rest } = ctx;
  void _ignored;
  return buildLine({
    ...rest,
    ...classify(method, pathname, status),
    ...extra,
    ts: isoWita(t0),
    app: APP,
    method,
    path: cleanPath(pathname),
    status,
    dur_ms: Math.max(0, Math.round(Date.now() - t0)),
  });
}

// ------------------------------------------------------------------ pembungkus handler

export function didCookie(value, secure) {
  const name = secure ? "__Host-did" : "did";
  const attrs = `Max-Age=${DID_MAX_AGE}; Path=/; HttpOnly; SameSite=Lax`;
  return `${name}=${value}; ${attrs}${secure ? "; Secure" : ""}`;
}

export function readDid(cookieHeader) {
  for (const part of String(cookieHeader || "").split(";")) {
    const idx = part.indexOf("=");
    if (idx < 0) continue;
    const name = part.slice(0, idx).trim();
    if (name !== "__Host-did" && name !== "did") continue;
    const value = part.slice(idx + 1).trim();
    if (DID.test(value)) return value;
  }
  return null;
}

function shouldLog(method, p, status, isPrefetch) {
  if (isProxyPath(p)) {
    // Backend mencatat panggilan yang diteruskan; route.ts mencatat penolakan lokalnya.
    return !PROXY_METHODS.has(method);
  }
  if (status >= 400) return true;
  if (isStatic(p) || isHealth(p)) return false;
  return !isPrefetch;
}

/**
 * Bungkus handler Next: konteks klien tepercaya, cookie did, X-Request-ID, header konteks
 * untuk proxy /api/backend, lalu satu baris log saat respons selesai.
 * @param {(req: import("node:http").IncomingMessage, res: import("node:http").ServerResponse) => unknown} handle
 * @param {{secureCookie?: boolean, dir?: string}} [options]
 */
export function wrapHandler(handle, options = {}) {
  const secureCookie = options.secureCookie ?? process.env.DID_COOKIE_INSECURE !== "1";
  const dir = options.dir;
  const originAuth = options.originAuth ?? originAuthConfig();
  const allowSpoofLine = createSpoofLimiter(options.spoofWindowMs);
  return function securityLogListener(req, res) {
    let ctx = null;
    try {
      const t0 = Date.now();
      const headers = req.headers;
      const method = clean(req.method || "GET", 16).toUpperCase();
      const pathname = cleanPath(req.url);
      const auth = checkOriginAuth(headers, originAuth);
      // Kunci asal tidak pernah diteruskan ke Next/backend/log.
      deleteHeader(req, originAuth.header);
      const trusted = auth === "off" || auth === "ok";
      let spoof = null;
      if (!trusted) {
        const claimed = clientIpHeadersPresent(headers);
        if (claimed.length) {
          spoof = {
            reason: auth === "missing" ? "origin_auth_missing" : "origin_auth_invalid",
            detail: `header: ${claimed.join(", ")}`,
          };
        }
        // Header klien Cloudflare/proxy tidak dipercaya untuk keperluan apa pun di hilir.
        for (const name of Object.keys(headers)) {
          if (UNTRUSTED_CLIENT_HEADERS.has(name) || name.startsWith("cf-")) deleteHeader(req, name);
        }
      }
      const info = resolveClient(
        headers,
        req.socket?.remoteAddress,
        req.socket?.remotePort,
        trusted,
      );
      if (spoof && !allowSpoofLine(info.ip)) spoof = null;
      const rid = newRid();
      let did = readDid(header(headers, "cookie"));
      let setDid = null;
      if (!did) {
        did = newDid();
        setDid = didCookie(did, secureCookie);
      }
      const fp = fingerprint(headers);
      const ref = cleanRef(header(headers, "referer"));
      const ua = clean(header(headers, "user-agent"), 200);
      const isPrefetch =
        header(headers, "next-router-prefetch") === "1" ||
        header(headers, "purpose") === "prefetch" ||
        header(headers, "sec-purpose").includes("prefetch");
      const isRsc = header(headers, "rsc") === "1";

      // Header konteks dari klien TIDAK pernah dipercaya: buang lalu isi ulang.
      for (const name of Object.keys(headers)) {
        if (name.startsWith("x-icalora-") || name === "x-request-id") delete headers[name];
      }
      headers["x-request-id"] = rid;
      headers["x-icalora-ts"] = String(t0);
      headers["x-icalora-client-ip"] = info.ip;
      headers["x-icalora-via"] = info.via;
      if (info.port) headers["x-icalora-client-port"] = String(info.port);
      if (info.peer) headers["x-icalora-peer"] = info.peer;
      headers["x-icalora-did"] = did;
      headers["x-icalora-fp"] = fp;
      if (ref) headers["x-icalora-ref"] = ref;
      if (info.country) headers["x-icalora-country"] = info.country;
      if (info.city) headers["x-icalora-city"] = encodeURIComponent(info.city);

      res.setHeader("X-Request-ID", rid);
      if (setDid) {
        res.appendHeader("Set-Cookie", setDid);
        // Next bisa menimpa Set-Cookie dengan setHeader (cookies() saat render): pertahankan did.
        const original = res.setHeader.bind(res);
        res.setHeader = (name, value) => {
          if (String(name).toLowerCase() === "set-cookie") {
            const list = (Array.isArray(value) ? value : [value]).map(String);
            if (!list.some((c) => /^(__Host-)?did=/.test(c))) list.push(setDid);
            return original(name, list);
          }
          return original(name, value);
        };
      }
      ctx = {
        t0, method, pathname, info, rid, did, fp, ref, ua, isPrefetch, isRsc, spoof, done: false,
      };
    } catch (err) {
      warn(`gagal menyiapkan konteks (${err && err.name ? err.name : "galat"})`);
      ctx = null;
    }

    const finish = (finished) => {
      if (!ctx || ctx.done) return;
      ctx.done = true;
      try {
        const status = finished || res.headersSent ? res.statusCode : 0;
        const events = [];
        if (shouldLog(ctx.method, ctx.pathname, status, ctx.isPrefetch)) {
          const auto = classify(ctx.method, ctx.pathname, status);
          const extra = auto.event === "PAGE_ACCESS" && ctx.isRsc ? { detail: "navigasi" } : {};
          events.push({ ...auto, ...extra });
        }
        if (ctx.spoof) events.push({ event: "SPOOF_ATTEMPT", risk: "HIGH", ...ctx.spoof });
        for (const fields of events) {
          const line = buildLine({
            ...fields,
            ts: isoWita(ctx.t0),
            app: APP,
            ip: ctx.info.ip,
            port: ctx.info.port,
            via: ctx.info.via,
            peer: ctx.info.peer,
            method: ctx.method,
            path: ctx.pathname,
            status,
            dur_ms: Math.max(0, Date.now() - ctx.t0),
            rid: ctx.rid,
            ua: ctx.ua,
            ref: ctx.ref,
            did: ctx.did,
            fp: ctx.fp,
            country: ctx.info.country,
            city: ctx.info.city,
          });
          void writeLine(line, dir);
        }
      } catch (err) {
        warn(`gagal menyusun baris (${err && err.name ? err.name : "galat"})`);
      }
    };
    res.once("finish", () => finish(true));
    res.once("close", () => finish(res.writableFinished));
    return handle(req, res);
  };
}
