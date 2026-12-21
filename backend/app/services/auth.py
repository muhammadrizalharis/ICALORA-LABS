"""Autentikasi & sesi pengguna.

- Sesi disimpan dalam cookie HTTP-only yang ditandatangani HMAC (stdlib, tanpa
  dependency tambahan).
- Login via Google OAuth (butuh GOOGLE_CLIENT_ID/SECRET) atau demo-login lokal
  (untuk pengembangan; semua fitur gratis, token tak terbatas).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import datetime, timedelta

import zstandard
from sqlalchemy import text

from app.core import seclog
from app.core.clients import engine
from app.core.config import get_settings

settings = get_settings()

_ZSTD_C = zstandard.ZstdCompressor(level=19)
_ZSTD_D = zstandard.ZstdDecompressor()


def _optimize_pdf(data: bytes) -> bytes:
    """Rapikan PDF (buang objek tak terpakai + deflate stream) tanpa mengubah
    tampilan. Mengembalikan versi terkecil; aman gagal ke data asli."""
    try:
        import pymupdf

        doc = pymupdf.open(stream=data, filetype="pdf")
        opt = doc.tobytes(garbage=4, deflate=True, clean=True)
        doc.close()
        return opt if 0 < len(opt) < len(data) else data
    except Exception:  # noqa: BLE001
        return data


def _pack_file_bytes(data: bytes, mime: str | None, filename: str | None) -> tuple[bytes, str]:
    """Kompres berkas untuk disimpan: optimasi PDF (bila PDF) lalu zstd."""
    body = data
    is_pdf = (mime or "").lower() == "application/pdf" or (filename or "").lower().endswith(".pdf")
    if is_pdf:
        body = _optimize_pdf(data)
    return _ZSTD_C.compress(body), "zstd"


def _unpack_file_bytes(data: bytes, compression: str | None) -> bytes:
    if compression == "zstd" and data:
        try:
            return _ZSTD_D.decompress(data)
        except Exception:  # noqa: BLE001
            return data
    return data


def _sign(payload: dict) -> str:
    raw = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    sig = hmac.new(settings.session_secret.encode(), raw.encode(), hashlib.sha256).hexdigest()
    return f"{raw}.{sig}"


def make_session_token(user_id: int, session_version: int = 0) -> str:
    """Token sesi bertanda tangan. Klaim "sv" = users.session_version saat token terbit."""
    exp = int(time.time()) + settings.session_ttl_days * 86400
    return _sign({"uid": user_id, "exp": exp, "sv": int(session_version)})


def _valid_payload(token: str | None) -> dict | None:
    """Payload token yang tanda tangannya sah dan belum kedaluwarsa (tanpa cek DB)."""
    if not token or "." not in token:
        return None
    raw, sig = token.rsplit(".", 1)
    expected = hmac.new(settings.session_secret.encode(), raw.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(raw.encode()).decode())
        if not isinstance(payload, dict) or payload.get("exp", 0) < int(time.time()):
            return None
        int(payload["uid"]), int(payload.get("sv", 0)), int(payload["exp"])
    except Exception:  # noqa: BLE001
        return None
    return payload


def session_claims(token: str | None) -> tuple[int, int] | None:
    """(uid, versi sesi) dari token yang tanda tangannya sah dan belum kedaluwarsa.

    Token lama tanpa klaim "sv" (terbit sebelum fitur cabut sesi) dianggap versi 0, sama
    dengan DEFAULT kolom users.session_version, jadi tidak ada yang ter-logout saat deploy.
    Pencabutan (versi berbeda / token di-logout) dicek di get_user(..., session_version=...).
    """
    payload = _valid_payload(token)
    if payload is None:
        return None
    return int(payload["uid"]), int(payload.get("sv", 0))


def token_digest(token: str) -> str:
    """Sidik token untuk daftar pencabutan (token asli tidak pernah disimpan)."""
    return hashlib.sha256(token.encode()).hexdigest()


def verify_session_token(token: str | None) -> int | None:
    """uid dari token sah (tanda tangan & kedaluwarsa saja, tanpa cek pencabutan)."""
    claims = session_claims(token)
    return claims[0] if claims else None


def session_cookie_names() -> tuple[str, ...]:
    """Nama cookie sesi yang dibaca: nama utama (bisa "__Host-…") lalu nama lama."""
    primary = settings.session_cookie_name
    if primary == settings.session_cookie:
        return (primary,)
    return (primary, settings.session_cookie)


def session_token_from_request(request) -> str | None:
    cookies = getattr(request, "cookies", None) or {}
    for name in session_cookie_names():
        token = cookies.get(name)
        if token:
            return token
    return None


def session_user(token: str | None) -> dict | None:
    """User pemilik token sesi yang sah, belum kedaluwarsa, dan belum dicabut."""
    claims = session_claims(token)
    if claims is None:
        return None
    uid, sv = claims
    return get_user(uid, session_version=sv, token=token)


def revoke_session_token(token: str | None) -> bool:
    """Cabut SATU token (logout perangkat ini) sampai masa berlakunya habis."""
    payload = _valid_payload(token)
    if payload is None or not token:
        return False
    ensure_user_schema()
    with engine.begin() as c:
        c.execute(text("DELETE FROM revoked_session WHERE expires_at < now()"))
        c.execute(
            text(
                "INSERT INTO revoked_session (token_hash, user_id, expires_at) "
                "VALUES (:h, :uid, to_timestamp(:exp)) ON CONFLICT (token_hash) DO NOTHING"
            ),
            {"h": token_digest(token), "uid": int(payload["uid"]), "exp": int(payload["exp"])},
        )
    return True


def revoke_user_sessions(user_id: int) -> int | None:
    """Cabut semua sesi login user (semua perangkat) dengan menaikkan users.session_version.

    Token yang sudah terbit membawa versi lama sehingga ditolak. Mengembalikan versi baru,
    atau None bila user tidak ada.
    """
    ensure_user_schema()
    with engine.begin() as c:
        r = c.execute(
            text(
                "UPDATE users SET session_version = session_version + 1 "
                "WHERE id = :id RETURNING session_version"
            ),
            {"id": user_id},
        ).first()
    return int(r.session_version) if r else None


def _row_to_user(r) -> dict:
    return {
        "id": r.id,
        "email": r.email,
        "name": r.name,
        "picture": r.picture,
        "token_balance": r.token_balance,
        "is_demo": r.is_demo,
        "is_admin": bool(getattr(r, "is_admin", False)),
        "is_staff": bool(getattr(r, "is_staff", False)),
        "role": user_role(r),
        "is_active": bool(getattr(r, "is_active", True)),
        # Dipakai saat menerbitkan cookie sesi (klaim "sv").
        "session_version": int(getattr(r, "session_version", 0) or 0),
    }


def user_role(r) -> str:
    """super = Super Admin (satu-satunya); admin = admin biasa; demo; user."""
    if getattr(r, "is_admin", False):
        return "super"
    if getattr(r, "is_staff", False):
        return "admin"
    if getattr(r, "is_demo", False):
        return "demo"
    return "user"


_user_schema_ready = False


def ensure_user_schema() -> None:
    """Pastikan kolom is_admin, admin_password_hash, password_hash, is_active, is_staff &
    session_version ada (idempoten; migrasi skema proyek ini berjalan saat runtime)."""
    global _user_schema_ready
    if _user_schema_ready:
        return
    with engine.begin() as c:
        c.execute(
            text(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS "
                "is_admin BOOLEAN NOT NULL DEFAULT FALSE"
            )
        )
        c.execute(
            text("ALTER TABLE users ADD COLUMN IF NOT EXISTS admin_password_hash TEXT")
        )
        c.execute(
            text("ALTER TABLE users ADD COLUMN IF NOT EXISTS password_hash TEXT")
        )
        c.execute(
            text(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS "
                "is_active BOOLEAN NOT NULL DEFAULT TRUE"
            )
        )
        c.execute(
            text(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS "
                "is_staff BOOLEAN NOT NULL DEFAULT FALSE"
            )
        )
        # Versi sesi untuk cabut sesi per pengguna. DEFAULT 0 = token lama tanpa klaim "sv"
        # tetap sah setelah deploy. PostgreSQL >= 11: hanya ubah metadata, tanpa rewrite tabel.
        c.execute(
            text(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS "
                "session_version INTEGER NOT NULL DEFAULT 0"
            )
        )
        # Token yang di-logout (per perangkat) sampai kedaluwarsa; hanya sidik SHA-256.
        c.execute(
            text(
                "CREATE TABLE IF NOT EXISTS revoked_session ("
                "token_hash text PRIMARY KEY, user_id bigint, "
                "expires_at timestamptz NOT NULL)"
            )
        )
        c.execute(
            text(
                "CREATE INDEX IF NOT EXISTS idx_revoked_session_expires "
                "ON revoked_session(expires_at)"
            )
        )
        # Tautan atur-sandi sekali pakai (dibuat Super Admin); hanya sidik SHA-256 token.
        c.execute(
            text(
                "CREATE TABLE IF NOT EXISTS password_setup_token ("
                "token_hash text PRIMARY KEY, user_id bigint NOT NULL, created_by bigint, "
                "created_at timestamptz NOT NULL DEFAULT now(), "
                "expires_at timestamptz NOT NULL, used_at timestamptz)"
            )
        )
    _user_schema_ready = True


def generate_password(length: int = 12) -> str:
    """Buat kata sandi acak mudah-dibaca (tanpa karakter ambigu)."""
    alphabet = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(length))


def set_user_password(user_id: int, password: str) -> int | None:
    """Simpan hash kata sandi login untuk pengguna mana pun dan cabut semua sesinya.

    Mengembalikan versi sesi baru (None bila user tidak ada) agar pemanggil bisa
    menerbitkan ulang cookie perangkat yang sedang dipakai.
    """
    ensure_user_schema()
    h = _hash_password(password)
    with engine.begin() as c:
        r = c.execute(
            text(
                "UPDATE users SET password_hash = :h, session_version = session_version + 1 "
                "WHERE id = :id RETURNING session_version"
            ),
            {"h": h, "id": user_id},
        ).first()
    return int(r.session_version) if r else None


def clear_user_password(user_id: int) -> int | None:
    """Hapus kata sandi login pengguna dan cabut semua sesinya (sebelum tautan atur-sandi).

    Mengembalikan versi sesi baru, atau None bila user tidak ada.
    """
    ensure_user_schema()
    with engine.begin() as c:
        r = c.execute(
            text(
                "UPDATE users SET password_hash = NULL, session_version = session_version + 1 "
                "WHERE id = :id RETURNING session_version"
            ),
            {"id": user_id},
        ).first()
    return int(r.session_version) if r else None


def create_password_setup_token(
    user_id: int, created_by: int | None, ttl_hours: int
) -> tuple[str, datetime | None]:
    """Buat token atur-sandi sekali pakai; tautan lama pengguna ini ikut dibatalkan.

    Yang disimpan hanya SHA-256 token, jadi isi DB/backup tidak bisa dipakai sebagai tautan.
    """
    ensure_user_schema()
    token = secrets.token_urlsafe(32)
    hours = max(1, min(int(ttl_hours or 24), 24 * 7))
    with engine.begin() as c:
        c.execute(
            text(
                "DELETE FROM password_setup_token WHERE user_id = :uid "
                "OR expires_at < now() - interval '7 days'"
            ),
            {"uid": user_id},
        )
        r = c.execute(
            text(
                "INSERT INTO password_setup_token (token_hash, user_id, created_by, expires_at) "
                "VALUES (:h, :uid, :by, now() + make_interval(hours => :hours)) "
                "RETURNING expires_at"
            ),
            {"h": token_digest(token), "uid": user_id, "by": created_by, "hours": hours},
        ).first()
    return token, (r[0] if r else None)


def consume_password_setup_token(token: str, new_password: str) -> int | None:
    """Pakai token atur-sandi: simpan kata sandi baru dan cabut semua sesi pengguna.

    Mengembalikan user_id, atau None bila token tidak dikenal, sudah dipakai, kedaluwarsa,
    atau akunnya nonaktif. Token selalu habis setelah satu kali dicoba dengan benar.
    """
    if not token or len(token) > 200:
        return None
    ensure_user_schema()
    th = token_digest(token)
    with engine.connect() as c:
        live = c.execute(
            text(
                "SELECT user_id FROM password_setup_token "
                "WHERE token_hash = :th AND used_at IS NULL AND expires_at > now()"
            ),
            {"th": th},
        ).first()
    if live is None:
        return None  # tanpa hashing: tebakan token tidak membebani CPU
    h = _hash_password(new_password)
    with engine.begin() as c:
        r = c.execute(
            text(
                "UPDATE password_setup_token SET used_at = now() "
                "WHERE token_hash = :th AND used_at IS NULL AND expires_at > now() "
                "RETURNING user_id"
            ),
            {"th": th},
        ).first()
        if r is None:
            return None
        uid = int(r[0])
        done = c.execute(
            text(
                "UPDATE users SET password_hash = :h, session_version = session_version + 1 "
                "WHERE id = :id AND COALESCE(is_active, TRUE) RETURNING id"
            ),
            {"h": h, "id": uid},
        ).first()
        c.execute(
            text("DELETE FROM password_setup_token WHERE user_id = :uid AND used_at IS NULL"),
            {"uid": uid},
        )
    return uid if done else None


# PBKDF2-HMAC-SHA256: parameter tersimpan di string hash ("pbkdf2_sha256$iterasi$garam$hash"),
# jadi hash lama (200.000 iterasi) tetap bisa diverifikasi lalu di-hash ulang saat login.
_PBKDF2_ALGO = "pbkdf2_sha256"
MIN_PBKDF2_ITERATIONS = 600_000
_MAX_PBKDF2_ITERATIONS = 10_000_000


def _pbkdf2_iterations() -> int:
    return max(MIN_PBKDF2_ITERATIONS, int(settings.password_pbkdf2_iterations or 0))


def _hash_password(password: str) -> str:
    """Hash kata sandi dengan PBKDF2-HMAC-SHA256 (stdlib, bergaram, >= 600.000 iterasi)."""
    salt = os.urandom(16)
    iterations = _pbkdf2_iterations()
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"{_PBKDF2_ALGO}${iterations}${salt.hex()}${dk.hex()}"


def _verify_password_hash(password: str, stored: str) -> bool:
    try:
        algo, iter_s, salt_hex, hash_hex = stored.split("$", 3)
        iterations = int(iter_s)
        if algo != _PBKDF2_ALGO or not 1 <= iterations <= _MAX_PBKDF2_ITERATIONS:
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), iterations
        )
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:  # noqa: BLE001
        return False


def password_needs_rehash(stored: str | None) -> bool:
    """True bila hash memakai parameter lebih lemah dari setelan sekarang."""
    try:
        algo, iter_s, _salt, _hash = (stored or "").split("$", 3)
        return algo != _PBKDF2_ALGO or int(iter_s) < _pbkdf2_iterations()
    except ValueError:
        return False


_DUMMY_HASH: list[str] = []


def _dummy_password_check(password: str) -> None:
    """Samakan waktu respons untuk email tak terdaftar/tanpa sandi (anti enumerasi akun)."""
    if not _DUMMY_HASH:
        _DUMMY_HASH.append(_hash_password(secrets.token_urlsafe(16)))
    _verify_password_hash(password, _DUMMY_HASH[0])


def verify_user_login(email: str, password: str, outcome: dict | None = None) -> dict | None:
    """Verifikasi login email+kata sandi; kembalikan user bila cocok.

    Hash berparameter lama di-hash ulang dengan parameter sekarang setelah login berhasil.
    ``outcome`` (opsional) diisi alasan gagal untuk log keamanan: unknown_user, no_password,
    account_disabled, bad_password, atau empty. Respons ke klien tetap sama untuk semua alasan.
    """
    out = outcome if outcome is not None else {}
    if not email or not password:
        out["reason"] = "empty"
        return None
    ensure_user_schema()
    with engine.connect() as c:
        r = c.execute(
            text(
                "SELECT id, email, name, picture, token_balance, is_demo, is_admin, is_staff, "
                "COALESCE(is_active, TRUE) AS is_active, session_version, "
                "password_hash FROM users WHERE lower(email) = lower(:email) "
                "ORDER BY id LIMIT 1"
            ),
            {"email": email},
        ).first()
    if r is None or not r.password_hash or not bool(getattr(r, "is_active", True)):
        out["reason"] = (
            "unknown_user" if r is None
            else "account_disabled" if not bool(getattr(r, "is_active", True))
            else "no_password"
        )
        _dummy_password_check(password)
        return None
    if not _verify_password_hash(password, r.password_hash):
        out["reason"] = "bad_password"
        return None
    with engine.begin() as c:
        c.execute(text("UPDATE users SET last_login_at = now() WHERE id = :id"), {"id": r.id})
        if password_needs_rehash(r.password_hash):
            # Bersyarat hash lama: tidak menimpa sandi yang baru saja diganti di tempat lain.
            c.execute(
                text(
                    "UPDATE users SET password_hash = :h "
                    "WHERE id = :id AND password_hash = :old"
                ),
                {"h": _hash_password(password), "id": r.id, "old": r.password_hash},
            )
    return _row_to_user(r)


def _admin_password_hash() -> str | None:
    """Ambil hash kata sandi admin tersimpan (bila sudah pernah diganti)."""
    ensure_user_schema()
    with engine.connect() as c:
        r = c.execute(
            text("SELECT admin_password_hash FROM users WHERE email = :email"),
            {"email": settings.admin_email},
        ).first()
    return r[0] if r and r[0] else None


def admin_configured() -> bool:
    """Super admin aktif bila kata sandi di-env ATAU sudah diset di DB."""
    return bool(settings.admin_password) or _admin_password_hash() is not None


def verify_admin_password(password: str) -> bool:
    """Verifikasi kata sandi admin: utamakan hash DB, fallback ke env.

    Hash DB berparameter lama di-hash ulang setelah verifikasi berhasil (sesi tidak dicabut).
    """
    if not password:
        return False
    stored = _admin_password_hash()
    if stored is not None:
        ok = _verify_password_hash(password, stored)
        if ok and password_needs_rehash(stored):
            with engine.begin() as c:
                c.execute(
                    text(
                        "UPDATE users SET admin_password_hash = :h "
                        "WHERE email = :email AND admin_password_hash = :old"
                    ),
                    {"h": _hash_password(password), "email": settings.admin_email, "old": stored},
                )
        return ok
    if settings.admin_password:
        return hmac.compare_digest(password.encode(), settings.admin_password.encode())
    return False


def set_admin_password(new_password: str) -> None:
    """Simpan kata sandi admin baru (hash) di DB, menimpa nilai env; sesi admin dicabut."""
    upsert_admin_user()
    h = _hash_password(new_password)
    with engine.begin() as c:
        c.execute(
            text(
                "UPDATE users SET admin_password_hash = :h, "
                "session_version = session_version + 1 WHERE email = :email"
            ),
            {"h": h, "email": settings.admin_email},
        )


def get_user(
    user_id: int, session_version: int | None = None, token: str | None = None
) -> dict | None:
    """Ambil user berdasarkan id.

    Bila `session_version` diisi (klaim token sesi), user hanya dikembalikan jika sama
    dengan users.session_version; bila `token` diisi, token yang sudah di-logout ditolak.
    Kedua cek menumpang query primary key yang memang sudah berjalan tiap request.
    """
    ensure_user_schema()
    sql = (
        "SELECT id, email, name, picture, token_balance, is_demo, is_admin, is_staff, "
        "COALESCE(is_active, TRUE) AS is_active, session_version "
        "FROM users WHERE id = :id"
    )
    params: dict = {"id": user_id}
    if token:
        sql += (
            " AND NOT EXISTS (SELECT 1 FROM revoked_session WHERE token_hash = :th)"
        )
        params["th"] = token_digest(token)
    with engine.connect() as c:
        r = c.execute(text(sql), params).first()
    if r is None:
        return None
    if session_version is not None and int(r.session_version) != int(session_version):
        return None
    return _row_to_user(r)


def internal_service_token() -> str:
    """Token panggilan internal (bot Telegram -> backend), diturunkan dari session_secret.

    Layanan sisi-server yang tak punya akun pengguna memakai ini sebagai pengganti
    login. Tidak butuh variabel .env baru; berubah otomatis bila session_secret diganti.
    """
    return hmac.new(
        settings.session_secret.encode(), b"icalora-internal-service:v1", hashlib.sha256
    ).hexdigest()


def is_internal_service_request(request) -> bool:
    sent = request.headers.get("x-internal-token", "")
    return bool(sent) and hmac.compare_digest(
        sent.encode("utf-8", "surrogateescape"), internal_service_token().encode()
    )


def optional_user_from_request(request) -> dict | None:
    """Ambil user dari cookie sesi jika ada (tanpa memaksa login); sesi dicabut = None."""
    user = session_user(session_token_from_request(request))
    seclog.note_user(user)
    return user


class RegistrationClosed(Exception):
    """Pendaftaran pengguna baru sedang ditutup oleh Super Admin."""


def upsert_google_user(sub: str, email: str, name: str, picture: str) -> dict:
    ensure_user_schema()
    # Lazy import untuk menghindari circular import (admin -> auth).
    from app.services import admin as admin_svc

    with engine.connect() as c:
        existing = c.execute(
            text("SELECT id FROM users WHERE google_sub = :sub"), {"sub": sub}
        ).first()

    if existing is None and not admin_svc.is_registration_open():
        raise RegistrationClosed()

    grant = admin_svc.default_token_grant() if existing is None else None
    with engine.begin() as c:
        r = c.execute(
            text(
                """
                INSERT INTO users (google_sub, email, name, picture,
                                   token_balance, last_login_at)
                VALUES (:sub, :email, :name, :picture,
                        COALESCE(:grant, 0), now())
                ON CONFLICT (google_sub) DO UPDATE
                   SET email = EXCLUDED.email, name = EXCLUDED.name,
                       picture = EXCLUDED.picture, last_login_at = now()
                RETURNING id, email, name, picture, token_balance, is_demo, is_admin, is_staff,
                          session_version
                """
            ),
            {"sub": sub, "email": email, "name": name, "picture": picture, "grant": grant},
        ).first()
    user = _row_to_user(r)
    if existing is None:
        seclog.extra("REGISTER", user=user.get("email"), uid=user.get("id"), detail="google")
    return user


def upsert_admin_user() -> dict:
    """Buat/ambil akun super admin tunggal (berdasarkan email admin)."""
    ensure_user_schema()
    cols = "id, email, name, picture, token_balance, is_demo, is_admin, is_staff, session_version"
    with engine.begin() as c:
        r = c.execute(
            text(
                "UPDATE users SET is_admin = TRUE, name = :name, last_login_at = now() "
                f"WHERE email = :email RETURNING {cols}"
            ),
            {"email": settings.admin_email, "name": settings.admin_name},
        ).first()
        if r is None:
            r = c.execute(
                text(
                    "INSERT INTO users (email, name, is_admin, last_login_at) "
                    f"VALUES (:email, :name, TRUE, now()) RETURNING {cols}"
                ),
                {"email": settings.admin_email, "name": settings.admin_name},
            ).first()
    return _row_to_user(r)



def purge_expired_history() -> int:
    """Kosongkan riwayat yang lebih tua dari batas retensi (default 3 hari).

    Dipanggil secara oportunistik setiap kali riwayat dicatat/dibaca. Sesuai
    kebijakan retensi, berkas & isi hasil dihapus permanen — tetapi baris
    riwayatnya tetap ada (judul, nama file, skor ringkas, status, tanggal) agar
    pengguna masih melihat daftar pemeriksaannya, persis seperti layanan sejenis.
    """
    days = max(1, int(settings.history_retention_days))
    ensure_file_schema()
    ensure_history_schema()
    with engine.begin() as c:
        c.execute(
            text(
                "DELETE FROM tool_file "
                "WHERE created_at < now() - make_interval(days => :days)"
            ),
            {"days": days},
        )
        res = c.execute(
            text(
                "UPDATE tool_history SET result = NULL, input_preview = NULL, "
                "purged_at = now() "
                "WHERE purged_at IS NULL "
                "AND created_at < now() - make_interval(days => :days)"
            ),
            {"days": days},
        )
    return res.rowcount or 0


_SUMMARY_SCORE_KEYS: tuple[tuple[str, str], ...] = (
    ("integrity_index", "Kemiripan"),
    ("overall_similarity", "Kemiripan"),
    ("similarity_index", "Kemiripan"),
    ("ai_probability", "Terdeteksi AI"),
    ("ai_percentage", "Terdeteksi AI"),
    ("ai_score", "Terdeteksi AI"),
    ("overall_score", "Nilai"),
    ("score", "Skor"),
)


def history_summary(result: object) -> dict:
    """Ringkasan kecil (skor utama) yang tetap disimpan setelah isi dihapus."""
    if not isinstance(result, dict):
        return {}
    for key, label in _SUMMARY_SCORE_KEYS:
        v = result.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 100:
            return {"score": round(float(v), 1), "score_label": label}
    return {}


def _source_filename(result: object) -> str | None:
    if isinstance(result, dict):
        fn = result.get("source_filename")
        if isinstance(fn, str) and fn.strip():
            return fn.strip()[:300]
    return None


_HISTORY_SCHEMA_READY = False


def ensure_history_schema() -> None:
    """Kolom ringkasan riwayat (idempoten).

    Saat kolom pertama kali dibuat: isi ringkasan riwayat yang masih ada, lalu
    pulihkan baris riwayat yang dulu terhapus total oleh retensi lama dari
    `tool_job` (judul, tool, tanggal — skor tidak lagi tersedia).
    """
    global _HISTORY_SCHEMA_READY
    if _HISTORY_SCHEMA_READY:
        return
    with engine.begin() as c:
        fresh = not c.execute(
            text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_name = 'tool_history' AND column_name = 'purged_at'"
            )
        ).first()
        c.execute(text("ALTER TABLE tool_history ADD COLUMN IF NOT EXISTS summary jsonb"))
        c.execute(text("ALTER TABLE tool_history ADD COLUMN IF NOT EXISTS filename text"))
        c.execute(
            text("ALTER TABLE tool_history ADD COLUMN IF NOT EXISTS purged_at timestamptz")
        )
        if fresh:
            for r in c.execute(
                text("SELECT id, result FROM tool_history WHERE result IS NOT NULL")
            ).all():
                c.execute(
                    text(
                        "UPDATE tool_history SET summary = CAST(:s AS jsonb), "
                        "filename = :fn WHERE id = :id"
                    ),
                    {
                        "s": json.dumps(history_summary(r.result)),
                        "fn": _source_filename(r.result),
                        "id": r.id,
                    },
                )
            if c.execute(text("SELECT to_regclass('public.tool_job') IS NOT NULL")).scalar():
                c.execute(
                    text(
                        "INSERT INTO tool_history "
                        "(id, user_id, tool, title, created_at, purged_at, summary) "
                        "SELECT DISTINCT ON (j.history_id) j.history_id, j.user_id, j.tool, "
                        "left(j.title, 200), j.created_at, now(), '{}'::jsonb "
                        "FROM tool_job j "
                        "WHERE j.status = 'done' AND j.history_id IS NOT NULL "
                        "AND j.user_id IS NOT NULL AND NOT EXISTS "
                        "(SELECT 1 FROM tool_history h WHERE h.id = j.history_id) "
                        "ORDER BY j.history_id, j.created_at"
                    )
                )
    _HISTORY_SCHEMA_READY = True


_FILE_SCHEMA_READY = False


def ensure_file_schema() -> None:
    """Buat tabel penyimpanan berkas asli (di VM Postgres) bila belum ada.

    Berkas asli (mis. PDF) disimpan sebagai bytea DI VM yang sama dengan
    riwayat — tidak menyentuh disk HPC — dan ikut kebijakan hapus 3 hari.
    """
    global _FILE_SCHEMA_READY
    if _FILE_SCHEMA_READY:
        return
    with engine.begin() as c:
        c.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS tool_file (
                    id          bigserial PRIMARY KEY,
                    user_id     bigint NOT NULL,
                    history_id  bigint,
                    filename    text,
                    mime        text,
                    byte_size   bigint,
                    sha256      text,
                    data        bytea NOT NULL,
                    created_at  timestamptz NOT NULL DEFAULT now()
                )
                """
            )
        )
        c.execute(
            text("CREATE INDEX IF NOT EXISTS idx_tool_file_history ON tool_file(history_id)")
        )
        c.execute(
            text("CREATE INDEX IF NOT EXISTS idx_tool_file_user ON tool_file(user_id)")
        )
        c.execute(
            text("ALTER TABLE tool_file ADD COLUMN IF NOT EXISTS compression text")
        )
        c.execute(
            text("ALTER TABLE tool_file ADD COLUMN IF NOT EXISTS stored_size bigint")
        )
    _FILE_SCHEMA_READY = True


