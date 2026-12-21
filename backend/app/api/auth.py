"""Endpoint autentikasi, sesi, profil, dan riwayat (history) pengguna."""

from __future__ import annotations

import logging
import secrets
import urllib.parse
from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import APIRouter, Cookie, Depends, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from app.core import seclog
from app.core.config import get_settings
from app.services import admin as admin_svc
from app.services import auth as svc
from app.services import billing as billing_svc
from app.services import email as email_svc
from app.services import login_guard as guard
from app.services import notify

settings = get_settings()
router = APIRouter(prefix="/auth", tags=["auth"])
logger = logging.getLogger("icalora.auth")


class AdminLoginIn(BaseModel):
    password: str
    otp: str = ""


class AdminPasswordIn(BaseModel):
    current_password: str
    new_password: str


class PasswordLoginIn(BaseModel):
    email: str
    password: str


class SetPasswordIn(BaseModel):
    token: str = Field(min_length=20, max_length=200)
    new_password: str = Field(max_length=256)


class AdminUserPatchIn(BaseModel):
    token_balance: int | None = None
    is_staff: bool | None = None  # peran "Admin" (admin biasa); hanya Super Admin yang bisa
    is_active: bool | None = None
    name: str | None = None


class AdminTokenIn(BaseModel):
    add: int | None = Field(default=None, ge=1)  # tambah saldo (admin biasa & super)
    set: int | None = Field(default=None, ge=0)  # tetapkan saldo (hanya super)
    # ID transaksi DANA/bank; bonus referral hanya cair untuk top-up berreferensi.
    payment_ref: str | None = Field(default=None, max_length=120)


class AdminSettingsIn(BaseModel):
    maintenance_mode: bool | None = None
    registration_open: bool | None = None
    default_token_grant: int | None = None
    feature_flags: dict[str, bool] | None = None
    rate_limit_enabled: bool | None = None
    rate_limit_per_min: int | None = None
    token_enforcement: bool | None = None
    default_tool_cost: int | None = None
    tool_costs: dict[str, int] | None = None
    payment_info: dict[str, Any] | None = None
    packages: dict[str, Any] | None = None


class AdminSubscriptionIn(BaseModel):
    days: int | None = Field(default=None, ge=1, le=366)  # kosong = durasi paket
    cancel: bool = False
    # Wajib untuk admin biasa; bonus referral hanya cair bila diisi.
    payment_ref: str | None = Field(default=None, max_length=120)


# Admin biasa hanya boleh memperpanjang langganan yang sisa masanya <= ini (anti menumpuk).
STAFF_RENEW_WINDOW_DAYS = 7
# Pengaturan yang mengubah uang/tujuan bayar: selalu diaudit DAN dikabarkan ke pemilik.
_SENSITIVE_SETTINGS = ("payment_info", "packages", "tool_costs", "default_tool_cost",
                       "token_enforcement", "default_token_grant")
MIN_USER_PASSWORD_LEN = 10

GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"  # noqa: S105
GOOGLE_USERINFO = "https://openidconnect.googleapis.com/v1/userinfo"


def _set_session(resp: Response, user_id: int, session_version: int = 0) -> None:
    """Pasang cookie sesi; `session_version` = users.session_version saat ini (klaim "sv").

    Secure/"__Host-" mengikuti SESSION_COOKIE_SECURE; cookie nama lama (tanpa prefiks)
    dihapus agar tidak ada salinan sesi tanpa Secure yang tertinggal di browser.
    """
    name = settings.session_cookie_name
    resp.set_cookie(
        key=name,
        value=svc.make_session_token(user_id, session_version),
        max_age=settings.session_ttl_days * 86400,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        path="/",
    )
    if name != settings.session_cookie:
        resp.delete_cookie(settings.session_cookie, path="/", samesite="lax")


def _clear_session(resp: Response) -> None:
    """Hapus cookie sesi (nama utama & nama lama) di browser ini."""
    for name in svc.session_cookie_names():
        resp.delete_cookie(
            name, path="/", secure=name.startswith("__Host-") or settings.cookie_secure,
            httponly=True, samesite="lax",
        )


def _oauth_state_cookie() -> str:
    return settings.cookie_name("oauth_state")


