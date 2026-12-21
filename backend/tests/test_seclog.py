"""Uji log keamanan terpadu (app/core/seclog.py): bentuk JSON, kepercayaan proxy, tanpa rahasia."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import stat

import pytest
from fastapi.testclient import TestClient

from app.api import auth as auth_api
from app.core import seclog
from app.core.config import get_settings
from app.main import app
from app.services import login_guard as guard
from tests.test_session_revoke import make_fake_db

settings = get_settings()
SECRET = "uji-rahasia-proxy-0123456789abcdef"
TOTP = base64.b32encode(b"icalora-uji-2fa-0001").decode()
REQUIRED = ("ts", "app", "event", "ip", "method", "path", "status", "dur_ms", "rid")
TS = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}\+08:00")
LOCAL = ("127.0.0.1", 41000)


@pytest.fixture
def logdir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "security_log_dir", str(tmp_path))
    seclog.reset_spoof_limiter()
    return tmp_path


def _lines(logdir) -> list[dict]:
    out: list[dict] = []
    for path in sorted(logdir.glob("icalora-*.jsonl")):
        for raw in path.read_text(encoding="utf-8").splitlines():
            assert len(raw.encode()) < 4096
            out.append(json.loads(raw))
    return out


def _raw(logdir) -> str:
    return "".join(p.read_text(encoding="utf-8") for p in logdir.glob("icalora-*.jsonl"))


def _proxy_headers(**extra: str) -> dict:
    return {
        "x-icalora-proxy-auth": SECRET,
        "x-icalora-client-ip": "198.51.100.23",
        "x-icalora-client-port": "51234",
        "x-icalora-via": "cloudflare",
        "x-icalora-peer": "127.0.0.1",
        "x-request-id": "0123456789abcdef",
        "x-icalora-did": "AbCdEfGhIjKlMnOpQrStUv",
        "x-icalora-fp": "fedcba9876543210",
        "x-icalora-ref": "https://icalora.contoh.id/login",
        "x-icalora-country": "ID",
        **extra,
    }


# ------------------------------------------------------------------ bentuk & berkas


def test_line_shape_file_name_mode_and_request_id(logdir):
    r = TestClient(app).get("/", headers={"user-agent": "UjiUA/1.0"})
    assert r.status_code == 200
    (line,) = _lines(logdir)
    for key in REQUIRED:
        assert key in line, key
    assert line["app"] == "icalora" and line["event"] == "API_CALL"
    assert TS.fullmatch(line["ts"])
    assert re.fullmatch(r"[0-9a-f]{16}", line["rid"]) and r.headers["x-request-id"] == line["rid"]
    assert isinstance(line["status"], int) and isinstance(line["dur_ms"], int)
    assert line["ua"] == "UjiUA/1.0" and re.fullmatch(r"[0-9a-f]{16}", line["fp"])
    assert None not in line.values()
    (path,) = list(logdir.glob("icalora-*.jsonl"))
    assert path.name == f"icalora-{line['ts'][:10]}.jsonl"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o640


def test_query_string_and_secrets_never_logged(logdir, monkeypatch):
    make_fake_db(monkeypatch)
    TestClient(app).post(
        "/auth/login?token=TOKEN-QUERY-RAHASIA&x=1",
        json={"email": "tidak-ada@uji.id", "password": "SandiRahasia-123"},
        headers={
            "authorization": "Bearer BEARER-RAHASIA",
            "cookie": "__Host-icalora_session=SESI-RAHASIA; other=COOKIE-RAHASIA",
            "x-api-key": "APIKEY-RAHASIA",
        },
    )
    raw = _raw(logdir)
    for secret in (
        "TOKEN-QUERY",
        "SandiRahasia",
        "BEARER-RAHASIA",
        "SESI-RAHASIA",
        "COOKIE-RAHASIA",
        "APIKEY-RAHASIA",
        "?",
    ):
        assert secret not in raw, secret
    (line,) = _lines(logdir)
    assert line["path"] == "/auth/login"


def test_static_health_and_polling_skipped_unless_error(logdir, monkeypatch):
    c = TestClient(app)
    c.get("/health")
    assert _lines(logdir) == []
    assert seclog.is_polling("GET", "/api/backend/tools/job/abc")
    assert seclog.is_polling("GET", "/tools/jobs/active")
    assert not seclog.is_polling("POST", "/tools/jobs/active")
    assert seclog.is_static("/_next/static/x.js") and seclog.is_static("/favicon.ico")
    c.get("/tools/job/tidak-ada")  # 401 (belum login) -> tetap dicatat
    (line,) = _lines(logdir)
    assert line["event"] == "ACCESS_DENIED" and line["status"] == 401


# ------------------------------------------------------------------ kepercayaan IP


def test_trusted_frontend_proxy_headers_are_used(logdir, monkeypatch):
    monkeypatch.setattr(settings, "icalora_proxy_secret", SECRET)
    r = TestClient(app, client=LOCAL).get("/", headers=_proxy_headers())
    (line,) = _lines(logdir)
    assert line["ip"] == "198.51.100.23" and line["port"] == 51234
    assert line["via"] == "cloudflare" and line["peer"] == "127.0.0.1"
    assert line["rid"] == "0123456789abcdef" == r.headers["x-request-id"]
    assert line["did"] == "AbCdEfGhIjKlMnOpQrStUv" and line["fp"] == "fedcba9876543210"
    assert line["ref"] == "https://icalora.contoh.id/login" and line["country"] == "ID"
    assert line["path"] == "/api/backend/"


@pytest.mark.parametrize(
    ("client", "auth"),
    [(LOCAL, "salah-rahasia-0123456789"), (("203.0.113.50", 5555), SECRET), (LOCAL, None)],
)
def test_spoofed_forwarding_headers_from_untrusted_peer_are_ignored(
    logdir, monkeypatch, client, auth
):
    monkeypatch.setattr(settings, "icalora_proxy_secret", SECRET)
    headers = _proxy_headers(**{"cf-connecting-ip": "192.0.2.77"})
    if auth is None:
        headers.pop("x-icalora-proxy-auth")
    else:
        headers["x-icalora-proxy-auth"] = auth
    r = TestClient(app, client=client).get("/", headers=headers)
    line, spoof = _lines(logdir)
    assert line["ip"] == client[0] and line["port"] == client[1]
    assert line["rid"] != "0123456789abcdef" and r.headers["x-request-id"] == line["rid"]
    assert "did" not in line and line["fp"] != "fedcba9876543210" and "country" not in line
    assert line["path"] == "/"
    # Akses langsung ke backend dengan header IP palsu: SPOOF_ATTEMPT dengan IP peer asli.
    assert spoof["event"] == "SPOOF_ATTEMPT" and spoof["risk"] == "HIGH"
    assert spoof["ip"] == client[0] and spoof["rid"] == line["rid"]
    assert spoof["reason"] == (
        "proxy_auth_missing"
        if auth is None
        else ("proxy_auth_invalid" if client == LOCAL else "proxy_peer_untrusted")
    )
    assert spoof["detail"] == "header: cf-connecting-ip, x-icalora-client-ip"
    assert "192.0.2.77" not in _raw(logdir) and SECRET not in _raw(logdir)


def test_spoof_attempt_rate_limited_and_not_logged_without_claims(logdir, monkeypatch):
    monkeypatch.setattr(settings, "icalora_proxy_secret", SECRET)
    c = TestClient(app, client=LOCAL)
    fake = {"cf-connecting-ip": "203.0.113.77"}
    c.get("/", headers=fake)
    c.get("/", headers=fake)
    c.get("/", headers={"user-agent": "lokal"})
    c.get("/", headers=_proxy_headers(**fake))
    events = [line["event"] for line in _lines(logdir)]
    assert events.count("SPOOF_ATTEMPT") == 1
    assert "203.0.113.77" not in _raw(logdir)
    # Tanpa rahasia proxy: perilaku lama, tanpa SPOOF_ATTEMPT.
    monkeypatch.setattr(settings, "icalora_proxy_secret", "")
    seclog.reset_spoof_limiter()
    c.get("/", headers=fake)
    assert [line["event"] for line in _lines(logdir)].count("SPOOF_ATTEMPT") == 1


def test_login_guard_ignores_spoofed_ip_on_direct_backend_access(logdir, monkeypatch):
    make_fake_db(monkeypatch)
    monkeypatch.setattr(settings, "icalora_proxy_secret", SECRET)
    seen: list[str] = []
    real = guard.client_ip
    monkeypatch.setattr(guard, "client_ip", lambda request: seen.append(real(request)) or seen[-1])
    TestClient(app, client=LOCAL).post(
        "/auth/login",
        json={"email": "tidak-ada@uji.id", "password": "SandiSalah-123"},
        headers={"cf-connecting-ip": "203.0.113.77"},
    )
    assert seen and set(seen) == {"127.0.0.1"}
    lines = _lines(logdir)
    assert {line["ip"] for line in lines} == {"127.0.0.1"}
    assert "SPOOF_ATTEMPT" in [line["event"] for line in lines]


def test_login_guard_uses_same_trust_rules(monkeypatch):
    monkeypatch.setattr(settings, "icalora_proxy_secret", SECRET)

    class Req:
        def __init__(self, headers, host):
            self.headers = headers
            self.client = type("C", (), {"host": host, "port": 1})()

    spoof = {"cf-connecting-ip": "192.0.2.1", "x-icalora-client-ip": "192.0.2.2"}
    assert guard.client_ip(Req(spoof, "127.0.0.1")) == "127.0.0.1"
    assert guard.client_ip(Req({**spoof, "x-icalora-proxy-auth": SECRET}, "127.0.0.1")) == (
        "192.0.2.2"
    )
    # Tanpa rahasia: perilaku lama (CF-Connecting-IP), X-Forwarded-For tetap diabaikan.
    monkeypatch.setattr(settings, "icalora_proxy_secret", "")
    assert guard.client_ip(Req(spoof, "127.0.0.1")) == "192.0.2.1"
    assert guard.client_ip(Req({"x-forwarded-for": "192.0.2.9"}, "127.0.0.1")) == "127.0.0.1"


def test_device_cookie_and_fingerprint(logdir):
    headers = {
        "user-agent": "UA",
        "accept-language": "id-ID",
        "accept-encoding": "gzip",
        "sec-ch-ua": '"Chromium";v="140"',
        "sec-ch-ua-platform": '"Linux"',
        "sec-ch-ua-mobile": "?0",
        "cookie": "__Host-did=AbCdEfGhIjKlMnOpQrStUv",
        "x-device-fp": "0011223344556677",
    }
    TestClient(app, client=LOCAL).get("/", headers=headers)
    TestClient(app, client=LOCAL).get(
        "/", headers={"cookie": "__Host-did=pendek", "x-device-fp": "BUKAN-HEX"}
    )
    first, second = _lines(logdir)
    raw = 'UA|id-ID|gzip|"Chromium";v="140"|"Linux"|?0'
    assert first["fp"] == hashlib.sha256(raw.encode()).hexdigest()[:16]
    assert first["did"] == "AbCdEfGhIjKlMnOpQrStUv" and first["fpjs"] == "0011223344556677"
    assert first["via"] == "local" and first["ip"] == "127.0.0.1" and first["port"] == 41000
    assert "did" not in second and "fpjs" not in second


# ------------------------------------------------------------------ peristiwa


def test_failed_login_unknown_user_is_logged_without_password(logdir, monkeypatch):
    make_fake_db(monkeypatch)
    c = TestClient(app, client=LOCAL)
    r = c.post("/auth/login", json={"email": "Bukan.Akun@uji.id", "password": "Rahasia-Uji-1"})
    assert r.status_code == 401
    (line,) = _lines(logdir)
    assert line["event"] == "FAILED_LOGIN" and line["reason"] == "unknown_user"
    assert line["tried"] == "Bukan.Akun@uji.id" and line["attempt"] == 1
    assert line["risk"] == "LOW" and line["status"] == 401
    assert "Rahasia-Uji-1" not in _raw(logdir)
    # Kata sandi yang salah ketik di kolom email tidak pernah tercatat.
    c.post("/auth/login", json={"email": "SandiTanpaAt123", "password": "x"})
    assert _lines(logdir)[-1]["tried"] == "(tidak valid)"
    assert "SandiTanpaAt123" not in _raw(logdir)


def test_login_success_and_account_lock(logdir, monkeypatch):
    from tests.test_session_revoke import PW

    make_fake_db(monkeypatch)
    c = TestClient(app, client=LOCAL)
    assert c.post("/auth/login", json={"email": "mhs@uji.id", "password": PW}).status_code == 200
    ok = _lines(logdir)[-1]
    assert ok["event"] == "LOGIN_SUCCESS" and ok["user"] == "mhs@uji.id" and ok["uid"] == 3
    assert "tried" not in ok
    for _ in range(guard.LOGIN_PER_EMAIL.limit):
        c.post("/auth/login", json={"email": "mhs@uji.id", "password": "salah-salah"})
    events = [ln["event"] for ln in _lines(logdir)]
    assert events.count("FAILED_LOGIN") == guard.LOGIN_PER_EMAIL.limit
    assert events[-1] == "ACCOUNT_LOCKED"
    last_fail = [ln for ln in _lines(logdir) if ln["event"] == "FAILED_LOGIN"][-1]
    assert last_fail["reason"] == "bad_password" and last_fail["risk"] == "HIGH"
    c.post("/auth/login", json={"email": "mhs@uji.id", "password": PW})
    limited = _lines(logdir)[-1]
    assert limited["event"] == "RATE_LIMITED" and limited["status"] == 429
    assert limited["tried"] == "mhs@uji.id"


@pytest.fixture
def fake_admin(monkeypatch):
    monkeypatch.setattr(auth_api.svc, "admin_configured", lambda: True)
    monkeypatch.setattr(auth_api.svc, "verify_admin_password", lambda p: p == "sandi-benar")
    monkeypatch.setattr(
        auth_api.svc,
        "upsert_admin_user",
        lambda: {"id": 1, "email": "admin@uji", "is_admin": True, "session_version": 0},
    )
    monkeypatch.setattr(settings, "admin_totp_secret", TOTP)


def test_superadmin_password_mfa_events(logdir, fake_admin):
    c = TestClient(app, client=LOCAL)
    c.post("/auth/admin-login", json={"password": "salah", "otp": "123456"})
    c.post("/auth/admin-login", json={"password": "sandi-benar", "otp": "000000"})
    code = guard.totp_at(TOTP, int(__import__("time").time()) // 30)
    r = c.post("/auth/admin-login", json={"password": "sandi-benar", "otp": code})
    assert r.status_code == 200
    c.post("/auth/admin-login", json={"password": "sandi-benar", "otp": code})  # replay
    lines = _lines(logdir)
    assert [ln["event"] for ln in lines] == [
        "FAILED_LOGIN",
        "MFA_FAILED",
        "LOGIN_SUCCESS",
        "MFA_SUCCESS",
        "MFA_FAILED",
    ]
    assert lines[0]["detail"] == "superadmin" and lines[0]["reason"] == "bad_password"
    assert lines[1]["reason"] == "mfa_invalid" and lines[1]["risk"] == "MEDIUM"
    assert lines[2]["user"] == "admin@uji" and lines[2]["role"] == "super"
    assert lines[2]["rid"] == lines[3]["rid"]
    assert lines[4]["reason"] == "mfa_replay"
    raw = _raw(logdir)
    assert "sandi-benar" not in raw and code not in raw


def test_csrf_scanner_and_not_found(logdir):
    c = TestClient(app, client=LOCAL)
    c.post("/auth/logout", headers={"origin": "https://jahat.contoh"})
    c.get("/.env")
    c.get("/wp-login.php")
    c.get("/tidak-ada")
    csrf, env, wp, nf = _lines(logdir)
    assert csrf["event"] == "CSRF_REJECTED" and csrf["reason"] == "csrf_origin"
    assert csrf["detail"] == "origin=https://jahat.contoh" and csrf["risk"] == "MEDIUM"
    assert env["event"] == wp["event"] == "SCANNER" and env["risk"] == "HIGH"
    assert env["reason"] == "scanner_path"
    assert nf["event"] == "NOT_FOUND"


def test_admin_action_from_audit_and_classify_helpers(logdir):
    ctx = seclog._start(
        {
            "type": "http",
            "method": "PATCH",
            "path": "/auth/admin/users/7",
            "raw_path": b"/auth/admin/users/7",
            "headers": [],
            "client": LOCAL,
        }
    )
    token = seclog._CTX.set(ctx)
    try:
        seclog.note_user({"id": 1, "email": "admin@uji", "is_admin": True})
        seclog.admin_action(
            {"id": 1, "is_admin": True},
            "user.role",
            {"id": 7},
            {"from": False, "to": True, "name": "Nama Rahasia"},
        )
        seclog.admin_action({"id": 9, "role": "user"}, "user.password_set_via_link", {"id": 9})
    finally:
        seclog._CTX.reset(token)
    seclog._finish(ctx, 200)
    (line,) = _lines(logdir)
    assert line["event"] == "ADMIN_ACTION" and line["risk"] == "MEDIUM"
    assert line["detail"] == "user.role target_uid=7 from=False to=True"
    assert line["user"] == "admin@uji" and line["role"] == "super"
    assert seclog.classify("POST", "/tools/x", 413, upload=True) == (
        "UPLOAD",
        {"detail": "ditolak", "reason": "too_large"},
    )
    assert seclog.classify("POST", "/tools/x", 200, upload=True)[0] == "UPLOAD"
    assert seclog.classify("POST", "/api/backend/auth/login", 422)[0] == "BAD_REQUEST"
    assert seclog.classify("GET", "/x/../../etc/passwd", 404)[0] == "SCANNER"
    assert seclog.clean_ref("https://u:p@Contoh.ID:8443/a/b?token=x#f") == (
        "https://contoh.id:8443/a/b"
    )
    assert seclog.login_risk(4) == "LOW" and seclog.login_risk(5) == "MEDIUM"
