"""Middleware keamanan ASGI: request-id, cek Origin (CSRF), dan migrasi cookie sesi lama.

- Setiap respons membawa ``X-Request-ID``; nilai yang sama tercatat di log galat sehingga
  pesan 5xx ke klien cukup generik (tanpa detail internal).
- POST/PUT/PATCH/DELETE dari browser ditolak bila header ``Origin`` bukan asal frontend.
  SameSite=Lax tidak cukup: semua subdomain di bawah public suffix (mis. ``*.my.id``) dihitung
  satu "site", jadi subdomain lain bisa memicu permintaan berkredensial. Klien non-browser
  (bot internal, curl) tidak mengirim ``Origin`` dan tidak terpengaruh.
- Browser yang masih membawa cookie sesi bernama lama (tanpa ``Secure``/``__Host-``) diberi
  cookie baru berisi token yang sama dan cookie lama dihapus, tanpa perlu login ulang.
"""

from __future__ import annotations

import time
import uuid

from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import cookie_parser
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core import seclog
from app.core.config import get_settings, normalize_origin

_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def request_id_of(request) -> str:
    rid = getattr(getattr(request, "state", None), "request_id", None)
    return rid or uuid.uuid4().hex[:16]


def origin_allowed(headers: Headers) -> bool:
    """True bila permintaan pengubah boleh diproses menurut Origin/Sec-Fetch-Site."""
    settings = get_settings()
    if not settings.csrf_origin_check:
        return True
    origin = headers.get("origin")
    if origin is None:
        # Browser modern selalu mengirim Origin untuk POST; tanpa Origin = klien non-browser,
        # kecuali browser lama yang masih menandai permintaan lintas-situs.
        return (headers.get("sec-fetch-site") or "").strip().lower() != "cross-site"
    norm = normalize_origin(origin)
    return norm is not None and norm in settings.trusted_origins


def _legacy_migration_headers(scope: Scope) -> list[str]:
    """Header Set-Cookie untuk memindahkan cookie sesi nama lama ke nama "__Host-"."""
    settings = get_settings()
    primary, legacy = settings.session_cookie_name, settings.session_cookie
    if primary == legacy:
        return []
    cookies = cookie_parser(Headers(scope=scope).get("cookie", ""))
    token = cookies.get(legacy)
    if not token or cookies.get(primary):
        return []
    from app.services.auth import _valid_payload  # impor lambat: hindari siklus saat startup

    payload = _valid_payload(token)
    if payload is None:
        return []
    remaining = int(payload["exp"]) - int(time.time())
    if remaining <= 0:
        return []
    tmp = Response()
    tmp.set_cookie(
        primary, token, max_age=remaining, httponly=True, secure=True, samesite="lax", path="/"
    )
    tmp.delete_cookie(legacy, path="/", samesite="lax")
    return tmp.headers.getlist("set-cookie")


class SecurityMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # Request-id dari SecurityLogMiddleware (bisa diteruskan proxy frontend tepercaya).
        state = scope.setdefault("state", {})
        rid = state.get("request_id") or uuid.uuid4().hex[:16]
        state["request_id"] = rid
        headers_in = Headers(scope=scope)
        if scope.get("method", "GET").upper() in _UNSAFE_METHODS and not origin_allowed(
            headers_in
        ):
            origin = headers_in.get("origin")
            seclog.event(
                "CSRF_REJECTED", reason="csrf_origin", risk="MEDIUM",
                detail=(
                    f"origin={normalize_origin(origin) or '(tidak valid)'}"
                    if origin is not None else "sec-fetch-site=cross-site"
                ),
            )
            resp = JSONResponse(
                {"detail": "Asal permintaan tidak diizinkan.", "request_id": rid},
                status_code=403,
                headers={"X-Request-ID": rid},
            )
            await resp(scope, receive, send)
            return
        migrate = _legacy_migration_headers(scope)
        session_names = {get_settings().session_cookie_name, get_settings().session_cookie}

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = rid
                headers.setdefault("X-Content-Type-Options", "nosniff")
                if migrate and not any(
                    c.split("=", 1)[0].strip() in session_names
                    for c in headers.getlist("set-cookie")
                ):
                    for value in migrate:
                        headers.append("set-cookie", value)
            await send(message)

        await self.app(scope, receive, send_wrapper)
