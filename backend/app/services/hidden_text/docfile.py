"""Teks tersembunyi di berkas (DOCX/PDF) dan koreksi typo langsung di dalam DOCX.

Hanya temuan yang pasti yang dilaporkan: lebih baik terlewat daripada menuduh.
"""

from __future__ import annotations

import io
import logging
import re
from dataclasses import dataclass

import pymupdf
from docx.oxml.ns import qn

from app.services.docformat import docx_edit
from app.services.docformat.common import one_line
from app.services.docformat.pdf_edit import PdfEditor
from app.services.docformat.pdf_to_docx import build_docx, has_inline_formula, raw_text
from app.services.hidden_text import _BIDI, _HOMOGLYPHS, _INVISIBLE
from app.services.hidden_text.typos import Edit, TypoReport, find_corrections

logger = logging.getLogger(__name__)

_T, _R, _P, _RPR = qn("w:t"), qn("w:r"), qn("w:p"), qn("w:rPr")
_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_INDEX_FIELD_RE = re.compile(r"^\s*(?:XE|TC|TA|INDEX|TOC|TOA|PAGEREF|NOTEREF)\b", re.IGNORECASE)
_TOC_STYLE_RE = re.compile(r"^(?:toc|index|table of|daftar isi|tabel isi)", re.IGNORECASE)
_WORD_NS_BOOL_OFF = {"0", "false", "off", "none"}
_RTL_RE = re.compile(r"[\u0590-\u08ff\ufb1d-\ufdff\ufe70-\ufefc]")
MAX_HIDDEN_ITEMS = 100


@dataclass
class _Seg:
    el: object
    start: int
    protected: bool


def _paragraphs(doc) -> list[tuple[object, str, list[_Seg]]]:
    """Semua paragraf badan dokumen: teks dari w:t saja, dengan peta posisi ke tiap w:t."""
    out = []
    for p in doc.element.body.iter(_P):
        anc = list(p.iterancestors())
        if any(a.tag in (qn("w:txbxContent"), qn("w:del")) for a in anc):
            continue
        parts: list[str] = []
        segs: list[_Seg] = []
        pos = depth = 0
        for n in p.iter(_T, qn("w:tab"), qn("w:br"), qn("w:cr"), qn("w:fldChar"),
                        qn("w:noBreakHyphen")):
            if n.tag == qn("w:fldChar"):
                kind = n.get(qn("w:fldCharType"))
                depth = depth + 1 if kind == "begin" else max(0, depth - 1) if kind == "end" \
                    else depth
                continue
            if n.tag == _T:
                text = n.text or ""
                in_link = any(a.tag == qn("w:hyperlink") for a in n.iterancestors())
                segs.append(_Seg(n, pos, depth > 0 or in_link))
                parts.append(text)
                pos += len(text)
            elif n.tag == qn("w:noBreakHyphen"):
                parts.append("-")
                pos += 1
            else:
                parts.append("\t")
                pos += 1
        out.append((p, "".join(parts), segs))
    return out


def _write_t(el, text: str) -> None:
    el.text = text
    el.set(_XML_SPACE, "preserve")


def _apply_to_paragraph(text: str, segs: list[_Seg], edits: list[Edit]) -> list[Edit]:
    """Tulis suntingan ke w:t (run utuh). Kembalikan suntingan yang benar-benar diterapkan."""
    spans = [(s, s.start, s.start + len(s.el.text or "")) for s in segs]
    ok: list[Edit] = []
    for e in edits:
        touched = [(s, a, b) for s, a, b in spans if a < e.end and b > e.start] or [
            (s, a, b) for s, a, b in spans if a <= e.start <= b
        ][:1]
        if not touched or any(s.protected for s, _, _ in touched):
            continue
        if e.end > e.start and (e.end - e.start) != sum(
            min(b, e.end) - max(a, e.start) for _, a, b in touched
        ):
            continue  # menjangkau tab/baris baru atau objek
        ok.append(e)
    for e in sorted(ok, key=lambda x: -x.start):
        touched = [(s, a, b) for s, a, b in spans if a < e.end and b > e.start] or [
            (s, a, b) for s, a, b in spans if a <= e.start <= b
        ][:1]
        for k, (s, a, b) in enumerate(touched):
            cur = s.el.text or ""
            lo, hi = max(e.start, a) - a, min(e.end, b) - a
            _write_t(s.el, cur[:lo] + (e.new if k == 0 else "") + cur[hi:])
    return ok


