"""Versi Word dari PDF: teks, tabel, dan gambar bisa diedit; tata letak mendekati aslinya."""

from __future__ import annotations

import io
import logging
import re

import pymupdf
from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor

from app.services.docformat.common import MARK_RE, one_line, word_count
from app.services.docformat.docx_edit import save_docx
from app.services.docformat.pdf_edit import Line, Para, PdfEditor, Style

logger = logging.getLogger(__name__)

_WORD_FONTS = {"serif": "Times New Roman", "sans": "Arial", "mono": "Courier New",
               "calibri": "Calibri", "cambria": "Cambria"}
_BAD_XML_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff\ud800-\udfff]")


def _add_run(p, text: str, st: Style | None, size: float) -> None:
    text = _BAD_XML_RE.sub("", text)
    if not text:
        return
    run = p.add_run(text)
    run.font.size = Pt(round(size * 2) / 2)
    if st is None:
        return
    name = _WORD_FONTS[st.family]
    run.font.name = name
    run._element.rPr.rFonts.set(qn("w:eastAsia"), name)
    run.bold, run.italic = st.bold or None, st.italic or None
    if st.shift:
        run.font.superscript = st.shift > 0 or None
        run.font.subscript = st.shift < 0 or None
    if st.color and st.color != 0xFFFFFF:
        run.font.color.rgb = RGBColor.from_string(f"{st.color:06X}")


def has_inline_formula(par: Para) -> bool:
    """Simbol tersimpan terpisah dari kalimatnya, jadi urutan dan spasi hurufnya tak pasti."""
    return any(ln.pierced for ln in par.lines)


def raw_text(ed: PdfEditor, par: Para) -> str:
    page = ed.doc[par.lines[0].page]
    return one_line(" ".join(
        page.get_textbox(pymupdf.Rect(ln.x0 - 1, ln.y0, ln.x1 + 1, ln.y1)) for ln in par.lines
    ))


def _add_para(doc, ed: PdfEditor, par: Para) -> None:
    p = doc.add_paragraph()
    fmt = p.paragraph_format
    fmt.space_before = Pt(0)
    fmt.space_after = Pt(4)
    first = par.lines[0]
    page = ed.doc[first.page]
    left = min(ln.x0 for ln in par.lines)
    width = page.rect.width
    mid = (first.x0 + max(ln.x1 for ln in par.lines)) / 2
    if len(par.lines) <= 3 and left > 0.16 * width and abs(mid - width / 2) < 0.02 * width:
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    elif ed._justified(par):
        p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
    if len(par.lines) > 1 and not par.prefix:
        indent = first.x0 - par.lines[1].x0
        if 0.9 * par.size < indent < 6 * par.size and p.alignment != WD_ALIGN_PARAGRAPH.CENTER:
            fmt.first_line_indent = Pt(indent)
    if par.prefix:
        _add_run(p, par.prefix, par.base_style, par.size)
    if has_inline_formula(par) and par.new_text is None:
        _add_run(p, raw_text(ed, par), par.base_style, par.size)
        return
    text = par.new_text if par.new_text is not None else par.text
    pos = 0
    for m in MARK_RE.finditer(text):
        _add_run(p, text[pos: m.start()], par.base_style, par.size)
        obj = par.objects.get(int(m.group(1)), [])
        for k, (t, st) in enumerate(obj):
            t = t.lstrip() if k == 0 else t
            _add_run(p, t.rstrip() if k == len(obj) - 1 else t, st, par.size)
        pos = m.end()
    _add_run(p, text[pos:], par.base_style, par.size)


def _add_picture(doc, png: bytes, width: float, max_width: float) -> None:
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.add_run().add_picture(io.BytesIO(png), width=Pt(min(width, max_width)))


def _clip(page: pymupdf.Page, box: pymupdf.Rect) -> bytes:
    return page.get_pixmap(clip=box, dpi=200).tobytes("png")


