// Uji unit log keamanan sisi frontend: `npm run test:unit` (node:test, tanpa dependensi tambahan).
import assert from "node:assert/strict";
import { mkdtempSync, readdirSync, readFileSync, rmSync, statSync } from "node:fs";
import { request as httpRequest, createServer } from "node:http";
import path from "node:path";
import { after, before, describe, test } from "node:test";

import {
  checkOriginAuth,
  classify,
  cleanRef,
  createSpoofLimiter,
  originAuthConfig,
  contextFromHeaders,
  fingerprint,
  isScanner,
  isoWita,
  proxyRejectLine,
  readDid,
  resolveClient,
  wrapHandler,
  writeLine,
} from "./log-keamanan.mjs";

const REQUIRED = ["ts", "app", "event", "ip", "method", "path", "status", "dur_ms", "rid"];
const TS = /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}\+08:00$/;
const DID = "AbCdEfGhIjKlMnOpQrStUv";

const dir = mkdtempSync(path.join(import.meta.dirname, ".uji-"));
after(() => rmSync(dir, { recursive: true, force: true }));

function lines() {
  const out = [];
  for (const name of readdirSync(dir).sort()) {
    if (!name.endsWith(".jsonl")) continue;
    for (const raw of readFileSync(path.join(dir, name), "utf8").split("\n")) {
      if (!raw) continue;
      assert.ok(Buffer.byteLength(raw) < 4096);
      out.push(JSON.parse(raw));
    }
  }
  return out;
}

function rawLog() {
  return readdirSync(dir)
    .filter((n) => n.endsWith(".jsonl"))
    .map((n) => readFileSync(path.join(dir, n), "utf8"))
    .join("");
}

async function settle() {
  await new Promise((r) => setTimeout(r, 60));
}

test("format waktu WITA dan kunci berurutan tanpa nilai kosong", () => {
  assert.match(isoWita(Date.UTC(2026, 11, 21, 10, 15, 32, 418)), TS);
  assert.equal(isoWita(Date.UTC(2026, 11, 21, 10, 15, 32, 418)), "2026-12-21T18:15:32.418+08:00");
  assert.equal(isoWita(Date.UTC(2026, 11, 21, 16, 30)), "2026-12-22T00:30:00.000+08:00");
});

test("fp sama dengan backend (vektor tetap)", () => {
  const headers = {
    "user-agent": "UA",
    "accept-language": "id-ID",
    "accept-encoding": "gzip",
    "sec-ch-ua": '"Chromium";v="140"',
    "sec-ch-ua-platform": '"Linux"',
    "sec-ch-ua-mobile": "?0",
  };
  assert.equal(fingerprint(headers), "e2c5bcffc6d3661d");
});

test("IP dari header hanya dipercaya dari loopback (cloudflared lokal)", () => {
  const h = {
    "cf-connecting-ip": "198.51.100.7",
    "x-client-port": "50123",
    "cf-ipcountry": "id",
    "cf-ipcity": "Makassar",
  };
  assert.deepEqual(resolveClient(h, "127.0.0.1", 41000), {
    ip: "198.51.100.7",
    via: "cloudflare",
    peer: "127.0.0.1",
    port: 50123,
    country: "ID",
    city: "Makassar",
  });
  assert.deepEqual(resolveClient(h, "::ffff:203.0.113.9", 5555), {
    ip: "203.0.113.9",
    via: "direct",
    port: 5555,
  });
  assert.deepEqual(resolveClient({}, "::1", 6000), { ip: "::1", via: "local", port: 6000 });
  assert.equal(resolveClient(h, "100.101.102.103", 1).via, "tailscale");
  assert.equal(resolveClient(h, "192.168.1.5", 1).via, "lan");
  assert.equal(resolveClient({ "cf-connecting-ip": "bukan-ip" }, "127.0.0.1", 1).via, "local");
});

