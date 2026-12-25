"""Ganti teks paragraf DOCX di tempat; gaya, gambar, tabel, sitasi, dan rumus tetap."""

from __future__ import annotations

import copy
import io
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field

from docx import Document
from docx.oxml.ns import qn

from app.services.docformat.common import (
    MARK_RE,
    MIN_WORDS,
    SectionTracker,
    is_prose,
    one_line,
    word_count,
)

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

_R, _T, _RPR, _PPR, _P = qn("w:r"), qn("w:t"), qn("w:rPr"), qn("w:pPr"), qn("w:p")
_FLD, _FLDTYPE = qn("w:fldChar"), qn("w:fldCharType")
_IGNORED_IN_RUN = {_RPR, qn("w:lastRenderedPageBreak")}
_BREAKS = {qn("w:tab"), qn("w:br"), qn("w:cr"), qn("w:ptab")}
_ANCHOR_START = {qn("w:bookmarkStart"), qn("w:commentRangeStart"), qn("w:permStart")}
_ANCHOR_END = {qn("w:bookmarkEnd"), qn("w:commentRangeEnd"), qn("w:permEnd")}
_NOISE = {qn("w:proofErr")}
_SKIP_STYLE_RE = re.compile(
    r"heading|judul|title|subtitle|toc|table of|caption|keterangan|bibliograph|daftar pustaka|"
    r"reference|code|kode|author|affiliation|header|footer",
    re.IGNORECASE,
)
_SYMBOL_FONT_RE = re.compile(r"symbol|wingdings|webdings|math", re.IGNORECASE)
# Pemformatan yang terlihat di dalam kalimat; perbedaan lain (bahasa, rsid) diabaikan.
_EMPHASIS = ("b", "i", "u", "strike", "dstrike", "vertAlign", "color", "highlight", "caps",
             "smallCaps", "shd", "vanish")


def open_docx(data: bytes):
    try:
        return Document(io.BytesIO(data))
    except Exception as exc:  # noqa: BLE001 - paket rusak/terkunci sandi, apa pun galatnya
        raise ValueError(
            "Berkas Word tidak dapat dibuka. Pastikan berkas .docx tidak rusak atau terkunci sandi."
        ) from exc


def save_docx(doc) -> bytes:
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _emphasis_key(run) -> tuple:
    rpr = run.find(_RPR)
    if rpr is None:
        return ()
    key = []
    for name in _EMPHASIS:
        el = rpr.find(qn(f"w:{name}"))
        if el is None:
            continue
        val = el.get(qn("w:val")) or el.get(qn("w:fill")) or "1"
        if val.lower() in {"0", "false", "none", "auto", "baseline", "000000", "clear"}:
            continue
        key.append((name, val))
    fonts = rpr.find(qn("w:rFonts"))
    if fonts is not None:
        face = fonts.get(qn("w:ascii")) or ""
        if _SYMBOL_FONT_RE.search(face):
            key.append(("font", face))
    return tuple(key)


def visible_text(el) -> str:
    """Teks tampil sebuah elemen (tanpa kode field dan teks yang dihapus)."""
    out = []
    for n in el.iter(_T, qn("w:tab"), qn("w:br"), qn("w:noBreakHyphen")):
        if n.tag == _T:
            out.append(n.text or "")
        elif n.tag == qn("w:noBreakHyphen"):
            out.append("-")
        elif n.getparent() is not None and n.getparent().tag == _R:
            out.append(" ")
    return "".join(out)


def _run_text(run) -> str | None:
    """Teks run bila isinya hanya teks; None bila memuat objek."""
    parts = []
    for c in run:
        if c.tag in _IGNORED_IN_RUN:
            continue
        if c.tag == _T:
            parts.append(c.text or "")
        elif c.tag == qn("w:noBreakHyphen"):
            parts.append("-")
        else:
            return None
    return "".join(parts)


def _split_mixed_runs(p) -> None:
    """Pecah run yang mencampur teks dan objek (tab, baris baru, gambar) tanpa ubah tampilan."""
    for run in p.findall(_R):
        kids = [c for c in run if c.tag != _RPR]
        if len(kids) < 2 or _run_text(run) is not None:
            continue
        rpr = run.find(_RPR)
        for kid in kids:
            piece = run.makeelement(_R, dict(run.attrib))
            if rpr is not None:
                piece.append(copy.deepcopy(rpr))
            piece.append(kid)
            run.addprevious(piece)
        p.remove(run)


