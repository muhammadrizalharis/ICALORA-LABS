"""Cabut sesi per pengguna (audit LOW #25): klaim "sv" di token vs users.session_version."""

import base64
import collections
import contextlib
import datetime
import re
import time

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.api import auth as auth_api
from app.core.config import get_settings
from app.main import app
from app.services import admin as admin_svc
from app.services import auth as auth_svc
from app.services import login_guard as guard

COOKIE = get_settings().session_cookie
PW = "sandi-lama-123"
PW_HASH = auth_svc._hash_password(PW)
TOTP_SECRET = base64.b32encode(b"icalora-uji-sesi-001").decode()

_DEFAULTS = {
    "email": None, "name": "N", "picture": None, "token_balance": 0, "is_demo": False,
    "is_admin": False, "is_staff": False, "is_active": True, "session_version": 0,
    "password_hash": None, "admin_password_hash": None,
}


class _Result:
    def __init__(self, row=None):
        self._row = row

    def first(self):
        return self._row


class FakeUsersDB:
    """Tabel `users` mini di memori untuk SQL alur sesi (uji tanpa Postgres).

    Baris hasil hanya berisi kolom yang benar-benar di-SELECT/RETURNING, jadi query yang
    lupa mengambil session_version ikut ketahuan.
    """

    def __init__(self, *users):
        self.users = {u["id"]: {**_DEFAULTS, **u} for u in users}
        self.sql: list[str] = []
        self.audit: list = []
        self.revoked: dict[str, int] = {}  # tabel revoked_session: token_hash -> user_id
        self.setup_tokens: dict[str, dict] = {}  # tabel password_setup_token
        self.now = time.time()

    @contextlib.contextmanager
    def connect(self):
        yield self

    begin = connect

    @staticmethod
    def _row(user, cols):
        names = [c.strip().rsplit(" AS ", 1)[-1] for c in cols.split(",")]
        names = [n for n in names if n.isidentifier()]
        return collections.namedtuple("Row", names)(*(user[n] for n in names))

    def _find(self, where, params):
        conds = where.split(" AND NOT EXISTS ")
        if len(conds) == 2:
            assert conds[1] == "(SELECT 1 FROM revoked_session WHERE token_hash = :th)", where
            if params["th"] in self.revoked:
                return None
            where = conds[0]
        if " AND " in where and not where.startswith("lower("):
            first, rest = where.split(" AND ", 1)
            u = self._find(first, params)
            if u is None:
                return None
            for cond in rest.split(" AND "):
                if cond == "COALESCE(is_active, TRUE)":
                    if not u["is_active"]:
                        return None
                    continue
                col, param = (x.strip() for x in cond.split("=", 1))
                if u[col] != params[param.lstrip(":")]:
                    return None
            return u
        if where == "id = :id":
            return self.users.get(params["id"])
        if where == "email = :email":
            hits = [u for u in self.users.values() if u["email"] == params["email"]]
        elif where.startswith("lower(email) = lower(:email)"):
            want = params["email"].lower()
            hits = [u for u in self.users.values() if (u["email"] or "").lower() == want]
        else:
            raise AssertionError(f"WHERE tak terduga: {where}")
        return min(hits, key=lambda u: u["id"], default=None)

    def _setup_token_sql(self, sql, params):
        live = lambda t: t["used_at"] is None and t["expires_at"] > self.now  # noqa: E731
        if sql.startswith("DELETE FROM password_setup_token WHERE user_id = :uid OR"):
            self.setup_tokens = {
                h: t for h, t in self.setup_tokens.items() if t["user_id"] != params["uid"]
            }
            return _Result()
        if sql.startswith("DELETE FROM password_setup_token WHERE user_id = :uid AND"):
            self.setup_tokens = {
                h: t for h, t in self.setup_tokens.items()
                if not (t["user_id"] == params["uid"] and t["used_at"] is None)
            }
            return _Result()
        if sql.startswith("INSERT INTO password_setup_token"):
            exp = self.now + params["hours"] * 3600
            self.setup_tokens[params["h"]] = {
                "user_id": params["uid"], "created_by": params["by"], "expires_at": exp,
                "used_at": None,
            }
            row = collections.namedtuple("Row", "expires_at")(
                datetime.datetime.fromtimestamp(exp, datetime.timezone.utc)
            )
            return _Result(row)
        t = self.setup_tokens.get(params.get("th"))
        if sql.startswith("SELECT user_id FROM password_setup_token"):
            return _Result((t["user_id"],) if t and live(t) else None)
        if sql.startswith("UPDATE password_setup_token SET used_at = now()"):
            if not t or not live(t):
                return _Result()
            t["used_at"] = self.now
            return _Result((t["user_id"],))
        raise AssertionError(f"SQL token tak terduga: {sql}")

    def execute(self, stmt, params=None):
        sql = " ".join(str(stmt).split())
        params = params or {}
        self.sql.append(sql)
        if sql.startswith(
            ("ALTER TABLE users ADD COLUMN IF NOT EXISTS", "CREATE TABLE IF NOT EXISTS",
             "CREATE INDEX IF NOT EXISTS")
        ):
            return _Result()
        if sql == "DELETE FROM revoked_session WHERE expires_at < now()":
            return _Result()
        if sql.startswith("INSERT INTO revoked_session"):
            self.revoked.setdefault(params["h"], params["uid"])
            return _Result()
        if "password_setup_token" in sql:
            return self._setup_token_sql(sql, params)
        m = re.fullmatch(r"SELECT (.+?) FROM users WHERE (.+)", sql)
        if m:
            u = self._find(m.group(2), params)
            return _Result(self._row(u, m.group(1)) if u else None)
        m = re.fullmatch(r"UPDATE users SET (.+?) WHERE (.+?)(?: RETURNING (.+))?", sql)
        if m:
            u = self._find(m.group(2), params)
            if u is None:
                return _Result()
            for assign in m.group(1).split(","):
                col, expr = (s.strip() for s in assign.split("=", 1))
                if expr.startswith(":"):
                    u[col] = params[expr[1:]]
                elif expr == f"{col} + 1":
                    u[col] += 1
                elif expr in ("TRUE", "FALSE"):
                    u[col] = expr == "TRUE"
                elif expr == "NULL":
                    u[col] = None
            return _Result(self._row(u, m.group(3)) if m.group(3) else None)
        raise AssertionError(f"SQL tak terduga di uji: {sql}")


