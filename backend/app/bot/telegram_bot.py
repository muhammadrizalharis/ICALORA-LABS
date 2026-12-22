"""Bot Telegram ICALORA-LABS (long-polling, akses privat).

Menghubungkan Telegram ke backend lokal (:58010). Tidak membuka port publik:
bot menarik update via getUpdates. Akses dibatasi allowlist chat id
(TELEGRAM_ALLOWED_CHAT_IDS). Jika allowlist kosong, bot hanya membalas chat id
pemanggil agar bisa dikunci.

Perintah:
  /cek, /grammar, /parafrase, /humanize, /hitung  — fitur teks
  /status  — status lengkap (API, infra, web-search, korpus)
  /ping    — cek bot & backend hidup
  /services, /ingest, /backup  — admin (wajib secret)
  /restart, /logs  — DIMATIKAN: bot sengaja tidak punya akses Docker (audit keamanan)
  /start, /help, /whoami

Jalankan:
    python -m app.bot.telegram_bot
"""

from __future__ import annotations

import html
import ipaddress
import socket
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from app.core.config import get_settings, session_secret_problem

settings = get_settings()
API = settings.backend_base_url.rstrip("/")
TG = f"https://api.telegram.org/bot{settings.telegram_bot_token}"
ROOT = Path(__file__).resolve().parents[3]

_HELP = (
    "<b>ICALORA-LABS Bot</b>\n\n"
    "<b>Fitur teks:</b>\n"
    "/cek &lt;teks&gt; — cek kemiripan/plagiarisme\n"
    "/grammar &lt;teks&gt; — perbaiki tata bahasa\n"
    "/parafrase &lt;teks&gt; — parafrase\n"
    "/humanize &lt;teks&gt; — humanize teks AI\n"
    "/hitung &lt;teks&gt; — word count\n"
    "/status — status lengkap (API, DB, web-search, korpus)\n"
    "/ping — cek bot &amp; backend hidup\n"
    "/whoami — chat id Anda\n\n"
    "<b>Admin (wajib secret):</b>\n"
    "/backup &lt;secret&gt; — backup DB ke Drive\n"
    "/services &lt;secret&gt; — status semua layanan\n"
    "/ingest &lt;secret&gt; &lt;openalex|pmc|embed&gt; &lt;start|stop|restart|status&gt;\n\n"
    "/restart &amp; /logs dimatikan (bot tanpa akses Docker); lakukan lewat server."
)

# Unit ingest (korpus) — berjalan sebagai systemd one-shot di host, bukan kontainer.
_INGEST_UNITS = {
    "openalex": "icalora-ingest-openalex",
    "pmc": "icalora-ingest-pmc",
    "embed": "icalora-ingest-embed",
}


def _allowed() -> set[int]:
    raw = settings.telegram_allowed_chat_ids.strip()
    return {int(x) for x in raw.split(",") if x.strip().isdigit()} if raw else set()


def _send(chat_id: int, text: str) -> None:
    try:
        r = httpx.post(
            f"{TG}/sendMessage",
            json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
            timeout=30,
        )
        if r.status_code == 400:
            # HTML gagal di-parse → kirim ulang sebagai teks biasa
            httpx.post(
                f"{TG}/sendMessage",
                json={"chat_id": chat_id, "text": text},
                timeout=30,
            )
    except Exception as exc:  # noqa: BLE001
        print(f"[bot] gagal kirim: {exc}", flush=True)


def _internal_headers() -> dict:
    """Backend mewajibkan login; bot memakai token internal turunan session_secret."""
    from app.services.auth import internal_service_token

    return {"x-internal-token": internal_service_token()}


# Cek plagiarisme menjalankan pipeline penuh (identitas + pencarian + korpus lokal): 2-19 menit.
_LONG_TIMEOUTS = {"/tools/plagiarism": 1500}
_BG_SLOTS = threading.BoundedSemaphore(3)  # maks. perintah teks berat serempak dari bot


def _post(path: str, body: dict) -> dict:
    r = httpx.post(
        f"{API}{path}",
        json=body,
        headers=_internal_headers(),
        timeout=_LONG_TIMEOUTS.get(path, 180),
    )
    r.raise_for_status()
    return r.json()


def _get(path: str) -> dict:
    r = httpx.get(f"{API}{path}", headers=_internal_headers(), timeout=60)
    r.raise_for_status()
    return r.json()