def _clean_chars(text: str) -> list[str]:
    """Pengganti tiap karakter: karakter siluman dibuang, huruf tiruan di dalam kata Latin
    dikembalikan. Teks beraksara Arab dan simbol Yunani/Kiril yang berdiri sendiri dibiarkan."""
    out = list(text)
    rtl = bool(_RTL_RE.search(text))
    for i, c in enumerate(text):
        if not rtl and (c in _INVISIBLE or c in _BIDI):
            out[i] = ""
    for m in re.finditer(r"[^\W\d_]+", "".join(out)) if any(c in _HOMOGLYPHS for c in text) else ():
        if not re.search(r"[A-Za-z]", m.group(0)):
            continue
        seen = -1
        for i, c in enumerate(out):
            seen += len(c)
            if c and m.start() <= seen < m.end():
                out[i] = _HOMOGLYPHS.get(c, c)
    return out


def strip_hidden_chars(doc) -> None:
    """Buang karakter siluman langsung di w:t; format run tidak berubah."""
    for _, text, segs in _paragraphs(doc):
        if not any(c in _INVISIBLE or c in _BIDI or c in _HOMOGLYPHS for c in text):
            continue
        clean = _clean_chars(text)
        for s in segs:
            cur = s.el.text or ""
            new = "".join(clean[s.start:s.start + len(cur)])
            if new != cur:
                _write_t(s.el, new)


def correct_docx(
    doc, skip: frozenset[str] = frozenset(), from_pdf: bool = False
) -> tuple[str, TypoReport]:
    """Perbaiki typo langsung di w:t. Kembalikan (teks benar, laporan)."""
    strip_hidden_chars(doc)
    paras = _paragraphs(doc)
    texts = [t for _, t, _ in paras]
    per_para, report = find_corrections(texts, skip=skip)
    applied_total: dict[tuple, int] = {}
    for (_, text, segs), edits in zip(paras, per_para, strict=True):
        if from_pdf:  # awal paragraf bisa berupa sambungan kalimat setelah rumus/halaman
            edits = [e for e in edits if e.kind != "huruf" or e.start > 0]
        if not edits:
            continue
        for e in _apply_to_paragraph(text, segs, edits):
            key = (e.kind, e.wrong, e.right)
            applied_total[key] = applied_total.get(key, 0) + 1
    kept = []
    for item in report.items:
        n = applied_total.get((item["kind"], item["wrong"], item["suggestion"]), 0)
        if n:
            kept.append({**item, "count": n})
    report.items = kept
    return docx_edit.full_text(doc), report


# --- Teks tersembunyi: DOCX -----------------------------------------------------------------

def _val(el) -> str | None:
    return None if el is None else el.get(qn("w:val"))


def _style_chain(styles: dict, sid: str | None) -> list:
    chain, seen = [], set()
    while sid and sid not in seen and sid in styles:
        seen.add(sid)
        st = styles[sid]
        chain.append(st)
        based = st.find(qn("w:basedOn"))
        sid = _val(based)
    return chain


def _rpr_prop(rprs: list, tag: str):
    for rpr in rprs:
        if rpr is None:
            continue
        el = rpr.find(qn(tag))
        if el is not None:
            return el
    return None


def _is_off(el) -> bool:
    return (_val(el) or "").lower() in _WORD_NS_BOOL_OFF


def _is_white(color_el) -> bool:
    if color_el is None:
        return False
    val = (color_el.get(qn("w:val")) or "").upper()
    theme = (color_el.get(qn("w:themeColor")) or "").lower()
    if theme in ("background1", "bg1") and val in ("", "AUTO", "FFFFFF"):
        return True
    if len(val) == 6 and all(c in "0123456789ABCDEF" for c in val):
        r, g, b = (int(val[i:i + 2], 16) for i in (0, 2, 4))
        return min(r, g, b) >= 0xF5
    return False