def current_user(request: Request) -> dict:
    token = svc.session_token_from_request(request)
    claims = svc.session_claims(token)
    if not claims:
        raise HTTPException(status_code=401, detail="Belum login.")
    uid, sv = claims
    # None juga bila sesi sudah dicabut (versi sesi beda) atau token ini sudah di-logout.
    user = svc.get_user(uid, session_version=sv, token=token)
    if not user:
        raise HTTPException(status_code=401, detail="Sesi tidak valid.")
    seclog.note_user(user)
    if not user.get("is_active", True) and not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="Akun Anda dinonaktifkan.")
    return user


def optional_user(request: Request) -> dict | None:
    user = svc.session_user(svc.session_token_from_request(request))
    seclog.note_user(user)
    if user and not user.get("is_active", True) and not user.get("is_admin"):
        return None
    return user


def require_admin(request: Request) -> dict:
    user = current_user(request)
    if not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="Hanya Super Admin.")
    return user


def require_staff(request: Request) -> dict:
    """Super Admin ATAU admin biasa (is_staff, akun aktif)."""
    user = current_user(request)
    if user.get("is_admin"):
        return user
    if user.get("is_staff") and user.get("is_active", True):
        return user
    raise HTTPException(status_code=403, detail="Hanya admin.")


@router.get("/me")
def me(request: Request) -> dict:
    user = optional_user(request)
    return {
        "authenticated": user is not None,
        "user": user,
        "google_enabled": bool(settings.google_client_id and settings.google_client_secret),
        "admin_enabled": svc.admin_configured(),
        "admin_totp_required": guard.admin_totp_enabled(),
        "password_login_enabled": True,
        "email_enabled": email_svc.smtp_configured(),
        "history_retention_days": settings.history_retention_days,
        "maintenance_mode": admin_svc.is_maintenance(),
        "registration_open": admin_svc.is_registration_open(),
        "token_enforcement": admin_svc.token_enforcement_enabled(),
        "default_tool_cost": admin_svc.tool_cost(""),
        "tool_costs": admin_svc.public_tool_costs(),
        "payment_info": admin_svc.payment_info(),
        "packages": billing_svc.packages(),
        "billing": billing_svc.user_billing(int(user["id"])) if user else None,
    }


@router.post("/login")
def password_login(body: PasswordLoginIn, request: Request, response: Response) -> dict:
    """Login email + kata sandi (alternatif Google). Kegagalan dibatasi per IP & per email."""
    ip = guard.client_ip(request)
    email_key = body.email.strip().lower()
    tried = seclog.tried_value(body.email, email=True)
    seclog.set_fields(tried=tried, detail="login email")
    guard.check((guard.LOGIN_PER_IP, ip), (guard.LOGIN_PER_EMAIL, email_key))
    outcome: dict = {}
    user = svc.verify_user_login(body.email.strip(), body.password, outcome)
    if not user:
        guard.LOGIN_PER_IP.fail(ip)
        guard.LOGIN_PER_EMAIL.fail(email_key)
        attempt = max(guard.LOGIN_PER_IP.count(ip), guard.LOGIN_PER_EMAIL.count(email_key))
        reason = outcome.get("reason", "bad_password")
        if reason == "account_disabled":
            seclog.event("ACCOUNT_DISABLED_LOGIN", reason=reason, attempt=attempt, risk="HIGH")
        else:
            seclog.event(
                "FAILED_LOGIN", reason=reason, attempt=attempt, risk=seclog.login_risk(attempt)
            )
        if guard.LOGIN_PER_EMAIL.count(email_key) == guard.LOGIN_PER_EMAIL.limit:
            seclog.extra(
                "ACCOUNT_LOCKED", tried=tried, reason="too_many_failures", risk="HIGH",
                detail="login email dikunci 15 menit",
            )
        raise HTTPException(status_code=401, detail="Email atau kata sandi salah.")
    guard.LOGIN_PER_EMAIL.reset(email_key)
    _set_session(response, user["id"], user.get("session_version", 0))
    seclog.note_user(user)
    seclog.event("LOGIN_SUCCESS")
    return {"ok": True, "user": user}