def _fmt_plagiarism(d: dict) -> str:
    lines = [
        f"<b>Indeks Kemiripan (salinan):</b> {d['overall_similarity']}%",
        f"<b>Risiko Parafrase (semantik):</b> {d['paraphrase_similarity']}%",
        f"{d['word_count']} kata · {d['char_count']} karakter",
        "",
        "<b>Sumber teratas:</b>",
    ]
    for s in d["sources"][:5]:
        title = html.escape((s.get("title") or "(tanpa judul)")[:70])
        lines.append(f"• {s['similarity']}% — {title} [{s['source']}]")
    return "\n".join(lines)


def _mark(ok: bool) -> str:
    return "✅" if ok else "❌"


def _status() -> str:
    """Status menyeluruh: API, infrastruktur, web-search (kuota), korpus & ingest."""
    try:
        d = _get("/health/status")
    except Exception as exc:  # noqa: BLE001
        return f"❌ <b>Backend tak terjangkau</b>\n<code>{html.escape(str(exc))}</code>"

    overall_ok = d.get("status") == "ok"
    out = [
        f"{_mark(overall_ok)} <b>Status ICALORA-LABS</b> — "
        f"<code>{html.escape(str(d.get('status', '?')))}</code>",
        "",
        "<b>🔌 API &amp; Infrastruktur</b>",
    ]

    infra = d.get("infra", {}).get("services", {})

    pg = infra.get("postgres", {})
    out.append(
        f"{_mark(pg.get('ok'))} PostgreSQL"
        + (f" · pgvector {'aktif' if pg.get('pgvector') else 'nonaktif'}" if pg.get("ok") else "")
        + (f" · <code>{html.escape(str(pg.get('error'))[:60])}</code>" if pg.get("error") else "")
    )

    rd = infra.get("redis", {})
    out.append(
        f"{_mark(rd.get('ok'))} Redis"
        + (f" · <code>{html.escape(str(rd.get('error'))[:60])}</code>" if rd.get("error") else "")
    )

    s3 = infra.get("s3", {})
    buckets = s3.get("buckets") or []
    out.append(
        f"{_mark(s3.get('ok'))} Object storage (S3)"
        + (f" · {len(buckets)} bucket" if s3.get("ok") else "")
        + (f" · <code>{html.escape(str(s3.get('error'))[:60])}</code>" if s3.get("error") else "")
    )

    llm = infra.get("llm", {})
    out.append(
        f"{_mark(llm.get('ok'))} LLM ({html.escape(str(llm.get('provider', '?')))})"
        + (
            f" · model <code>{html.escape(str(llm.get('model', '?')))}</code>"
            f" {'tersedia' if llm.get('model_available') else 'BELUM diunduh'}"
            if llm.get("ok")
            else ""
        )
        + (f" · <code>{html.escape(str(llm.get('error'))[:60])}</code>" if llm.get("error") else "")
    )

    # ---- Web-search (verifikasi daring) ----
    ws = d.get("websearch", {})
    out.append("")
    out.append("<b>🌐 Web-search daring (verifikasi)</b>")
    if not ws.get("enabled"):
        out.append("⚪ Dinonaktifkan (ONLINE_WEBSEARCH_ENABLED=false)")
    elif not ws.get("provider"):
        out.append("⚠️ Tak ada penyedia terpasang (Tavily/Brave key kosong)")
    else:
        used = ws.get("used", -1)
        cap = ws.get("cap", 0)
        remaining = ws.get("remaining")
        prov = str(ws.get("provider", "?")).capitalize()
        if used == -1:
            quota_ok = False
            quota_txt = "kuota tak terbaca (Redis?)"
        else:
            quota_ok = remaining is None or remaining > 0
            pct = f" ({used * 100 // cap}%)" if cap else ""
            rem_txt = f" · sisa {remaining}" if remaining is not None else ""
            quota_txt = f"{used}/{cap}{pct}{rem_txt} — bulan {ws.get('month', '?')}"
        out.append(f"{_mark(bool(ws.get('provider')))} Penyedia aktif: <b>{prov}</b>")
        tav = ws.get("providers_configured", {}).get("tavily")
        brv = ws.get("providers_configured", {}).get("brave")
        out.append(f"   Kunci: Tavily {_mark(tav)} · Brave {_mark(brv)}")
        out.append(f"{_mark(quota_ok)} Kuota: {quota_txt}")
        out.append(
            f"   Tuning: {ws.get('sentences_per_paper', '?')} kalimat/paper · "
            f"{ws.get('results_per_sentence', '?')} hasil/kalimat"
        )

    # ---- Korpus & ingest ----
    corpus = d.get("corpus", {})
    out.append("")
    out.append("<b>📚 Korpus &amp; ingest</b>")
    if corpus.get("error"):
        out.append(f"❌ <code>{html.escape(str(corpus['error'])[:80])}</code>")
    else:
        out.append(f"Total dokumen: <b>{corpus.get('total_documents', '?')}</b>")
        by_source = corpus.get("by_source", {})
        if isinstance(by_source, dict) and by_source:
            for src, cnt in sorted(by_source.items(), key=lambda kv: -int(kv[1] or 0)):
                out.append(f"• {html.escape(str(src))}: {cnt}")
        jobs = corpus.get("jobs", [])
        running = [j for j in jobs if j.get("status") == "running"]
        if running:
            out.append("<b>Job ingest berjalan:</b>")
            for j in running[:6]:
                out.append(
                    f"🔄 {html.escape(str(j.get('source')))} · "
                    f"{j.get('docs_ingested')}/{j.get('docs_target') or '?'}"
                )
        else:
            out.append("Tidak ada job ingest berjalan.")
        errored = [j for j in jobs if j.get("status") == "error" and j.get("last_error")]
        if errored:
            j = errored[0]
            out.append(
                f"⚠️ Error terbaru ({html.escape(str(j.get('source')))}): "
                f"<code>{html.escape(str(j.get('last_error'))[:80])}</code>"
            )

    return "\n".join(out)


