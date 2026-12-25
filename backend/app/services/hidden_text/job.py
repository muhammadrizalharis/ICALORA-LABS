"""Hasil lengkap Cek Hidden Text & Typo untuk teks tempel dan berkas."""

from __future__ import annotations

from app.services.docformat.pdf_to_docx import text_to_docx
from app.services.hidden_text import check_hidden_text
from app.services.hidden_text.docfile import check_file
from app.services.hidden_text.typos import TypoReport, correct_text

TEXT_EXT = (".txt", ".md", ".csv", ".tex")


def _summary(report: TypoReport, hidden: list[dict]) -> str:
    n = len(report.items)
    typo = (
        f"{n} jenis kesalahan ejaan/tanda baca/spasi diperbaiki"
        if n else "Tidak ditemukan kesalahan ejaan, tanda baca, atau spasi"
    )
    skipped = report.paragraphs_total - report.paragraphs_checked
    note = (
        f" ({report.paragraphs_checked} dari {report.paragraphs_total} paragraf diperiksa; "
        "sisanya terlalu pendek, daftar pustaka, atau tidak sempat diproses)"
        if skipped > 0 else ""
    )
    hid = f"; {len(hidden)} teks tersembunyi ditemukan di berkas" if hidden else ""
    return typo + note + hid + "."


def _result(base: dict, corrected: str, report: TypoReport, hidden: list[dict]) -> dict:
    risk = base["risk"]
    if hidden:
        risk = "tinggi"
    return {
        **base,
        "risk": risk,
        "typos": report.items,
        "corrected_text": corrected,
        "hidden_content": hidden,
        "paragraphs_total": report.paragraphs_total,
        "paragraphs_checked": report.paragraphs_checked,
        "summary": _summary(report, hidden),
        "has_docx": True,
    }


def run_text(text: str) -> tuple[dict, bytes]:
    base = check_hidden_text(text, check_typos=False)
    corrected, report = correct_text(base["cleaned_text"])
    return _result(base, corrected, report, []), text_to_docx(corrected)


def run_file(filename: str, data: bytes) -> tuple[dict, bytes]:
    name = (filename or "").lower()
    if name.endswith(TEXT_EXT):
        from app.services.file_extract import extract_text

        return run_text(extract_text(filename, data))
    fr = check_file(filename, data)
    base = check_hidden_text(fr.original_text, check_typos=False)
    return _result(base, fr.corrected_text, fr.report, fr.hidden), fr.docx