@router.post("/reset-password")
async def reset_password(request: Request, response: Response) -> dict:
    """Buat kata sandi baru untuk pengguna aktif: tampil SEKALI di layar perangkat ini.

    Kata sandi TIDAK dikirim lewat email (salinannya akan tersimpan di folder Terkirim);
    email hanya berisi pemberitahuan. Semua sesi lama pengguna dicabut; perangkat ini tetap
    login dengan cookie baru."""
    user = current_user(request)
    new_pw = svc.generate_password(16)
    sv = svc.set_user_password(user["id"], new_pw)
    if sv is not None:
        _set_session(response, user["id"], sv)
    seclog.event("PASSWORD_CHANGED", detail="sandi baru dibuat sendiri; sesi lain dicabut")
    emailed = False
    email_error: str | None = None
    to = user.get("email")
    if to and email_svc.smtp_configured():
        try:
            await run_in_threadpool(email_svc.send_password_changed_notice, to, user.get("name"))
            emailed = True
        except Exception as exc:  # noqa: BLE001
            logger.warning("Email pemberitahuan sandi gagal (%s).", type(exc).__name__)
            email_error = "Pemberitahuan email gagal dikirim."
    elif not email_svc.smtp_configured():
        email_error = "Email server belum dikonfigurasi."
    elif not to:
        email_error = "Akun tidak memiliki alamat email."
    return {
        "ok": True,
        "password": new_pw,
        "email": to,
        "emailed": emailed,
        "email_error": email_error,
        "password_emailed": False,
    }


@router.post("/set-password")
def set_password_with_link(body: SetPasswordIn, request: Request) -> dict:
    """Atur kata sandi lewat tautan sekali pakai dari Super Admin (tanpa login).

    Dibatasi per IP seperti login; token salah/kedaluwarsa/terpakai ditolak dengan pesan sama.
    Semua sesi pengguna dicabut; pengguna lalu masuk dengan email + kata sandi barunya."""
    ip = guard.client_ip(request)
    guard.check((guard.LOGIN_PER_IP, ip))
    new_pw = body.new_password or ""
    if len(new_pw) < MIN_USER_PASSWORD_LEN or not new_pw.strip():
        raise HTTPException(
            status_code=422,
            detail=f"Kata sandi baru minimal {MIN_USER_PASSWORD_LEN} karakter.",
        )
    uid = svc.consume_password_setup_token(body.token.strip(), new_pw)
    if uid is None:
        guard.LOGIN_PER_IP.fail(ip)
        seclog.set_fields(reason="invalid_token", attempt=guard.LOGIN_PER_IP.count(ip))
        raise HTTPException(
            status_code=400,
            detail=(
                "Tautan tidak valid, sudah dipakai, atau kedaluwarsa. "
                "Minta tautan baru ke admin."
            ),
        )
    target = admin_svc.get_admin_user(uid)
    seclog.note_user(target or {"id": uid})
    seclog.event("PASSWORD_RESET_USED", detail="tautan atur-sandi sekali pakai")
    if target:
        admin_svc.record_audit(target, "user.password_set_via_link", target)
    return {"ok": True}