def _run_backup() -> str:
    script = ROOT / "scripts" / "backup_to_drive.sh"
    try:
        subprocess.Popen(
            ["bash", str(script)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return "Backup dijalankan di latar belakang. Cek /status atau log server."
    except Exception as exc:  # noqa: BLE001
        return f"Gagal memulai backup: {exc}"


def _systemctl(*args: str) -> str:
    try:
        res = subprocess.run(
            ["systemctl", "--user", *args],
            capture_output=True,
            text=True,
            timeout=30,
        )
        out = (res.stdout or "") + (res.stderr or "")
        return out.strip() or "(tidak ada output)"
    except Exception as exc:  # noqa: BLE001
        return f"Gagal systemctl: {exc}"


_FRONTEND_URL = settings.frontend_base_url.rstrip("/")
_NO_DOCKER_MSG = (
    "Perintah ini dimatikan demi keamanan: bot tidak lagi punya akses Docker "
    "(docker.sock setara root server). Restart/log dilakukan admin di server."
)


def _probe_once(url: str, ip: str | None = None) -> tuple[bool, str]:
    """GET sekali; bila `ip` diisi, sambungan dipaksa ke IP itu (Host & SNI tetap host asli)."""
    try:
        target = httpx.URL(url)
        headers, extensions = {}, {}
        if ip:
            headers["Host"] = target.netloc.decode("ascii")
            extensions["sni_hostname"] = target.host
            target = target.copy_with(host=ip)
        with httpx.Client(timeout=10, follow_redirects=False) as client:
            r = client.get(target, headers=headers, extensions=extensions)
        return r.status_code < 500, f"HTTP {r.status_code}"
    except Exception as exc:  # noqa: BLE001
        msg = str(exc) or str(exc.__cause__ or "") or type(exc).__name__
        return False, msg[:60]


def _has_route(ip: str) -> bool:
    """Ada rute ke IP ini? (connect UDP hanya mencari rute, tidak mengirim paket)."""
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as s:
            s.connect((ip, 443))
        return True
    except OSError:
        return False


def _edge_ips(host: str) -> list[str]:
    """Semua IP host saat ini: A selalu, AAAA hanya bila server punya rute IPv6. IPv4 dulu."""
    v4: list[str] = []
    v6: list[str] = []
    for family, _, _, _, sockaddr in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM):
        ip = sockaddr[0]
        bucket = v6 if family == socket.AF_INET6 else v4
        if ip not in bucket:
            bucket.append(ip)
    if v6 and not _has_route(v6[0]):
        v6 = []
    return v4 + v6


def _probe(url: str) -> tuple[bool, str]:
    """Situs publik di balik CDN punya beberapa IP edge; jalur server ke salah satunya bisa rusak.
    Cek lewat SETIAP IP (paralel): semua gagal = gagal; sebagian gagal = tetap OK + catatan."""
    host = httpx.URL(url).host
    try:
        ipaddress.ip_address(host)
        literal = True
    except ValueError:
        literal = host == "localhost"
    if literal or not url.startswith("https://"):
        return _probe_once(url)
    try:
        ips = _edge_ips(host)
    except OSError:
        ips = []
    if not ips:
        return _probe_once(url)
    with ThreadPoolExecutor(max_workers=len(ips)) as pool:
        results = list(pool.map(lambda ip: _probe_once(url, ip), ips))
    good = [info for ok, info in results if ok]
    bad = [ip for ip, (ok, _) in zip(ips, results, strict=True) if not ok]
    if not good:
        return False, f"semua {len(ips)} IP gagal: {results[0][1]}"[:80]
    if bad:
        return True, f"{good[0]} · sebagian jalur gagal (IP {', '.join(bad)} gagal)"
    return True, good[0]


def _services_status() -> str:
    """Status layanan lewat HTTP & /health/status backend (tanpa Docker API)."""
    lines = ["<b>Status layanan:</b>", "✅ bot: menjawab"]
    for name, url in (("backend", f"{API}/health"), ("frontend", _FRONTEND_URL)):
        ok, info = _probe(url)
        lines.append(f"{_mark(ok)} {name}: <code>{html.escape(info)}</code>")
    try:
        infra = _get("/health/status").get("infra", {}).get("services", {})
        for key, label in (("postgres", "postgres"), ("redis", "redis"), ("s3", "storage")):
            item = infra.get(key, {})
            err = ""
            if item.get("error"):
                err = f": <code>{html.escape(str(item.get('error'))[:60])}</code>"
            lines.append(f"{_mark(bool(item.get('ok')))} {label}{err}")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"⚠️ infra tak terbaca: <code>{html.escape(str(exc)[:60])}</code>")
    return "\n".join(lines)


