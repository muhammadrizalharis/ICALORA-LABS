"""Endpoint status ingest korpus."""

from fastapi import APIRouter, Request
from sqlalchemy import text

from app.core.clients import engine
from app.services.auth import is_internal_service_request, optional_user_from_request

router = APIRouter(prefix="/ingest", tags=["ingest"])


def _privileged(request: Request | None) -> bool:
    if request is None:
        return False
    if is_internal_service_request(request):
        return True
    user = optional_user_from_request(request)
    return bool(user and user.get("is_admin"))


@router.get("/status")
def status(request: Request) -> dict:
    """Jumlah dokumen korpus (publik). Rincian job ingest, termasuk pesan galat terakhir,
    hanya untuk bot internal / Super Admin karena bisa memuat detail infrastruktur."""
    with engine.connect() as conn:
        jobs = (
            conn.execute(
                text(
                    "SELECT id, source, status, docs_ingested, docs_target, last_error, "
                    "started_at, updated_at FROM ingest_jobs ORDER BY id DESC LIMIT 20"
                )
            )
            .mappings()
            .all()
        )
        total_docs = conn.execute(text("SELECT count(*) FROM corpus_documents")).scalar()
        by_source = (
            conn.execute(text("SELECT source, count(*) AS n FROM corpus_documents GROUP BY source"))
            .mappings()
            .all()
        )
    full = _privileged(request)
    return {
        "total_documents": total_docs,
        "by_source": {r["source"]: r["n"] for r in by_source},
        "jobs": [
            dict(j) if full else {k: v for k, v in dict(j).items() if k != "last_error"}
            for j in jobs
        ],
    }