test("klasifikasi pemindai, 404, dan referer tanpa query", () => {
  for (const p of ["/.env", "/.git/config", "/wp-login.php", "/x/%2e%2e/etc/passwd", "/phpmyadmin/"]) {
    assert.equal(classify("GET", p, 404).event, "SCANNER", p);
  }
  assert.equal(isScanner("/.well-known/security.txt"), false);
  assert.equal(isScanner("/admin=-000"), false);
  assert.equal(classify("GET", "/tidak-ada", 404).event, "NOT_FOUND");
  assert.equal(classify("GET", "/dashboard", 200).event, "PAGE_ACCESS");
  assert.equal(classify("POST", "/api/backend/tools/x", 413).event, "UPLOAD");
  assert.equal(classify("POST", "/api/backend/auth/login", 400).event, "BAD_REQUEST");
  assert.equal(cleanRef("https://u:p@Contoh.id/a?token=x#f"), "https://contoh.id/a");
  assert.equal(cleanRef("javascript:alert(1)"), null);
  assert.equal(readDid(`a=1; __Host-did=${DID}; b=2`), DID);
  assert.equal(readDid("__Host-did=pendek"), null);
});

test("penolakan lokal proxy memakai konteks dari server.mjs", async () => {
  const headers = new Map(
    Object.entries({
      "x-icalora-client-ip": "198.51.100.8",
      "x-icalora-client-port": "40000",
      "x-icalora-via": "cloudflare",
      "x-icalora-peer": "127.0.0.1",
      "x-request-id": "0123456789abcdef",
      "x-icalora-did": DID,
      "x-icalora-fp": "fedcba9876543210",
      "x-icalora-ts": String(Date.now() - 5),
      "x-icalora-city": encodeURIComponent("Kota Baru"),
      "user-agent": "UA",
    }),
  );
  const ctx = contextFromHeaders((n) => headers.get(n) ?? null);
  const line = proxyRejectLine(ctx, "GET", "/api/backend/docs", 404);
  for (const key of REQUIRED) assert.ok(key in line, key);
  assert.equal(line.event, "NOT_FOUND");
  assert.equal(line.ip, "198.51.100.8");
  assert.equal(line.port, 40000);
  assert.equal(line.rid, "0123456789abcdef");
  assert.equal(line.city, "Kota Baru");
  assert.ok(!("t0" in line));
  assert.equal(contextFromHeaders(() => null), null);
  assert.ok(await writeLine(line, dir));
  const file = readdirSync(dir).find((n) => n.endsWith(".jsonl"));
  assert.equal(statSync(path.join(dir, file)).mode & 0o777, 0o640);
});

