"""Endpoint fitur ringan Fase 1."""

import asyncio
import logging
import os
import re
import threading
import time
import unicodedata
from collections import defaultdict, deque
from collections.abc import Iterator
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from pydantic import BaseModel, Field, field_validator

from app.core.config import get_settings
from app.services import admin as admin_svc
from app.services import billing as billing_svc
from app.services import user_corpus
from app.services.ai_detector import detect_ai
from app.services.ai_detector.report_pdf import build_ai_report_pdf
from app.services.auth import (
    get_history_item,
    get_tool_file_by_history,
    is_internal_service_request,
    optional_user_from_request,
    record_history,
    save_tool_file,
)
from app.services.authorship import analyze_authorship
from app.services.citation import find_citations
from app.services.file_extract import (
    MAX_UPLOAD_BYTES,
    OcrUnavailableError,
    expand_ligatures,
    extract_text,
    is_scanned_pdf,
    ocr_available,
    ocr_pdf,
    pdf_page_count,
)
from app.services.grammar.report_pdf import build_grammar_report_pdf
from app.services.hidden_text import check_hidden_text
from app.services.jobs import complete_job, create_job, fail_job, get_job, list_active_jobs
from app.services.llm.tasks import (
    build_resume,
    chat,
    doc_chat,
    generate_toc,
    grade_essay,
    grammar_check,
    humanize,
    improve_document,
    paraphrase,
    reader_reactions,
    rewrite,
)
from app.services.login_guard import client_ip
from app.services.plagiarism import check_plagiarism, embed_query_vectors
from app.services.plagiarism.online import (
    BUDGET_FLAG,
    RATE_LIMIT_NOTE_MIN,
    begin_rate_limit_tracking,
    identity_candidates,
    online_candidates,
    online_check,
    single_source_coverage,
)
from app.services.plagiarism.report_pdf import build_report_pdf
from app.services.plagiarism.semantic import find_semantic_source
from app.services.publikasi import recommend_journals
from app.services.report import MAX_HTML_BYTES, render_pdf
from app.services.report.reports import (
    ai_detector_report_html,
    grammar_report_html,
    toc_report_html,
    transform_report_html,
)
from app.services.text_tools import analyze_text
from app.services.textnorm import manipulation_summary
from app.services.transkrip import (
    MAX_AUDIO_BYTES,
    is_supported,
    transcribe_audio,
)

router = APIRouter(prefix="/tools", tags=["tools"])
logger = logging.getLogger(__name__)

# Tidak ada batas fungsional untuk panjang teks. Angka ini hanya pagar
# keamanan agar server (dibagi 24/7) tidak kehabisan memori pada input
# ekstrem — setara buku/tesis sangat panjang (~340rb kata). Analisis semantik
# memakai embedding per-jendela, jadi seluruh isi dokumen tetap diperiksa.
MAX_CHARS = 2_000_000
# MIME peran untuk laporan overlay AI yang sudah dibangun & di-cache pada
# riwayat (dibedakan dari PDF asli "application/pdf"). Laporan dibangun sekali
# di latar belakang saat deteksi (bisa ~1 mnt) lalu disajikan seketika agar
# unduhan tidak melewati batas waktu proxy (Cloudflare 524).
AI_REPORT_MIME = "application/x-icalora-ai-report"
GRAMMAR_REPORT_MIME = "application/x-icalora-grammar-report"
# MIME laporan alat transformasi (parafrase/humanize/rewrite/perbaikan): laporan
# diff bersorotan (asli vs hasil) yang dibangun & di-cache saat job selesai.
TRANSFORM_REPORT_MIME = "application/x-icalora-transform-report"
# MIME berkas HASIL parafrase dokumen (format asli), terpisah dari laporan perbandingan.
TRANSFORM_RESULT_MIME = {
    "pdf": "application/x-icalora-transform-result-pdf",
    "docx": "application/x-icalora-transform-result-docx",
}
_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
# MIME laporan Daftar Isi Otomatis (struktur bab/sub-bab ber-jenjang).
TOC_REPORT_MIME = "application/x-icalora-toc-report"
# Batas waktu transkripsi (detik) agar tidak menahan worker pada berkas panjang.
TRANSCRIBE_TIMEOUT = int(os.environ.get("WHISPER_TIMEOUT", "900"))
settings = get_settings()


# Peta endpoint /tools/<suffix> -> slug fitur (untuk on/off oleh Super Admin).
_FEATURE_BY_PATH: dict[str, str] = {
    "word-count": "word-count",
    "extract-text": "extract-text",
    "grammar-check": "grammar-checker",
    "grammar-check-async": "grammar-checker",
    "grammar-check-file-async": "grammar-checker",
    "paraphrase": "paraphraser",
    "paraphrase-async": "paraphraser",
    "paraphrase-file-async": "paraphraser",
    "humanize": "humanizer",
    "humanize-async": "humanizer",
    "humanize-file-async": "humanizer",
    "rewrite": "ai-rewriter",
    "rewrite-async": "ai-rewriter",
    "rewrite-file-async": "ai-rewriter",
    "improve-async": "perbaikan-dokumen",
    "improve-file-async": "perbaikan-dokumen",
    "toc-async": "daftar-isi",
    "toc-file-async": "daftar-isi",
    "plagiarism": "plagiarism-checker",
    "plagiarism-online": "plagiarism-checker",
    "plagiarism-file": "plagiarism-checker",
    "plagiarism-async": "plagiarism-checker",
    "plagiarism-file-async": "plagiarism-checker",
    "chat": "ai-chat",
    "grade": "ai-grader",
    "reader-reactions": "reader-reactions",
    "resume": "resume-builder",
    "citations": "citation-finder",
    "ai-detect": "ai-detector",
    "ai-detect-file": "ai-detector",
    "ai-detect-file-async": "ai-detector",
    "authorship": "authorship",
    "toc": "toc-generator",
    "improve": "document-improver",
    "hidden-text": "hidden-text",
    "hidden-text-async": "hidden-text",
    "hidden-text-file-async": "hidden-text",
    "doc-chat": "doc-chat",
    "publikasi": "publikasi",
    "transcribe": "transcribe",
    "report-pdf": "report-pdf",
}


def _access_guard(request: Request) -> Iterator[None]:
    """Dependency router: tegakkan maintenance, blokir akun, dan on/off fitur.

    Super Admin dikecualikan dari semua pembatasan agar tetap bisa menguji.
    Saldo yang dipotong dikembalikan bila permintaan gagal (exception), kecuali
    tanggung jawabnya sudah dipindah ke job latar belakang (lihat `_new_job`).
    """
    user = optional_user_from_request(request)
    is_admin = bool(user and user.get("is_admin"))
    if is_admin:
        yield
        return
    # Semua layanan wajib login (Google/email). Pengecualian: panggilan internal bot.
    if not user and not is_internal_service_request(request):
        raise HTTPException(
            status_code=401,
            detail="Silakan masuk dulu (Google atau email) untuk memakai layanan ini.",
        )
    if admin_svc.is_maintenance():
        raise HTTPException(
            status_code=503,
            detail="Situs sedang dalam pemeliharaan. Silakan coba lagi nanti.",
        )
    if user and not user.get("is_active", True):
        raise HTTPException(status_code=403, detail="Akun Anda dinonaktifkan.")
    suffix = request.url.path.rsplit("/", 1)[-1]
    slug = _FEATURE_BY_PATH.get(suffix)
    if slug and not admin_svc.feature_enabled(slug):
        raise HTTPException(
            status_code=403, detail="Fitur ini sedang dinonaktifkan oleh admin."
        )
    # --- Proteksi penyalahgunaan (hanya aktif bila di-ON-kan admin) ---
    if slug:
        _enforce_rate_limit(request, user)
        if slug == _AI_DETECT_SLUG:
            _enforce_ai_detect_limit(request, user)
        _enforce_token_cost(request, user, slug)
    try:
        yield
    except Exception:
        charged = int(getattr(request.state, "charged", 0) or 0)
        if charged and not getattr(request.state, "charge_moved", False) and user:
            admin_svc.refund_tokens(user.get("id"), charged)
        raise


# Rate limiter in-memory sederhana (sliding window per identitas).
# Cukup untuk 1 proses; default OFF, hanya pagar anti-abuse bila di-ON-kan.
_RL_LOCK = threading.Lock()
_RL_HITS: dict[str, deque[float]] = defaultdict(deque)
# Batas deteksi AI per akun per jam (selalu aktif bila AI_DETECT_RATE_PER_HOUR > 0) agar
# detektor tidak dipakai sebagai "oracle" untuk menyetel teks sampai lolos.
_AI_RL_HITS: dict[str, deque[float]] = defaultdict(deque)
_AI_DETECT_SLUG = "ai-detector"

# Pesan job gagal yang boleh tampil apa adanya (galat isi berkas pengguna, bukan infrastruktur).
_USER_FACING_ERRORS = (ValueError, OcrUnavailableError)


def _job_error(job_id: str, exc: BaseException) -> str:
    """Pesan galat job untuk pengguna; galat internal hanya dicatat di log (dengan job id)."""
    if isinstance(exc, HTTPException) and exc.status_code < 500:
        return str(exc.detail)[:300]
    if isinstance(exc, _USER_FACING_ERRORS):
        return str(exc)[:300]
    logger.error("Job %s gagal", job_id, exc_info=(type(exc), exc, exc.__traceback__))
    return f"Terjadi kesalahan saat memproses. Silakan coba lagi (kode job {job_id[:8]})."


def _client_identity(request: Request, user: dict | None) -> str:
    if user and user.get("id") is not None:
        return f"u:{user['id']}"
    # X-Forwarded-For bisa dipalsukan klien (diteruskan apa adanya oleh proxy frontend).
    return f"ip:{client_ip(request)}"


def _enforce_rate_limit(request: Request, user: dict | None) -> None:
    if not admin_svc.rate_limit_enabled():
        return
    limit = admin_svc.rate_limit_per_min()
    key = _client_identity(request, user)
    now = time.monotonic()
    window = 60.0
    with _RL_LOCK:
        hits = _RL_HITS[key]
        while hits and now - hits[0] > window:
            hits.popleft()
        if len(hits) >= limit:
            retry = max(1, int(window - (now - hits[0])))
            raise HTTPException(
                status_code=429,
                detail=f"Terlalu banyak permintaan. Coba lagi dalam {retry} detik.",
                headers={"Retry-After": str(retry)},
            )
        hits.append(now)