def _add_table(doc, rows: list[list[str]], size: float) -> None:
    cols = max(len(r) for r in rows)
    table = doc.add_table(rows=len(rows), cols=cols)
    table.style = "Table Grid"
    for r, row in enumerate(rows):
        for c, cell in enumerate(row):
            p = table.cell(r, c).paragraphs[0]
            p.paragraph_format.space_after = Pt(0)
            _add_run(p, one_line(cell or ""), Style("serif", r == 0, False, 0), size)
    doc.add_paragraph().paragraph_format.space_after = Pt(2)


def _columns(lines: list[Line]) -> list[tuple[float, float]]:
    """Rentang kolom dari sel-sel yang saling bertumpuk secara horizontal."""
    out: list[list[float]] = []
    for x0, x1 in sorted((ln.x0, ln.x1) for ln in lines):
        if out and x0 <= out[-1][1] + 1:
            out[-1][1] = max(out[-1][1], x1)
        else:
            out.append([x0, x1])
    return [(a, b) for a, b in out]


def _grid_rows(paras: list[Para]) -> list[list[str]] | None:
    """Tabel tanpa garis tegak: baris yang selnya sejajar disusun menjadi baris tabel."""
    lines = sorted((ln for p in paras for ln in p.lines), key=lambda ln: (ln.base, ln.x0))
    cols = _columns(lines)
    rows: list[list[Line]] = []
    for ln in lines:
        if rows and abs(rows[-1][0].base - ln.base) < 0.5 * ln.size:
            rows[-1].append(ln)
        else:
            rows.append([ln])
    if len(cols) < 2 or len(rows) < 2:
        return None
    out = []
    for row in rows:
        cells = [""] * len(cols)
        for ln in row:
            k = next(i for i, (a, b) in enumerate(cols) if a - 1 <= ln.x0 <= b + 1)
            cells[k] = f"{cells[k]} {ln.text}".strip()
        out.append(cells)
    return out


def _is_cell(par: Para, others: list[Para]) -> bool:
    """Teks pendek yang punya tetangga pada garis dasar yang sama = sel tabel."""
    if len(par.lines) > 1 or word_count(par.text) >= 12:
        return False
    a = par.lines[0]
    return any(
        o is not par and len(o.lines) == 1 and abs(o.lines[0].base - a.base) < 0.4 * a.size
        for o in others
    )


def _is_formula(par: Para) -> bool:
    spans = [s for ln in par.lines for s in ln.spans]
    return word_count(par.text) < 6 and (
        any(s.math for s in spans)
        or any(ln.pierced for ln in par.lines)
        or bool(re.search(r"[=∑Σ√∫∂∇‖|⎧⎨⎩]", par.text))
    )


def _formula_end(mine: list[Para], i: int) -> int:
    """Indeks setelah rumus yang mulai di `i`: potongan pendek yang saling berdekatan disatukan."""
    if not _is_formula(mine[i]):
        return i
    j = i + 1
    while j < len(mine) and word_count(mine[j].text) < 4:
        near = _bbox(mine[i:j]) + (-400, -9, 400, 9)
        if not near.intersects(_bbox([mine[j]])) or mine[j].base_style.bold:
            break
        j += 1
    return j


def _running_text(par: Para, height: float) -> bool:
    """Kepala/kaki halaman dan nomor halaman; di Word akan mengganggu alur teks."""
    if len(par.lines) > 1 or par.editable:
        return False
    ln = par.lines[0]
    if ln.y1 < 0.06 * height or ln.y0 > 0.94 * height:
        return True
    edge = ln.y1 < 0.12 * height or ln.y0 > 0.86 * height
    return edge and bool(re.fullmatch(r"\s*(?:\d{1,4}|[ivxlc]{1,6})\s*", ln.text))


def _bbox(paras: list[Para]) -> pymupdf.Rect:
    lines = [ln for p in paras for ln in p.lines]
    return pymupdf.Rect(min(ln.x0 for ln in lines), min(ln.y0 for ln in lines),
                        max(ln.x1 for ln in lines), max(ln.y1 for ln in lines))


