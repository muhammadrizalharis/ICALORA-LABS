"""Pagar login: batas percobaan gagal & 2FA TOTP Super Admin.

- IP klien mengikuti aturan kepercayaan proxy log keamanan (app/core/seclog.py): bila
  ICALORA_PROXY_SECRET diisi, hanya IP yang diteruskan proxy frontend tepercaya (loopback +
  rahasia cocok); tanpa rahasia, CF-Connecting-IP (perilaku lama); selain itu alamat soket.
  X-Forwarded-For TIDAK pernah dipercaya karena bisa diisi bebas oleh klien.
- Hitungan kegagalan disimpan di memori proses (backend = satu proses uvicorn); hilang saat restart.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import struct
import threading
import time
from collections import deque

from fastapi import HTTPException

from app.core import seclog
from app.core.config import get_settings

WINDOW_SECONDS = 15 * 60
_MAX_KEYS = 20_000


def client_ip(request) -> str:
    return seclog.client_ip_of(request)


class FailureLimiter:
    """Jendela geser kegagalan per kunci; kunci tertahan saat jumlah kegagalan mencapai batas."""

    def __init__(self, limit: int, window: float = WINDOW_SECONDS) -> None:
        self.limit = limit
        self.window = window
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, key: str, now: float) -> deque[float] | None:
        hits = self._hits.get(key)
        if hits is None:
            return None
        while hits and now - hits[0] > self.window:
            hits.popleft()
        if not hits:
            del self._hits[key]
            return None
        return hits

    def retry_after(self, key: str) -> int:
        """0 bila boleh mencoba; selain itu detik sampai kunci dibuka."""
        now = time.monotonic()
        with self._lock:
            hits = self._prune(key, now)
            if hits is None or len(hits) < self.limit:
                return 0
            return max(1, int(self.window - (now - hits[0])) + 1)

    def count(self, key: str) -> int:
        """Jumlah kegagalan dalam jendela saat ini (untuk kolom attempt/risk log keamanan)."""
        now = time.monotonic()
        with self._lock:
            hits = self._prune(key, now)
            return len(hits) if hits else 0

    def fail(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            if len(self._hits) >= _MAX_KEYS:
                for k in list(self._hits):
                    self._prune(k, now)
            self._hits.setdefault(key, deque()).append(now)

    def reset(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._hits.clear()


# Super Admin hanya satu akun: batas per IP + gabungan semua IP (tebakan tersebar ikut tertahan).
ADMIN_PER_IP = FailureLimiter(10)
ADMIN_ALL = FailureLimiter(50)
LOGIN_PER_IP = FailureLimiter(30)
LOGIN_PER_EMAIL = FailureLimiter(10)


def check(*pairs: tuple[FailureLimiter, str]) -> None:
    retry = max((limiter.retry_after(key) for limiter, key in pairs), default=0)
    if retry:
        minutes = max(1, (retry + 59) // 60)
        raise HTTPException(
            status_code=429,
            detail=f"Terlalu banyak percobaan gagal. Coba lagi dalam {minutes} menit.",
            headers={"Retry-After": str(retry)},
        )


def reset_all() -> None:
    for limiter in (ADMIN_PER_IP, ADMIN_ALL, LOGIN_PER_IP, LOGIN_PER_EMAIL):
        limiter.clear()
    with _TOTP_LOCK:
        _TOTP_LAST_STEP[0] = -1


# ---------------- TOTP (RFC 6238: SHA-1, 6 digit, langkah 30 detik) ----------------

_TOTP_LOCK = threading.Lock()
_TOTP_LAST_STEP = [-1]


class TotpConfigError(Exception):
    """ADMIN_TOTP_SECRET terisi tetapi tidak valid."""


def secret_bytes(secret: str) -> bytes:
    s = "".join(secret.split()).upper()
    try:
        key = base64.b32decode(s + "=" * (-len(s) % 8))
    except (binascii.Error, ValueError) as exc:
        raise TotpConfigError("ADMIN_TOTP_SECRET bukan base32 yang valid") from exc
    if len(key) < 10:
        raise TotpConfigError(
            "ADMIN_TOTP_SECRET terlalu pendek (minimal 80 bit / 16 karakter base32)"
        )
    return key


def totp_at(secret: str, step: int, digits: int = 6) -> str:
    mac = hmac.new(secret_bytes(secret), struct.pack(">Q", step), hashlib.sha1).digest()
    offset = mac[-1] & 0x0F
    code = (struct.unpack(">I", mac[offset : offset + 4])[0] & 0x7FFFFFFF) % (10**digits)
    return str(code).zfill(digits)


def totp_status(secret: str, code: str, *, now: float | None = None, drift: int = 1) -> str:
    """"ok", "invalid", atau "replay" (kode benar tetapi langkahnya sudah pernah dipakai)."""
    code = "".join((code or "").split())
    if len(code) != 6 or not code.isdigit():
        return "invalid"
    current = int((time.time() if now is None else now) // 30)
    for step in range(current - drift, current + drift + 1):
        if hmac.compare_digest(totp_at(secret, step), code):
            with _TOTP_LOCK:
                if step <= _TOTP_LAST_STEP[0]:
                    return "replay"
                _TOTP_LAST_STEP[0] = step
            return "ok"
    return "invalid"


def verify_totp(secret: str, code: str, *, now: float | None = None, drift: int = 1) -> bool:
    """Cocokkan kode dalam ±drift langkah; kode langkah yang sudah dipakai ditolak (anti-replay)."""
    return totp_status(secret, code, now=now, drift=drift) == "ok"


def admin_totp_enabled() -> bool:
    return bool(get_settings().admin_totp_secret.strip())


def admin_otp_status(code: str) -> str:
    """Status kode 2FA Super Admin ("ok"/"invalid"/"replay"); 503 bila rahasia salah konfigurasi."""
    try:
        return totp_status(get_settings().admin_totp_secret, code)
    except TotpConfigError:
        raise HTTPException(
            status_code=503, detail="2FA Super Admin salah konfigurasi di server."
        ) from None


def verify_admin_otp(code: str) -> bool:
    return admin_otp_status(code) == "ok"