def _enforce_ai_detect_limit(request: Request, user: dict | None) -> None:
    """Batas deteksi AI per akun per jam (AI_DETECT_RATE_PER_HOUR; 0 = mati)."""
    limit = int(settings.ai_detect_rate_per_hour or 0)
    if limit <= 0:
        return
    key = _client_identity(request, user)
    now = time.monotonic()
    window = 3600.0
    with _RL_LOCK:
        hits = _AI_RL_HITS[key]
        while hits and now - hits[0] > window:
            hits.popleft()
        if len(hits) >= limit:
            retry = max(1, int(window - (now - hits[0])))
            minutes = max(1, (retry + 59) // 60)
            raise HTTPException(
                status_code=429,
                detail=(
                    f"Batas {limit} deteksi AI per jam tercapai. "
                    f"Coba lagi dalam {minutes} menit."
                ),
                headers={"Retry-After": str(retry)},
            )
        hits.append(now)


# Endpoint yang mencocokkan dokumen lewat _new_billed_job (syarat harga revisi sementara).
_REVISION_ENDPOINTS = {"plagiarism-async", "plagiarism-file-async", "ai-detect-file-async"}


def _enforce_token_cost(request: Request, user: dict | None, slug: str) -> None:
    if not admin_svc.token_enforcement_enabled():
        return
    if not user or user.get("id") is None:
        # Tanpa akun tidak bisa dipotong token; rate-limit sudah menjaga.
        return
    if user.get("is_demo"):
        return  # akun demo: token tidak terbatas (Super Admin sudah dikecualikan di guard)
    cost = admin_svc.tool_cost(slug)
    if cost <= 0:
        return
    if billing_svc.subscription_active(int(user["id"])):
        return  # langganan aktif: bebas pakai tanpa memotong saldo
    uid = int(user["id"])
    if not admin_svc.charge_tokens(uid, cost):
        # Saldo kurang dari harga penuh, tapi mungkin cukup untuk cek ulang revisi:
        # potong harga diskon dulu; dokumen dicocokkan di _new_billed_job.
        try:
            endpoint = request.url.path.rsplit("/", 1)[-1]
            if endpoint in _REVISION_ENDPOINTS and billing_svc.has_revision_candidate(uid, slug):
                disc = billing_svc.revision_price(cost)
                if 0 < disc < cost and admin_svc.charge_tokens(uid, disc):
                    request.state.charged = disc
                    request.state.revision_full = cost
                    return
        except Exception:  # noqa: BLE001
            logger.exception("cek kandidat revisi gagal")
        balance = int(user.get("token_balance") or 0)
        raise HTTPException(
            status_code=402,
            detail=(
                f"Saldo Anda tidak cukup. Biaya fitur ini {_rp(cost)}, "
                f"saldo Anda {_rp(balance)}. Silakan isi saldo lewat menu Isi Saldo."
            ),
        )
    request.state.charged = cost


def _rp(n: int) -> str:
    return "Rp" + f"{int(n):,}".replace(",", ".")


def _new_job(request: Request, uid: int | None, tool: str, title: str | None) -> str:
    """Buat job dan pindahkan saldo terpotong ke job (dikembalikan bila job gagal)."""
    charged = int(getattr(request.state, "charged", 0) or 0)
    job_id = create_job(uid, tool, title, charged=charged)
    request.state.charge_moved = True
    return job_id


def _new_billed_job(
    request: Request, uid: int | None, tool: str, title: str | None, doc: str
) -> str:
    """Seperti `_new_job`, plus diskon cek ulang revisi untuk dokumen yang sama."""
    charged = int(getattr(request.state, "charged", 0) or 0)
    full = getattr(request.state, "revision_full", None)
    if uid and full:
        return _new_provisional_revision_job(request, int(uid), tool, title, doc, int(full))
    quote: dict | None = None
    if uid and charged > 0:
        try:
            quote = billing_svc.revision_quote(int(uid), tool, doc, charged)
        except Exception:  # noqa: BLE001 - diskon tak boleh menggagalkan pemeriksaan
            logger.exception("revision_quote gagal")
            quote = None
        if quote and quote["discount"] > 0:
            admin_svc.refund_tokens(uid, quote["discount"])
            request.state.charged = charged - quote["discount"]
    job_id = _new_job(request, uid, tool, title)
    if quote is not None:
        try:
            billing_svc.log_charge(int(uid), tool, request.state.charged, quote, job_id)
        except Exception:  # noqa: BLE001
            logger.exception("log_charge gagal")
    return job_id


def _new_provisional_revision_job(
    request: Request, uid: int, tool: str, title: str | None, doc: str, full: int
) -> str:
    """Saldo hanya cukup untuk harga revisi: pastikan dokumen memang revisi, atau tagih selisih."""
    charged = int(request.state.charged)
    quote = billing_svc.revision_quote(uid, tool, doc, full)
    if not quote["discount"]:
        extra = full - charged
        if not admin_svc.charge_tokens(uid, extra):
            raise HTTPException(
                status_code=402,
                detail=(
                    f"Saldo Anda tidak cukup. Dokumen ini tidak terdeteksi sebagai revisi "
                    f"dari pemeriksaan sebelumnya, jadi biayanya penuh {_rp(full)}. "
                    "Silakan isi saldo lewat menu Isi Saldo."
                ),
            )
        request.state.charged = charged = full
    else:
        # Harga diskon yang sudah dipotong = full - diskon (rumus sama).
        quote["discount"] = full - charged
    job_id = _new_job(request, uid, tool, title)
    try:
        billing_svc.log_charge(uid, tool, charged, quote, job_id)
    except Exception:  # noqa: BLE001
        logger.exception("log_charge gagal")
    return job_id


router.dependencies.append(Depends(_access_guard))


class TextIn(BaseModel):
    text: str = Field(..., min_length=1)

    @field_validator("text")
    @classmethod
    def _expand_ligatures(cls, v: str) -> str:
        # Teks tempelan dari PDF sering memuat ligatur ("ﬁ"); samakan dengan jalur berkas.
        return expand_ligatures(v)


class ParaphraseIn(TextIn):
    style: str = Field(default="standar")


class ExcludeIn(BaseModel):
    """Pengaturan Exclude pra-pengecekan (dikunci pada hasil)."""

    bibliography: bool = False
    quotes: bool = False
    min_source_percent: float = Field(default=0.0, ge=0.0, le=100.0)


class PlagiarismIn(TextIn):
    top_k: int = Field(default=30, ge=1, le=60)
    exclude: ExcludeIn | None = None
    title: str = Field(default="", max_length=300)  # judul dokumen dari user


class RewriteIn(TextIn):
    tone: str = Field(default="formal")


class ChatMessage(BaseModel):
    role: str
    content: str


class ChatIn(BaseModel):
    messages: list[ChatMessage] = Field(..., min_length=1)
    system: str | None = Field(default=None)


class GradeIn(TextIn):
    rubric: str | None = Field(default=None)


class CitationIn(TextIn):
    top_k: int = Field(default=15, ge=1, le=40)


class ResumeIn(BaseModel):
    info: str = Field(..., min_length=1)
    target_role: str | None = Field(default=None)


class AuthorshipIn(TextIn):
    compare: str | None = Field(default=None)


class ImproveIn(TextIn):
    goal: str | None = Field(default=None)


class HiddenTextIn(TextIn):
    check_typos: bool = Field(default=True)


class DocChatIn(BaseModel):
    context: str = Field(..., min_length=1)
    messages: list[ChatMessage] = Field(..., min_length=1)


class PublikasiIn(TextIn):
    top_k: int = Field(default=15, ge=1, le=40)


_SCAN_NO_OCR_MSG = (
    "PDF ini tampaknya hasil pindaian (tidak memuat teks) dan OCR belum tersedia di "
    "server. Unggah PDF yang memuat teks."
)
_SCAN_OTHER_TOOLS_MSG = (
    "PDF ini tampaknya hasil pindaian (tidak memuat teks). Fitur ini membutuhkan teks: "
    "gunakan Plagiarism Checker (mendukung OCR) atau unggah PDF yang memuat teks."
)


def _guard(text: str) -> None:
    if len(text) > MAX_CHARS:
        raise HTTPException(
            status_code=413,
            detail=(
                f"Teks melebihi batas keamanan server ({MAX_CHARS:,} karakter). "
                "Pisahkan dokumen menjadi beberapa bagian."
            ),
        )


def _log(request: Request, tool: str, title: str, preview: str, result: dict) -> None:
    """Catat riwayat bila pengguna login (tidak memblokir bila gagal)."""
    try:
        user = optional_user_from_request(request)
        if user:
            record_history(user["id"], tool, title, preview, result)
    except Exception:  # noqa: BLE001, S110
        pass


@router.post("/word-count")
def word_count(body: TextIn, request: Request) -> dict:
    res = analyze_text(body.text)
    _log(request, "word-count", "Word Count", body.text[:200], res)
    return res


@router.post("/extract-text")
async def extract_text_ep(  # noqa: B008
    request: Request, file: UploadFile = File(...)  # noqa: B008
) -> dict:
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="Berkas kosong.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Berkas melebihi {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.",
        )
    try:
        text = extract_text(file.filename or "", data)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    text = text.strip()
    is_pdf = (file.filename or "").lower().endswith(".pdf")
    if is_pdf and is_scanned_pdf(data, text):
        # PDF pindaian: OCR berjalan di job Plagiarism Checker (terlalu lama untuk
        # satu request HTTP). Klien diberi tahu agar bisa menampilkan catatan.
        if not ocr_available():
            if not text:
                raise HTTPException(status_code=422, detail=_SCAN_NO_OCR_MSG)
        else:
            return {
                "filename": file.filename,
                "text": text,
                "chars": len(text),
                "scanned": True,
                "pages": pdf_page_count(data),
            }
    if not text:
        raise HTTPException(
            status_code=422,
            detail="Tidak ada teks yang dapat diekstrak dari berkas.",
        )
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS]
    _submit_corpus(optional_user_from_request(request), "extract-text", file.filename, text)
    return {"filename": file.filename, "text": text, "chars": len(text)}