def _fld_delta(el) -> int:
    d = 0
    for f in el.iter(_FLD):
        kind = f.get(_FLDTYPE)
        d += 1 if kind == "begin" else -1 if kind == "end" else 0
    return d


@dataclass
class _Item:
    kind: str  # "t" teks, "o" objek
    els: list
    text: str
    key: tuple = ()


@dataclass
class DocxUnit:
    """Satu rangkaian teks di sebuah paragraf yang bisa diganti sekaligus."""

    items: list[_Item]
    base_key: tuple
    text: str = ""
    lead: str = ""
    tail: str = ""
    objects: dict[int, list] = field(default_factory=dict)

    def __post_init__(self) -> None:
        parts: list[str] = []
        n = 0
        for it in self.items:
            if it.kind == "t" and it.key == self.base_key:
                parts.append(it.text)
                continue
            n += 1
            left = right = ""
            label = one_line(it.text)
            if it.kind == "t":
                left = it.text[: len(it.text) - len(it.text.lstrip())]
                right = it.text[len(it.text.rstrip()):]
            self.objects[n] = it.els
            mark = f"⟦{n}:{label[:120]}⟧" if label else f"⟦{n}⟧"
            parts.append(f"{left}{mark}{right}")
        raw = "".join(parts)
        self.lead = raw[: len(raw) - len(raw.lstrip())]
        self.tail = raw[len(raw.rstrip()):]
        self.text = one_line(raw)

    def apply(self, new_text: str) -> None:
        base = next(it for it in self.items if it.kind == "t" and it.key == self.base_key)
        proto = max(
            (it for it in self.items if it.kind == "t" and it.key == self.base_key),
            key=lambda it: len(it.text),
            default=base,
        ).els[0]
        rpr = proto.find(_RPR)
        first = self.items[0].els[0]
        anchor = first.makeelement(_R, {})
        first.addprevious(anchor)
        out: list = []

        def add_text(s: str) -> None:
            if not s:
                return
            run = first.makeelement(_R, {})
            if rpr is not None:
                run.append(copy.deepcopy(rpr))
            t = run.makeelement(_T, {"{http://www.w3.org/XML/1998/namespace}space": "preserve"})
            t.text = s
            run.append(t)
            out.append(run)

        body = f"{self.lead}{one_line(new_text)}{self.tail}"
        pos = 0
        for m in MARK_RE.finditer(body):
            add_text(body[pos: m.start()])
            els = self.objects[int(m.group(1))]
            _trim_edges(els)
            out.extend(els)
            pos = m.end()
        add_text(body[pos:])
        keep = {id(e) for e in out}
        for it in self.items:
            for el in it.els:
                if id(el) not in keep and el.getparent() is not None:
                    el.getparent().remove(el)
        for el in out:
            anchor.addprevious(el)
        anchor.getparent().remove(anchor)


def _trim_edges(els: list) -> None:
    """Spasi tepi istilah sudah ditulis di luar penanda; buang dari run aslinya."""
    if not els or any(e.tag != _R or _run_text(e) is None for e in els):
        return
    texts = [t for e in els for t in e.iter(_T)]
    if texts:
        texts[0].text = (texts[0].text or "").lstrip()
        texts[-1].text = (texts[-1].text or "").rstrip()


def _paragraph_units(p) -> list[DocxUnit]:
    """Pecah satu paragraf menjadi unit; tab/baris baru menjadi batas yang tak tersentuh."""
    _split_mixed_runs(p)
    segments: list[list[_Item]] = [[]]
    fld: list = []
    depth = 0
    starts, ends = [], []
    for child in list(p):
        if child.tag == _PPR:
            continue
        if child.tag in _NOISE:
            p.remove(child)
            continue
        delta = _fld_delta(child)
        if depth > 0 or delta > 0:
            fld.append(child)
            depth += delta
            if depth <= 0:
                depth = 0
                text = "".join(visible_text(e) for e in fld)
                segments[-1].append(_Item("o", fld, text))
                fld = []
            continue
        if child.tag in _ANCHOR_START:
            if (child.get(qn("w:name")) or "").startswith("_Ref"):
                return []  # sasaran rujuk-silang: jangan geser isinya
            starts.append(child)
            continue
        if child.tag in _ANCHOR_END:
            ends.append(child)
            continue
        if child.tag == _R:
            text = _run_text(child)
            if text is not None:
                if text:
                    segments[-1].append(_Item("t", [child], text, _emphasis_key(child)))
                continue
            if any(c.tag in _BREAKS for c in child):
                segments.append([])
                continue
        segments[-1].append(_Item("o", [child], visible_text(child)))
    if depth or fld:
        return []

    units: list[DocxUnit] = []
    for seg in segments:
        units.extend(_segment_units(_merge_same(seg)))
    if units and (starts or ends):
        head = p.find(_PPR)
        for el in reversed(starts):
            p.remove(el)
            if head is not None:
                head.addnext(el)
            else:
                p.insert(0, el)
        for el in ends:
            p.remove(el)
            p.append(el)
    return units