describe("server HTTP terbungkus (loopback)", () => {
  let server;
  let base;
  const seen = [];

  before(async () => {
    const handle = (req, res) => {
      seen.push({ ...req.headers });
      const url = req.url.split("?")[0];
      if (url === "/override-cookie") {
        res.setHeader("Set-Cookie", ["sesi=dari-next; Path=/"]);
      }
      if (url.startsWith("/api/backend/")) {
        res.statusCode = 200;
        res.setHeader("content-type", "application/json");
        res.end("{}");
        return;
      }
      const ok = ["/", "/override-cookie", "/dashboard"].includes(url) || url.startsWith("/_next/");
      res.statusCode = ok ? 200 : 404;
      res.setHeader("content-type", "text/html");
      res.end("<html></html>");
    };
    server = createServer(wrapHandler(handle, { dir, secureCookie: true }));
    await new Promise((r) => server.listen(0, "127.0.0.1", r));
    base = { host: "127.0.0.1", port: server.address().port };
  });
  after(() => server.close());

  function get(urlPath, headers = {}, method = "GET") {
    return new Promise((resolve, reject) => {
      const req = httpRequest({ ...base, path: urlPath, method, headers }, (res) => {
        res.resume();
        res.on("end", () => resolve(res));
      });
      req.on("error", reject);
      req.end();
    });
  }

  test("halaman: X-Request-ID, cookie did, baris PAGE_ACCESS tanpa query/rahasia", async () => {
    const before = lines().length;
    const res = await get("/?token=RAHASIA-QUERY&q=1", {
      "user-agent": "UjiUA/1.0",
      authorization: "Bearer RAHASIA-BEARER",
      cookie: "__Host-icalora_session=RAHASIA-SESI",
      "cf-connecting-ip": "198.51.100.9",
      "x-client-port": "51515",
      "x-icalora-client-ip": "192.0.2.66",
      "x-request-id": "ffffffffffffffff",
      referer: "https://icalora.contoh.id/login?next=RAHASIA-REF",
    });
    await settle();
    const rid = res.headers["x-request-id"];
    assert.match(rid, /^[0-9a-f]{16}$/);
    assert.notEqual(rid, "ffffffffffffffff");
    const cookie = res.headers["set-cookie"].find((c) => c.startsWith("__Host-did="));
    assert.match(
      cookie,
      /^__Host-did=[A-Za-z0-9_-]{22}; Max-Age=34560000; Path=\/; HttpOnly; SameSite=Lax; Secure$/,
    );
    const line = lines()[before];
    for (const key of REQUIRED) assert.ok(key in line, key);
    assert.equal(line.event, "PAGE_ACCESS");
    assert.equal(line.app, "icalora");
    assert.equal(line.path, "/");
    assert.equal(line.rid, rid);
    assert.equal(line.ip, "198.51.100.9");
    assert.equal(line.port, 51515);
    assert.equal(line.via, "cloudflare");
    assert.equal(line.peer, "127.0.0.1");
    assert.equal(line.did, cookie.slice("__Host-did=".length, "__Host-did=".length + 22));
    assert.match(line.fp, /^[0-9a-f]{16}$/);
    assert.equal(line.ref, "https://icalora.contoh.id/login");
    const raw = rawLog();
    for (const secret of ["RAHASIA", "?", "192.0.2.66", "ffffffffffffffff"]) {
      assert.ok(!raw.includes(secret), secret);
    }
    // Header konteks dari klien dibuang lalu diisi ulang untuk Next/proxy.
    const injected = seen.at(-1);
    assert.equal(injected["x-icalora-client-ip"], "198.51.100.9");
    assert.equal(injected["x-request-id"], rid);
  });

  test("cookie did yang sah dipakai ulang; 404 pemindai dicatat SCANNER", async () => {
    const before = lines().length;
    const res = await get("/.env", { cookie: `__Host-did=${DID}` });
    await settle();
    assert.equal(res.statusCode, 404);
    assert.equal(res.headers["set-cookie"], undefined);
    const line = lines()[before];
    assert.equal(line.event, "SCANNER");
    assert.equal(line.reason, "scanner_path");
    assert.equal(line.risk, "HIGH");
    assert.equal(line.did, DID);
    assert.equal(line.via, "local");
    assert.equal(line.ip, "127.0.0.1");
  });

  test("Set-Cookie dari Next tidak menghapus cookie did", async () => {
    const res = await get("/override-cookie");
    await settle();
    const cookies = res.headers["set-cookie"];
    assert.ok(cookies.some((c) => c.startsWith("sesi=dari-next")));
    assert.ok(cookies.some((c) => c.startsWith("__Host-did=")));
  });

  test("aset statis, prefetch, dan proxy /api/backend tidak dicatat di sini", async () => {
    const before = lines().length;
    await get("/_next/static/chunks/app.js", { cookie: `__Host-did=${DID}` });
    await get("/dashboard", { "next-router-prefetch": "1", rsc: "1" });
    await get("/api/backend/auth/me");
    await settle();
    assert.equal(lines().length, before);
    await get("/dashboard", { rsc: "1" });
    await settle();
    const nav = lines()[before];
    assert.equal(nav.event, "PAGE_ACCESS");
    assert.equal(nav.detail, "navigasi");
  });
});