@router.post("/grammar-check")
def grammar(body: TextIn, request: Request) -> dict:
    _guard(body.text)
    try:
        res = grammar_check(body.text)
        _log(request, "grammar-checker", "Grammar Check", body.text[:200], res)
        return res
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="LLM gagal.") from exc


def _store_grammar_file_result(
    user_id: int | None, text: str, data: bytes, filename: str | None, is_pdf: bool,
) -> tuple[dict, int | None]:
    """Jalankan grammar check pada teks penuh, simpan hasil + PDF asli, lalu
    bangun & cache laporan overlay (sorotan masalah di atas dokumen asli).
    Mengembalikan (hasil, history_id)."""
    res = grammar_check(text)
    res["has_original_pdf"] = is_pdf
    res["source_filename"] = filename
    hist_id = None
    if user_id is not None:
        hist_id = record_history(
            user_id, "grammar-checker", filename or "Grammar Check", text[:200], res
        )
        if hist_id and is_pdf:
            save_tool_file(user_id, hist_id, filename, "application/pdf", data, None)
            try:
                report_pdf = build_grammar_report_pdf(data, res, {"title": filename})
                save_tool_file(
                    user_id, hist_id, filename, GRAMMAR_REPORT_MIME, report_pdf, None
                )
            except Exception:  # noqa: BLE001, S110
                pass  # gagal-aman: endpoint laporan akan membangun on-demand
    return res, hist_id


async def _job_run_grammar_text(
    job_id: str, user_id: int | None, text: str, title: str,
) -> None:
    try:
        res = await run_in_threadpool(grammar_check, text)
        hist_id = None
        if user_id is not None:
            hist_id = await run_in_threadpool(
                record_history, user_id, "grammar-checker", title, text[:200], res
            )
        complete_job(job_id, hist_id)
    except Exception as exc:  # noqa: BLE001
        fail_job(job_id, _job_error(job_id, exc))


async def _job_run_grammar_file(
    job_id: str, user_id: int | None, text: str, data: bytes, filename: str | None,
    is_pdf: bool,
) -> None:
    try:
        _, hist_id = await run_in_threadpool(
            _store_grammar_file_result, user_id, text, data, filename, is_pdf
        )
        complete_job(job_id, hist_id)
    except Exception as exc:  # noqa: BLE001
        fail_job(job_id, _job_error(job_id, exc))


@router.post("/grammar-check-async")
async def grammar_async_ep(body: TextIn, request: Request) -> dict:
    """Versi async grammar check untuk teks tempel; kembalikan `job_id` segera
    (aman dari timeout proxy untuk dokumen besar yang dipecah per-chunk)."""
    _guard(body.text)
    user = optional_user_from_request(request)
    uid = user["id"] if user else None
    title = body.text[:60].strip() or "Grammar Check"
    job_id = _new_job(request, uid, "grammar-checker", title)
    _spawn(_job_run_grammar_text(job_id, uid, body.text, title))
    return {"job_id": job_id, "status": "processing"}


@router.post("/grammar-check-file-async")
async def grammar_file_async_ep(  # noqa: B008
    request: Request,
    file: UploadFile = File(...),  # noqa: B008
) -> dict:
    """Versi async grammar check dari BERKAS PDF; kembalikan `job_id` segera.
    Menyimpan PDF asli agar laporan berformat identik dengan sorotan masalah."""
    data, text = await _read_pdf_upload(file, (), request, "grammar-checker")
    is_pdf = (file.filename or "").lower().endswith(".pdf")
    user = optional_user_from_request(request)
    uid = user["id"] if user else None
    job_id = _new_job(request, uid, "grammar-checker", file.filename or "Grammar Check")
    _spawn(_job_run_grammar_file(job_id, uid, text, data, file.filename, is_pdf))
    return {"job_id": job_id, "status": "processing"}


@router.post("/paraphrase")
def paraphrase_ep(body: ParaphraseIn, request: Request) -> dict:
    _guard(body.text)
    try:
        res = paraphrase(body.text, body.style)
        _log(request, "paraphraser", "Parafrase", body.text[:200], res)
        return res
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="LLM gagal.") from exc


@router.post("/humanize")
def humanize_ep(body: TextIn, request: Request) -> dict:
    _guard(body.text)
    try:
        res = humanize(body.text)
        _log(request, "humanizer", "Humanize", body.text[:200], res)
        return res
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="LLM gagal.") from exc


# --- Alat transformasi: versi async + unggah PDF + laporan diff bersorotan -----
# paraphrase/humanize/rewrite/improve berbagi bentuk: teks masuk -> teks hasil.
# Versi async aman dari timeout proxy untuk dokumen panjang (diproses per-chunk).

# tool_key -> (slug_riwayat, label_tampilan)
_TRANSFORM_META: dict[str, tuple[str, str]] = {
    "paraphrase": ("paraphraser", "Parafrase"),
    "humanize": ("humanizer", "Humanize"),
    "rewrite": ("ai-rewriter", "AI Rewriter"),
    "improve": ("perbaikan-dokumen", "Perbaikan Dokumen"),
}
_TRANSFORM_SLUGS = {slug for slug, _ in _TRANSFORM_META.values()}


def _run_transform(tool: str, text: str, opts: dict) -> tuple[dict, str]:
    """Jalankan satu alat transformasi; kembalikan (hasil_dict, teks_hasil)."""
    if tool == "paraphrase":
        res = paraphrase(text, opts.get("style") or "standar")
        return res, res.get("result") or ""
    if tool == "humanize":
        res = humanize(text)
        return res, res.get("result") or ""
    if tool == "rewrite":
        res = rewrite(text, opts.get("tone") or "formal")
        return res, res.get("result") or ""
    if tool == "improve":
        res = improve_document(text, opts.get("goal"))
        return res, res.get("improved") or ""
    raise ValueError(f"alat transformasi tak dikenal: {tool}")


def _store_transform_result(
    user_id: int | None, tool: str, title: str, original_text: str,
    data: bytes | None, filename: str | None, is_pdf: bool, opts: dict,
) -> tuple[dict, int | None]:
    """Jalankan transformasi, simpan riwayat + PDF asli (bila ada), lalu bangun &
    cache laporan diff bersorotan (asli vs hasil)."""
    slug, label = _TRANSFORM_META[tool]
    res, result_text = _run_transform(tool, original_text, opts)
    res["original_text"] = original_text
    res["result_text"] = result_text
    res["tool_label"] = label
    res["has_original_pdf"] = is_pdf
    res["source_filename"] = filename
    hist_id = None
    if user_id is not None:
        hist_id = record_history(user_id, slug, title, original_text[:200], res)
        if hist_id:
            if is_pdf and data is not None:
                save_tool_file(user_id, hist_id, filename, "application/pdf", data, None)
            try:
                report_pdf = render_pdf(
                    transform_report_html(
                        original_text, result_text,
                        {"tool_label": label, "title": title},
                    )
                )
                save_tool_file(
                    user_id, hist_id, filename, TRANSFORM_REPORT_MIME, report_pdf, None
                )
            except Exception:  # noqa: BLE001, S110
                pass  # gagal-aman: laporan dibangun on-demand di endpoint
    return res, hist_id


async def _job_run_transform(
    job_id: str, user_id: int | None, tool: str, title: str, text: str,
    data: bytes | None, filename: str | None, is_pdf: bool, opts: dict,
) -> None:
    try:
        _, hist_id = await run_in_threadpool(
            _store_transform_result, user_id, tool, title, text, data, filename,
            is_pdf, opts,
        )
        complete_job(job_id, hist_id)
    except Exception as exc:  # noqa: BLE001
        fail_job(job_id, _job_error(job_id, exc))


def _launch_transform_text(
    request: Request, tool: str, text: str, opts: dict,
) -> dict:
    _guard(text)
    slug, label = _TRANSFORM_META[tool]
    user = optional_user_from_request(request)
    uid = user["id"] if user else None
    title = text[:60].strip() or label
    job_id = _new_job(request, uid, slug, title)
    _spawn(_job_run_transform(job_id, uid, tool, title, text, None, None, False, opts))
    return {"job_id": job_id, "status": "processing"}


def _store_paraphrase_doc(
    user_id: int | None, title: str, original_text: str, data: bytes, filename: str | None,
    style: str,
) -> tuple[dict, int | None]:
    """Parafrase DOCX/PDF dengan format tetap; simpan hasil, laporan, lalu berkas asli."""
    from app.services.docformat.rewrite import paraphrase_docx, paraphrase_pdf

    is_pdf = (filename or "").lower().endswith(".pdf")
    out = (paraphrase_pdf if is_pdf else paraphrase_docx)(data, style)
    label = _TRANSFORM_META["paraphrase"][1]
    res = {
        "style": out.style,
        "original_text": out.original_text,
        "result_text": out.result_text,
        "tool_label": label,
        "has_original_pdf": is_pdf,
        "source_filename": filename,
        "paragraphs_total": out.total,
        "paragraphs_changed": out.changed,
        "result_formats": sorted(out.files),
        "summary": (
            f"{out.changed} dari {out.total} paragraf diparafrase, sisanya dipertahankan "
            "seperti asli."
        ),
    }
    hist_id = None
    if user_id is not None:
        hist_id = record_history(user_id, "paraphraser", title, original_text[:200], res)
        if hist_id:
            stem = (filename or "dokumen").rsplit(".", 1)[0]
            for fmt, blob in out.files.items():
                save_tool_file(
                    user_id, hist_id, f"hasil-{stem}.{fmt}", TRANSFORM_RESULT_MIME[fmt], blob
                )
            try:
                report_pdf = render_pdf(
                    transform_report_html(
                        out.original_text, out.result_text,
                        {"tool_label": label, "title": title},
                    )
                )
                save_tool_file(
                    user_id, hist_id, filename, TRANSFORM_REPORT_MIME, report_pdf, None
                )
            except Exception:  # noqa: BLE001, S110
                pass  # laporan dibangun on-demand di endpoint
            # Paling akhir: panel Informasi File membaca berkas terbaru.
            save_tool_file(
                user_id, hist_id, filename,
                "application/pdf" if is_pdf else _DOCX_MIME, data, None,
            )
    return res, hist_id


