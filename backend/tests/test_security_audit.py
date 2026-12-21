"""Uji perbaikan audit: rate limit & 2FA login admin, fail-fast SESSION_SECRET, bot tanpa Docker."""

import base64
import pathlib
import time

import pytest
import yaml
from fastapi.testclient import TestClient

from app.api import auth as auth_api
from app.bot import telegram_bot as bot
from app.core.config import DEFAULT_SESSION_SECRET, get_settings, session_secret_problem
from app.main import app
from app.services import login_guard as guard

# RFC 6238 lampiran B: kunci ASCII "12345678901234567890" (SHA-1).
RFC_SECRET = base64.b32encode(b"12345678901234567890").decode()
SECRET = base64.b32encode(b"icalora-uji-2fa-0001").decode()
COMPOSE = (
    pathlib.Path(__file__).resolve().parents[2] / "deploy" / "docker" / "docker-compose.app.yml"
)

client = TestClient(app)


class _Req:
    def __init__(self, headers=None, host="203.0.113.9"):
        self.headers = headers or {}
        self.client = type("C", (), {"host": host})()


# ---------------- TOTP ----------------


def test_totp_matches_rfc6238_vectors():
    assert guard.totp_at(RFC_SECRET, 59 // 30) == "287082"
    assert guard.totp_at(RFC_SECRET, 1111111109 // 30) == "081804"
    assert guard.totp_at(RFC_SECRET, 2000000000 // 30) == "279037"


def test_verify_totp_drift_replay_and_format():
    now = 1_800_000_000
    code = guard.totp_at(SECRET, now // 30 - 1)
    assert guard.verify_totp(SECRET, code, now=now)  # 1 langkah lalu masih diterima
    assert not guard.verify_totp(SECRET, code, now=now)  # kode sama dipakai ulang -> ditolak
    assert not guard.verify_totp(SECRET, guard.totp_at(SECRET, now // 30 - 3), now=now)
    for bad in ("", "12345", "abcdef", "1234567"):
        assert not guard.verify_totp(SECRET, bad, now=now)


def test_invalid_totp_secret_raises_config_error():
    with pytest.raises(guard.TotpConfigError):
        guard.secret_bytes("bukan-base32!")
    with pytest.raises(guard.TotpConfigError):
        guard.secret_bytes("MFRGG")  # < 80 bit


# ---------------- IP & limiter ----------------


def test_client_ip_prefers_cloudflare_and_ignores_xff():
    assert (
        guard.client_ip(_Req({"cf-connecting-ip": "192.0.2.1", "x-forwarded-for": "198.51.100.2"}))
        == "192.0.2.1"
    )
    assert guard.client_ip(_Req({"x-forwarded-for": "198.51.100.2"})) == "203.0.113.9"


def test_failure_limiter_locks_and_resets():
    lim = guard.FailureLimiter(3, window=60)
    for _ in range(3):
        assert lim.retry_after("k") == 0
        lim.fail("k")
    assert lim.retry_after("k") > 0
    lim.reset("k")
    assert lim.retry_after("k") == 0


# ---------------- Endpoint login ----------------


@pytest.fixture
def fake_admin(monkeypatch):
    monkeypatch.setattr(auth_api.svc, "admin_configured", lambda: True)
    monkeypatch.setattr(auth_api.svc, "verify_admin_password", lambda p: p == "sandi-benar")
    monkeypatch.setattr(
        auth_api.svc, "upsert_admin_user", lambda: {"id": 1, "email": "admin@uji", "is_admin": True}
    )
    monkeypatch.setattr(get_settings(), "admin_totp_secret", "")


def test_admin_login_rate_limited_per_ip(fake_admin):
    for _ in range(10):
        assert client.post("/auth/admin-login", json={"password": "salah"}).status_code == 401
    r = client.post("/auth/admin-login", json={"password": "sandi-benar"})
    assert r.status_code == 429
    assert "Retry-After" in r.headers


def test_admin_login_spoofed_xff_does_not_bypass_limit(fake_admin):
    for i in range(10):
        r = client.post(
            "/auth/admin-login",
            json={"password": "salah"},
            headers={"X-Forwarded-For": f"198.51.100.{i}"},
        )
        assert r.status_code == 401
    r = client.post(
        "/auth/admin-login",
        json={"password": "salah"},
        headers={"X-Forwarded-For": "198.51.100.99"},
    )
    assert r.status_code == 429


def test_admin_login_requires_valid_totp_when_enabled(fake_admin, monkeypatch):
    monkeypatch.setattr(get_settings(), "admin_totp_secret", SECRET)
    assert client.post("/auth/admin-login", json={"password": "sandi-benar"}).status_code == 401
    assert client.post(
        "/auth/admin-login", json={"password": "sandi-benar", "otp": "000000"}
    ).status_code in (401,)
    code = guard.totp_at(SECRET, int(time.time() // 30))
    assert (
        client.post("/auth/admin-login", json={"password": "salah", "otp": code}).status_code == 401
    )
    r = client.post("/auth/admin-login", json={"password": "sandi-benar", "otp": code})
    assert r.status_code == 200, r.text
    assert "icalora_session" in r.cookies or get_settings().session_cookie in r.cookies
    # Kode yang sama tidak bisa dipakai ulang.
    assert (
        client.post("/auth/admin-login", json={"password": "sandi-benar", "otp": code}).status_code
        == 401
    )


def test_admin_login_fails_closed_on_bad_totp_secret(fake_admin, monkeypatch):
    monkeypatch.setattr(get_settings(), "admin_totp_secret", "bukan-base32!")
    r = client.post("/auth/admin-login", json={"password": "sandi-benar", "otp": "123456"})
    assert r.status_code == 503


def test_password_login_rate_limited_per_email(monkeypatch):
    monkeypatch.setattr(auth_api.svc, "verify_user_login", lambda email, pw, outcome=None: None)
    for _ in range(10):
        assert (
            client.post("/auth/login", json={"email": "Korban@uji.id", "password": "x"}).status_code
            == 401
        )
    assert (
        client.post("/auth/login", json={"email": "korban@uji.id ", "password": "x"}).status_code
        == 429
    )
    assert (
        client.post("/auth/login", json={"email": "lain@uji.id", "password": "x"}).status_code
        == 401
    )


# ---------------- Fail-fast SESSION_SECRET ----------------


def test_session_secret_problem():
    assert session_secret_problem(DEFAULT_SESSION_SECRET)
    assert session_secret_problem("")
    assert session_secret_problem("pendek")
    assert session_secret_problem("x" * 32) is None


def test_backend_refuses_to_start_with_default_secret(monkeypatch):
    monkeypatch.setattr(get_settings(), "session_secret", DEFAULT_SESSION_SECRET)
    with pytest.raises(RuntimeError):
        with TestClient(app):
            pass


def test_bot_refuses_to_start_with_default_secret(monkeypatch):
    monkeypatch.setattr(bot.settings, "session_secret", DEFAULT_SESSION_SECRET)
    with pytest.raises(SystemExit):
        bot.main()


# ---------------- Bot tanpa Docker ----------------


def test_bot_compose_has_no_docker_socket():
    services = yaml.safe_load(COMPOSE.read_text())["services"]
    for name, svc in services.items():
        mounts = " ".join(str(v) for v in svc.get("volumes", []))
        assert "docker.sock" not in mounts, name
    assert "group_add" not in services["bot"]


def test_restart_and_logs_are_disabled(monkeypatch):
    sent = []
    monkeypatch.setattr(bot, "_send", lambda chat_id, text: sent.append(text))
    bot._handle(1, "/restart rahasia backend")
    bot._handle(1, "/logs rahasia backend")
    assert len(sent) == 2
    assert all("dimatikan" in t for t in sent)
    assert not hasattr(bot, "_docker_api")


def test_services_status_uses_http(monkeypatch):
    monkeypatch.setattr(bot, "_probe", lambda url: (True, "HTTP 200"))
    monkeypatch.setattr(
        bot,
        "_get",
        lambda path: {
            "infra": {
                "services": {
                    "postgres": {"ok": True},
                    "redis": {"ok": True},
                    "s3": {"ok": False, "error": "mati"},
                }
            }
        },
    )
    out = bot._services_status()
    assert "backend" in out and "frontend" in out
    assert "storage: <code>mati</code>" in out
