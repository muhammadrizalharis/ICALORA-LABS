"""Endpoint health & kesiapan infrastruktur.

`/health` publik (hanya "ok"). Rincian infrastruktur (`/health/infra|providers|status`) hanya
untuk bot internal (header x-internal-token) atau sesi Super Admin, dan galat dilaporkan
sebagai nama kelasnya saja; pesan lengkap (host, port, versi) hanya di log server.
"""

import logging

from fastapi import APIRouter, HTTPException, Request

from app.core.clients import check_llm, check_postgres, check_redis, check_s3
from app.core.config import DEFAULT_SESSION_SECRET, get_settings
from app.services.auth import is_internal_service_request, optional_user_from_request

router = APIRouter(tags=["health"])
logger = logging.getLogger("icalora.health")


def require_ops(request: Request) -> None:
    """Hanya bot internal atau Super Admin yang boleh melihat rincian infrastruktur."""
    if is_internal_service_request(request):
        return
    user = optional_user_from_request(request)
    if user and user.get("is_admin"):
        return
    raise HTTPException(status_code=404, detail="Not Found")


def _error_label(name: str, exc: Exception) -> str:
    logger.warning("Cek %s gagal: %s", name, exc)
    return f"{type(exc).__name__} (rincian di log server)"


@router.get("/health")
def health() -> dict:
    return {"status": "ok", "service": "icalora-labs-api"}


def _infra() -> dict:
    results: dict[str, dict] = {}
    for name, fn in (
        ("postgres", check_postgres),
        ("redis", check_redis),
        ("s3", check_s3),
        ("llm", check_llm),
    ):
        try:
            results[name] = fn()
        except Exception as exc:  # noqa: BLE001
            results[name] = {"ok": False, "error": _error_label(name, exc)}
    overall = all(r.get("ok") for r in results.values())
    return {"status": "ok" if overall else "degraded", "services": results}


@router.get("/health/infra")
def health_infra(request: Request) -> dict:
    require_ops(request)
    return _infra()


def _rate_limited_today() -> dict:
    """Jumlah HTTP 429 dari penyedia sumber daring hari ini (OpenAlex/Crossref/dll)."""
    try:
        from app.services.plagiarism.online import rate_limit_usage

        return rate_limit_usage()
    except Exception as exc:  # noqa: BLE001
        return {"error": _error_label("rate-limit", exc)}


def _websearch() -> dict:
    """Konfigurasi + pemakaian kuota layer web-search (verifikasi daring)."""
    s = get_settings()
    try:
        from app.services.plagiarism.online import websearch_usage

        usage = websearch_usage()
    except Exception as exc:  # noqa: BLE001
        usage = {
            "used": -1,
            "cap": s.online_websearch_monthly_cap,
            "error": _error_label("websearch", exc),
        }
    if s.tavily_api_key:
        provider = "tavily"
    elif s.brave_api_key:
        provider = "brave"
    else:
        provider = None
    used = usage.get("used", -1)
    cap = usage.get("cap", s.online_websearch_monthly_cap)
    remaining = (cap - used) if (isinstance(used, int) and used >= 0 and cap > 0) else None
    return {
        "enabled": s.online_websearch_enabled,
        "provider": provider,
        "providers_configured": {
            "tavily": bool(s.tavily_api_key),
            "brave": bool(s.brave_api_key),
        },
        "sentences_per_paper": s.online_websearch_sentences,
        "results_per_sentence": s.online_websearch_per_sentence,
        "month": usage.get("month"),
        "used": used,
        "cap": cap,
        "remaining": remaining,
        "ok": bool(s.online_websearch_enabled and provider and used != -1),
        "rate_limited_today": _rate_limited_today(),
        "session_secret_default": s.session_secret == DEFAULT_SESSION_SECRET,
    }


@router.get("/health/providers")
def health_providers(request: Request) -> dict:
    require_ops(request)
    return _websearch()


@router.get("/health/status")
def health_status(request: Request) -> dict:
    """Ringkasan kesehatan menyeluruh untuk pemantauan (bot/admin).

    Menggabungkan: health API, infrastruktur (DB/Redis/S3/LLM), layer
    web-search (kuota + penyedia), dan ringkasan korpus/ingest.
    """
    require_ops(request)
    infra = _infra()
    websearch = _websearch()

    corpus: dict = {}
    try:
        from app.api.ingest import status as ingest_status

        corpus = ingest_status(request)
    except Exception as exc:  # noqa: BLE001
        corpus = {"error": _error_label("corpus", exc)}

    infra_ok = infra.get("status") == "ok"
    overall = "ok" if infra_ok else "degraded"
    return {
        "status": overall,
        "service": "icalora-labs-api",
        "infra": infra,
        "websearch": websearch,
        "corpus": corpus,
    }
