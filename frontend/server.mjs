// Server produksi ICALORA (pengganti `next start`): Next.js di balik pembungkus log keamanan
// (server/log-keamanan.mjs) yang menetapkan IP klien tepercaya, cookie perangkat (did),
// X-Request-ID, dan mencatat akses halaman/404/pemindai ke berkas JSON Lines harian.
//
//   PORT (58030) · HOSTNAME (127.0.0.1) · SECURITY_LOG_DIR (/var/log/keamanan; kosong = mati)
//   ORIGIN_AUTH_SECRET (kosong = perilaku lama) · ORIGIN_AUTH_HEADER (X-Origin-Auth): kunci asal
//   dari Transform Rule Cloudflare; hanya bila cocok, header CF-Connecting-IP dkk. dipercaya
//   (lapis terdepan; backend tetap memakai ICALORA_PROXY_SECRET). Lihat docs/15-log-keamanan.md.
import { createServer } from "node:http";
import next from "next";
import { wrapHandler } from "./server/log-keamanan.mjs";

const port = Number.parseInt(process.env.PORT || "58030", 10);
const hostname = process.env.HOSTNAME || "127.0.0.1";
const dev = process.env.NODE_ENV !== "production";

// Penanda untuk route.ts: header x-icalora-* sudah dibersihkan & diisi ulang oleh server ini,
// jadi boleh diteruskan ke backend bersama rahasia proxy.
process.env.ICALORA_SECLOG_SERVER = "1";

const app = next({ dev, hostname, port, dir: import.meta.dirname });
await app.prepare();
const handle = app.getRequestHandler();

const server = createServer(wrapHandler((req, res) => handle(req, res)));
server.listen(port, hostname, () => {
  console.log(`> ICALORA siap di http://${hostname}:${port} (${dev ? "development" : "production"})`);
});

let closing = false;
function shutdown(signal) {
  if (closing) return;
  closing = true;
  console.log(`> ${signal}: menutup server`);
  const force = setTimeout(() => process.exit(0), 8_000);
  force.unref();
  server.close(() => {
    app.close().finally(() => process.exit(0));
  });
  server.closeIdleConnections?.();
}
process.on("SIGTERM", () => shutdown("SIGTERM"));
process.on("SIGINT", () => shutdown("SIGINT"));