@pytest.fixture
def db(monkeypatch):
    return make_fake_db(monkeypatch)


def make_fake_db(monkeypatch):
    """FakeUsersDB baku + tambalan layanan auth/admin (dipakai ulang modul uji lain)."""
    fake = FakeUsersDB(
        {"id": 1, "email": get_settings().admin_email, "is_admin": True, "session_version": 3},
        {"id": 2, "email": "staf@uji.id", "is_staff": True},
        {"id": 3, "email": "mhs@uji.id", "password_hash": PW_HASH},
        {"id": 4, "email": "lain@uji.id"},
    )
    monkeypatch.setattr(auth_svc, "engine", fake)
    monkeypatch.setattr(auth_svc, "_user_schema_ready", True)
    monkeypatch.setattr(
        admin_svc, "get_admin_user", lambda i: dict(fake.users[i]) if i in fake.users else None
    )
    monkeypatch.setattr(
        admin_svc,
        "record_audit",
        lambda a, act, t=None, d=None: fake.audit.append((a["id"], act, t and t["id"])),
    )
    return fake


class _Req:
    def __init__(self, token=None):
        self.cookies = {COOKIE: token} if token else {}


def _call(method, path, token=None, **kw):
    """Satu perangkat = satu klien baru; cookie sesi dikirim eksplisit."""
    headers = {"cookie": f"{COOKIE}={token}"} if token else {}
    return getattr(TestClient(app), method)(path, headers=headers, **kw)