async def _job_run_paraphrase_doc(
    job_id: str, user_id: int | None, title: str, text: str, data: bytes,
    filename: str | None, style: str,
) -> None:
    try:
        _, hist_id = await run_in_threadpool(
            _store_paraphrase_doc, user_id, title, text, data, filename, style
        )
        complete_job(job_id, hist_id)
    except Exception as exc:  # noqa: BLE001
        fail_job(job_id, _job_error(job_id, exc))


async def _launch_transform_file(
    request: Request, tool: str, file: UploadFile, opts: dict,
) -> dict:
    data, text = await _read_pdf_upload(
        file, (".docx",) if tool == "paraphrase" else (), request, tool
    )
    is_pdf = (file.filename or "").lower().endswith(".pdf")
    slug, label = _TRANSFORM_META[tool]
    user = optional_user_from_request(request)
    uid = user["id"] if user else None
    title = file.filename or label
    job_id = _new_job(request, uid, slug, title)
    if tool == "paraphrase":
        _spawn(_job_run_paraphrase_doc(
            job_id, uid, title, text, data, file.filename, opts.get("style") or "standar"
        ))
    else:
        _spawn(
            _job_run_transform(job_id, uid, tool, title, text, data, file.filename, is_pdf, opts)
        )
    return {"job_id": job_id, "status": "processing"}


@router.post("/paraphrase-async")
async def paraphrase_async_ep(body: ParaphraseIn, request: Request) -> dict:
    return _launch_transform_text(request, "paraphrase", body.text, {"style": body.style})


@router.post("/paraphrase-file-async")
async def paraphrase_file_async_ep(  # noqa: B008
    request: Request,
    file: UploadFile = File(...),  # noqa: B008
    style: str = Form("standar"),  # noqa: B008
) -> dict:
    return await _launch_transform_file(request, "paraphrase", file, {"style": style})


@router.post("/humanize-async")
async def humanize_async_ep(body: TextIn, request: Request) -> dict:
    return _launch_transform_text(request, "humanize", body.text, {})


@router.post("/humanize-file-async")
async def humanize_file_async_ep(  # noqa: B008
    request: Request,
    file: UploadFile = File(...),  # noqa: B008
) -> dict:
    return await _launch_transform_file(request, "humanize", file, {})


@router.post("/rewrite-async")
async def rewrite_async_ep(body: RewriteIn, request: Request) -> dict:
    return _launch_transform_text(request, "rewrite", body.text, {"tone": body.tone})


@router.post("/rewrite-file-async")
async def rewrite_file_async_ep(  # noqa: B008
    request: Request,
    file: UploadFile = File(...),  # noqa: B008
    tone: str = Form("formal"),  # noqa: B008
) -> dict:
    return await _launch_transform_file(request, "rewrite", file, {"tone": tone})


@router.post("/improve-async")
async def improve_async_ep(body: ImproveIn, request: Request) -> dict:
    return _launch_transform_text(request, "improve", body.text, {"goal": body.goal})


@router.post("/improve-file-async")
async def improve_file_async_ep(  # noqa: B008
    request: Request,
    file: UploadFile = File(...),  # noqa: B008
    goal: str | None = Form(None),  # noqa: B008
) -> dict:
    return await _launch_transform_file(request, "improve", file, {"goal": goal})


@router.get("/transform-report/{history_id}")
def transform_report_ep(history_id: int, request: Request, dl: int = 0) -> Response:
    """Laporan PDF diff bersorotan untuk alat transformasi: sajikan cache bila
    ada, jika tidak bangun on-demand dari teks asli + hasil di riwayat."""
    user = optional_user_from_request(request)
    if not user:
        raise HTTPException(status_code=401, detail="Perlu login.")
    uid = user["id"]
    item = get_history_item(uid, history_id)
    if not item or item.get("tool") not in _TRANSFORM_SLUGS:
        raise HTTPException(status_code=404, detail="Riwayat tidak ditemukan.")
    result = item.get("result") or {}

    cached = get_tool_file_by_history(uid, history_id, TRANSFORM_REPORT_MIME)
    if cached and cached.get("data"):
        base = (cached.get("filename") or "laporan").rsplit(".", 1)[0]
        return _pdf_response(cached["data"], f"laporan-{base}.pdf", dl)

    original = result.get("original_text") or ""
    result_text = result.get("result_text") or result.get("result") or result.get("improved") or ""
    label = result.get("tool_label") or "Transformasi Teks"
    try:
        pdf = render_pdf(
            transform_report_html(
                original, result_text, {"tool_label": label, "title": item.get("title")}
            )
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="Render laporan gagal.") from exc
    try:
        save_tool_file(
            uid, history_id, result.get("source_filename"), TRANSFORM_REPORT_MIME, pdf, None
        )
    except Exception:  # noqa: BLE001, S110
        pass
    return _pdf_response(pdf, f"laporan-{history_id}.pdf", dl)


@router.get("/transform-result/{history_id}")
def transform_result_ep(
    history_id: int, request: Request, fmt: str = "pdf", dl: int = 0
) -> Response:
    """Berkas HASIL parafrase (format asli): PDF, atau Word untuk DOCX/PDF."""
    user = optional_user_from_request(request)
    if not user:
        raise HTTPException(status_code=401, detail="Perlu login.")
    if fmt not in TRANSFORM_RESULT_MIME:
        raise HTTPException(status_code=400, detail="Format harus pdf atau docx.")
    uid = user["id"]
    item = get_history_item(uid, history_id)
    if not item or item.get("tool") != "paraphraser":
        raise HTTPException(status_code=404, detail="Riwayat tidak ditemukan.")
    f = get_tool_file_by_history(uid, history_id, TRANSFORM_RESULT_MIME[fmt])
    if not f or not f.get("data"):
        raise HTTPException(status_code=404, detail="Berkas hasil tidak tersedia.")
    return _file_response(
        f["data"], "application/pdf" if fmt == "pdf" else _DOCX_MIME,
        f.get("filename") or f"hasil.{fmt}", dl,
    )


def _require_pdf_upload(filename: str | None, extra_ext: tuple[str, ...] = ()) -> None:
    """Plagiarism Checker hanya menerima PDF.

    Laporan berformat identik (sorotan langsung di atas halaman asli) HANYA bisa
    dibuat dari PDF. Word/DOCX tidak bisa dibuat laporan berformat-asli, dan
    mengonversinya otomatis ke PDF membuat tata letak & posisi sorotan tidak
    akurat. Maka berkas non-PDF ditolak dengan panduan jelas; pengguna dapat
    menempel teks (paste) bila hanya ingin skor, atau menyimpan dokumennya
    sebagai PDF lalu mengunggah ulang.
    """
    name = (filename or "").lower()
    if name.endswith((".pdf", *extra_ext)):
        return
    raise HTTPException(
        status_code=415,
        detail=(
            "Unggah berkas " + ", ".join(e.lstrip(".").upper() for e in (".pdf", *extra_ext)) + "."
            if extra_ext
            else (
                "Untuk Plagiarism Checker, unggah berkas PDF. Dokumen Word (.docx) "
                "tidak didukung karena laporan berformat identik tidak bisa dibuat. "
                "Simpan dokumen Anda sebagai PDF lalu unggah ulang — atau tempel "
                "teksnya langsung bila hanya ingin skor kemiripan."
            )
        ),
    )


def _clean_doc_title(raw: str | None, fallback: str = "") -> str:
    """Judul dokumen dari input user: buang karakter kontrol/spasi ganda, maks 200."""
    t = re.sub(r"[\x00-\x1f\x7f]+", " ", raw or "")
    t = re.sub(r"\s+", " ", t).strip()[:200]
    return t or fallback


def _title_hint_from_filename(filename: str | None) -> str:
    """Judul perkiraan dari nama berkas unggahan (banyak PDF akademik dinamai
    sesuai judulnya). Buang ekstensi & pemisah umum agar jadi query judul."""
    import os
    import re as _re

    stem = os.path.splitext(filename or "")[0]
    stem = _re.sub(r"[_\-]+", " ", stem)
    stem = _re.sub(r"\s+", " ", stem).strip()
    return stem


def _broad_timeout(elapsed: float) -> float:
    """Sisa anggaran fase luas: dipangkas agar total job tak melewati batas polling klien."""
    total = settings.online_total_budget_seconds
    return max(30.0, min(float(settings.online_budget_seconds), total - elapsed - 120))


def _semantic_budget(elapsed: float) -> float:
    total = settings.online_total_budget_seconds
    return max(20.0, min(float(settings.online_semantic_seconds - 25), total - elapsed))