// ------------------------------------------------------------------ kunci asal Cloudflare

const ORIGIN_SECRET = "uji-kunci-asal-0123456789abcdef-RAHASIA";

test("konfigurasi & cek kunci asal (constant-time, panjang aman)", () => {
  assert.deepEqual(originAuthConfig({}), { secret: "", header: "x-origin-auth" });
  assert.deepEqual(originAuthConfig({ ORIGIN_AUTH_SECRET: " s ", ORIGIN_AUTH_HEADER: "X-Kunci" }), {
    secret: "s",
    header: "x-kunci",
  });
  const cfg = { secret: ORIGIN_SECRET, header: "x-origin-auth" };
  assert.equal(checkOriginAuth({ "x-origin-auth": ORIGIN_SECRET }, { secret: "", header: "x" }), "off");
  assert.equal(checkOriginAuth({ "x-origin-auth": ORIGIN_SECRET }, cfg), "ok");
  assert.equal(checkOriginAuth({}, cfg), "missing");
  assert.equal(checkOriginAuth({ "x-origin-auth": "  " }, cfg), "missing");
  assert.equal(checkOriginAuth({ "x-origin-auth": "x" }, cfg), "invalid");
  assert.equal(checkOriginAuth({ "x-origin-auth": ORIGIN_SECRET + "x" }, cfg), "invalid");
  // (a) tanpa kunci asal: perilaku lama (header Cloudflare dari loopback dipercaya).
  assert.equal(resolveClient({ "cf-connecting-ip": "198.51.100.7" }, "127.0.0.1", 1).ip, "198.51.100.7");
  assert.equal(
    resolveClient({ "cf-connecting-ip": "198.51.100.7" }, "127.0.0.1", 1, false).ip,
    "127.0.0.1",
  );
});

test("pembatas SPOOF_ATTEMPT: 1 baris per peer per jendela", () => {
  const allow = createSpoofLimiter(10_000);
  assert.equal(allow("127.0.0.1", 1_000), true);
  assert.equal(allow("127.0.0.1", 5_000), false);
  assert.equal(allow("::1", 5_000), true);
  assert.equal(allow("127.0.0.1", 11_000), true);
});

describe("server HTTP terbungkus dengan kunci asal aktif", () => {
  let server;
  let base;
  const seen = [];

  before(async () => {
    const handle = (req, res) => {
      seen.push({ headers: { ...req.headers }, raw: [...req.rawHeaders] });
      res.statusCode = req.url.split("?")[0] === "/" ? 200 : 404;
      res.setHeader("content-type", "text/html");
      res.end("<html></html>");
    };
    const originAuth = { secret: ORIGIN_SECRET, header: "x-origin-auth" };
    server = createServer(
      wrapHandler(handle, { dir, secureCookie: true, originAuth, spoofWindowMs: 250 }),
    );
    await new Promise((r) => server.listen(0, "127.0.0.1", r));
    base = { host: "127.0.0.1", port: server.address().port };
  });
  after(() => server.close());

  function get(urlPath, headers = {}) {
    return new Promise((resolve, reject) => {
      const req = httpRequest({ ...base, path: urlPath, headers }, (res) => {
        res.resume();
        res.on("end", () => resolve(res));
      });
      req.on("error", reject);
      req.end();
    });
  }

  function byRid(rid) {
    return lines().filter((l) => l.rid === rid);
  }

  const cfHeaders = {
    "cf-connecting-ip": "203.0.113.77",
    "x-client-port": "50123",
    "cf-ipcountry": "ID",
    "cf-ray": "abc-SIN",
    "user-agent": "UjiUA/1.0",
  };

  test("(b) kunci asal benar: IP Cloudflare dipakai, header kunci tidak diteruskan", async () => {
    const res = await get("/", { ...cfHeaders, "x-origin-auth": ORIGIN_SECRET });
    await settle();
    const found = byRid(res.headers["x-request-id"]);
    assert.equal(found.length, 1);
    const [line] = found;
    assert.equal(line.event, "PAGE_ACCESS");
    assert.equal(line.ip, "203.0.113.77");
    assert.equal(line.via, "cloudflare");
    assert.equal(line.port, 50123);
    assert.equal(line.country, "ID");
    const { headers, raw } = seen.at(-1);
    assert.equal(headers["x-origin-auth"], undefined);
    assert.ok(!raw.some((v) => String(v).toLowerCase() === "x-origin-auth"));
    assert.equal(headers["x-icalora-client-ip"], "203.0.113.77");
    assert.equal(headers["cf-connecting-ip"], "203.0.113.77");
  });

  for (const [label, auth, reason] of [
    ["tidak ada", undefined, "origin_auth_missing"],
    ["salah", "kunci-palsu-0123456789abcdef", "origin_auth_invalid"],
  ]) {
    test(`(c)(e) kunci asal ${label} + CF-Connecting-IP palsu: IP peer + SPOOF_ATTEMPT`, async () => {
      const headers = { ...cfHeaders, "x-forwarded-for": "203.0.113.78" };
      if (auth) headers["x-origin-auth"] = auth;
      await new Promise((r) => setTimeout(r, 300)); // lewati jendela pembatas uji sebelumnya
      const res = await get("/", headers);
      await settle();
      const found = byRid(res.headers["x-request-id"]);
      const main = found.find((l) => l.event === "PAGE_ACCESS");
      const spoof = found.find((l) => l.event === "SPOOF_ATTEMPT");
      assert.equal(res.statusCode, 200);
      assert.equal(main.ip, "127.0.0.1");
      assert.equal(main.via, "local");
      assert.ok(!("country" in main));
      assert.equal(spoof.ip, "127.0.0.1");
      assert.equal(spoof.risk, "HIGH");
      assert.equal(spoof.reason, reason);
      assert.equal(spoof.detail, "header: cf-connecting-ip, x-forwarded-for");
      // Hilir (Next, proxy ke backend, pagar login backend) hanya melihat IP peer.
      const seenHeaders = seen.at(-1).headers;
      assert.equal(seenHeaders["x-icalora-client-ip"], "127.0.0.1");
      assert.equal(seenHeaders["x-icalora-via"], "local");
      const dropped = ["cf-connecting-ip", "x-forwarded-for", "x-client-port", "cf-ipcountry", "cf-ray"];
      for (const name of [...dropped, "x-origin-auth"]) {
        assert.equal(seenHeaders[name], undefined, name);
      }
      assert.ok(!JSON.stringify(found).includes("203.0.113.77"));
      // Dibatasi: permintaan kedua dalam jendela (produksi 10 detik) tanpa SPOOF_ATTEMPT baru.
      const res2 = await get("/", headers);
      await settle();
      assert.ok(!byRid(res2.headers["x-request-id"]).some((l) => l.event === "SPOOF_ATTEMPT"));
    });
  }

  test("tanpa header IP klien (akses lokal/LAN/healthcheck): tanpa SPOOF_ATTEMPT", async () => {
    const res = await get("/", { "user-agent": "UjiUA/1.0" });
    await settle();
    const found = byRid(res.headers["x-request-id"]);
    assert.deepEqual(found.map((l) => l.event), ["PAGE_ACCESS"]);
    assert.equal(found[0].ip, "127.0.0.1");
  });

  test("(d) nilai kunci asal tidak pernah muncul di log", async () => {
    await get("/.env", { "x-origin-auth": ORIGIN_SECRET });
    await get("/", { "x-origin-auth": ORIGIN_SECRET + "-salah", "cf-connecting-ip": "198.51.100.1" });
    await settle();
    const raw = rawLog();
    assert.ok(!raw.includes(ORIGIN_SECRET));
    assert.ok(!raw.includes("RAHASIA"));
    assert.ok(!raw.includes("kunci-palsu"));
  });
});