def _merge_same(seg: list[_Item]) -> list[_Item]:
    """Satukan run berurutan yang tampilannya sama (Word sering memecah satu kalimat)."""
    out: list[_Item] = []
    for it in seg:
        prev = out[-1] if out else None
        if prev is not None and prev.kind == it.kind == "t":
            blank = not any(c.isalnum() for c in it.text)
            if prev.key == it.key or (blank and it.key == ()):
                prev.els = prev.els + it.els
                prev.text += it.text
                continue
        out.append(_Item(it.kind, list(it.els), it.text, it.key))
    return out


def _segment_units(seg: list[_Item]) -> list[DocxUnit]:
    weight: Counter = Counter()
    for it in seg:
        if it.kind == "t":
            weight[it.key] += len(it.text)
    if not weight:
        return []
    base = weight.most_common(1)[0][0]
    groups: list[list[_Item]] = [[]]
    for it in seg:
        if it.kind == "t" and it.key != base and word_count(it.text) >= MIN_WORDS:
            groups += [[it], []]
        else:
            groups[-1].append(it)
    units = []
    for g in groups:
        keys: Counter = Counter()
        for it in g:
            if it.kind == "t":
                keys[it.key] += len(it.text)
        if keys:
            units.append(DocxUnit(g, keys.most_common(1)[0][0]))
    return units


def _style_table(doc) -> dict[str, tuple[str, bool]]:
    out = {}
    for st in doc.styles.element.iter(qn("w:style")):
        name = st.find(qn("w:name"))
        lvl = st.find(f"{_PPR}/{qn('w:outlineLvl')}")
        out[st.get(qn("w:styleId"))] = (name.get(qn("w:val")) if name is not None else "",
                                        lvl is not None)
    return out


def _in_generated_block(p) -> bool:
    """Kotak teks, daftar isi otomatis, atau daftar pustaka Mendeley/Word."""
    for a in p.iterancestors():
        if a.tag == qn("w:txbxContent"):
            return True
        if a.tag == qn("w:sdt"):
            pr = a.find(qn("w:sdtPr"))
            if pr is None:
                continue
            gallery = pr.find(f".//{qn('w:docPartGallery')}")
            tag = pr.find(qn("w:tag"))
            label = f"{gallery.get(qn('w:val')) if gallery is not None else ''} " + (
                tag.get(qn("w:val")) or "" if tag is not None else ""
            )
            if re.search(r"bibliograph|table of contents", label, re.IGNORECASE):
                return True
    return False


def iter_body_paragraphs(doc) -> Iterator[tuple[object, bool]]:
    """(paragraf, boleh_diubah) sesuai urutan dokumen."""
    styles = _style_table(doc)
    paras = [p for p in doc.element.body.iter(_P)]
    track = SectionTracker([visible_text(p) for p in paras])
    depth = 0
    for p in paras:
        before = depth
        depth = max(0, depth + _fld_delta(p))
        ok = track.allowed(visible_text(p))
        ppr = p.find(_PPR)
        if ppr is not None:
            st = ppr.find(qn("w:pStyle"))
            name, outlined = styles.get(st.get(qn("w:val")) if st is not None else "", ("", False))
            if outlined or _SKIP_STYLE_RE.search(name) or ppr.find(qn("w:outlineLvl")) is not None:
                ok = False
        if before or depth or _in_generated_block(p):
            ok = False
        yield p, ok


def collect_units(doc) -> list[DocxUnit]:
    """Semua unit isi yang boleh diparafrase, sesuai urutan dokumen."""
    units: list[DocxUnit] = []
    for p, ok in iter_body_paragraphs(doc):
        if ok and word_count(visible_text(p)) >= MIN_WORDS:
            units.extend(u for u in _paragraph_units(p) if is_prose(u.text))
    return units


def full_text(doc) -> str:
    out = []
    for p in doc.element.body.iter(_P):
        if any(a.tag == qn("w:txbxContent") for a in p.iterancestors()):
            continue
        t = one_line(visible_text(p))
        if t:
            out.append(t)
    return "\n\n".join(out)