def _cookie(resp) -> str:
    """Token dari Set-Cookie. Nilai berisi '=' dikutip Starlette; browser mengirimnya balik
    apa adanya dan Starlette membuang kutipnya, jadi di sini dibuang juga."""
    return resp.cookies[COOKIE].strip('"')


def _status(token) -> int:
    try:
        auth_api.current_user(_Req(token))
    except HTTPException as exc:
        return exc.status_code
    return 200


def test_migration_adds_session_version_with_default_zero(monkeypatch):
    fake = FakeUsersDB()
    monkeypatch.setattr(auth_svc, "engine", fake)
    monkeypatch.setattr(auth_svc, "_user_schema_ready", False)
    auth_svc.ensure_user_schema()
    assert (
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS session_version INTEGER NOT NULL DEFAULT 0"
        in fake.sql
    )


def test_old_token_without_sv_claim_stays_valid_after_deploy(db):
    legacy = auth_svc._sign({"uid": 3, "exp": int(time.time()) + 3600})  # format pra-deploy
    assert auth_svc.session_claims(legacy) == (3, 0)
    assert auth_svc.verify_session_token(legacy) == 3
    assert auth_api.current_user(_Req(legacy))["id"] == 3
    assert auth_api.optional_user(_Req(legacy))["id"] == 3
    assert auth_svc.optional_user_from_request(_Req(legacy))["id"] == 3
    # Token lama juga ikut tercabut bila versi pengguna dinaikkan.
    assert auth_svc.revoke_user_sessions(3) == 1
    assert _status(legacy) == 401


def test_token_carries_version_and_any_other_version_is_rejected(db):
    tok = auth_svc.make_session_token(1, 3)
    assert auth_svc.session_claims(tok) == (1, 3)
    assert _status(tok) == 200
    for sv in (0, 2, 4):
        stale = auth_svc.make_session_token(1, sv)
        assert _status(stale) == 401
        assert auth_api.optional_user(_Req(stale)) is None
        assert auth_svc.optional_user_from_request(_Req(stale)) is None


def test_malformed_claims_are_rejected():
    exp = int(time.time()) + 60
    for payload in ({"exp": exp}, {"uid": "x", "exp": exp}, {"uid": 1, "exp": exp, "sv": "x"}):
        assert auth_svc.session_claims(auth_svc._sign(payload)) is None
    assert auth_svc.session_claims(auth_svc._sign({"uid": 1, "exp": 1, "sv": 0})) is None


def test_password_login_issues_token_with_current_version(db):
    db.users[3]["session_version"] = 2
    r = _call("post", "/auth/login", json={"email": "MHS@uji.id", "password": PW})
    assert r.status_code == 200, r.text
    tok = _cookie(r)
    assert auth_svc.session_claims(tok) == (3, 2)
    assert _status(tok) == 200
    # Cookie dikirim balik persis seperti browser (bisa berkutip) tetap diterima.
    assert _call("post", "/auth/logout-all", token=r.cookies[COOKIE]).status_code == 200
    assert _status(tok) == 401


def test_password_change_revokes_old_tokens(db):
    old = auth_svc.make_session_token(3, 0)
    other_device = auth_svc._sign({"uid": 3, "exp": int(time.time()) + 3600})
    r = _call("post", "/auth/reset-password", token=old)
    assert r.status_code == 200, r.text
    assert db.users[3]["session_version"] == 1
    assert db.users[3]["password_hash"] != PW_HASH
    for tok in (old, other_device):
        assert _status(tok) == 401
        assert auth_svc.optional_user_from_request(_Req(tok)) is None
    assert _call("post", "/auth/reset-password", token=old).status_code == 401
    # Perangkat yang mengganti sandi tetap login dengan cookie versi baru.
    fresh = _cookie(r)
    assert auth_svc.session_claims(fresh) == (3, 1)
    assert _status(fresh) == 200
    # Sandi baru bisa dipakai login dan menghasilkan token versi baru.
    new_pw = r.json()["password"]
    r2 = _call("post", "/auth/login", json={"email": "mhs@uji.id", "password": new_pw})
    assert r2.status_code == 200, r2.text
    assert auth_svc.session_claims(_cookie(r2)) == (3, 1)