async def _run_plagiarism_merged(
    text: str, top_k: int, title_hint: str = "", exclude: dict | None = None,
    user_id: int | None = None,
) -> dict:
    """Jalankan cek plagiarisme korpus lokal, lalu—bila diaktifkan—gabungkan
    sumber daring (tanpa-unduh) ke dalam skor yang sama. Galat daring tidak
    membatalkan laporan; cukup turun ke hasil korpus lokal saja. `title_hint`
    (mis. nama berkas) membantu menemukan paper terbit yang identik. `exclude`
    adalah pengaturan Exclude pra-pengecekan yang dikunci pada hasil."""
    extra: list[dict] = []
    providers: dict = {}
    rate_limited = begin_rate_limit_tracking()
    timings: dict[str, float] = {}
    skipped_broad: dict | None = None
    t_start = t_phase = time.monotonic()
    # Embedding dokumen (untuk korpus lokal) berjalan PARALEL dengan fase pencarian daring yang
    # terikat-jaringan, sehingga tak lagi menambah waktu di ujung job. Tak pernah melempar.
    embed_task = asyncio.ensure_future(run_in_threadpool(embed_query_vectors, text))

    def _lap(name: str) -> None:
        nonlocal t_phase
        now = time.monotonic()
        timings[name] = round(now - t_phase, 1)
        t_phase = now

    if settings.online_check_enabled:
        # 1) PASS IDENTITAS DULU (cepat, ~9–60 dtk): resolusi judul/DOI + unduh
        #    teks-penuh paper dokumen itu sendiri. WAJIB dijalankan SEBELUM
        #    pencarian luas, karena pencarian luas membanjiri Crossref/OpenAlex
        #    dengan ribuan permintaan → kueri identitas kena rate-limit (429)
        #    dan paper terbit milik user tak ditemukan. Mendahulukannya menjamin
        #    kandidat identitas selalu tertangkap, lalu digabung ke hasil luas.
        ident: list[dict] = []
        ident_ok = False
        try:
            ident = await asyncio.wait_for(
                identity_candidates(text, title_hint),
                timeout=max(30, settings.online_identity_budget_seconds),
            )
            ident_ok = True
        except Exception:  # noqa: BLE001
            logger.warning("Fase identitas gagal/timeout", exc_info=True)
            ident = []
        _lap("identity")
        # Satu paper OA sudah memuat hampir seluruh dokumen -> pencarian luas (80-90% waktu job)
        # tak mengubah kesimpulan; lewati. Pencocokan korpus lokal & semantik tetap berjalan.
        thr = settings.online_skip_broad_coverage
        if ident_ok and ident and thr > 0:
            cov, best = await run_in_threadpool(single_source_coverage, text, ident)
            if cov >= thr and best is not None:
                skipped_broad = {"coverage": round(cov, 1), "title": best.get("title")}
        # 2) Pencarian luas per-kalimat dengan sisa anggaran. Bila timeout, hasil
        #    identitas di atas tetap dipakai (laporan tak pernah kehilangan paper
        #    terbit hanya karena fase luas lambat).
        try:
            if skipped_broad is None:
                extra, providers = await asyncio.wait_for(
                    online_candidates(text, title_hint, skip_identity=ident_ok),
                    timeout=_broad_timeout(time.monotonic() - t_start),
                )
        except Exception:  # noqa: BLE001
            logger.warning("Fase pencarian luas gagal/timeout", exc_info=True)
            extra, providers = [], {}
        _lap("broad")
        # Gabungkan: dedup per DOI/judul, pertahankan teks-penuh TERPANJANG agar
        # cakupan pencocokan maksimal (paper terbit sering hanya lengkap dari
        # pass identitas).
        merged: dict[str, dict] = {}
        for cand in list(extra) + list(ident):
            if not cand.get("_fulltext") or not cand.get("title"):
                continue
            key = (cand.get("doi") or cand["title"]).lower().strip()
            cur = merged.get(key)
            if cur is None or len(cand["_fulltext"]) > len(cur.get("_fulltext") or ""):
                if cur is not None and not cand.get("_oa_url") and cur.get("_oa_url"):
                    cand["_oa_url"] = cur["_oa_url"]
                merged[key] = cand
        extra = list(merged.values())
    t_phase = time.monotonic()
    query_vectors = await embed_task
    _lap("embed_wait")
    res = await run_in_threadpool(
        check_plagiarism, text, top_k, extra, exclude, query_vectors, user_id
    )
    _lap("local_check")
    res["online_merged"] = bool(extra)
    # Parafrase: bandingkan MAKNA dengan teks penuh paper kandidat (kata-demi-kata sudah dicek
    # di atas). Gagal/lambat tidak boleh membatalkan laporan.
    if extra and settings.online_semantic_enabled:
        sem_budget = _semantic_budget(time.monotonic() - t_start)
        try:
            sem = await asyncio.wait_for(
                run_in_threadpool(
                    lambda: find_semantic_source(text, extra, res, budget_seconds=sem_budget)
                ),
                timeout=sem_budget + 30,
            )
        except Exception:  # noqa: BLE001
            # Jangan batalkan laporan, tetapi JANGAN ditelan diam-diam: kegagalan harus
            # terlihat di log agar bug seperti ini tak butuh reproduksi manual lagi.
            logger.warning("Deteksi parafrase semantik gagal", exc_info=True)
            sem = None
        if sem:
            res["semantic_match"] = sem
        _lap("semantic")
    res["online_timings"] = timings
    if skipped_broad:
        res["online_broad_skipped"] = skipped_broad
    logger.info(
        "Cek plagiarisme selesai: %s total=%.0fs openalex=%d",
        timings,
        sum(timings.values()),
        int(rate_limited.get("_oa_calls", 0)),
    )
    res["online_openalex_calls"] = int(rate_limited.get("_oa_calls", 0))
    if rate_limited.get(BUDGET_FLAG):
        res["online_budget_exhausted"] = True
    counts = {k: v for k, v in rate_limited.items() if not k.startswith("_")}
    if sum(counts.values()) >= RATE_LIMIT_NOTE_MIN:
        res["online_rate_limited"] = counts
    res["online_providers"] = [
        {"name": k, "hits": v} for k, v in sorted(providers.items(), key=lambda kv: -kv[1])
    ]
    # Cek karakter tersembunyi/homoglyph otomatis (pencocokan sudah memakai teks ternormalisasi).
    res["hidden_text"] = manipulation_summary(text)
    return res


@router.post("/plagiarism")
async def plagiarism_ep(body: PlagiarismIn, request: Request) -> dict:
    _guard(body.text)
    ex = body.exclude.model_dump() if body.exclude else None
    try:
        user = optional_user_from_request(request)
        res = await _run_plagiarism_merged(
            body.text, body.top_k, exclude=ex, user_id=user["id"] if user else None
        )
        _log(request, "plagiarism-checker", "Cek Plagiarisme", body.text[:200], res)
        return res
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="Cek plagiarisme gagal.") from exc


@router.post("/plagiarism-online")
async def plagiarism_online_ep(body: PlagiarismIn, request: Request) -> dict:
    """Pemeriksaan daring tanpa-unduh terhadap sumber akademik gratis
    (OpenAlex/Crossref/arXiv/Wikipedia + CORE bila diizinkan). Pelengkap
    korpus lokal; tidak menyimpan data sumber."""
    if not settings.online_check_enabled:
        raise HTTPException(status_code=503, detail="Cek daring dinonaktifkan.")
    _guard(body.text)
    try:
        res = await online_check(body.text)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="Cek daring gagal.") from exc
    return res


def _exclude_from_query(
    exclude_bibliography: bool, exclude_quotes: bool, exclude_min_percent: float
) -> dict:
    """Bangun pengaturan Exclude dari query param (untuk endpoint unggah berkas)."""
    return {
        "bibliography": bool(exclude_bibliography),
        "quotes": bool(exclude_quotes),
        "min_source_percent": max(0.0, min(100.0, float(exclude_min_percent or 0.0))),
    }


@router.post("/plagiarism-file")
async def plagiarism_file_ep(  # noqa: B008
    request: Request,
    file: UploadFile = File(...),  # noqa: B008
    top_k: int = 30,
    exclude_bibliography: bool = False,
    exclude_quotes: bool = False,
    exclude_min_percent: float = 0.0,
    doc_title: str = "",
) -> dict:
    """Cek plagiarisme dari BERKAS asli; simpan PDF asli di VM untuk laporan
    berformat identik (sorotan di atas dokumen asli)."""
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="Berkas kosong.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413, detail=f"Berkas melebihi {MAX_UPLOAD_BYTES // (1024 * 1024)} MB."
        )
    _require_pdf_upload(file.filename)
    try:
        text = extract_text(file.filename or "", data).strip()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not text:
        raise HTTPException(
            status_code=422,
            detail=(
                _SCAN_OTHER_TOOLS_MSG
                if is_scanned_pdf(data, text)
                else "Tidak ada teks yang dapat diekstrak."
            ),
        )
    _guard(text)
    ex = _exclude_from_query(exclude_bibliography, exclude_quotes, exclude_min_percent)
    try:
        _user = optional_user_from_request(request)
        _submit_corpus(_user, "plagiarism-checker", file.filename, text)
        res = await _run_plagiarism_merged(
            text, min(max(top_k, 1), 60), _title_hint_from_filename(file.filename), ex,
            _user["id"] if _user else None,
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="Cek plagiarisme gagal.") from exc

    is_pdf = (file.filename or "").lower().endswith(".pdf")
    title = _clean_doc_title(doc_title, file.filename or "Cek Plagiarisme")
    res["has_original_pdf"] = is_pdf
    res["source_filename"] = file.filename
    res["doc_title"] = title
    try:
        user = optional_user_from_request(request)
        if user:
            hist_id = record_history(
                user["id"], "plagiarism-checker", title, text[:200], res,
            )
            if hist_id and is_pdf:
                save_tool_file(
                    user["id"], hist_id, file.filename, "application/pdf", data,
                    res.get("content_sha256"),
                )
    except Exception:  # noqa: BLE001, S110
        pass
    return res


# ── Pekerjaan latar-belakang (async) untuk cek plagiarisme ───────────────────
# Menghindari koneksi HTTP panjang (rawan timeout proxy): submit → job_id →
# polling status. Pemrosesan berjalan di event loop backend.
_BG_TASKS: set = set()


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)


async def _job_run_text(
    job_id: str, user_id: int | None, text: str, top_k: int, title: str,
    exclude: dict | None = None,
) -> None:
    try:
        res = await _run_plagiarism_merged(text, top_k, exclude=exclude, user_id=user_id)
        res["doc_title"] = title
        hist_id = None
        if user_id is not None:
            hist_id = await run_in_threadpool(
                record_history, user_id, "plagiarism-checker", title, text[:200], res
            )
        complete_job(job_id, hist_id)
    except Exception as exc:  # noqa: BLE001
        fail_job(job_id, _job_error(job_id, exc))