def _ingest_control(source: str, action: str) -> str:
    source = source.lower().strip()
    action = action.lower().strip()
    if source not in _INGEST_UNITS:
        return f"Sumber tidak dikenal: {html.escape(source)}"
    if action not in ("start", "stop", "restart", "status"):
        return f"Aksi tidak dikenal: {html.escape(action)}"
    unit = _INGEST_UNITS[source]
    if action == "status":
        return f"{source}: <code>{_systemctl('is-active', unit).splitlines()[0]}</code>"
    out = _systemctl(action, unit)
    if out.startswith("Gagal"):
        return (
            f"ingest {source}: {action} GAGAL (systemd tak tersedia). "
            "Ingest korpus dijalankan sebagai job host, bukan kontainer."
        )
    return f"ingest {source}: {action} dikirim."


def _check_secret(arg: str) -> tuple[bool, str]:
    """Pisahkan secret (token pertama) dari sisa argumen."""
    secret, _, rest = arg.partition(" ")
    expected = settings.telegram_bot_secret or ""
    if not expected:
        return False, "Secret admin belum dikonfigurasi di server."
    if secret != expected:
        return False, "Secret salah atau kosong. Format: /perintah &lt;secret&gt; ..."
    return True, rest.strip()


_TIMEOUT_MSG = (
    "⏳ Pemrosesan melebihi batas waktu bot. Teks panjang sebaiknya diperiksa lewat situs "
    "(Plagiarism Checker berjalan di latar belakang dan menerima dokumen PDF)."
)


def _http_error_msg(status: int) -> str:
    if status == 402:
        return "Saldo token tidak mencukupi. Hubungi admin."
    if status in (401, 403):
        return "Bot tidak diizinkan memakai layanan ini (periksa konfigurasi rahasia bot)."
    if status == 413:
        return "Teks terlalu panjang untuk bot. Gunakan situs."
    if status == 429:
        return "Terlalu banyak permintaan. Coba lagi sebentar."
    if status == 503:
        return "Layanan sedang dalam pemeliharaan atau dinonaktifkan."
    return f"Layanan membalas galat {status}."


