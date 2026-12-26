"""Parafrase dokumen DOCX/PDF: isi berubah, tata letak tetap."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from app.services.docformat import docx_edit
from app.services.docformat.common import paraphrase_ok
from app.services.docformat.pdf_edit import PdfEditor
from app.services.docformat.pdf_to_docx import build_docx
from app.services.llm.tasks import paraphrase_units

logger = logging.getLogger(__name__)

# Job dihentikan server pada 25 menit; sisakan waktu untuk menulis berkas dan laporan.
BUDGET_SECONDS = 1080.0

_NO_PROSE = (
    "Tidak ditemukan paragraf isi yang bisa diparafrase. Judul, tabel, keterangan gambar, dan "
    "daftar pustaka memang tidak diubah."
)


@dataclass
class DocResult:
    style: str
    original_text: str
    result_text: str
    total: int
    changed: int
    files: dict[str, bytes] = field(default_factory=dict)


def paraphrase_docx(data: bytes, style: str) -> DocResult:
    doc = docx_edit.open_docx(data)
    before = docx_edit.full_text(doc)
    units = docx_edit.collect_units(doc)
    if not units:
        raise ValueError(_NO_PROSE)
    key, outs = paraphrase_units(
        [u.text for u in units], style, lambda i, t: paraphrase_ok(units[i].text, t),
        BUDGET_SECONDS,
    )
    for unit, out in zip(units, outs, strict=True):
        if out is not None:
            unit.apply(out)
    changed = sum(o is not None for o in outs)
    _require_change(changed)
    return DocResult(key, before, docx_edit.full_text(doc), len(units), changed,
                     {"docx": docx_edit.save_docx(doc)})


def paraphrase_pdf(data: bytes, style: str) -> DocResult:
    ed = PdfEditor(data)
    before = ed.full_text()
    paras = ed.editable()
    if not paras:
        raise ValueError(_NO_PROSE)
    key, outs = paraphrase_units(
        [p.text for p in paras], style,
        lambda i, t: paraphrase_ok(paras[i].text, t) and ed.layout(paras[i], t) is not None,
        BUDGET_SECONDS,
    )
    for par, out in zip(paras, outs, strict=True):
        par.new_text = out
    ed.drop_harmful()  # sebelum versi Word dibuat, supaya isi PDF dan Word sama
    changed = sum(par.new_text is not None for par in paras)
    _require_change(changed)
    files: dict[str, bytes] = {}
    try:
        # Sebelum apply(): gambar dan tabel diambil dari halaman yang belum diubah.
        files["docx"] = build_docx(ed)
    except Exception:  # noqa: BLE001 - versi Word hanya pelengkap; PDF tetap diberikan
        logger.exception("versi Word dari PDF gagal dibuat")
    ed.apply()
    files["pdf"] = ed.save()
    return DocResult(key, before, ed.full_text(), len(paras), changed, files)


def _require_change(changed: int) -> None:
    if not changed:
        raise RuntimeError("LLM tidak menghasilkan parafrase yang valid")