@router.post("/admin-login")
def admin_login(body: AdminLoginIn, request: Request, response: Response) -> dict:
    """Login super admin: kata sandi privat (+ kode TOTP bila ADMIN_TOTP_SECRET diisi).
    Kegagalan dibatasi per IP dan gabungan semua IP."""
    if not svc.admin_configured():
        raise HTTPException(status_code=503, detail="Super admin belum dikonfigurasi.")
    ip = guard.client_ip(request)
    seclog.set_fields(detail="superadmin")
    guard.check((guard.ADMIN_PER_IP, ip), (guard.ADMIN_ALL, "admin"))
    totp = guard.admin_totp_enabled()
    ok = svc.verify_admin_password(body.password)
    mfa = None
    if ok and totp:
        mfa = guard.admin_otp_status(body.otp)
        ok = mfa == "ok"
    if not ok:
        guard.ADMIN_PER_IP.fail(ip)
        guard.ADMIN_ALL.fail("admin")
        attempt = guard.ADMIN_PER_IP.count(ip)
        if mfa is not None:
            # Sandi BENAR tetapi kode 2FA salah: tanda sandi Super Admin mungkin bocor.
            seclog.event(
                "MFA_FAILED", reason="mfa_replay" if mfa == "replay" else "mfa_invalid",
                attempt=attempt, risk="HIGH" if attempt >= 3 else "MEDIUM",
                detail="superadmin: sandi benar, kode 2FA salah",
            )
        else:
            seclog.event(
                "FAILED_LOGIN", reason="bad_password", attempt=attempt,
                risk=seclog.login_risk(attempt), detail="superadmin",
            )
        if guard.ADMIN_ALL.count("admin") == guard.ADMIN_ALL.limit:
            seclog.extra(
                "ACCOUNT_LOCKED", reason="too_many_failures", risk="HIGH",
                detail="login superadmin dikunci 15 menit (semua IP)",
            )
        detail = "Kata sandi atau kode 2FA salah." if totp else "Kata sandi admin salah."
        raise HTTPException(status_code=401, detail=detail)
    guard.ADMIN_PER_IP.reset(ip)
    user = svc.upsert_admin_user()
    _set_session(response, user["id"], user.get("session_version", 0))
    seclog.note_user({**user, "role": "super"})
    if totp:
        seclog.extra("MFA_SUCCESS", detail="superadmin TOTP")
    seclog.event("LOGIN_SUCCESS", detail="superadmin" + (" + 2FA" if totp else ""))
    return {"ok": True, "user": user}


@router.post("/admin-password")
def admin_password(body: AdminPasswordIn, request: Request, response: Response) -> dict:
    """Ubah kata sandi super admin (butuh sesi admin + kata sandi lama).

    Sesi admin di perangkat lain dicabut; perangkat ini tetap login dengan cookie baru."""
    user = current_user(request)
    if not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="Hanya super admin.")
    if not svc.verify_admin_password(body.current_password):
        seclog.event(
            "FAILED_LOGIN", reason="bad_password", risk="MEDIUM",
            detail="superadmin: sandi lama salah saat ubah sandi",
        )
        raise HTTPException(status_code=401, detail="Kata sandi lama salah.")
    new_pw = (body.new_password or "").strip()
    if len(new_pw) < 8:
        raise HTTPException(status_code=422, detail="Kata sandi baru minimal 8 karakter.")
    svc.set_admin_password(new_pw)
    fresh = svc.get_user(user["id"])
    if fresh:
        _set_session(response, user["id"], fresh["session_version"])
    seclog.event("PASSWORD_CHANGED", detail="superadmin; sesi lain dicabut")
    return {"ok": True}


@router.post("/logout")
def logout(request: Request, response: Response) -> dict:
    """Logout perangkat ini: token yang dikirim dicabut di server (bukan hanya cookie dihapus),
    jadi salinan cookie yang tercuri ikut tidak berlaku. Sesi di perangkat lain tetap."""
    token = svc.session_token_from_request(request)
    claims = svc.session_claims(token)
    seclog.event("LOGOUT", uid=claims[0] if claims else None)
    svc.revoke_session_token(token)
    _clear_session(response)
    return {"ok": True}


@router.post("/logout-all")
def logout_all(request: Request, response: Response) -> dict:
    """Logout semua perangkat: cabut semua sesi pengguna ini, termasuk perangkat ini."""
    user = current_user(request)
    svc.revoke_user_sessions(user["id"])
    _clear_session(response)
    seclog.event("SESSION_REVOKED", detail="logout semua perangkat")
    return {"ok": True}


@router.get("/google/login")
def google_login() -> RedirectResponse:
    if not settings.google_client_id:
        raise HTTPException(status_code=503, detail="Google OAuth belum dikonfigurasi.")
    state = secrets.token_urlsafe(16)
    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": settings.google_redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "access_type": "online",
        "prompt": "select_account",
    }
    url = f"{GOOGLE_AUTH}?{urllib.parse.urlencode(params)}"
    resp = RedirectResponse(url)
    resp.set_cookie(
        _oauth_state_cookie(), state, max_age=600, httponly=True,
        secure=settings.cookie_secure, samesite="lax", path="/",
    )
    return resp