def test_admin_password_reset_revokes_target_sessions_only(db):
    target = auth_svc.make_session_token(3, 0)
    admin = auth_svc.make_session_token(1, 3)
    r = _call("post", "/auth/admin/users/3/reset-password", token=admin)
    assert r.status_code == 200, r.text
    assert _status(target) == 401
    assert _status(admin) == 200
    assert "set-cookie" not in r.headers


def test_logout_all_devices(db):
    phone = auth_svc.make_session_token(4, 0)
    laptop = auth_svc._sign({"uid": 4, "exp": int(time.time()) + 3600})
    someone_else = auth_svc.make_session_token(3, 0)
    assert _call("post", "/auth/logout-all").status_code == 401
    r = _call("post", "/auth/logout-all", token=phone)
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True}
    assert "max-age=0" in r.headers["set-cookie"].lower()  # cookie perangkat ini dihapus
    assert db.users[4]["session_version"] == 1
    for tok in (phone, laptop):
        assert _status(tok) == 401
    assert _call("post", "/auth/logout-all", token=phone).status_code == 401
    assert _status(someone_else) == 200
    assert _status(auth_svc.make_session_token(4, 1)) == 200  # login ulang berlaku


def test_admin_revokes_all_sessions_of_a_user(db):
    target = auth_svc.make_session_token(3, 0)
    admin = auth_svc.make_session_token(1, 3)
    r = _call("post", "/auth/admin/users/3/revoke-sessions", token=admin)
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "user_id": 3}
    assert db.users[3]["session_version"] == 1
    assert _status(target) == 401
    assert _status(admin) == 200
    assert "set-cookie" not in r.headers
    assert db.audit == [(1, "user.revoke_sessions", 3)]
    assert _call("post", "/auth/admin/users/99/revoke-sessions", token=admin).status_code == 404


def test_revoke_sessions_is_super_admin_only(db):
    assert _call("post", "/auth/admin/users/3/revoke-sessions").status_code == 401
    for uid in (2, 4):  # admin biasa (staf) & pengguna biasa
        tok = auth_svc.make_session_token(uid, 0)
        assert _call("post", "/auth/admin/users/3/revoke-sessions", token=tok).status_code == 403
    assert db.users[3]["session_version"] == 0
    assert db.audit == []


def test_super_admin_totp_login_unaffected(db, monkeypatch):
    monkeypatch.setattr(auth_api.svc, "admin_configured", lambda: True)
    monkeypatch.setattr(auth_api.svc, "verify_admin_password", lambda p: p == "sandi-admin")
    monkeypatch.setattr(get_settings(), "admin_totp_secret", TOTP_SECRET)
    assert _call("post", "/auth/admin-login", json={"password": "sandi-admin"}).status_code == 401
    code = guard.totp_at(TOTP_SECRET, int(time.time() // 30))
    r = _call("post", "/auth/admin-login", json={"password": "sandi-admin", "otp": code})
    assert r.status_code == 200, r.text
    tok = _cookie(r)
    # upsert_admin_user (asli) membawa versi sesi tersimpan ke token.
    assert auth_svc.session_claims(tok) == (1, 3)
    admin = auth_api.require_admin(_Req(tok))
    assert admin["id"] == 1 and admin["role"] == "super"
    # Kode TOTP yang sama tetap tidak bisa dipakai ulang.
    again = _call("post", "/auth/admin-login", json={"password": "sandi-admin", "otp": code})
    assert again.status_code == 401
    # Ganti sandi admin: sesi lain dicabut, perangkat ini dapat cookie baru.
    r2 = _call(
        "post",
        "/auth/admin-password",
        token=tok,
        json={"current_password": "sandi-admin", "new_password": "sandi-admin-baru"},
    )
    assert r2.status_code == 200, r2.text
    assert _status(tok) == 401
    fresh = _cookie(r2)
    assert auth_svc.session_claims(fresh) == (1, 4)
    assert auth_api.require_admin(_Req(fresh))["id"] == 1
