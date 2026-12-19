"""Titik masuk aplikasi FastAPI ICALORA-LABS by MRH INNOVEX."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import auth, features, health, ingest, tools
from app.core.config import get_settings, session_secret_problem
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


app = FastAPI(
    title=settings.app_name,
    version="0.1.0",
    description="Backend ICALORA-LABS (akademik AI toolkit) by MRH INNOVEX",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health.router)
app.include_router(auth.router)
app.include_router(features.router)
app.include_router(tools.router)
app.include_router(ingest.router)


@app.get("/")
def root() -> dict:
    return {"name": settings.app_name, "status": "ok", "docs": "/docs"}