async def _job_run_file(
    job_id: str, user_id: int | None, text: str, data: bytes, filename: str | None,
    is_pdf: bool, top_k: int, exclude: dict | None = None, doc_title: str = "",
    scanned: bool = False,
) -> None:
    try:
        if scanned:
            # PDF pindaian: OCR dulu (lama, di thread) -> PDF yang bisa dicari + teks.
            try:
                data, text = await run_in_threadpool(ocr_pdf, data)
            except (OcrUnavailableError, ValueError) as exc:
                fail_job(job_id, _job_error(job_id, exc))
                return
            if len(text.strip()) < 200:
                fail_job(
                    job_id,
                    "OCR tidak menemukan teks yang cukup pada PDF pindaian ini. "
                    "Pastikan pindaian jelas (tidak buram/miring) lalu unggah ulang.",
                )
                return
            _guard(text)
            if user_id is not None:
                user_corpus.submit(user_id, "plagiarism-checker", filename, text)
        res = await _run_plagiarism_merged(
            text, top_k, _title_hint_from_filename(filename), exclude, user_id
        )
        title = _clean_doc_title(doc_title, filename or "Cek Plagiarisme")
        res["has_original_pdf"] = is_pdf
        res["source_filename"] = filename
        res["doc_title"] = title
        if scanned:
            res["ocr_used"] = True
        hist_id = None
        if user_id is not None:
            hist_id = await run_in_threadpool(
                record_history, user_id, "plagiarism-checker", title, text[:200], res,
            )
            if hist_id and is_pdf:
                await run_in_threadpool(
                    save_tool_file, user_id, hist_id, filename, "application/pdf",
                    data, res.get("content_sha256"),
                )
        complete_job(job_id, hist_id)
    except Exception as exc:  # noqa: BLE001
        fail_job(job_id, _job_error(job_id, exc))


@router.post("/plagiarism-async")
async def plagiarism_async_ep(body: PlagiarismIn, request: Request) -> dict:
    """Mulai cek plagiarisme di latar belakang; kembalikan `job_id` segera."""
    _guard(body.text)
    user = optional_user_from_request(request)
    uid = user["id"] if user else None
    title = _clean_doc_title(body.title, body.text[:60].strip() or "Cek Plagiarisme")
    ex = body.exclude.model_dump() if body.exclude else None
    job_id = _new_billed_job(request, uid, "plagiarism-checker", title, body.text)
    _spawn(_job_run_text(job_id, uid, body.text, body.top_k, title, ex))
    return {"job_id": job_id, "status": "processing"}


@router.post("/plagiarism-file-async")
async def plagiarism_file_async_ep(  # noqa: B008
    request: Request,
    file: UploadFile = File(...),  # noqa: B008
    top_k: int = 30,
    exclude_bibliography: bool = False,
    exclude_quotes: bool = False,
    exclude_min_percent: float = 0.0,
    doc_title: str = "",
) -> dict:
    """Versi async dari cek berkas; kembalikan `job_id` segera."""
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="Berkas kosong.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413, detail=f"Berkas melebihi {MAX_UPLOAD_BYTES // (1024 * 1024)} MB."
        )
    _require_pdf_upload(file.filename)
    try:
        text = extract_text(file.filename or "", data).strip()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    scanned = is_scanned_pdf(data, text)
    if scanned and not ocr_available():
        if not text:
            raise HTTPException(status_code=422, detail=_SCAN_NO_OCR_MSG)
        scanned = False  # Tika sudah mendapat teks; lanjut tanpa sorotan di PDF asli
    if not text and not scanned:
        raise HTTPException(status_code=422, detail="Tidak ada teks yang dapat diekstrak.")
    _guard(text)
    user = optional_user_from_request(request)
    uid = user["id"] if user else None
    if not scanned:
        _submit_corpus(user, "plagiarism-checker", file.filename, text)
    is_pdf = (file.filename or "").lower().endswith(".pdf")
    ex = _exclude_from_query(exclude_bibliography, exclude_quotes, exclude_min_percent)
    title = _clean_doc_title(doc_title, file.filename or "Cek Plagiarisme")
    job_id = _new_billed_job(request, uid, "plagiarism-checker", title, text)
    _spawn(
        _job_run_file(
            job_id, uid, text, data, file.filename, is_pdf, min(max(top_k, 1), 60), ex,
            title, scanned,
        )
    )
    return {"job_id": job_id, "status": "processing"}


@router.get("/jobs/active")
def active_jobs_ep(request: Request) -> dict:
    """Job latar-belakang milik pengguna yang masih berjalan (pemulihan setelah refresh)."""
    user = optional_user_from_request(request)
    if not user:
        raise HTTPException(status_code=401, detail="Perlu login.")
    return {"items": list_active_jobs(user["id"])}


@router.get("/job/{job_id}")
def job_status_ep(job_id: str, request: Request) -> dict:
    """Status pekerjaan latar-belakang: processing | done | error."""
    user = optional_user_from_request(request)
    uid = user["id"] if user else None
    job = get_job(job_id, uid)
    if not job:
        raise HTTPException(status_code=404, detail="Job tidak ditemukan.")
    return job


@router.get("/plagiarism-report/{history_id}")
def plagiarism_report_ep(history_id: int, request: Request, dl: int = 0) -> Response:
    """Laporan PDF berformat identik dengan berkas asli (sorotan + sampul)."""
    user = optional_user_from_request(request)
    if not user:
        raise HTTPException(status_code=401, detail="Perlu login.")
    item = get_history_item(user["id"], history_id)
    if not item or item.get("tool") != "plagiarism-checker":
        raise HTTPException(status_code=404, detail="Riwayat tidak ditemukan.")
    f = get_tool_file_by_history(user["id"], history_id)
    if not f or not f.get("data"):
        raise HTTPException(
            status_code=404,
            detail="Dokumen asli tidak tersedia (kedaluwarsa atau bukan unggahan PDF).",
        )
    try:
        pdf = build_report_pdf(f["data"], item["result"] or {})
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="Render laporan gagal.") from exc
    base = (item.get("result") or {}).get("doc_title") or (
        (f.get("filename") or "laporan").rsplit(".", 1)[0]
    )
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip("-")[:80] or "laporan"
    name = f"laporan-integritas-{base}.pdf"
    disp = "attachment" if dl else "inline"
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'{disp}; filename="{name}"'},
    )


def _report_history(request: Request, history_id: int, expect_tool: str) -> dict:
    user = optional_user_from_request(request)
    if not user:
        raise HTTPException(status_code=401, detail="Perlu login.")
    item = get_history_item(user["id"], history_id)
    if not item or item.get("tool") != expect_tool:
        raise HTTPException(status_code=404, detail="Riwayat tidak ditemukan.")
    return item


def _content_disposition(name: str, dl: int) -> str:
    """Header unduhan (RFC 6266): nama seperti "Bab 1 – Pendahuluan.docx" bukan Latin-1 dan
    tanpa filename* membuat respons gagal (500)."""
    name = re.sub(r"[\x00-\x1f\x7f/\\\\]+", " ", name).strip() or "unduhan"
    plain = unicodedata.normalize("NFKD", re.sub("[\u2010-\u2015]", "-", name))
    plain = plain.encode("ascii", "ignore").decode().replace('"', "'")
    plain = re.sub(r"\s+", " ", plain).strip() or "unduhan"
    kind = "attachment" if dl else "inline"
    return f"{kind}; filename=\"{plain}\"; filename*=UTF-8''{quote(name, safe='')}"


def _file_response(data: bytes, media_type: str, name: str, dl: int) -> Response:
    return Response(
        content=data,
        media_type=media_type,
        headers={"Content-Disposition": _content_disposition(name, dl)},
    )


def _pdf_response(pdf: bytes, name: str, dl: int) -> Response:
    return _file_response(pdf, "application/pdf", name, dl)


@router.get("/ai-detect-report/{history_id}")
def ai_detect_report_ep(history_id: int, request: Request, dl: int = 0) -> Response:
    """Laporan PDF hasil deteksi AI dari riwayat pengguna.

    Urutan: (1) sajikan laporan overlay yang sudah di-cache (instan, dibangun
    saat deteksi) bila ada; (2) bila hanya PDF asli tersimpan, bangun overlay
    on-demand lalu cache untuk unduhan berikutnya; (3) bila tak ada PDF, pakai
    laporan HTML untuk teks tempel.
    """
    item = _report_history(request, history_id, "ai-detector")
    result = item.get("result") or {}
    user = optional_user_from_request(request)
    uid = user["id"] if user else None

    cached = get_tool_file_by_history(uid, history_id, AI_REPORT_MIME) if uid else None
    if cached and cached.get("data"):
        base = (cached.get("filename") or "laporan").rsplit(".", 1)[0]
        return _pdf_response(cached["data"], f"laporan-ai-detector-{base}.pdf", dl)

    orig = get_tool_file_by_history(uid, history_id, "application/pdf") if uid else None
    if orig and orig.get("data"):
        try:
            pdf = build_ai_report_pdf(orig["data"], result, {"title": item.get("title")})
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=502, detail="Render laporan gagal."
            ) from exc
        if uid:
            try:
                save_tool_file(
                    uid, history_id, orig.get("filename"), AI_REPORT_MIME, pdf, None
                )
            except Exception:  # noqa: BLE001, S110
                pass
        base = (orig.get("filename") or "laporan").rsplit(".", 1)[0]
        return _pdf_response(pdf, f"laporan-ai-detector-{base}.pdf", dl)

    try:
        html = ai_detector_report_html(result, {"title": item.get("title")})
        pdf = render_pdf(html)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="Render laporan gagal.") from exc
    return _pdf_response(pdf, f"laporan-ai-detector-{history_id}.pdf", dl)


@router.get("/grammar-report/{history_id}")
def grammar_report_ep(history_id: int, request: Request, dl: int = 0) -> Response:
    """Laporan PDF hasil pemeriksaan tata bahasa dari riwayat pengguna.

    Urutan sama seperti deteksi AI: (1) sajikan laporan overlay ber-cache
    (instan) bila ada; (2) bila hanya PDF asli tersimpan, bangun overlay
    on-demand lalu cache; (3) bila tak ada PDF, pakai laporan HTML untuk teks
    tempel.
    """
    item = _report_history(request, history_id, "grammar-checker")
    result = item.get("result") or {}
    user = optional_user_from_request(request)
    uid = user["id"] if user else None

    cached = (
        get_tool_file_by_history(uid, history_id, GRAMMAR_REPORT_MIME) if uid else None
    )
    if cached and cached.get("data"):
        base = (cached.get("filename") or "laporan").rsplit(".", 1)[0]
        return _pdf_response(cached["data"], f"laporan-grammar-{base}.pdf", dl)

    orig = get_tool_file_by_history(uid, history_id, "application/pdf") if uid else None
    if orig and orig.get("data"):
        try:
            pdf = build_grammar_report_pdf(
                orig["data"], result, {"title": item.get("title")}
            )
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=502, detail="Render laporan gagal."
            ) from exc
        if uid:
            try:
                save_tool_file(
                    uid, history_id, orig.get("filename"), GRAMMAR_REPORT_MIME, pdf, None
                )
            except Exception:  # noqa: BLE001, S110
                pass
        base = (orig.get("filename") or "laporan").rsplit(".", 1)[0]
        return _pdf_response(pdf, f"laporan-grammar-{base}.pdf", dl)

    try:
        html = grammar_report_html(result, {"title": item.get("title")})
        pdf = render_pdf(html)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="Render laporan gagal.") from exc
    return _pdf_response(pdf, f"laporan-grammar-{history_id}.pdf", dl)