def _dark_fill(el) -> bool:
    """Latar bernoda (bukan putih/kosong) di elemen shd, atau sorotan warna."""
    if el is None:
        return False
    fill = (el.get(qn("w:fill")) or "").upper()
    return fill not in ("", "AUTO", "FFFFFF", "FFFFFE", "FEFEFE")


def scan_docx_hidden(doc) -> list[dict]:
    """Run dengan w:vanish, teks putih tanpa latar, atau ≤ 1 pt. Hanya yang pasti."""
    styles = {s.get(qn("w:styleId")): s for s in doc.styles.element.iter(qn("w:style"))}
    page_bg = doc.element.find(qn("w:background"))
    dark_page = page_bg is not None and _dark_fill_color(page_bg.get(qn("w:color")))
    found: list[dict] = []
    for idx, (p, _text, _segs) in enumerate(_paragraphs(doc), 1):
        if len(found) >= MAX_HIDDEN_ITEMS:
            break
        ppr = p.find(qn("w:pPr"))
        pstyle = _val(ppr.find(qn("w:pStyle"))) if ppr is not None else None
        p_chain = _style_chain(styles, pstyle)
        name = ""
        if p_chain:
            nm = p_chain[0].find(qn("w:name"))
            name = _val(nm) or ""
        if _TOC_STYLE_RE.match(name) or _in_toc_block(p):
            continue
        p_shd = ppr.find(qn("w:shd")) if ppr is not None else None
        cell_shd = _cell_shd(p)
        in_box = any(a.tag == qn("w:txbxContent") for a in p.iterancestors())
        p_rprs = [s.find(_RPR) for s in p_chain]
        field_stack: list[bool] = []
        pending_instr = False
        cur_instr = ""
        groups: dict[str, list[str]] = {}
        for run in p.iter(_R):
            for n in run:
                if n.tag == qn("w:fldChar"):
                    kind = n.get(qn("w:fldCharType"))
                    if kind == "begin":
                        field_stack.append(False)
                        pending_instr, cur_instr = True, ""
                    elif kind == "separate":
                        pending_instr = False
                        if field_stack:
                            field_stack[-1] = bool(_INDEX_FIELD_RE.match(cur_instr))
                    elif kind == "end" and field_stack:
                        field_stack.pop()
                elif n.tag == qn("w:instrText") and pending_instr:
                    cur_instr += n.text or ""
            text = "".join(t.text or "" for t in run.findall(_T))
            if not text.strip() or not any(c.isalnum() for c in text):
                continue
            if any(field_stack) or (pending_instr and _INDEX_FIELD_RE.match(cur_instr)):
                continue
            rpr = run.find(_RPR)
            r_style = _val(rpr.find(qn("w:rStyle"))) if rpr is not None else None
            rprs = [rpr, *[s.find(_RPR) for s in _style_chain(styles, r_style)], *p_rprs]
            vanish = _rpr_prop(rprs, "w:vanish")
            reason = None
            if vanish is not None and not _is_off(vanish):
                reason = "teks disembunyikan (Word: Hidden)"
            else:
                sz = _rpr_prop(rprs, "w:sz")
                if sz is not None and (_val(sz) or "").isdigit() and 0 < int(_val(sz)) <= 2:
                    reason = "ukuran huruf ≤ 1 pt"
                elif not in_box and not dark_page and _is_white(_rpr_prop(rprs, "w:color")):
                    run_shd = rpr.find(qn("w:shd")) if rpr is not None else None
                    hl = _rpr_prop(rprs, "w:highlight")
                    bg_ok = not (_dark_fill(run_shd) or _dark_fill(p_shd) or _dark_fill(cell_shd)
                                 or (hl is not None and _val(hl) not in (None, "none", "white")))
                    if bg_ok:
                        reason = "teks putih di latar putih"
            if reason:
                groups.setdefault(reason, []).append(text)
        for reason, parts in groups.items():
            snippet = one_line("".join(parts))
            if snippet:
                found.append({"type": "docx", "reason": reason, "text": snippet[:200],
                              "where": f"paragraf {idx}"})
    return found[:MAX_HIDDEN_ITEMS]


def _dark_fill_color(val: str | None) -> bool:
    return bool(val) and val.upper() not in ("AUTO", "FFFFFF", "FFFFFE", "FEFEFE")


