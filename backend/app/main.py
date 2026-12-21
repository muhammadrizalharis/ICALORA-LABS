"""Titik masuk aplikasi FastAPI ICALORA-LABS by MRH INNOVEX."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api import auth, features, health, ingest, tools
from app.core.config import get_settings, session_secret_problem
from app.core.seclog import SecurityLogMiddleware
from app.core.security import SecurityMiddleware, request_id_of
from app.services import login_guard
from app.services.jobs import fail_orphaned_jobs

settings = get_settings()
logger = logging.getLogger("icalora.main")


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Saat startup: tolak berjalan bila SESSION_SECRET tidak aman, lalu tutup job yatim.

    SESSION_SECRET menandatangani cookie sesi & menurunkan token internal bot; nilai bawaan
    (publik di repo) membuat siapa pun bisa memalsukan sesi Super Admin, jadi backend gagal cepat.

    Tugas latar belakang (mis. cek plagiarisme / deteksi AI) berjalan di dalam
    proses ini; bila proses mati/di-restart saat deploy, job yang sedang
    berjalan tidak akan pernah selesai. Tandai sebagai gagal agar klien langsung
    tahu dan dapat menjalankan ulang, bukan menunggu hingga batas waktu.
    """
    s = get_settings()
    problem = session_secret_problem(s.session_secret)
    if problem:
        logger.critical("%s: set SESSION_SECRET acak di backend/.env lalu jalankan ulang.", problem)
        raise RuntimeError(f"{problem}; backend menolak berjalan.")
    if s.admin_totp_secret.strip():
        try:
            login_guard.secret_bytes(s.admin_totp_secret)
        except login_guard.TotpConfigError as exc:
            logger.critical("%s: login Super Admin akan ditolak (503) sampai diperbaiki.", exc)
    try:
        n = fail_orphaned_jobs()
        if n:
            logger.info("Menutup %d job yatim saat startup.", n)
    except Exception:  # noqa: BLE001
        logger.warning("Gagal menyapu job yatim saat startup.", exc_info=True)
    yield


# Dokumentasi API (/docs, /redoc, /openapi.json) memetakan semua endpoint termasuk admin:
# hanya aktif bila ENABLE_API_DOCS=true (pengembangan lokal).
_DOCS = settings.enable_api_docs

app = FastAPI(
    title=settings.app_name,
    version="0.1.0",
    description="Backend ICALORA-LABS (akademik AI toolkit) by MRH INNOVEX",
    lifespan=lifespan,
    docs_url="/docs" if _DOCS else None,
    redoc_url="/redoc" if _DOCS else None,
    openapi_url="/openapi.json" if _DOCS else None,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# Request-id + cek Origin sebelum CORS/rute.
app.add_middleware(SecurityMiddleware)
# Ditambahkan terakhir = lapisan terluar: IP klien tepercaya, request-id, log keamanan.
app.add_middleware(SecurityLogMiddleware)


@app.exception_handler(StarletteHTTPException)
async def _http_error(request: Request, exc: StarletteHTTPException):
    """4xx apa adanya; 5xx dicatat lengkap (termasuk penyebab) dan klien hanya menerima pesan
    generik + kode rujukan (request-id), tanpa detail galat internal."""
    if exc.status_code < 500:
        return await http_exception_handler(request, exc)
    rid = request_id_of(request)
    cause = exc.__cause__
    logger.warning(
        "HTTP %s %s %s [rid=%s]: %s",
        exc.status_code, request.method, request.url.path, rid, exc.detail,
        exc_info=(type(cause), cause, cause.__traceback__) if cause else None,
    )
    detail = exc.detail if isinstance(exc.detail, str) and exc.detail else (
        "Terjadi kesalahan pada server."
    )
    return JSONResponse(
        {"detail": detail, "request_id": rid},
        status_code=exc.status_code,
        headers=dict(exc.headers or {}),
    )


@app.exception_handler(Exception)
async def _unhandled_error(request: Request, exc: Exception):
    rid = request_id_of(request)
    logger.error(
        "Galat tak tertangani %s %s [rid=%s]", request.method, request.url.path, rid,
        exc_info=(type(exc), exc, exc.__traceback__),
    )
    return JSONResponse(
        {"detail": f"Terjadi kesalahan internal. Kode rujukan: {rid}", "request_id": rid},
        status_code=500,
        headers={"X-Request-ID": rid},
    )


app.include_router(health.router)
app.include_router(auth.router)
app.include_router(features.router)
app.include_router(tools.router)
app.include_router(ingest.router)


@app.get("/")
def root() -> dict:
    return {"name": settings.app_name, "status": "ok"}