@router.post("/rewrite")
def rewrite_ep(body: RewriteIn, request: Request) -> dict:
    _guard(body.text)
    try:
        res = rewrite(body.text, body.tone)
        _log(request, "ai-rewriter", "AI Rewriter", body.text[:200], res)
        return res
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="LLM gagal.") from exc


@router.post("/chat")
def chat_ep(body: ChatIn, request: Request) -> dict:
    total = sum(len(m.content) for m in body.messages)
    if total > MAX_CHARS:
        raise HTTPException(
            status_code=413,
            detail=f"Percakapan melebihi batas keamanan server ({MAX_CHARS:,} karakter).",
        )
    try:
        res = chat([m.model_dump() for m in body.messages], body.system)
        last = next((m.content for m in reversed(body.messages) if m.role == "user"), "")
        _log(request, "ai-chat", "AI Chat", last[:200], res)
        return res
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="LLM gagal.") from exc


@router.post("/grade")
def grade_ep(body: GradeIn, request: Request) -> dict:
    _guard(body.text)
    try:
        res = grade_essay(body.text, body.rubric)
        _log(request, "ai-grader", "AI Grader", body.text[:200], res)
        return res
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="LLM gagal.") from exc


@router.post("/reader-reactions")
def reader_reactions_ep(body: TextIn, request: Request) -> dict:
    _guard(body.text)
    try:
        res = reader_reactions(body.text)
        _log(request, "reader-reactions", "Reader Reactions", body.text[:200], res)
        return res
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="LLM gagal.") from exc


@router.post("/resume")
def resume_ep(body: ResumeIn, request: Request) -> dict:
    if len(body.info) > MAX_CHARS:
        raise HTTPException(
            status_code=413,
            detail=(
                f"Teks melebihi batas keamanan server ({MAX_CHARS:,} karakter). "
                "Pisahkan dokumen menjadi beberapa bagian."
            ),
        )
    try:
        res = build_resume(body.info, body.target_role)
        _log(request, "resume-builder", "Resume Builder", body.info[:200], res)
        return res
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="LLM gagal.") from exc


@router.post("/citations")
def citations_ep(body: CitationIn, request: Request) -> dict:
    _guard(body.text)
    try:
        res = find_citations(body.text, body.top_k)
        _log(request, "citation-finder", "Citation Finder", body.text[:200], res)
        return res
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="Pencarian sitasi gagal.") from exc


# Skor AI untuk selain Super Admin ditampilkan dalam pita 5 poin: angka sangat rinci
# memudahkan detektor dipakai sebagai "oracle" untuk menyetel teks sampai lolos.
_AI_BAND = 5
_AI_SCORE_KEYS = (
    "ai_probability", "raw_score", "stat_probability", "llm_probability",
    "model_probability", "emb_model_probability",
)


def _band(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return value
    return float(max(0, min(100, round(value / _AI_BAND) * _AI_BAND)))


def _public_ai_result(res: dict, exact: bool) -> dict:
    if exact:
        return res
    out = dict(res)
    for key in _AI_SCORE_KEYS:
        if key in out:
            out[key] = _band(out[key])
    if isinstance(out.get("binoculars_score"), (int, float)):
        out["binoculars_score"] = round(float(out["binoculars_score"]), 2)
    if isinstance(out.get("segments"), list):
        out["segments"] = [
            {**seg, "ai_probability": _band(seg.get("ai_probability"))}
            if isinstance(seg, dict) else seg
            for seg in out["segments"]
        ]
    out["score_band"] = _AI_BAND
    return out


def _exact_ai_scores(request: Request) -> bool:
    user = optional_user_from_request(request)
    return bool(user and user.get("is_admin"))


@router.post("/ai-detect")
def ai_detect_ep(body: TextIn, request: Request) -> dict:
    _guard(body.text)
    try:
        res = _public_ai_result(detect_ai(body.text), _exact_ai_scores(request))
        logged = {**res, "input_text": body.text}
        _log(request, "ai-detector", "AI Detector", body.text[:200], logged)
        return res
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="Deteksi AI gagal.") from exc


def _store_ai_file_result(
    user_id: int | None, text: str, data: bytes, filename: str | None, is_pdf: bool,
    exact: bool = False,
) -> tuple[dict, int | None]:
    """Jalankan deteksi AI pada teks penuh, simpan hasil + PDF asli (untuk laporan
    berformat identik dengan sorotan segmen). Mengembalikan (hasil, history_id)."""
    res = _public_ai_result(detect_ai(text), exact)
    res["has_original_pdf"] = is_pdf
    res["source_filename"] = filename
    logged = {**res, "input_text": text}
    hist_id = None
    if user_id is not None:
        hist_id = record_history(
            user_id, "ai-detector", filename or "AI Detector", text[:200], logged
        )
        if hist_id and is_pdf:
            save_tool_file(user_id, hist_id, filename, "application/pdf", data, None)
            # Bangun laporan overlay SEKARANG (di latar belakang job, bebas batas
            # proxy) lalu cache — agar unduhan nanti instan & tak kena 524.
            try:
                report_pdf = build_ai_report_pdf(data, logged, {"title": filename})
                save_tool_file(
                    user_id, hist_id, filename, AI_REPORT_MIME, report_pdf, None
                )
            except Exception:  # noqa: BLE001, S110
                pass  # gagal-aman: endpoint laporan akan membangun on-demand
    return res, hist_id


def _submit_corpus(user: dict | None, tool: str, filename: str | None, text: str) -> None:
    """Simpan teks berkas unggahan baru ke korpus pembanding (latar belakang)."""
    if user:
        user_corpus.submit(user["id"], tool, filename, text)


async def _read_pdf_upload(
    file: UploadFile, extra_ext: tuple[str, ...] = (), request: Request | None = None,
    tool: str = "upload",
) -> tuple[bytes, str]:
    """Baca unggahan PDF, validasi, ekstrak teks penuh (tanpa pemotongan)."""
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="Berkas kosong.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413, detail=f"Berkas melebihi {MAX_UPLOAD_BYTES // (1024 * 1024)} MB."
        )
    _require_pdf_upload(file.filename, extra_ext)
    try:
        text = extract_text(file.filename or "", data).strip()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not text:
        raise HTTPException(
            status_code=422,
            detail=(
                _SCAN_OTHER_TOOLS_MSG
                if is_scanned_pdf(data, text)
                else "Tidak ada teks yang dapat diekstrak."
            ),
        )
    _guard(text)
    if request is not None:
        _submit_corpus(optional_user_from_request(request), tool, file.filename, text)
    return data, text


@router.post("/ai-detect-file")
async def ai_detect_file_ep(  # noqa: B008
    request: Request,
    file: UploadFile = File(...),  # noqa: B008
) -> dict:
    """Deteksi AI dari BERKAS PDF asli; simpan PDF untuk laporan berformat identik
    (sorotan segmen di atas dokumen asli, seperti cek plagiarisme)."""
    data, text = await _read_pdf_upload(file, (), request, "ai-detector")
    is_pdf = (file.filename or "").lower().endswith(".pdf")
    try:
        user = optional_user_from_request(request)
        uid = user["id"] if user else None
        res, _ = await run_in_threadpool(
            _store_ai_file_result, uid, text, data, file.filename, is_pdf,
            bool(user and user.get("is_admin")),
        )
        return res
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="Deteksi AI gagal.") from exc


async def _job_run_ai_file(
    job_id: str, user_id: int | None, text: str, data: bytes, filename: str | None,
    is_pdf: bool, exact: bool = False,
) -> None:
    try:
        _, hist_id = await run_in_threadpool(
            _store_ai_file_result, user_id, text, data, filename, is_pdf, exact
        )
        complete_job(job_id, hist_id)
    except Exception as exc:  # noqa: BLE001
        fail_job(job_id, _job_error(job_id, exc))


@router.post("/ai-detect-file-async")
async def ai_detect_file_async_ep(  # noqa: B008
    request: Request,
    file: UploadFile = File(...),  # noqa: B008
) -> dict:
    """Versi async deteksi AI dari berkas; kembalikan `job_id` segera (aman dari
    timeout proxy untuk dokumen besar)."""
    data, text = await _read_pdf_upload(file, (), request, "ai-detector")
    is_pdf = (file.filename or "").lower().endswith(".pdf")
    user = optional_user_from_request(request)
    uid = user["id"] if user else None
    job_id = _new_billed_job(request, uid, "ai-detector", file.filename or "AI Detector", text)
    _spawn(_job_run_ai_file(
        job_id, uid, text, data, file.filename, is_pdf, bool(user and user.get("is_admin"))
    ))
    return {"job_id": job_id, "status": "processing"}


@router.post("/authorship")
def authorship_ep(body: AuthorshipIn, request: Request) -> dict:
    _guard(body.text)
    try:
        res = analyze_authorship(body.text, body.compare)
        _log(request, "authorship", "Authorship", body.text[:200], res)
        return res
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="Analisis kepenulisan gagal.") from exc


@router.post("/toc")
def toc_ep(body: TextIn, request: Request) -> dict:
    _guard(body.text)
    try:
        res = generate_toc(body.text)
        _log(request, "daftar-isi", "Daftar Isi Otomatis", body.text[:200], res)
        return res
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="LLM gagal.") from exc