def _cell_shd(p):
    for a in p.iterancestors():
        if a.tag == qn("w:tc"):
            pr = a.find(qn("w:tcPr"))
            return pr.find(qn("w:shd")) if pr is not None else None
    return None


def _in_toc_block(p) -> bool:
    for a in p.iterancestors():
        if a.tag == qn("w:sdt"):
            pr = a.find(qn("w:sdtPr"))
            if pr is not None and pr.find(f".//{qn('w:docPartGallery')}") is not None:
                return True
    return False


# --- Teks tersembunyi: PDF ------------------------------------------------------------------

def _flat(rect: pymupdf.Rect, page: pymupdf.Page) -> bool:
    """Wilayah halaman berwarna seragam setelah dirender (teks di situ tak mungkin terbaca)."""
    clip = rect & page.rect
    if clip.is_empty or clip.width < 0.5 or clip.height < 0.5:
        return True
    pix = page.get_pixmap(matrix=pymupdf.Matrix(2, 2), clip=clip, alpha=False)
    samples = pix.samples
    n = pix.n
    lo = [255] * n
    hi = [0] * n
    for k in range(0, len(samples) - n + 1, n):
        for c in range(n):
            v = samples[k + c]
            if v < lo[c]:
                lo[c] = v
            if v > hi[c]:
                hi[c] = v
    return max(h - lw for h, lw in zip(hi, lo, strict=True)) <= 12


def _ocr_layer(page: pymupdf.Page) -> bool:
    area = page.rect.width * page.rect.height
    return any(
        (pymupdf.Rect(i["bbox"]) & page.rect).get_area() >= 0.7 * area
        for i in page.get_image_info()
    )


def scan_pdf_hidden(data: bytes) -> list[dict]:
    found: list[dict] = []
    doc = pymupdf.open(stream=data, filetype="pdf")
    try:
        for pno in range(min(doc.page_count, 300)):
            if len(found) >= MAX_HIDDEN_ITEMS:
                break
            page = doc[pno]
            ocr = None
            for sp in page.get_texttrace():
                text = "".join(chr(c[0]) for c in sp["chars"]).strip()
                if not text or not any(ch.isalnum() for ch in text):
                    continue
                rect = pymupdf.Rect(sp["bbox"])
                reason = None
                if sp["type"] == 3:
                    ocr = _ocr_layer(page) if ocr is None else ocr
                    if not ocr:
                        reason = "mode render tak terlihat (tidak digambar)"
                elif not rect.intersects(page.rect):
                    reason = "di luar halaman"
                elif sp["size"] <= 1.0 and len(re.findall(r"[^\W\d_]{2,}", text)) >= 3:
                    # Tanda kecil penerbit (mis. "Pdf_Folio:445") bukan teks siluman.
                    reason = "ukuran huruf ≤ 1 pt"
                elif sp.get("opacity", 1.0) == 0 or min(sp["color"]) >= 0.96:
                    if _flat(rect, page):
                        reason = "warna sama dengan latar (tak terlihat)"
                if reason:
                    found.append({"type": "pdf", "reason": reason, "text": text[:200],
                                  "where": f"halaman {pno + 1}"})
    finally:
        doc.close()
    return found[:MAX_HIDDEN_ITEMS]


# --- Titik masuk ----------------------------------------------------------------------------

@dataclass
class FileResult:
    original_text: str
    corrected_text: str
    report: TypoReport
    hidden: list[dict]
    docx: bytes


def check_file(filename: str, data: bytes) -> FileResult:
    name = (filename or "").lower()
    skip: frozenset[str] = frozenset()
    if name.endswith(".pdf"):
        hidden = scan_pdf_hidden(data)
        ed = PdfEditor(data)
        skip = frozenset(
            one_line(p.prefix + raw_text(ed, p)) for p in ed.paras if has_inline_formula(p)
        )
        doc = docx_edit.open_docx(build_docx(ed))
    else:
        hidden = scan_docx_hidden(docx_edit.open_docx(data))
        doc = docx_edit.open_docx(data)
    before = docx_edit.full_text(doc)
    corrected, report = correct_docx(doc, skip, from_pdf=name.endswith(".pdf"))
    buf = io.BytesIO()
    doc.save(buf)
    return FileResult(before, corrected, report, hidden, buf.getvalue())
