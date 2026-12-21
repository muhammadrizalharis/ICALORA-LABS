"""Log keamanan terpadu ICALORA (JSON Lines; spesifikasi v1, 21 Des 2026).

Setiap permintaan HTTP dicatat sebagai satu objek JSON per baris (< 4 KB) yang ditambahkan dengan
O_APPEND (atomik) ke ``<SECURITY_LOG_DIR>/icalora-YYYY-MM-DD.jsonl`` (tanggal lokal WITA,
``+08:00``; berkas mode 0640). Frontend Next (``frontend/server.mjs``) menulis ke berkas yang sama
untuk akses halaman & 404/pemindai; backend mencatat panggilan API beserta peristiwa
autentikasi & admin (satu baris utama per permintaan + baris tambahan bila perlu, rid sama).

Kepercayaan IP klien (dipakai juga oleh pagar login & rate limit lewat ``client_ip_of``):
- ``ICALORA_PROXY_SECRET`` terisi: IP/port klien, request-id, did, fp, ref & lokasi dari header
  ``x-icalora-*`` hanya diterima bila soket berasal dari loopback DAN header
  ``x-icalora-proxy-auth`` cocok (proxy frontend). Permintaan lain dicatat dengan alamat soketnya.
  Permintaan langsung (tanpa rahasia proxy yang cocok) yang membawa header IP klien
  (CF-Connecting-IP, X-Forwarded-For, True-Client-IP, X-Real-IP, x-icalora-client-ip) dicatat
  ``SPOOF_ATTEMPT`` (risk HIGH, maks. 1 baris per peer per 10 detik) dan tetap dilayani.
- Kosong: perilaku lama (``CF-Connecting-IP`` dipercaya).

Kunci asal Cloudflare (``ORIGIN_AUTH_SECRET``/``X-Origin-Auth``) dicek di lapis terdepan
(``frontend/server.mjs``); backend hanya menerima IP yang sudah lolos cek lewat proxy frontend.

Tidak pernah dicatat: query string, badan permintaan/respons, kata sandi, OTP, token, cookie
(kecuali nilai did), header Authorization, isi berkas, isi chat. Mencatat tidak pernah
menggagalkan permintaan: semua galat ditelan (peringatan ke log aplikasi paling sering 1x/10 menit).
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import stat
import threading
import time
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote, urlsplit

from starlette.datastructures import Headers
from starlette.requests import cookie_parser
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import get_settings

APP = "icalora"
WITA = timezone(timedelta(hours=8))
MAX_LINE_BYTES = 4000
PROXY_PREFIX = "/api/backend"
MIN_PROXY_SECRET_LEN = 16
DID_COOKIES = ("__Host-did", "did")
INVALID_TRIED = "(tidak valid)"

logger = logging.getLogger("icalora.seclog")

_CTRL = {**{i: " " for i in range(32)}, 0x7F: " ", 0x2028: " ", 0x2029: " "}
_RID = re.compile(r"[0-9a-f]{16}")
_DID = re.compile(r"[A-Za-z0-9_-]{22}")
_HEX16 = re.compile(r"[0-9a-f]{16}")
_TRIED = re.compile(r"[A-Za-z0-9._%+@-]{1,64}")
_COUNTRY = re.compile(r"[A-Z0-9]{2}")
_VIA = frozenset({"cloudflare", "gateway", "lan", "tailscale", "local", "direct"})
_RISK = frozenset({"LOW", "MEDIUM", "HIGH", "CRITICAL"})
_TAILSCALE = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
_FP_HEADERS = (
    "user-agent",
    "accept-language",
    "accept-encoding",
    "sec-ch-ua",
    "sec-ch-ua-platform",
    "sec-ch-ua-mobile",
)

# Aset statis & health check hanya dicatat bila status >= 400 (§7).
_STATIC_PREFIXES = ("/_next/", "/static/", "/assets/")
_STATIC_FILES = frozenset(
    {"/favicon.ico", "/robots.txt", "/manifest.json", "/manifest.webmanifest", "/site.webmanifest"}
)
_STATIC_EXT = (
    ".js",
    ".css",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    ".ico",
    ".webp",
    ".woff",
    ".woff2",
    ".map",
)
# Endpoint yang di-polling frontend tiap 2-3 detik: hanya dicatat bila status >= 400.
POLLING_PATHS = ("GET /tools/job/{job_id}", "GET /tools/jobs/active")
_POLLING = (re.compile(r"/tools/job/[^/]+"), re.compile(r"/tools/jobs/active"))

# Jalur pemindai/serangan umum (aplikasi ini bukan PHP/ASP/Java, tanpa berkas dot di web).
_SCAN_RAW = ("%2e%2e", "%252e", "..%2f", "..%5c", "%c0%ae", "%00", "..\\")
_SCAN_EXT = (
    ".php",
    ".php5",
    ".phtml",
    ".asp",
    ".aspx",
    ".jsp",
    ".jspa",
    ".cgi",
    ".pl",
    ".sql",
    ".bak",
    ".old",
    ".orig",
    ".swp",
    ".tar",
    ".tgz",
    ".gz",
    ".zip",
    ".rar",
    ".7z",
    ".env",
    ".ini",
    ".log",
    ".yml",
    ".yaml",
    ".conf",
)
_SCAN_SUBSTR = (
    "/wp-",
    "/wordpress",
    "xmlrpc",
    "phpmyadmin",
    "/pma",
    "/myadmin",
    "phpinfo",
    "/cgi-bin",
    "/vendor/",
    "/actuator",
    "/server-status",
    "/solr",
    "/druid",
    "/telescope",
    "/_ignition",
    "/boaform",
    "/hnap1",
    "/owa/",
    "/ecp/",
    "/autodiscover",
    "/remote/login",
    "/geoserver",
    "/manager/html",
    "/jenkins",
    "/etc/passwd",
    "/proc/self",
    "win.ini",
    "boot.ini",
    "swagger",
    "openapi",
    "api-docs",
    "/graphql",
    "composer.json",
    "package.json",
    "/config.json",
    "/console",
    "/shell",
    "/eval",
)


# ------------------------------------------------------------------ nilai & validasi


def now() -> datetime:
    return datetime.now(WITA)


def iso(dt: datetime) -> str:
    """``2026-12-21T18:15:32.418+08:00``."""
    return dt.astimezone(WITA).isoformat(timespec="milliseconds")


def clean(value: object, limit: int) -> str:
    """Teks satu baris (karakter kontrol & pemisah baris Unicode jadi spasi), dipotong ``limit``."""
    return str(value).translate(_CTRL).strip()[:limit]


def norm_ip(value: object) -> str | None:
    """Alamat IP kanonis (IPv4-mapped IPv6 -> IPv4) atau None bila bukan IP."""
    if not value:
        return None
    text = str(value).strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return None
    if addr.version == 6 and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return str(addr)


def _is_loopback(ip: str | None) -> bool:
    try:
        return ipaddress.ip_address(ip or "").is_loopback
    except ValueError:
        return False


def peer_via(ip: str | None) -> str:
    """Jenis jalur untuk klien yang terhubung langsung (tanpa proxy tepercaya)."""
    try:
        addr = ipaddress.ip_address(ip or "")
    except ValueError:
        return "direct"
    if addr.is_loopback:
        return "local"
    if any(addr.version == net.version and addr in net for net in _TAILSCALE):
        return "tailscale"
    if addr.is_private or addr.is_link_local:
        return "lan"
    return "direct"


def fingerprint(headers: Mapping[str, str]) -> str:
    """fp: 16 heks pertama sha256 atas header peramban (sama persis dengan frontend)."""
    raw = "|".join((headers.get(name) or "") for name in _FP_HEADERS)
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:16]


def clean_path(raw: str | bytes | None) -> str:
    """Jalur saja (tanpa query string/fragmen), maks. 300 karakter."""
    if isinstance(raw, bytes | bytearray):
        raw = bytes(raw).decode("latin-1")
    text = (raw or "/").split("?", 1)[0].split("#", 1)[0]
    return clean(text, 300) or "/"


def clean_ref(value: object) -> str | None:
    """Referer -> origin + jalur (tanpa kredensial, query, fragmen), maks. 200 karakter."""
    if not value:
        return None
    try:
        parts = urlsplit(str(value).strip())
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not host:
        return None
    if ":" in host:
        host = f"[{host}]"
    netloc = host + (f":{port}" if port else "")
    return clean(f"{parts.scheme}://{netloc}{parts.path or '/'}", 200)


def tried_value(value: object, *, email: bool = False) -> str:
    """Identitas yang dicoba saat login gagal; selain pola aman -> "(tidak valid)".

    ``email=True``: wajib berbentuk email (mengandung "@") agar kata sandi yang salah ketik di
    kolom email tidak pernah tercatat.
    """
    text = str(value or "").strip()
    if _TRIED.fullmatch(text) and (not email or "@" in text):
        return text
    return INVALID_TRIED


def login_risk(attempt: int) -> str:
    """Risiko FAILED_LOGIN menurut jumlah kegagalan dalam jendela (spec §3)."""
    if attempt >= 10:
        return "HIGH"
    return "MEDIUM" if attempt >= 5 else "LOW"


def _app_path(path: str) -> str:
    """Jalur backend tanpa prefiks proxy frontend (untuk pencocokan rute)."""
    if path == PROXY_PREFIX or path.startswith(PROXY_PREFIX + "/"):
        return path[len(PROXY_PREFIX) :] or "/"
    return path


def is_static(path: str) -> bool:
    low = path.lower()
    return low.startswith(_STATIC_PREFIXES) or low in _STATIC_FILES or low.endswith(_STATIC_EXT)


def is_health(path: str) -> bool:
    last = path.lower().rstrip("/").rsplit("/", 1)[-1]
    return last in ("health", "healthz")


def is_polling(method: str, path: str) -> bool:
    if method not in ("GET", "HEAD"):
        return False
    app_path = _app_path(path)
    return any(p.fullmatch(app_path) for p in _POLLING)


def is_scanner(path: str) -> bool:
    """Jalur khas pemindai: berkas dot (.env/.git/...), traversal, PHP/ASP/JSP, panel admin umum."""
    raw = path.lower()
    if any(tok in raw for tok in _SCAN_RAW):
        return True
    decoded = unquote(raw)
    segments = [s for s in decoded.split("/") if s]
    for seg in segments:
        if seg == ".." or (seg.startswith(".") and seg != ".well-known"):
            return True
        if seg.endswith(_SCAN_EXT):
            return True
    return any(tok in decoded for tok in _SCAN_SUBSTR)


def _upload_fields(status: int) -> dict:
    if status < 400:
        return {"detail": "diterima"}
    reason = {413: "too_large", 415: "bad_type"}.get(status, "invalid_file")
    return {"detail": "ditolak", "reason": reason}


def classify(method: str, path: str, status: int, *, upload: bool = False) -> tuple[str, dict]:
    """Event bawaan dari status & jalur bila endpoint tidak menetapkan event khusus."""
    if status >= 400 and is_scanner(path):
        return "SCANNER", {"reason": "scanner_path", "risk": "HIGH"}
    if status == 404:
        return "NOT_FOUND", {}
    if status in (401, 403):
        return "ACCESS_DENIED", {}
    if status == 429:
        return "RATE_LIMITED", {"reason": "rate_limited"}
    if status >= 500:
        return "SERVER_ERROR", {}
    if upload:
        return "UPLOAD", _upload_fields(status)
    if status in (400, 422) and _app_path(path).startswith("/auth/"):
        return "BAD_REQUEST", {}
    return "API_CALL", {}


def _port(value: object) -> int | None:
    try:
        port = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return port if 0 < port < 65536 else None


# ------------------------------------------------------------------ kepercayaan proxy


def _proxy_secret() -> str:
    secret = (get_settings().icalora_proxy_secret or "").strip()
    return secret if len(secret) >= MIN_PROXY_SECRET_LEN else ""


# Header IP klien yang menandai pemalsuan bila datang tanpa rahasia proxy yang cocok.
_SPOOF_HEADERS = (
    "cf-connecting-ip",
    "true-client-ip",
    "x-forwarded-for",
    "x-real-ip",
    "x-icalora-client-ip",
)
SPOOF_WINDOW_SECONDS = 10.0
_SPOOF_MAX_PEERS = 10_000
_SPOOF_LOCK = threading.Lock()
_SPOOF_SEEN: dict[str, float] = {}


def _allow_spoof_line(peer: str, now_m: float | None = None) -> bool:
    """Pembatas SPOOF_ATTEMPT: paling banyak satu baris per peer per SPOOF_WINDOW_SECONDS."""
    now_m = time.monotonic() if now_m is None else now_m
    with _SPOOF_LOCK:
        last = _SPOOF_SEEN.get(peer)
        if last is not None and now_m - last < SPOOF_WINDOW_SECONDS:
            return False
        if len(_SPOOF_SEEN) >= _SPOOF_MAX_PEERS:
            for key, seen in list(_SPOOF_SEEN.items()):
                if now_m - seen >= SPOOF_WINDOW_SECONDS:
                    del _SPOOF_SEEN[key]
            if len(_SPOOF_SEEN) >= _SPOOF_MAX_PEERS:
                _SPOOF_SEEN.clear()
        _SPOOF_SEEN[peer] = now_m
        return True


def reset_spoof_limiter() -> None:
    with _SPOOF_LOCK:
        _SPOOF_SEEN.clear()


def spoof_attempt(headers: Mapping[str, str], peer_ip: str | None) -> dict | None:
    """Kolom SPOOF_ATTEMPT bila header IP klien dikirim tanpa rahasia proxy yang cocok."""
    if not _proxy_secret() or from_trusted_proxy(headers, peer_ip):
        return None
    claimed = [name for name in _SPOOF_HEADERS if (headers.get(name) or "").strip()]
    if not claimed:
        return None
    if not (headers.get("x-icalora-proxy-auth") or "").strip():
        reason = "proxy_auth_missing"
    elif not _is_loopback(peer_ip):
        reason = "proxy_peer_untrusted"
    else:
        reason = "proxy_auth_invalid"
    return {"risk": "HIGH", "reason": reason, "detail": "header: " + ", ".join(claimed)}


def from_trusted_proxy(headers: Mapping[str, str], peer_ip: str | None) -> bool:
    """True bila permintaan datang dari proxy frontend (loopback + rahasia bersama cocok)."""
    secret = _proxy_secret()
    sent = headers.get("x-icalora-proxy-auth") or ""
    if not secret or not sent or not _is_loopback(peer_ip):
        return False
    return hmac.compare_digest(sent.encode("utf-8", "replace"), secret.encode("utf-8", "replace"))


def resolve(headers: Mapping[str, str], client) -> tuple[dict, bool]:
    """(info klien, lewat_proxy_tepercaya). info: ip, via, port?, peer?, rid?, did?, fp?, ..."""
    peer_host = client[0] if client else None
    peer_port = client[1] if client else None
    peer_ip = norm_ip(peer_host)
    sock_ip = peer_ip or (clean(peer_host, 64) if peer_host else "?")
    if from_trusted_proxy(headers, peer_ip):
        cf = norm_ip(headers.get("cf-connecting-ip"))
        ip = norm_ip(headers.get("x-icalora-client-ip")) or cf or sock_ip
        via = (headers.get("x-icalora-via") or "").strip()
        info: dict = {"ip": ip, "via": via if via in _VIA else ("cloudflare" if cf else "local")}
        port = _port(headers.get("x-icalora-client-port"))
        if port:
            info["port"] = port
        edge_peer = norm_ip(headers.get("x-icalora-peer"))
        if edge_peer and edge_peer != ip:
            info["peer"] = edge_peer
        for key, header, pattern in (
            ("rid", "x-request-id", _RID),
            ("did", "x-icalora-did", _DID),
            ("fp", "x-icalora-fp", _HEX16),
        ):
            value = (headers.get(header) or "").strip()
            if pattern.fullmatch(value):
                info[key] = value
        ref = clean_ref(headers.get("x-icalora-ref"))
        if ref:
            info["ref"] = ref
        country = (headers.get("x-icalora-country") or "").strip().upper()
        if _COUNTRY.fullmatch(country):
            info["country"] = country
        city = clean(unquote(headers.get("x-icalora-city") or ""), 64)
        if city:
            info["city"] = city
        return info, True
    if not _proxy_secret():
        # Mode lama (tanpa rahasia proxy): CF-Connecting-IP dipercaya seperti sebelumnya.
        cf = norm_ip(headers.get("cf-connecting-ip"))
        if cf:
            info = {"ip": cf, "via": "cloudflare"}
            if peer_ip and peer_ip != cf:
                info["peer"] = peer_ip
            return info, False
    info = {"ip": sock_ip, "via": peer_via(peer_ip)}
    if _port(peer_port):
        info["port"] = int(peer_port)
    return info, False


def client_ip_of(request) -> str:
    """IP klien untuk pagar login/rate limit: hasil middleware, atau dihitung dengan aturan sama."""
    state = getattr(request, "state", None)
    ip = getattr(state, "client_ip", None) if state is not None else None
    if isinstance(ip, str) and ip:
        return ip
    client = getattr(request, "client", None)
    host = getattr(client, "host", None)
    headers = getattr(request, "headers", None) or {}
    info, _ = resolve(headers, (host, getattr(client, "port", None)) if host else None)
    return info["ip"]


# ------------------------------------------------------------------ penulisan berkas

_WARN_LOCK = threading.Lock()
_LAST_WARN = [-1e9]


def _warn(message: str) -> None:
    now_m = time.monotonic()
    with _WARN_LOCK:
        if now_m - _LAST_WARN[0] < 600:
            return
        _LAST_WARN[0] = now_m
    logger.warning("Log keamanan: %s", message)


def _encode(obj: dict) -> bytes:
    data = (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
        "utf-8", "replace"
    )
    if len(data) <= MAX_LINE_BYTES:
        return data
    slim = {k: v for k, v in obj.items() if k not in ("ua", "ref", "detail", "city")}
    slim["path"] = str(slim.get("path", "/"))[:120]
    return (json.dumps(slim, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
        "utf-8", "replace"
    )


def write(obj: dict) -> bool:
    """Tambahkan satu baris ke berkas harian (O_APPEND, satu write(2)). Gagal-aman."""
    directory = (get_settings().security_log_dir or "").strip()
    if not directory:
        return False
    try:
        data = _encode(obj)
        name = f"{APP}-{str(obj['ts'])[:10]}.jsonl"
        fd = os.open(
            os.path.join(directory, name),
            os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW,
            0o640,
        )
        try:
            info = os.fstat(fd)
            if stat.S_IMODE(info.st_mode) != 0o640 and info.st_uid == os.geteuid():
                os.fchmod(fd, 0o640)
            os.write(fd, data)
        finally:
            os.close(fd)
        return True
    except Exception as exc:  # noqa: BLE001 - log tak boleh menggagalkan permintaan
        _warn(f"tidak bisa menulis ke {directory} ({type(exc).__name__})")
        return False


# ------------------------------------------------------------------ konteks per permintaan

_FIELD_LIMITS = {"user": 120, "role": 20, "reason": 40, "detail": 200}


def _sanitize(fields: Mapping[str, object]) -> dict:
    out: dict = {}
    for key, value in fields.items():
        if value is None:
            continue
        if key in ("uid", "attempt"):
            try:
                out[key] = int(value)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
        elif key == "risk":
            if value in _RISK:
                out[key] = value
        elif key == "tried":
            text = str(value)
            out[key] = text if text == INVALID_TRIED or _TRIED.fullmatch(text) else INVALID_TRIED
        elif key in _FIELD_LIMITS:
            text = clean(value, _FIELD_LIMITS[key])
            if text:
                out[key] = text
    return out


@dataclass
class _Ctx:
    t0: float
    ts: str
    method: str
    path: str
    base: dict
    upload: bool
    internal_token: str = ""
    event: str | None = None
    fields: dict = field(default_factory=dict)
    user: dict = field(default_factory=dict)
    extra: list = field(default_factory=list)
    t_end: float | None = None
    closed: bool = False


_CTX: ContextVar[_Ctx | None] = ContextVar("icalora_seclog", default=None)


def event(name: str, **fields: object) -> None:
    """Tetapkan event utama permintaan ini (mis. FAILED_LOGIN) beserta kolomnya."""
    ctx = _CTX.get()
    if ctx is None:
        return
    try:
        ctx.event = name
        ctx.fields.update(_sanitize(fields))
    except Exception:  # noqa: BLE001, S110
        pass


def set_fields(**fields: object) -> None:
    """Tambahkan kolom ke baris utama tanpa menetapkan event (event dari status)."""
    ctx = _CTX.get()
    if ctx is None:
        return
    try:
        ctx.fields.update(_sanitize(fields))
    except Exception:  # noqa: BLE001, S110
        pass


def extra(name: str, **fields: object) -> None:
    """Baris tambahan (rid sama) untuk peristiwa kedua dalam permintaan yang sama."""
    ctx = _CTX.get()
    if ctx is None:
        return
    try:
        item = (name, _sanitize(fields), iso(now()))
        if ctx.closed:
            write(_line(ctx, item, 0, 0))
        else:
            ctx.extra.append(item)
    except Exception:  # noqa: BLE001, S110
        pass


def note_user(user: Mapping | None) -> None:
    """Catat akun yang terautentikasi pada permintaan ini (user/uid/role)."""
    ctx = _CTX.get()
    if ctx is None or not user:
        return
    try:
        if user.get("id") is not None:
            ctx.user["uid"] = int(user["id"])
        ident = user.get("email") or user.get("name")
        if ident:
            ctx.user["user"] = clean(ident, _FIELD_LIMITS["user"])
        role = user.get("role") or (
            "super" if user.get("is_admin") else "admin" if user.get("is_staff") else None
        )
        if role:
            ctx.user["role"] = clean(role, _FIELD_LIMITS["role"])
    except Exception:  # noqa: BLE001, S110
        pass


def _audit_detail(action: str, target: Mapping | None, detail: Mapping | None) -> str:
    parts = [clean(action, 60)]
    if target and target.get("id") is not None:
        parts.append(f"target_uid={target.get('id')}")
    if isinstance(detail, Mapping):
        changes = detail.get("changes")
        if isinstance(changes, Mapping) and changes:
            parts.append("keys=" + ",".join(sorted(str(k) for k in changes)[:12]))
        for key in ("from", "to", "add", "set", "days", "emailed"):
            value = detail.get(key)
            if isinstance(value, bool | int) and not isinstance(value, str):
                parts.append(f"{key}={value}")
    return " ".join(parts)


def admin_action(
    actor: Mapping | None,
    action: str,
    target: Mapping | None = None,
    detail: Mapping | None = None,
) -> None:
    """ADMIN_ACTION dari audit admin (apa yang berubah; tanpa nilai rahasia/teks bebas)."""
    ctx = _CTX.get()
    if ctx is None or not actor:
        return
    try:
        role = actor.get("role")
        if not (actor.get("is_admin") or actor.get("is_staff") or role in ("super", "admin")):
            return
        fields = {"detail": _audit_detail(action, target, detail), "risk": "MEDIUM"}
        if ctx.event is None:
            event("ADMIN_ACTION", **fields)
        else:
            extra("ADMIN_ACTION", **fields)
    except Exception:  # noqa: BLE001, S110
        pass


# ------------------------------------------------------------------ middleware

_ORDER = (
    "ts",
    "app",
    "event",
    "ip",
    "port",
    "via",
    "peer",
    "method",
    "path",
    "status",
    "dur_ms",
    "rid",
    "user",
    "uid",
    "role",
    "tried",
    "attempt",
    "risk",
    "reason",
    "detail",
    "ua",
    "ref",
    "did",
    "fp",
    "fpjs",
    "country",
    "city",
)


# Peristiwa berhasil tidak membawa "tried" (identitas yang dicoba hanya untuk kegagalan).
_SUCCESS = frozenset(
    {
        "LOGIN_SUCCESS",
        "MFA_SUCCESS",
        "LOGOUT",
        "REGISTER",
        "PASSWORD_CHANGED",
        "PASSWORD_RESET_USED",
        "SESSION_REVOKED",
    }
)


def _line(ctx: _Ctx, item: tuple, status: int, dur_ms: int) -> dict:
    name, fields, ts = item
    merged = {
        "ts": ts,
        "app": APP,
        "event": name,
        "method": ctx.method,
        "path": ctx.path,
        "status": int(status),
        "dur_ms": int(dur_ms),
        **ctx.base,
        **ctx.user,
        **fields,
    }
    if name in _SUCCESS:
        merged.pop("tried", None)
    return {k: merged[k] for k in _ORDER if k in merged and merged[k] not in (None, "")}


def _main_item(ctx: _Ctx, status: int) -> tuple | None:
    name = ctx.event
    fields = dict(ctx.fields)
    if status >= 500:
        name = "SERVER_ERROR"
    elif name is None:
        if status < 400 and (
            is_static(ctx.path) or is_health(ctx.path) or is_polling(ctx.method, ctx.path)
        ):
            return None
        name, auto = classify(ctx.method, ctx.path, status, upload=ctx.upload)
        fields = {**auto, **fields}
    return (name, fields, ctx.ts)


def _mark_internal(ctx: _Ctx) -> None:
    if ctx.user or not ctx.internal_token:
        return
    from app.services.auth import internal_service_token  # impor lambat: hindari siklus

    if hmac.compare_digest(
        ctx.internal_token.encode("utf-8", "replace"), internal_service_token().encode()
    ):
        ctx.user = {"user": "bot-internal", "role": "internal"}


def _finish(ctx: _Ctx, status: int) -> None:
    try:
        end = ctx.t_end if ctx.t_end is not None else time.perf_counter()
        dur_ms = max(0, int((end - ctx.t0) * 1000))
        _mark_internal(ctx)
        items = []
        main = _main_item(ctx, status)
        if main is not None:
            items.append(main)
        items.extend(ctx.extra)
        ctx.closed = True
        for item in items:
            write(_line(ctx, item, status, dur_ms))
    except Exception as exc:  # noqa: BLE001
        _warn(f"gagal menyusun baris ({type(exc).__name__})")


def _start(scope: Scope) -> _Ctx | None:
    try:
        headers = Headers(scope=scope)
        info, proxied = resolve(headers, scope.get("client"))
        rid = info.pop("rid", None) or secrets.token_hex(8)
        path = clean_path(scope.get("raw_path") or scope.get("path"))
        if proxied:
            path = clean_path(PROXY_PREFIX + path)
        method = clean(scope.get("method") or "GET", 16).upper()
        if "did" not in info:
            cookies = cookie_parser(headers.get("cookie") or "")
            for name in DID_COOKIES:
                if _DID.fullmatch(cookies.get(name) or ""):
                    info["did"] = cookies[name]
                    break
        if "fp" not in info:
            info["fp"] = fingerprint(headers)
        if "ref" not in info and not proxied:
            ref = clean_ref(headers.get("referer"))
            if ref:
                info["ref"] = ref
        ua = clean(headers.get("user-agent") or "", 200)
        if ua:
            info["ua"] = ua
        fpjs = (headers.get("x-device-fp") or "").strip()
        if _HEX16.fullmatch(fpjs):
            info["fpjs"] = fpjs
        state = scope.setdefault("state", {})
        state["request_id"] = rid
        state["client_ip"] = info["ip"]
        content_type = (headers.get("content-type") or "").lower()
        ctx = _Ctx(
            t0=time.perf_counter(),
            ts=iso(now()),
            method=method,
            path=path,
            base={**info, "rid": rid},
            upload=method == "POST" and content_type.startswith("multipart/form-data"),
            internal_token=headers.get("x-internal-token") or "",
        )
        if not proxied:
            client = scope.get("client")
            spoof = spoof_attempt(headers, norm_ip(client[0]) if client else None)
            if spoof and _allow_spoof_line(info["ip"]):
                ctx.extra.append(("SPOOF_ATTEMPT", spoof, ctx.ts))
        return ctx
    except Exception as exc:  # noqa: BLE001
        _warn(f"gagal menyiapkan konteks ({type(exc).__name__})")
        return None


class SecurityLogMiddleware:
    """Lapisan ASGI terluar: IP klien & request-id tepercaya, lalu catat baris log keamanan."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        ctx = _start(scope)
        if ctx is None:
            await self.app(scope, receive, send)
            return
        status = 0

        async def send_wrapper(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message.get("status") or 0)
            elif message["type"] == "http.response.body" and not message.get("more_body"):
                ctx.t_end = time.perf_counter()
            await send(message)

        token = _CTX.set(ctx)
        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            if status == 0:
                status = 500
            raise
        finally:
            _CTX.reset(token)
            _finish(ctx, status)