def _store_toc_result(
    user_id: int | None, text: str, data: bytes | None, filename: str | None, is_pdf: bool,
) -> tuple[dict, int | None]:
    """Susun Daftar Isi, simpan riwayat + PDF asli (bila ada), bangun & cache
    laporan Daftar Isi PDF."""
    res = generate_toc(text)
    res["has_original_pdf"] = is_pdf
    res["source_filename"] = filename
    title = filename or "Daftar Isi Otomatis"
    hist_id = None
    if user_id is not None:
        hist_id = record_history(user_id, "daftar-isi", title, text[:200], res)
        if hist_id:
            if is_pdf and data is not None:
                save_tool_file(user_id, hist_id, filename, "application/pdf", data, None)
            try:
                report_pdf = render_pdf(toc_report_html(res, {"title": title}))
                save_tool_file(
                    user_id, hist_id, filename, TOC_REPORT_MIME, report_pdf, None
                )
            except Exception:  # noqa: BLE001, S110
                pass
    return res, hist_id


async def _job_run_toc(
    job_id: str, user_id: int | None, text: str, data: bytes | None,
    filename: str | None, is_pdf: bool,
) -> None:
    try:
        _, hist_id = await run_in_threadpool(
            _store_toc_result, user_id, text, data, filename, is_pdf
        )
        complete_job(job_id, hist_id)
    except Exception as exc:  # noqa: BLE001
        fail_job(job_id, _job_error(job_id, exc))


@router.post("/toc-async")
async def toc_async_ep(body: TextIn, request: Request) -> dict:
    _guard(body.text)
    user = optional_user_from_request(request)
    uid = user["id"] if user else None
    job_id = _new_job(request, uid, "daftar-isi", body.text[:60].strip() or "Daftar Isi Otomatis")
    _spawn(_job_run_toc(job_id, uid, body.text, None, None, False))
    return {"job_id": job_id, "status": "processing"}


@router.post("/toc-file-async")
async def toc_file_async_ep(  # noqa: B008
    request: Request,
    file: UploadFile = File(...),  # noqa: B008
) -> dict:
    data, text = await _read_pdf_upload(file, (), request, "daftar-isi")
    is_pdf = (file.filename or "").lower().endswith(".pdf")
    user = optional_user_from_request(request)
    uid = user["id"] if user else None
    job_id = _new_job(request, uid, "daftar-isi", file.filename or "Daftar Isi Otomatis")
    _spawn(_job_run_toc(job_id, uid, text, data, file.filename, is_pdf))
    return {"job_id": job_id, "status": "processing"}


@router.get("/toc-report/{history_id}")
def toc_report_ep(history_id: int, request: Request, dl: int = 0) -> Response:
    """Laporan PDF Daftar Isi: sajikan cache bila ada, jika tidak bangun on-demand."""
    item = _report_history(request, history_id, "daftar-isi")
    result = item.get("result") or {}
    user = optional_user_from_request(request)
    uid = user["id"] if user else None

    cached = get_tool_file_by_history(uid, history_id, TOC_REPORT_MIME) if uid else None
    if cached and cached.get("data"):
        base = (cached.get("filename") or "daftar-isi").rsplit(".", 1)[0]
        return _pdf_response(cached["data"], f"laporan-daftar-isi-{base}.pdf", dl)

    try:
        pdf = render_pdf(toc_report_html(result, {"title": item.get("title")}))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="Render laporan gagal.") from exc
    if uid:
        try:
            save_tool_file(
                uid, history_id, result.get("source_filename"), TOC_REPORT_MIME, pdf, None
            )
        except Exception:  # noqa: BLE001, S110
            pass
    return _pdf_response(pdf, f"laporan-daftar-isi-{history_id}.pdf", dl)


@router.post("/improve")
def improve_ep(body: ImproveIn, request: Request) -> dict:
    _guard(body.text)
    try:
        res = improve_document(body.text, body.goal)
        _log(request, "perbaikan-dokumen", "Perbaikan Dokumen", body.text[:200], res)
        return res
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="LLM gagal.") from exc


_HIDDEN_DOCX_MIME = "application/x-icalora-hidden-text-docx"


def _store_hidden_result(
    user_id: int | None, title: str, preview: str, filename: str | None,
    text: str | None, data: bytes | None,
) -> tuple[dict, int | None]:
    from app.services.hidden_text.job import run_file, run_text

    res, docx = run_text(text) if data is None else run_file(filename or "", data)
    res["source_filename"] = filename
    hist_id = None
    if user_id is not None:
        hist_id = record_history(user_id, "hidden-text", title, preview[:200], res)
        if hist_id:
            stem = (filename or "dokumen").rsplit(".", 1)[0]
            save_tool_file(user_id, hist_id, f"koreksi-{stem}.docx", _HIDDEN_DOCX_MIME, docx)
    return res, hist_id


async def _job_run_hidden(
    job_id: str, user_id: int | None, title: str, preview: str, filename: str | None,
    text: str | None, data: bytes | None,
) -> None:
    try:
        _, hist_id = await run_in_threadpool(
            _store_hidden_result, user_id, title, preview, filename, text, data
        )
        complete_job(job_id, hist_id)
    except Exception as exc:  # noqa: BLE001
        fail_job(job_id, _job_error(job_id, exc))


@router.post("/hidden-text-async")
async def hidden_text_async_ep(body: HiddenTextIn, request: Request) -> dict:
    _guard(body.text)
    user = optional_user_from_request(request)
    uid = user["id"] if user else None
    title = body.text[:60].strip() or "Cek Hidden Text & Typo"
    job_id = _new_job(request, uid, "hidden-text", title)
    _spawn(_job_run_hidden(job_id, uid, title, body.text, None, body.text, None))
    return {"job_id": job_id, "status": "processing"}


@router.post("/hidden-text-file-async")
async def hidden_text_file_async_ep(  # noqa: B008
    request: Request,
    file: UploadFile = File(...),  # noqa: B008
) -> dict:
    """Berkas PDF/DOCX/TXT: koreksi seluruh dokumen + deteksi teks tersembunyi."""
    data, text = await _read_pdf_upload(
        file, (".docx", ".txt", ".md", ".csv", ".tex"), request, "hidden-text"
    )
    user = optional_user_from_request(request)
    uid = user["id"] if user else None
    title = file.filename or "Cek Hidden Text & Typo"
    job_id = _new_job(request, uid, "hidden-text", title)
    _spawn(_job_run_hidden(job_id, uid, title, text, file.filename, None, data))
    return {"job_id": job_id, "status": "processing"}


@router.get("/hidden-text-result/{history_id}")
def hidden_text_result_ep(history_id: int, request: Request, dl: int = 1) -> Response:
    """Unduh berkas Word hasil koreksi."""
    user = optional_user_from_request(request)
    if not user:
        raise HTTPException(status_code=401, detail="Perlu login.")
    uid = user["id"]
    item = get_history_item(uid, history_id)
    if not item or item.get("tool") != "hidden-text":
        raise HTTPException(status_code=404, detail="Riwayat tidak ditemukan.")
    f = get_tool_file_by_history(uid, history_id, _HIDDEN_DOCX_MIME)
    if not f or not f.get("data"):
        raise HTTPException(status_code=404, detail="Berkas Word tidak tersedia.")
    return _file_response(f["data"], _DOCX_MIME, f.get("filename") or "koreksi.docx", dl)


@router.post("/hidden-text")
def hidden_text_ep(body: HiddenTextIn, request: Request) -> dict:
    _guard(body.text)
    try:
        res = check_hidden_text(body.text, body.check_typos)
        _log(request, "hidden-text", "Cek Hidden Text & Typo", body.text[:200], res)
        return res
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="Pemindaian gagal.") from exc


@router.post("/doc-chat")
def doc_chat_ep(body: DocChatIn, request: Request) -> dict:
    total = len(body.context) + sum(len(m.content) for m in body.messages)
    if total > MAX_CHARS * 2:
        raise HTTPException(status_code=413, detail="Dokumen + percakapan terlalu panjang.")
    try:
        res = doc_chat(body.context, [m.model_dump() for m in body.messages])
        last = next((m.content for m in reversed(body.messages) if m.role == "user"), "")
        _log(request, "chat-pdf", "Chat PDF", last[:200], res)
        return res
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="LLM gagal.") from exc


@router.post("/publikasi")
def publikasi_ep(body: PublikasiIn, request: Request) -> dict:
    _guard(body.text)
    try:
        res = recommend_journals(body.text, body.top_k)
        _log(request, "publikasi-jurnal", "Publikasi Jurnal", body.text[:200], res)
        return res
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="Rekomendasi publikasi gagal.") from exc


@router.post("/transcribe")
async def transcribe_ep(
    request: Request,
    file: UploadFile = File(...),  # noqa: B008
    language: str | None = None,
) -> dict:
    if not is_supported(file.filename or ""):
        raise HTTPException(
            status_code=422,
            detail="Format tidak didukung. Gunakan mp3/wav/m4a/ogg/mp4/webm, dll.",
        )
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="Berkas kosong.")
    if len(data) > MAX_AUDIO_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Berkas melebihi {MAX_AUDIO_BYTES // (1024 * 1024)} MB.",
        )
    try:
        res = await asyncio.wait_for(
            run_in_threadpool(transcribe_audio, file.filename or "audio", data, language),
            timeout=TRANSCRIBE_TIMEOUT,
        )
    except asyncio.TimeoutError as exc:
        raise HTTPException(
            status_code=504,
            detail=(
                f"Transkripsi melebihi batas waktu {TRANSCRIBE_TIMEOUT} dtk. "
                "Coba berkas lebih pendek."
            ),
        ) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="Transkripsi gagal.") from exc
    _log(request, "transkrip-audio", "Transkrip Audio", file.filename or "audio", res)
    return res


class ReportPdfIn(BaseModel):
    html: str = Field(..., min_length=1)
    filename: str = Field(default="laporan.pdf", max_length=120)


@router.post("/report-pdf")
async def report_pdf_ep(body: ReportPdfIn) -> Response:
    if len(body.html.encode("utf-8")) > MAX_HTML_BYTES:
        raise HTTPException(status_code=413, detail="Konten laporan terlalu besar.")
    name = body.filename.strip() or "laporan.pdf"
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    try:
        pdf = render_pdf(body.html)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="Render PDF gagal.") from exc
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )
