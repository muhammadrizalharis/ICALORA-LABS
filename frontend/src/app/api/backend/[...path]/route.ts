import { NextRequest } from "next/server";
// Modul .mjs bersama server.mjs (log keamanan; tanpa dependensi pihak ketiga).
import {
  contextFromHeaders,
  proxyRejectLine,
  writeLine,
} from "../../../../../server/log-keamanan.mjs";

// Proxy same-origin ke backend. Dibuat sebagai Route Handler (bukan rewrites)
// agar tidak terkena batas waktu 30 detik milik proxy rewrite bawaan Next —
// beberapa tool LLM (Daftar Isi, Perbaikan Dokumen, Grader) butuh lebih lama.
const BACKEND_ORIGIN = process.env.BACKEND_ORIGIN ?? "http://127.0.0.1:58010";

// Beri waktu lega untuk tugas LLM yang berat (detik).
const PROXY_TIMEOUT_MS = 240_000;

// Batas badan permintaan (unggahan audio backend maks. 50 MB + overhead multipart).
const MAX_BODY_BYTES = Math.max(1, Number(process.env.PROXY_MAX_BODY_MB ?? "60")) * 1024 * 1024;

export const maxDuration = 300;

// Hanya API yang dipakai frontend yang diteruskan. /docs, /openapi.json, /health/* (rincian
// infrastruktur), header internal bot, dan rute backend lain tidak terjangkau dari internet.
function isAllowedPath(segments: string[]): boolean {
  const [head, ...rest] = segments;
  switch (head) {
    case "auth":
    case "tools":
      return rest.length > 0;
    case "features":
    case "health":
      return rest.length === 0;
    case "ingest":
      return rest.length === 1 && rest[0] === "status";
    default:
      return false;
  }
}

// Segmen sudah di-decode Next: tolak "." / ".." / garis miring / karakter kontrol agar
// `auth%2F..%2Fdocs` dan sejenisnya tidak bisa keluar dari daftar izin.
function safeSegments(path: string[] | undefined): string[] | null {
  if (!Array.isArray(path) || path.length === 0 || path.length > 12) return null;
  for (const seg of path) {
    if (!seg || seg === "." || seg === ".." || seg.length > 200) return null;
    if (/[\/\\\u0000-\u001f\u007f]/.test(seg)) return null;
  }
  return path;
}

// Header permintaan yang diteruskan (lainnya, termasuk x-internal-token, dibuang).
const FORWARD_REQUEST_HEADERS = [
  "accept",
  "accept-language",
  "cf-connecting-ip",
  "content-type",
  "cookie",
  "origin",
  "sec-fetch-site",
  "user-agent",
  // Sidik perangkat sisi klien (fpjs) pada permintaan login/2FA; divalidasi backend.
  "x-device-fp",
];

// Konteks log keamanan yang disisipkan server.mjs (header klien bernama sama selalu dibuang
// di sana). Diteruskan bersama rahasia proxy agar backend memercayai IP/port/request-id ini.
const CONTEXT_HEADERS = [
  "x-request-id",
  "x-icalora-client-ip",
  "x-icalora-client-port",
  "x-icalora-via",
  "x-icalora-peer",
  "x-icalora-did",
  "x-icalora-fp",
  "x-icalora-ref",
  "x-icalora-country",
  "x-icalora-city",
];

function viaSecurityLogServer(): boolean {
  return process.env.ICALORA_SECLOG_SERVER === "1";
}

function proxySecret(): string {
  const secret = (process.env.ICALORA_PROXY_SECRET ?? "").trim();
  return secret.length >= 16 ? secret : "";
}

// Permintaan yang ditolak/gagal di proxy ini tidak sampai ke backend: catat di sini.
function logLocal(req: NextRequest, status: number, extra: Record<string, unknown> = {}): void {
  if (!viaSecurityLogServer()) return;
  try {
    const ctx = contextFromHeaders((name: string) => req.headers.get(name));
    if (!ctx) return;
    void writeLine(proxyRejectLine(ctx, req.method, req.nextUrl.pathname, status, extra));
  } catch {
    // log tidak boleh menggagalkan permintaan
  }
}

// Header respons backend yang diteruskan ke browser (Set-Cookie disalin terpisah).
const FORWARD_RESPONSE_HEADERS = new Set([
  "cache-control",
  "content-disposition",
  "content-language",
  "content-type",
  "etag",
  "expires",
  "last-modified",
  "location",
  "pragma",
  "retry-after",
  "vary",
  "x-content-type-options",
  "x-request-id",
]);

function jsonError(status: number, detail: string): Response {
  return new Response(JSON.stringify({ detail }), {
    status,
    headers: { "content-type": "application/json", "cache-control": "no-store" },
  });
}

async function readBody(req: NextRequest): Promise<Uint8Array | null | "too-large"> {
  if (!req.body) return null;
  const declared = Number(req.headers.get("content-length") ?? "0");
  if (Number.isFinite(declared) && declared > MAX_BODY_BYTES) return "too-large";
  const reader = req.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    total += value.byteLength;
    if (total > MAX_BODY_BYTES) {
      await reader.cancel();
      return "too-large";
    }
    chunks.push(value);
  }
  const out = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    out.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return out;
}

async function proxy(req: NextRequest, path: string[] | undefined): Promise<Response> {
  const segments = safeSegments(path);
  if (!segments) {
    logLocal(req, 400, { reason: "invalid_path" });
    return jsonError(400, "Path tidak valid.");
  }
  if (!isAllowedPath(segments)) {
    logLocal(req, 404);
    return jsonError(404, "Not Found");
  }

  const target = `${BACKEND_ORIGIN}/${segments.map(encodeURIComponent).join("/")}${req.nextUrl.search}`;

  const headers = new Headers();
  for (const name of FORWARD_REQUEST_HEADERS) {
    const value = req.headers.get(name);
    if (value !== null) headers.set(name, value);
  }
  const secret = proxySecret();
  if (secret && viaSecurityLogServer()) {
    for (const name of CONTEXT_HEADERS) {
      const value = req.headers.get(name);
      if (value !== null) headers.set(name, value);
    }
    headers.set("x-icalora-proxy-auth", secret);
  }

  let body: Uint8Array | undefined;
  if (req.method !== "GET" && req.method !== "HEAD") {
    const read = await readBody(req);
    if (read === "too-large") {
      logLocal(req, 413);
      return jsonError(413, `Permintaan melebihi ${Math.round(MAX_BODY_BYTES / 1048576)} MB.`);
    }
    body = read ?? undefined;
  }

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), PROXY_TIMEOUT_MS);
  try {
    const upstream = await fetch(target, {
      method: req.method,
      headers,
      body: body as BodyInit | undefined,
      signal: controller.signal,
      cache: "no-store",
      // Teruskan redirect (mis. alur OAuth Google) apa adanya ke browser,
      // jangan diikuti di sisi server agar Location + Set-Cookie sampai ke klien.
      redirect: "manual",
    });
    const respHeaders = new Headers();
    upstream.headers.forEach((value, key) => {
      if (FORWARD_RESPONSE_HEADERS.has(key.toLowerCase())) respHeaders.set(key, value);
    });
    // Set-Cookie bisa muncul lebih dari sekali (mis. callback Google mengirim cookie
    // sesi + penghapusan oauth_state). `set` akan menimpa; salin terpisah dengan append.
    for (const cookie of upstream.headers.getSetCookie()) {
      respHeaders.append("set-cookie", cookie);
    }
    return new Response(upstream.body, {
      status: upstream.status,
      statusText: upstream.statusText,
      headers: respHeaders,
    });
  } catch (err) {
    const aborted = err instanceof Error && err.name === "AbortError";
    logLocal(req, aborted ? 504 : 502, { detail: aborted ? "backend timeout" : "backend tidak terjangkau" });
    return jsonError(
      aborted ? 504 : 502,
      aborted
        ? "Permintaan ke backend melebihi batas waktu. Coba teks lebih pendek."
        : "Gagal menghubungi backend.",
    );
  } finally {
    clearTimeout(timer);
  }
}

type Ctx = { params: Promise<{ path: string[] }> };

async function handler(req: NextRequest, ctx: Ctx): Promise<Response> {
  const { path } = await ctx.params;
  return proxy(req, path);
}

export {
  handler as GET,
  handler as POST,
  handler as PUT,
  handler as PATCH,
  handler as DELETE,
  handler as HEAD,
};