def _handle(chat_id: int, text: str, background: bool = False) -> None:
    """`background=True` (dipakai loop bot): perintah teks berat dijalankan di thread supaya bot
    tetap menjawab /ping dkk. selama pemeriksaan panjang berjalan."""
    text = text.strip()
    cmd, _, arg = text.partition(" ")
    cmd = cmd.lower().lstrip("/").split("@")[0]
    arg = arg.strip()

    if cmd in ("start", "help"):
        _send(chat_id, _HELP)
        return
    if cmd == "whoami":
        _send(chat_id, f"chat_id Anda: <code>{chat_id}</code>")
        return
    if cmd == "ping":
        t0 = time.monotonic()
        try:
            _get("/health")
            dt = int((time.monotonic() - t0) * 1000)
            _send(chat_id, f"🏓 Pong! Bot ✅ · Backend ✅ ({dt} ms)")
        except Exception as exc:  # noqa: BLE001
            err = html.escape(str(exc)[:80])
            _send(chat_id, f"🏓 Pong! Bot ✅ · Backend ❌\n<code>{err}</code>")
        return

    # ---- Perintah admin (wajib secret) ----
    if cmd in ("restart", "logs"):
        _send(chat_id, _NO_DOCKER_MSG)
        return

    admin_cmds = {"backup", "services", "ingest"}
    if cmd in admin_cmds:
        ok, rest = _check_secret(arg)
        if not ok:
            _send(chat_id, rest)
            return
        if cmd == "backup":
            _send(chat_id, _run_backup())
        elif cmd == "services":
            _send(chat_id, _services_status())
        elif cmd == "ingest":
            parts = rest.split()
            if len(parts) < 2:
                _send(chat_id, "Format: /ingest &lt;secret&gt; &lt;sumber&gt; &lt;aksi&gt;")
            else:
                _send(chat_id, _ingest_control(parts[0], parts[1]))
        return

    if cmd == "status":
        try:
            _send(chat_id, _status())
        except Exception as exc:  # noqa: BLE001
            _send(chat_id, f"Gagal ambil status: {html.escape(str(exc))}")
        return

    text_cmds = {
        "cek": ("/tools/plagiarism", _fmt_plagiarism),
        "grammar": ("/tools/grammar-check", lambda d: html.escape(d.get("corrected", ""))),
        "parafrase": ("/tools/paraphrase", lambda d: html.escape(d.get("result", ""))),
        "humanize": ("/tools/humanize", lambda d: html.escape(d.get("result", ""))),
        "hitung": (
            "/tools/word-count",
            lambda d: (
                f"{d.get('words')} kata · {d.get('characters')} karakter · "
                f"{d.get('sentences')} kalimat"
            ),
        ),
    }
    if cmd in text_cmds:
        if not arg:
            _send(chat_id, f"Format: /{cmd} &lt;teks&gt;")
            return
        path, fmt = text_cmds[cmd]

        def run() -> None:
            try:
                d = _post(path, {"text": arg})
                _send(chat_id, fmt(d) or "(kosong)")
            except httpx.TimeoutException:
                _send(chat_id, _TIMEOUT_MSG)
            except httpx.HTTPStatusError as exc:
                _send(chat_id, _http_error_msg(exc.response.status_code))
            except Exception as exc:  # noqa: BLE001
                _send(chat_id, f"Gagal memproses: {html.escape(str(exc))}")

        if not background or cmd == "hitung":
            run()
            return
        if cmd == "cek":
            _send(chat_id, "⏳ Memeriksa… biasanya 2-10 menit. Hasilnya saya kirim di sini.")

        def guarded() -> None:
            with _BG_SLOTS:
                run()

        threading.Thread(target=guarded, daemon=True).start()
        return

    _send(chat_id, "Perintah tidak dikenal. Ketik /help.")


def main() -> None:
    problem = session_secret_problem(settings.session_secret)
    if problem:
        # Token internal bot diturunkan dari SESSION_SECRET; nilai bawaan bisa dipalsukan.
        print(f"[bot] {problem} — berhenti.", flush=True)
        raise SystemExit(1)
    if not settings.telegram_bot_token:
        print("[bot] TELEGRAM_BOT_TOKEN kosong — berhenti.", flush=True)
        return
    allowed = _allowed()
    print(f"[bot] mulai. allowlist={allowed or 'KOSONG (mode kunci)'}", flush=True)
    offset = None
    while True:
        try:
            params = {"timeout": 30}
            if offset is not None:
                params["offset"] = offset
            r = httpx.get(f"{TG}/getUpdates", params=params, timeout=40)
            updates = r.json().get("result", [])
        except Exception as exc:  # noqa: BLE001
            print(f"[bot] getUpdates error: {exc}", flush=True)
            time.sleep(5)
            continue
        for upd in updates:
            offset = upd["update_id"] + 1
            msg = upd.get("message") or upd.get("edited_message")
            if not msg:
                continue
            chat_id = msg["chat"]["id"]
            text = msg.get("text", "")
            if not text:
                continue
            if allowed and chat_id not in allowed:
                _send(chat_id, "Akses ditolak (bot privat).")
                continue
            if not allowed:
                _send(
                    chat_id,
                    "Bot belum dikunci. chat_id Anda: "
                    f"<code>{chat_id}</code>\nTambahkan ke TELEGRAM_ALLOWED_CHAT_IDS.",
                )
                _handle(chat_id, text, background=True)
                continue
            _handle(chat_id, text, background=True)


if __name__ == "__main__":
    main()