def _clear_oauth_state(resp: Response) -> None:
    resp.delete_cookie(
        _oauth_state_cookie(), path="/", secure=settings.cookie_secure, httponly=True,
        samesite="lax",
    )


@router.get("/google/callback")
def google_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    icalora_ref: str | None = Cookie(default=None),
) -> RedirectResponse:
    if not code:
        raise HTTPException(status_code=400, detail="Kode otorisasi tidak ada.")
    oauth_state = request.cookies.get(_oauth_state_cookie())
    if not oauth_state or not state or not secrets.compare_digest(
        state.encode(), oauth_state.encode()
    ):
        raise HTTPException(status_code=400, detail="State OAuth tidak cocok.")
    try:
        with httpx.Client(timeout=20) as client:
            tok = client.post(
                GOOGLE_TOKEN,
                data={
                    "code": code,
                    "client_id": settings.google_client_id,
                    "client_secret": settings.google_client_secret,
                    "redirect_uri": settings.google_redirect_uri,
                    "grant_type": "authorization_code",
                },
            )
            tok.raise_for_status()
            access_token = tok.json()["access_token"]
            info = client.get(
                GOOGLE_USERINFO, headers={"Authorization": f"Bearer {access_token}"}
            )
            info.raise_for_status()
            data = info.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="Gagal login Google. Coba lagi.") from exc

    try:
        user = svc.upsert_google_user(
            sub=data["sub"],
            email=data.get("email", ""),
            name=data.get("name", ""),
            picture=data.get("picture", ""),
        )
    except svc.RegistrationClosed:
        seclog.event("ACCESS_DENIED", reason="registration_closed", detail="google")
        resp = RedirectResponse(f"{settings.frontend_base_url}/login?error=registration_closed")
        _clear_oauth_state(resp)
        return resp
    if icalora_ref:
        try:
            billing_svc.attach_referral(int(user["id"]), icalora_ref)
        except Exception:  # noqa: BLE001 - referral tak boleh menggagalkan login
            pass
    resp = RedirectResponse(f"{settings.frontend_base_url}/dashboard")
    _set_session(resp, user["id"], user.get("session_version", 0))
    seclog.note_user(user)
    seclog.event("LOGIN_SUCCESS", detail="google")
    _clear_oauth_state(resp)
    resp.delete_cookie("icalora_ref", path="/")
    return resp


@router.get("/history")
def history(request: Request, tool: str | None = None, limit: int = 50) -> dict:
    user = current_user(request)
    return {"items": svc.list_history(user["id"], tool, min(limit, 100))}


@router.get("/history/{item_id}")
def history_item(item_id: int, user: dict = Depends(current_user)) -> dict:  # noqa: B008
    item = svc.get_history_item(user["id"], item_id, include_expired=True)
    if not item:
        raise HTTPException(status_code=404, detail="Riwayat tidak ditemukan.")
    return item