def _figures(page: pymupdf.Page, tables: list[pymupdf.Rect]) -> list[tuple[pymupdf.Rect, bytes]]:
    """Gambar raster dan grafik vektor di halaman (tanpa tabel dan garis hias)."""
    boxes = [pymupdf.Rect(i["bbox"]) & page.rect for i in page.get_image_info()]
    try:
        boxes += page.cluster_drawings()
    except Exception:  # noqa: BLE001 - grafik vektor rumit dilewati, gambar raster tetap ada
        logger.warning("cluster_drawings gagal", exc_info=True)
    merged: list[pymupdf.Rect] = []
    for b in sorted(boxes, key=lambda r: -abs(r)):
        if b.width < 24 or b.height < 24 or any(b.intersects(t) for t in tables):
            continue
        if any(b.intersects(m) for m in merged):
            continue
        merged.append(b)
    return [(b, _clip(page, b)) for b in merged]


def build_docx(ed: PdfEditor) -> bytes:
    """Susun DOCX dari isi PdfEditor (memakai teks baru pada paragraf yang sudah diganti)."""
    doc = Document()
    first = ed.doc[0].rect
    sec = doc.sections[0]
    sec.page_width, sec.page_height = Pt(first.width), Pt(first.height)
    margin = max(36.0, min((ln.x0 for lines in ed.lines.values() for ln in lines), default=72.0))
    margin = min(margin, 90.0)
    sec.left_margin = sec.right_margin = Pt(margin)
    sec.top_margin = sec.bottom_margin = Pt(64)
    room = first.width - 2 * margin
    doc.styles["Normal"].font.name = "Times New Roman"

    for page in ed.doc:
        mine = [p for p in ed.paras if p.lines[0].page == page.number]
        height = page.rect.height
        mine = [p for p in mine if not _running_text(p, height)]
        extras: list[tuple[pymupdf.Rect, str, object]] = []
        for box in ed.tables[page.number]:
            extras.append((box, "table", None))
        for box, png in _figures(page, ed.tables[page.number]):
            extras.append((box, "figure", png))
            mine = [p for p in mine if not box.contains(_bbox([p]).tl + (1, 1))]
        i = 0
        while i < len(mine):
            par = mine[i]
            top = _bbox([par]).y0
            for ex in [e for e in extras if e[0].y1 <= top + 4]:
                _emit_extra(doc, page, ex, room)
                extras.remove(ex)
            j = _formula_end(mine, i)
            if j > i:
                _emit_group(doc, page, mine[i:j], "formula", room)
                i = j
                continue
            while j < len(mine) and _is_cell(mine[j], mine):
                j += 1
            if j > i:
                _emit_group(doc, page, mine[i:j], "grid", room)
                i = j
                continue
            _add_para(doc, ed, par)
            i += 1
        for ex in extras:
            _emit_extra(doc, page, ex, room)
    return save_docx(doc)


def _emit_extra(doc, page, ex, room: float) -> None:
    box, kind, png = ex
    if kind == "figure":
        _add_picture(doc, png, box.width, room)
        return
    found = page.find_tables(clip=box + (-2, -2, 2, 2))
    if found.tables:
        rows = [[c or "" for c in r] for r in found.tables[0].extract()]
        if rows and any(any(r) for r in rows):
            _add_table(doc, rows, 9)
            return
    _add_picture(doc, _clip(page, box), box.width, room)


def _emit_group(doc, page, group: list[Para], kind: str, room: float) -> None:
    if kind == "grid":
        rows = _grid_rows(group)
        if rows:
            _add_table(doc, rows, group[0].size)
            return
    box = _bbox(group) + (-4, -5, 4, 6)
    _add_picture(doc, _clip(page, box), box.width, room)


def text_to_docx(text: str, title: str | None = None) -> bytes:
    """DOCX sederhana dari teks tempel: satu paragraf per baris."""
    doc = Document()
    doc.styles["Normal"].font.name = "Times New Roman"
    doc.styles["Normal"].font.size = Pt(12)
    if title:
        doc.core_properties.title = title[:200]
    for line in text.split("\n"):
        p = doc.add_paragraph(_BAD_XML_RE.sub("", line))
        p.paragraph_format.space_after = Pt(6)
    return save_docx(doc)