_USAGE_SCHEMA_READY = False


def ensure_usage_schema() -> None:
    """Log pemakaian tool berisi metadata saja (tanpa isi dokumen/hasil).

    Riwayat (`tool_history`) dihapus setelah masa retensi demi privasi, tetapi
    statistik panel admin harus tetap ada — maka analitik membaca tabel ini,
    yang TIDAK ikut dibersihkan. Saat pertama dibuat, diisi dari riwayat yang
    masih ada dan dari `tool_job` (job async yang selesai).
    """
    global _USAGE_SCHEMA_READY
    if _USAGE_SCHEMA_READY:
        return
    with engine.begin() as c:
        fresh = c.execute(text("SELECT to_regclass('public.tool_usage') IS NULL")).scalar()
        c.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS tool_usage (
                    id          bigserial PRIMARY KEY,
                    user_id     bigint,
                    tool        text NOT NULL,
                    title       text,
                    history_id  bigint,
                    created_at  timestamptz NOT NULL DEFAULT now()
                )
                """
            )
        )
        c.execute(
            text("CREATE INDEX IF NOT EXISTS idx_tool_usage_created ON tool_usage(created_at DESC)")
        )
        c.execute(
            text("CREATE INDEX IF NOT EXISTS idx_tool_usage_user ON tool_usage(user_id)")
        )
        if fresh:
            c.execute(
                text(
                    "INSERT INTO tool_usage (user_id, tool, title, history_id, created_at) "
                    "SELECT user_id, tool, title, id, created_at FROM tool_history"
                )
            )
            if c.execute(text("SELECT to_regclass('public.tool_job') IS NOT NULL")).scalar():
                c.execute(
                    text(
                        "INSERT INTO tool_usage (user_id, tool, title, history_id, created_at) "
                        "SELECT j.user_id, j.tool, left(j.title, 200), j.history_id, j.created_at "
                        "FROM tool_job j WHERE j.status = 'done' AND (j.history_id IS NULL "
                        "OR NOT EXISTS (SELECT 1 FROM tool_usage u "
                        "WHERE u.history_id = j.history_id))"
                    )
                )
    _USAGE_SCHEMA_READY = True


def _bounded_json(result: dict, max_chars: int = 1_500_000) -> str:
    """Serialisasi hasil ke JSON yang DIJAMIN valid dan terbatas ukurannya.

    Memotong *string* JSON akan merusaknya (menyebabkan error jsonb). Maka bila
    hasil terlalu besar, kita pangkas di level **data** — memotong string panjang
    dan membatasi jumlah elemen list secara rekursif — lalu serialisasi ulang,
    sehingga hasil akhir tetap JSON yang sah.

    Catatan: Postgres jsonb/text TIDAK bisa menyimpan NUL (\\u0000). json.dumps
    meng-escape NUL menjadi urutan 6-karakter "\\u0000" yang tetap ditolak jsonb,
    maka escape itu dibuang dari hasil akhir agar penyimpanan riwayat tak gagal.
    """

    def _dump(obj) -> str:
        return json.dumps(obj, ensure_ascii=False).replace("\\u0000", "")

    dumped = _dump(result)
    if len(dumped) <= max_chars:
        return dumped

    def _trim(obj, str_cap: int, list_cap: int):
        if isinstance(obj, str):
            return obj[:str_cap] + "…[dipangkas]" if len(obj) > str_cap else obj
        if isinstance(obj, list):
            trimmed = [_trim(x, str_cap, list_cap) for x in obj[:list_cap]]
            if len(obj) > list_cap:
                trimmed.append(f"…[{len(obj) - list_cap} item lain dipangkas]")
            return trimmed
        if isinstance(obj, dict):
            return {k: _trim(v, str_cap, list_cap) for k, v in obj.items()}
        return obj

    # Pangkas makin agresif sampai muat.
    for str_cap, list_cap in ((2000, 200), (800, 80), (300, 30), (120, 10)):
        candidate = _dump(_trim(result, str_cap, list_cap))
        if len(candidate) <= max_chars:
            return candidate
    # Cadangan terakhir: tetap JSON valid.
    return _dump(
        {"_truncated": True, "note": "Hasil terlalu besar untuk disimpan penuh."},
    )


def record_history(
    user_id: int, tool: str, title: str, input_preview: str, result: dict
) -> int | None:
    ensure_usage_schema()
    ensure_history_schema()
    with engine.begin() as c:
        row = c.execute(
            text(
                """
                INSERT INTO tool_history
                    (user_id, tool, title, input_preview, result, summary, filename)
                VALUES (:uid, :tool, :title, :prev, CAST(:res AS jsonb),
                        CAST(:sum AS jsonb), :fn)
                RETURNING id
                """
            ),
            {
                "uid": user_id,
                "tool": tool,
                "title": title[:200] if title else None,
                "prev": input_preview[:500] if input_preview else None,
                "res": _bounded_json(result),
                "sum": json.dumps(history_summary(result)),
                "fn": _source_filename(result),
            },
        ).first()
        c.execute(
            text(
                "INSERT INTO tool_usage (user_id, tool, title, history_id) "
                "VALUES (:uid, :tool, :title, :hid)"
            ),
            {
                "uid": user_id,
                "tool": tool,
                "title": title[:200] if title else None,
                "hid": int(row.id) if row else None,
            },
        )
    try:
        purge_expired_history()
    except Exception:  # noqa: BLE001, S110
        pass
    return int(row.id) if row else None


def save_tool_file(
    user_id: int,
    history_id: int | None,
    filename: str | None,
    mime: str | None,
    data: bytes,
    sha256: str | None = None,
) -> int | None:
    """Simpan berkas asli di VM (terkompresi). Kembalikan id baris."""
    ensure_file_schema()
    stored, comp = _pack_file_bytes(data, mime, filename)
    with engine.begin() as c:
        row = c.execute(
            text(
                """
                INSERT INTO tool_file
                    (user_id, history_id, filename, mime, byte_size, stored_size,
                     sha256, data, compression)
                VALUES (:uid, :hid, :fn, :mime, :sz, :ssz, :sha, :data, :comp)
                RETURNING id
                """
            ),
            {
                "uid": user_id,
                "hid": history_id,
                "fn": (filename or "")[:300] or None,
                "mime": (mime or "")[:120] or None,
                "sz": len(data),
                "ssz": len(stored),
                "sha": sha256,
                "data": stored,
                "comp": comp,
            },
        ).first()
    return int(row.id) if row else None


def get_tool_file_by_history(
    user_id: int, history_id: int, mime: str | None = None
) -> dict | None:
    """Ambil berkas untuk sebuah riwayat (hanya dalam masa retensi).

    ``mime`` opsional memfilter peran berkas — mis. membedakan PDF asli
    (``application/pdf``) dari laporan overlay yang di-cache
    (``application/x-icalora-ai-report``) saat keduanya disimpan pada satu
    riwayat.
    """
    ensure_file_schema()
    days = max(1, int(settings.history_retention_days))
    clause = ""
    params: dict = {"uid": user_id, "hid": history_id, "days": days}
    if mime is not None:
        clause = "AND mime = :mime "
        params["mime"] = mime
    with engine.connect() as c:
        r = c.execute(
            text(
                "SELECT filename, mime, byte_size, data, compression FROM tool_file "
                "WHERE user_id = :uid AND history_id = :hid " + clause
                + "AND created_at >= now() - make_interval(days => :days) "
                "ORDER BY id DESC LIMIT 1"
            ),
            params,
        ).first()
    if not r:
        return None
    raw = bytes(r.data) if r.data is not None else b""
    return {
        "filename": r.filename,
        "mime": r.mime,
        "byte_size": r.byte_size,
        "data": _unpack_file_bytes(raw, r.compression),
    }


def _expiry(created, purged_at, days: int) -> tuple[bool, str | None]:
    expires = (created + timedelta(days=days)) if created else None
    expired = purged_at is not None or (
        expires is not None and expires <= datetime.now(expires.tzinfo)
    )
    return expired, expires.isoformat() if expires else None


def list_history(user_id: int, tool: str | None = None, limit: int = 50) -> list[dict]:
    """Daftar riwayat — termasuk yang isinya sudah dihapus karena lewat masa simpan."""
    try:
        purge_expired_history()
    except Exception:  # noqa: BLE001, S110
        pass
    ensure_history_schema()
    days = max(1, int(settings.history_retention_days))
    q = (
        "SELECT id, tool, title, input_preview, created_at, summary, filename, purged_at "
        "FROM tool_history WHERE user_id = :uid"
    )
    params: dict = {"uid": user_id, "limit": limit}
    if tool:
        q += " AND tool = :tool"
        params["tool"] = tool
    q += " ORDER BY created_at DESC LIMIT :limit"
    with engine.connect() as c:
        rows = c.execute(text(q), params).all()
    out = []
    for r in rows:
        expired, expires_at = _expiry(r.created_at, r.purged_at, days)
        out.append(
            {
                "id": r.id,
                "tool": r.tool,
                "title": r.title,
                "input_preview": None if expired else r.input_preview,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "summary": r.summary or {},
                "filename": r.filename,
                "expired": expired,
                "expires_at": expires_at,
            }
        )
    return out


def get_history_item(
    user_id: int, item_id: int, *, include_expired: bool = False
) -> dict | None:
    """Detail riwayat. Yang lewat masa simpan hanya dikembalikan bila
    ``include_expired`` — tanpa isi (``result`` None), hanya ringkasannya."""
    ensure_history_schema()
    days = max(1, int(settings.history_retention_days))
    with engine.connect() as c:
        r = c.execute(
            text(
                "SELECT id, tool, title, input_preview, result, created_at, "
                "summary, filename, purged_at "
                "FROM tool_history WHERE user_id = :uid AND id = :id"
            ),
            {"uid": user_id, "id": item_id},
        ).first()
    if not r:
        return None
    created = r.created_at
    expired, expires_at = _expiry(created, r.purged_at, days)
    if expired and not include_expired:
        return None
    return {
        "id": r.id,
        "tool": r.tool,
        "title": r.title,
        "input_preview": None if expired else r.input_preview,
        "result": None if expired else r.result,
        "created_at": created.isoformat() if created else None,
        "expires_at": expires_at,
        "retention_days": days,
        "summary": r.summary or {},
        "filename": r.filename,
        "expired": expired,
        "file": None if expired else get_file_meta_by_history(user_id, item_id),
    }


def get_file_meta_by_history(user_id: int, history_id: int) -> dict | None:
    """Metadata berkas asli (tanpa blob data) untuk panel Informasi File."""
    ensure_file_schema()
    days = max(1, int(settings.history_retention_days))
    with engine.connect() as c:
        r = c.execute(
            text(
                "SELECT filename, mime, byte_size, sha256 FROM tool_file "
                "WHERE user_id = :uid AND history_id = :hid "
                "AND created_at >= now() - make_interval(days => :days) "
                "ORDER BY id DESC LIMIT 1"
            ),
            {"uid": user_id, "hid": history_id, "days": days},
        ).first()
    if not r:
        return None
    return {
        "filename": r.filename,
        "mime": r.mime,
        "byte_size": r.byte_size,
        "sha256": r.sha256,
    }


def delete_history_item(user_id: int, item_id: int) -> bool:
    ensure_file_schema()
    with engine.begin() as c:
        c.execute(
            text("DELETE FROM tool_file WHERE user_id = :uid AND history_id = :id"),
            {"uid": user_id, "id": item_id},
        )
        res = c.execute(
            text("DELETE FROM tool_history WHERE user_id = :uid AND id = :id"),
            {"uid": user_id, "id": item_id},
        )
    return res.rowcount > 0