@router.delete("/history/{item_id}")
def history_delete(item_id: int, user: dict = Depends(current_user)) -> dict:  # noqa: B008
    ok = svc.delete_history_item(user["id"], item_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Riwayat tidak ditemukan.")
    return {"ok": True}


# ====================== SUPER ADMIN: KELOLA PENGGUNA & PENGATURAN ======================


@router.get("/admin/users")
def admin_list_users(
    request: Request, q: str | None = None, limit: int = 200
) -> dict:
    require_staff(request)
    return {
        "users": admin_svc.list_users(q, limit),
        "stats": admin_svc.count_users(),
    }


@router.patch("/admin/users/{user_id}")
def admin_patch_user(user_id: int, body: AdminUserPatchIn, request: Request) -> dict:
    admin = require_admin(request)
    target = admin_svc.get_admin_user(user_id)
    if not target:
        raise HTTPException(status_code=404, detail="Pengguna tidak ditemukan.")
    # Jangan biarkan admin menonaktifkan dirinya sendiri.
    if user_id == admin["id"] and body.is_active is False:
        raise HTTPException(status_code=400, detail="Tidak bisa menonaktifkan diri sendiri.")
    if body.is_staff is not None and (target["is_admin"] or target["is_demo"]):
        raise HTTPException(
            status_code=400, detail="Peran Admin tidak berlaku untuk Super Admin/akun demo."
        )
    fields = body.model_dump(exclude_none=True)
    before = {k: target.get(k) for k in fields}  # ambil SEBELUM diubah (untuk audit)
    updated = admin_svc.update_user(user_id, fields)
    for key, label in (
        ("is_staff", "role"), ("is_active", "active"), ("token_balance", "tokens_set"),
        ("name", "rename"),
    ):
        if key in fields:
            admin_svc.record_audit(
                admin, f"user.{label}", target, {"from": before[key], "to": fields[key]}
            )
    return {"ok": True, "user": updated}


@router.post("/admin/users/{user_id}/tokens")
def admin_give_tokens(user_id: int, body: AdminTokenIn, request: Request) -> dict:
    """Beri token. Admin biasa: hanya `add` pada pengguna biasa, dibatasi per pemberian.

    Super Admin: `add` tanpa batas atau `set` (tetapkan saldo).
    """
    actor = require_staff(request)
    is_super = bool(actor.get("is_admin"))
    if (body.add is None) == (body.set is None):
        raise HTTPException(status_code=400, detail="Isi salah satu: add atau set.")
    if body.set is not None and not is_super:
        raise HTTPException(status_code=403, detail="Hanya Super Admin yang bisa menetapkan saldo.")
    target = admin_svc.get_admin_user(user_id)
    if not target:
        raise HTTPException(status_code=404, detail="Pengguna tidak ditemukan.")
    if not is_super:
        if user_id == actor["id"]:
            raise HTTPException(status_code=403, detail="Tidak bisa memberi token ke diri sendiri.")
        if target["is_admin"] or target["is_staff"]:
            raise HTTPException(
                status_code=403, detail="Admin biasa hanya bisa memberi token ke pengguna biasa."
            )
        if body.add and body.add > settings.staff_max_token_grant:
            cap = f"Rp{settings.staff_max_token_grant:,}".replace(",", ".")
            raise HTTPException(
                status_code=403,
                detail=f"Maksimal {cap} per pengisian saldo.",
            )
    if target["is_demo"]:
        raise HTTPException(status_code=400, detail="Akun demo sudah tak terbatas.")
    ref = (body.payment_ref or "").strip() or None
    if body.add is not None:
        new_balance = admin_svc.add_tokens(user_id, body.add)
        detail = {"add": body.add, "balance_before": target["token_balance"], "payment_ref": ref}
        action = "tokens.add"
        # Bonus referral hanya untuk top-up yang punya referensi pembayaran (bukan saldo gratis).
        reward = billing_svc.on_topup(user_id, body.add) if ref else None
        if reward:
            detail["referral_bonus"] = reward
            new_balance = (admin_svc.get_admin_user(user_id) or {}).get(
                "token_balance", new_balance
            )
    else:
        updated = admin_svc.update_user(user_id, {"token_balance": body.set})
        new_balance = updated["token_balance"] if updated else None
        detail = {"set": body.set, "balance_before": target["token_balance"]}
        action = "tokens.set"
    admin_svc.record_audit(actor, action, target, {**detail, "balance_after": new_balance})
    return {"ok": True, "user_id": user_id, "token_balance": new_balance}


def _sub_remaining_days(sub_until: str | None) -> float:
    if not sub_until:
        return 0.0
    try:
        end = datetime.fromisoformat(sub_until)
    except ValueError:
        return 0.0
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    return max(0.0, (end - datetime.now(timezone.utc)).total_seconds() / 86400)


@router.post("/admin/users/{user_id}/subscription")
def admin_subscription(user_id: int, body: AdminSubscriptionIn, request: Request) -> dict:
    """Aktifkan/perpanjang langganan setelah pembayaran dikonfirmasi (admin & super).

    Admin biasa: hanya untuk pengguna biasa (bukan diri sendiri/sesama admin), maksimal satu
    periode paket, wajib referensi pembayaran, dan hanya bila sisa langganan <= 7 hari.
    Bonus referral hanya cair bila referensi pembayaran diisi."""
    actor = require_staff(request)
    is_super = bool(actor.get("is_admin"))
    target = admin_svc.get_admin_user(user_id)
    if not target:
        raise HTTPException(status_code=404, detail="Pengguna tidak ditemukan.")
    if target["is_demo"]:
        raise HTTPException(status_code=400, detail="Akun demo sudah tak terbatas.")
    if not is_super:
        if user_id == actor["id"]:
            raise HTTPException(
                status_code=403, detail="Tidak bisa mengaktifkan langganan untuk diri sendiri."
            )
        if target["is_admin"] or target["is_staff"]:
            raise HTTPException(
                status_code=403,
                detail="Admin biasa hanya bisa mengelola langganan pengguna biasa.",
            )
    if body.cancel:
        if not is_super:
            raise HTTPException(status_code=403, detail="Hanya Super Admin yang bisa membatalkan.")
        billing_svc.cancel_subscription(user_id)
        admin_svc.record_audit(actor, "subscription.cancel", target)
        return {"ok": True, "user_id": user_id, "sub_until": None}
    pkg = billing_svc.packages()
    pkg_days = int(pkg["subscription_days"])
    days = body.days or pkg_days
    ref = (body.payment_ref or "").strip() or None
    if not is_super:
        if days > pkg_days:
            raise HTTPException(
                status_code=403, detail=f"Admin biasa maksimal {pkg_days} hari per aktivasi."
            )
        if not ref:
            raise HTTPException(
                status_code=422,
                detail="Isi referensi pembayaran (ID transaksi DANA/bank) sebelum mengaktifkan.",
            )
        left = _sub_remaining_days(target.get("sub_until"))
        if left > STAFF_RENEW_WINDOW_DAYS:
            raise HTTPException(
                status_code=403,
                detail=(
                    f"Langganan masih aktif {int(left)} hari; perpanjangan lebih awal hanya "
                    "oleh Super Admin."
                ),
            )
    until = billing_svc.activate_subscription(user_id, days)
    detail: dict[str, Any] = {"days": days, "sub_until": until, "payment_ref": ref}
    reward = billing_svc.on_topup(user_id, pkg["subscription_price"]) if ref else None
    if reward:
        detail["referral_bonus"] = reward
    admin_svc.record_audit(actor, "subscription.activate", target, detail)
    return {"ok": True, "user_id": user_id, "sub_until": until}


@router.delete("/admin/users/{user_id}")
def admin_delete_user(user_id: int, request: Request) -> dict:
    admin = require_admin(request)
    if user_id == admin["id"]:
        raise HTTPException(status_code=400, detail="Tidak bisa menghapus diri sendiri.")
    target = admin_svc.get_admin_user(user_id)
    if not admin_svc.delete_user(user_id):
        raise HTTPException(status_code=404, detail="Pengguna tidak ditemukan.")
    admin_svc.record_audit(admin, "user.delete", target)
    return {"ok": True}


@router.get("/admin/users/{user_id}/history")
def admin_user_history(
    user_id: int, request: Request, tool: str | None = None, limit: int = 50
) -> dict:
    require_admin(request)
    if not admin_svc.get_admin_user(user_id):
        raise HTTPException(status_code=404, detail="Pengguna tidak ditemukan.")
    return {"items": svc.list_history(user_id, tool, min(limit, 100))}


@router.post("/admin/users/{user_id}/reset-password")
async def admin_reset_user_password(user_id: int, request: Request, response: Response) -> dict:
    """Reset kata sandi pengguna lewat TAUTAN atur-sandi sekali pakai (bukan sandi polos).

    Sandi lama langsung tidak berlaku dan semua sesi pengguna dicabut. Tautan (berlaku
    PASSWORD_LINK_TTL_HOURS) dikirim ke email terdaftar pengguna bila SMTP aktif, dan
    ditampilkan sekali ke Super Admin untuk dikirim lewat kanal resmi bila email gagal."""
    admin = require_admin(request)
    target = admin_svc.get_admin_user(user_id)
    if not target:
        raise HTTPException(status_code=404, detail="Pengguna tidak ditemukan.")
    sv = svc.clear_user_password(user_id)
    if sv is None:
        raise HTTPException(status_code=404, detail="Pengguna tidak ditemukan.")
    seclog.event("PASSWORD_RESET_REQUESTED", detail=f"oleh admin untuk target_uid={user_id}")
    if user_id == admin["id"]:
        _set_session(response, user_id, sv)  # admin tetap login di perangkat ini
    ttl = max(1, int(settings.password_link_ttl_hours))
    token, expires_at = svc.create_password_setup_token(user_id, admin["id"], ttl)
    url = f"{settings.frontend_base_url.rstrip('/')}/atur-sandi#token={token}"
    emailed = False
    email_error: str | None = None
    to = target.get("email")
    if to and email_svc.smtp_configured():
        try:
            await run_in_threadpool(
                email_svc.send_password_setup_link, to, target.get("name"), url, ttl
            )
            emailed = True
        except Exception as exc:  # noqa: BLE001
            logger.warning("Email tautan atur-sandi gagal (%s).", type(exc).__name__)
            email_error = "Email tautan gagal dikirim."
    elif not email_svc.smtp_configured():
        email_error = "Email server belum dikonfigurasi."
    admin_svc.record_audit(admin, "user.reset_password", target, {"emailed": emailed})
    return {
        "ok": True,
        "reset_url": url,
        "expires_at": expires_at.isoformat() if expires_at else None,
        "email": to,
        "emailed": emailed,
        "email_error": email_error,
    }


@router.post("/admin/users/{user_id}/revoke-sessions")
def admin_revoke_user_sessions(user_id: int, request: Request, response: Response) -> dict:
    """Cabut semua sesi login pengguna (logout paksa di semua perangkat). Hanya Super Admin."""
    admin = require_admin(request)
    target = admin_svc.get_admin_user(user_id)
    if not target:
        raise HTTPException(status_code=404, detail="Pengguna tidak ditemukan.")
    if svc.revoke_user_sessions(user_id) is None:
        raise HTTPException(status_code=404, detail="Pengguna tidak ditemukan.")
    seclog.event("SESSION_REVOKED", detail=f"oleh admin untuk target_uid={user_id}")
    if user_id == admin["id"]:
        _clear_session(response)
    admin_svc.record_audit(admin, "user.revoke_sessions", target)
    return {"ok": True, "user_id": user_id}


@router.get("/admin/audit")
def admin_audit(request: Request, limit: int = 100) -> dict:
    """Log tindakan admin (pemberian token, perubahan peran, dll). Hanya Super Admin."""
    require_admin(request)
    return {"items": admin_svc.list_audit(limit)}


@router.get("/admin/analytics")
def admin_analytics(request: Request, days: int = 14) -> dict:
    require_admin(request)
    return admin_svc.analytics_overview(days)


@router.get("/admin/activity")
def admin_activity(request: Request, limit: int = 50, tool: str | None = None) -> dict:
    require_admin(request)
    return {"items": admin_svc.recent_activity(limit, tool)}


@router.get("/admin/settings")
def admin_get_settings(request: Request) -> dict:
    require_admin(request)
    return admin_svc.get_all_settings()


@router.put("/admin/settings")
def admin_put_settings(body: AdminSettingsIn, request: Request) -> dict:
    """Ubah pengaturan. Setiap perubahan dicatat di audit (nilai lama -> baru); perubahan
    yang menyangkut uang/tujuan bayar (mis. nomor DANA/WA) juga dikabarkan ke pemilik."""
    admin = require_admin(request)
    patch = body.model_dump(exclude_none=True)
    before = admin_svc.get_all_settings()
    after = admin_svc.update_settings(patch)
    changes = {
        key: {"from": before.get(key), "to": after.get(key)}
        for key in patch
        if before.get(key) != after.get(key)
    }
    if changes:
        admin_svc.record_audit(admin, "settings.update", None, {"changes": changes})
        sensitive = [k for k in changes if k in _SENSITIVE_SETTINGS]
        if sensitive:
            lines = [
                "⚠️ ICALORA-LABS: pengaturan sensitif diubah",
                f"Oleh: {admin.get('email') or admin.get('id')}",
            ]
            for key in sensitive:
                lines.append(f"- {key}: {changes[key]['from']} -> {changes[key]['to']}")
            lines.append("Bila bukan Anda, segera periksa panel admin dan ganti sandi admin.")
            notify.notify_owner("\n".join(lines))
    return {"ok": True, "settings": after}
