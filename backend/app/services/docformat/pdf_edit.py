"""Ganti teks paragraf PDF di tempat: teks baru diisikan ke posisi baris aslinya.

Gambar, tabel, garis, rumus, judul, dan nomor halaman tidak disentuh. Font tertanam di PDF
biasanya tak bisa dipakai menulis (peta hurufnya dibuang), jadi dipakai font pengganti yang
lebar hurufnya sama: Liberation (Times/Arial/Courier), Carlito (Calibri), Caladea (Cambria).
"""

from __future__ import annotations

import logging
import re
import statistics
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import pymupdf

from app.services.docformat.common import MARK_RE, SectionTracker, is_prose, one_line, word_count

logger = logging.getLogger(__name__)

_FONT_ROOT = Path("/usr/share/fonts/truetype")
_FAMILIES = {
    "serif": ("liberation", "LiberationSerif", ("Regular", "Bold", "Italic", "BoldItalic")),
    "sans": ("liberation", "LiberationSans", ("Regular", "Bold", "Italic", "BoldItalic")),
    "mono": ("liberation", "LiberationMono", ("Regular", "Bold", "Italic", "BoldItalic")),
    "calibri": ("crosextra", "Carlito", ("Regular", "Bold", "Italic", "BoldItalic")),
    "cambria": ("crosextra", "Caladea", ("Regular", "Bold", "Italic", "BoldItalic")),
}
_BUILTIN = {"serif": ("tiro", "tibo", "tiit", "tibi"), "sans": ("helv", "hebo", "heit", "hebi"),
            "mono": ("cour", "cobo", "coit", "cobi")}
_MATH_FONT_RE = re.compile(
    r"math|symbol|cmmi|cmsy|cmex|msam|msbm|stix.*(?:gen|siz)|wingding|dingbat|euler", re.IGNORECASE
)
_BULLET_RE = re.compile(
    r"^(?:[•●○▪■◦‣·\-–—*\uf0b7\uf0a7\uf0d8]|\(?(?:\d{1,3}|[a-zA-Z]|[ivxIVX]{1,5})[.)])\s+"
)
_EQ_NUMBER_RE = re.compile(r"^\(\d+(?:[.\-]\d+)*[a-z]?\)$")
_TERMINAL_RE = re.compile(r"[.!?:;][\"'”’)\]]*(?:\s*\[[\d,\s–-]+\])?\s*$")
_MIN_SCALE = 0.9
_SHARED_GLYPHS = ((b"00ad", b"002d"), (b"037e", b"003b"), (b"00a0", b"0020"),
                  (b"2126", b"03a9"), (b"2206", b"0394"), (b"00b5", b"03bc"), (b"2219", b"00b7"))
_MAX_GAP = 7.0  # kali lebar spasi; di atas ini baris dibiarkan rata kiri
_JOIN = "\ue0ff"  # penanda internal: potongan ini menempel pada kata sebelumnya


@lru_cache(maxsize=32)
def _font(family: str, bold: bool, italic: bool) -> pymupdf.Font:
    idx = int(bold) + 2 * int(italic)
    folder, stem, faces = _FAMILIES[family]
    path = _FONT_ROOT / folder / f"{stem}-{faces[idx]}.ttf"
    if path.exists():
        return pymupdf.Font(fontfile=str(path))
    base = {"calibri": "sans", "cambria": "serif"}.get(family, family)
    if base != family:
        return _font(base, bold, italic)
    return pymupdf.Font(_BUILTIN[base][idx])


def _family(span: dict) -> str:
    name = span["font"].lower()
    if "calibri" in name or "carlito" in name:
        return "calibri"
    if "cambria" in name or "caladea" in name:
        return "cambria"
    if span["flags"] & 8 or "courier" in name or "mono" in name or "consol" in name:
        return "mono"
    if re.search(r"arial|helvet|verdana|tahoma|sans|roboto|segoe|open", name):
        return "sans"
    return "serif" if span["flags"] & 4 or re.search(r"times|roman|serif|garamond|cmr", name) \
        else "sans"


@dataclass(frozen=True)
class Style:
    family: str
    bold: bool
    italic: bool
    color: int
    shift: int = 0  # 1 superskrip, -1 subskrip


@dataclass
class Span:
    text: str
    style: Style
    size: float
    x0: float
    x1: float
    base: float
    math: bool


@dataclass
class Line:
    page: int
    x0: float
    x1: float
    y0: float
    y1: float
    base: float
    size: float
    spans: list[Span]
    pierced: bool = False  # ada simbol dari font lain yang tersimpan terpisah di tengah baris

    @property
    def text(self) -> str:
        return "".join(s.text for s in self.spans)


@dataclass
class Para:
    """Satu paragraf; `lines` boleh melintasi kolom/halaman bila kalimatnya bersambung."""

    lines: list[Line]
    prefix: str = ""
    editable: bool = False
    links: list[dict] = field(default_factory=list)
    text: str = ""
    objects: dict[int, list[tuple[str, Style]]] = field(default_factory=dict)
    base_style: Style | None = None
    new_text: str | None = None

    @property
    def size(self) -> float:
        return statistics.median(ln.size for ln in self.lines)


def _style(span: dict, line_size: float, line_base: float) -> Style:
    flags = span["flags"]
    name = span["font"].lower()
    shift = 0
    if span["size"] < line_size * 0.86:
        if flags & 1 or span["origin"][1] < line_base - 0.12 * line_size:
            shift = 1
        elif span["origin"][1] > line_base + 0.05 * line_size:
            shift = -1
    return Style(
        _family(span),
        bool(flags & 16) or "bold" in name,
        bool(flags & 2) or "italic" in name or "oblique" in name,
        span["color"],
        shift,
    )


def _page_lines(page: pymupdf.Page) -> list[Line]:
    """Baris tampak; potongan sebaris yang berdekatan disatukan, kolom tetap terpisah."""
    flags = pymupdf.TEXT_PRESERVE_WHITESPACE | pymupdf.TEXT_MEDIABOX_CLIP
    out: list[Line] = []
    for block in page.get_text("dict", flags=flags)["blocks"]:
        for raw in block.get("lines", []):
            spans = [s for s in raw["spans"] if s["text"]]
            if not spans or not "".join(s["text"] for s in spans).strip():
                continue
            if abs(raw["dir"][0] - 1) > 0.01:
                continue
            weights: Counter = Counter()
            for s in spans:
                weights[round(s["size"], 1)] += len(s["text"].strip())
            size = weights.most_common(1)[0][0]
            base = next(s["origin"][1] for s in spans if round(s["size"], 1) == size)
            items = [
                Span(s["text"], _style(s, size, base), s["size"], s["bbox"][0], s["bbox"][2],
                     s["origin"][1], bool(_MATH_FONT_RE.search(s["font"])))
                for s in spans
            ]
            while items and not items[0].text.strip():
                items.pop(0)
            while items and not items[-1].text.strip():
                items.pop()
            ln = Line(page.number, items[0].x0, items[-1].x1,
                      base - 0.8 * size, base + 0.22 * size, base, size, items)
            prev = out[-1] if out else None
            gap = ln.x0 - prev.x1 if prev else 0
            if (
                prev is not None
                and abs(prev.base - ln.base) < 0.45 * max(size, prev.size)
                and -0.5 * size < gap < 1.6 * size
            ):
                if gap > 0.12 * size and not prev.text.endswith(" "):
                    prev.spans[-1].text += " "
                small = ln.size < prev.size * 0.86
                prev.spans += items
                prev.x1 = max(prev.x1, ln.x1)
                if not small:
                    prev.base, prev.size = ln.base, max(prev.size, ln.size)
                    prev.y0, prev.y1 = min(prev.y0, ln.y0), max(prev.y1, ln.y1)
                continue
            out.append(ln)
    for ln in out:
        for o in out:
            if o is not ln and abs(o.base - ln.base) < 0.5 * ln.size \
                    and min(o.x1, ln.x1) - max(o.x0, ln.x0) > 0.5:
                ln.pierced = o.pierced = True
    return out


def _table_boxes(page: pymupdf.Page) -> list[pymupdf.Rect]:
    if len(page.get_cdrawings()) < 4:
        return []
    getattr(pymupdf, "no_recommend_layout", lambda: None)()
    try:
        found = page.find_tables()
    except Exception:  # noqa: BLE001 - halaman dengan grafik rumit; anggap tanpa tabel
        logger.warning("find_tables gagal di halaman %d", page.number + 1, exc_info=True)
        return []
    return [pymupdf.Rect(t.bbox) for t in found.tables if t.col_count >= 2 and t.row_count >= 2]


def _same_flow(prev: Line, ln: Line, pitch: float | None) -> bool:
    if abs(prev.size - ln.size) > 0.6:
        return False
    step = ln.base - prev.base
    if not 0.8 * ln.size < step < 2.7 * ln.size:
        return False
    if pitch is not None and abs(step - pitch) > 0.22 * pitch:
        return False
    overlap = min(prev.x1, ln.x1) - max(prev.x0, ln.x0)
    return overlap > 0.5 * min(prev.x1 - prev.x0, ln.x1 - ln.x0)


def _all_bold(ln: Line) -> bool:
    return all(s.style.bold for s in ln.spans if s.text.strip())


def _group(lines: list[Line]) -> list[Para]:
    """Susun baris menjadi paragraf dari jarak baris, inden, dan baris penutup yang pendek."""
    paras: list[Para] = []
    cur: list[Line] = []
    pitch: float | None = None

    def right_edge(ln: Line) -> float:
        """Tepi kanan kolom tempat baris ini berada (kelompok ujung baris yang sejajar)."""
        near = sorted(o.x1 for o in lines if abs(o.size - ln.size) < 0.6
                      and abs(o.x0 - ln.x0) < 5 * ln.size and o.x1 > ln.x1 - 1)
        for i, x in enumerate(near):
            group = [v for v in near[i:] if v < x + 2.5]
            if len(group) >= 3:
                return group[-1]
        limit = ln.x0 + 1.6 * max(ln.x1 - ln.x0, 1)
        return max([x for x in near if x < limit] or [ln.x1])

    def flush() -> None:
        nonlocal cur, pitch
        if cur:
            paras.append(Para(cur))
        cur, pitch = [], None

    for ln in lines:
        if cur:
            prev = cur[-1]
            left = min(x.x0 for x in cur[1:]) if len(cur) > 1 else None
            first_word = ln.text.split(" ", 1)[0]
            need = _font("serif", False, False).text_length(first_word + " ", ln.size)
            broke = (
                not _same_flow(prev, ln, pitch)
                or bool(_BULLET_RE.match(ln.text))
                or bool(_EQ_NUMBER_RE.match(prev.text.strip()))
                or prev.x0 > ln.x0 + 7 * ln.size
                or _all_bold(prev) != _all_bold(ln)
                or (left is not None and ln.x0 > left + 0.9 * ln.size)
                or (left is not None and ln.x0 < left - 0.9 * ln.size)
                or right_edge(prev) - prev.x1 > need + 0.6 * ln.size
            )
            if broke:
                flush()
            else:
                step = ln.base - prev.base
                pitch = step if pitch is None else (pitch + step) / 2
        cur.append(ln)
    flush()
    return paras


def _vocabulary(lines: list[Line]) -> Counter:
    """Kata utuh di dokumen; potongan kata di ujung baris tidak ikut dihitung."""
    words: Counter = Counter()
    cut = False
    for ln in lines:
        text = ln.text.strip()
        if cut:
            text = re.sub(r"^[^\W\d_]+", "", text)
        cut = bool(re.search(r"[^\W\d_]-$", text))
        if cut:
            text = re.sub(r"[^\W\d_]+-$", "", text)
        for w in re.findall(r"[^\W\d_]+(?:-[^\W\d_]+)*", text.lower()):
            words[w] += 1
            if "-" in w:
                words.update(w.split("-"))
    return words


def _keeps_hyphen(left: str, right: str, vocab: Counter) -> bool:
    """Tanda hubung di ujung baris: milik kata ("data-driven") atau sekadar pemenggalan?"""
    a = re.search(r"([^\W\d_]+)-$", left)
    b = re.match(r"[^\W\d_]+", right)
    if not a or not b:
        return False
    x, y = a.group(1).lower(), b.group(0).lower()
    if vocab[f"{x}-{y}"] or x == y:
        return True
    return not vocab[x + y] and vocab[y] > 0 and (vocab[x] > 0 or len(x) >= 6)


def _build_text(par: Para, vocab: Counter) -> None:
    """Teks paragraf dengan penanda untuk istilah/sitasi berformat lain."""
    first = par.lines[0]
    m = _BULLET_RE.match(first.text)
    if m:
        par.prefix = m.group(0)
        left = len(par.prefix)
        while left > 0 and first.spans:
            s = first.spans[0]
            if len(s.text) <= left:
                left -= len(s.text)
                first.spans.pop(0)
            else:
                ratio = left / len(s.text)
                s.x0 += (s.x1 - s.x0) * ratio
                s.text = s.text[left:]
                left = 0
        if not first.spans:
            par.lines.pop(0)
            if not par.lines:
                return
            first = par.lines[0]
        first.x0 = first.spans[0].x0

    runs: list[tuple[str, Style]] = []
    for i, ln in enumerate(par.lines):
        for s in ln.spans:
            runs.append((s.text, s.style))
        if i + 1 < len(par.lines):
            nxt = par.lines[i + 1].text.lstrip()
            text, st = runs[-1]
            text = text.rstrip()
            if re.search(r"[^\W\d_]-$", text) and nxt[:1].islower():
                runs[-1] = (text if _keeps_hyphen(text, nxt, vocab) else text[:-1], st)
            elif text.endswith("\u00ad"):
                runs[-1] = (text[:-1], st)
            elif re.search(r"\w[-–]$", text) and nxt[:1].isalnum():
                runs[-1] = (text, st)  # "PCA-" + "FCM", "2016–" + "2017": tanpa spasi
            else:
                runs[-1] = (text + " ", st)
    merged: list[list] = []
    for text, st in runs:
        if merged and (merged[-1][1] == st or not text.strip()):
            merged[-1][0] += text
        else:
            merged.append([text, st])
    weight: Counter = Counter()
    for text, st in merged:
        weight[st] += len(text)
    base = weight.most_common(1)[0][0]
    par.base_style = base
    parts, n = [], 0
    glue: list[tuple[str, Style]] = []

    def close() -> None:
        nonlocal n, glue
        if not glue:
            return
        raw = "".join(t for t, _ in glue)
        n += 1
        par.objects[n] = [(t, s) for t, s in glue]
        head = raw[: len(raw) - len(raw.lstrip())]
        tail = raw[len(raw.rstrip()):]
        parts.append(f"{head}⟦{n}:{one_line(raw)[:120]}⟧{tail}")
        glue = []

    for text, st in merged:
        plain_punct = st != base and st.shift == 0 and not any(c.isalnum() for c in text)
        if st == base or (plain_punct and not glue):
            close()
            parts.append(text)
        else:
            glue.append((text, st))
    close()
    par.text = one_line("".join(parts))


def _is_editable(par: Para) -> bool:
    if not par.lines or par.base_style is None or not is_prose(par.text):
        return False
    if par.base_style.bold and len(par.lines) <= 3:
        return False
    if any(ln.pierced for ln in par.lines):
        return False
    spans = [s for ln in par.lines for s in ln.spans]
    if any(s.math and not re.fullmatch(r"[\w\s.,()+=<>%-]*", s.text) for s in spans):
        return False
    if any("\ufffd" in s.text or re.search(r"[\ue000-\uf8ff]", s.text) for s in spans):
        return False
    if any(st.shift and any(c.isalpha() for c in t) for o in par.objects.values() for t, st in o):
        return False  # variabel berindeks (X_ij): rumus sebaris dibiarkan seperti aslinya
    objects = sum(len(t) for o in par.objects.values() for t, _ in o)
    return objects <= 0.5 * max(1, len(par.text))


def _edge_line(par: Para, page_h: float) -> bool:
    y0, y1 = par.lines[0].y0, par.lines[-1].y1
    return len(par.lines) <= 2 and (y1 < 0.07 * page_h or y0 > 0.93 * page_h)


class PdfEditor:
    """Baca paragraf PDF, terima teks pengganti, lalu tulis ulang di posisi yang sama."""

    def __init__(self, data: bytes) -> None:
        try:
            self.doc = pymupdf.open(stream=data, filetype="pdf")
        except Exception as exc:  # noqa: BLE001
            raise ValueError("PDF tidak dapat dibuka atau rusak.") from exc
        if self.doc.needs_pass:
            raise ValueError("PDF terkunci kata sandi. Buka kuncinya lalu unggah ulang.")
        self._xref_start = self.doc.xref_length()
        self._raw = data
        self._checked = False
        self._draw_cache: dict[int, list[pymupdf.Rect]] = {}
        self.tables: dict[int, list[pymupdf.Rect]] = {}
        self.lines: dict[int, list[Line]] = {}
        self.paras: list[Para] = []
        for page in self.doc:
            boxes = self.tables[page.number] = _table_boxes(page)
            lines = _page_lines(page)
            self.lines[page.number] = lines
            free = [
                ln for ln in lines
                if not any(b.contains(pymupdf.Point((ln.x0 + ln.x1) / 2, ln.base - 1))
                           for b in boxes)
            ]
            self.paras += _group(free)
        self._vocab = _vocabulary([ln for page in self.lines.values() for ln in page])
        track = SectionTracker(["".join(ln.text for ln in p.lines) for p in self.paras])
        allowed = [track.allowed("".join(ln.text for ln in p.lines)) for p in self.paras]
        for par, ok in zip(self.paras, allowed, strict=True):
            page = self.doc[par.lines[0].page]
            _build_text(par, self._vocab)
            par.editable = bool(
                ok and par.lines and page.rotation == 0
                and not _edge_line(par, page.rect.height)
            )
        self._join_continuations()
        self.paras = [p for p in self.paras if p.lines]
        for par in self.paras:
            # Potongan kalimat (sambungannya tidak ditemukan) tidak bisa diparafrase dengan benar.
            shown = MARK_RE.sub(lambda m: m.group(2) or "", par.text)
            if (shown[:1].islower() and not par.prefix) or not _TERMINAL_RE.search(shown):
                par.editable = False
        for par in self.paras:
            par.editable = (
                par.editable and _is_editable(par) and not self._has_foreign_marks(par)
            )

    def _has_foreign_marks(self, par: Para) -> bool:
        """Ada tanda yang menempel pada kata tetapi bukan bagian teks paragraf (garis atas X̄,
        garis bawah, sorotan warna)? Bila katanya pindah, tanda itu tertinggal."""
        for number in {ln.page for ln in par.lines}:
            mine = [ln for ln in par.lines if ln.page == number]
            own = {id(ln) for ln in mine}
            area = pymupdf.Rect(min(ln.x0 for ln in mine), min(ln.y0 for ln in mine),
                                max(ln.x1 for ln in mine), max(ln.y1 for ln in mine))
            boxes = [
                pymupdf.Rect(o.x0, o.base - 0.3 * o.size, o.x1, o.base)
                for o in self.lines[number] if id(o) not in own
            ]
            boxes += [
                r for r in self._drawings(number)
                if not (r.x0 <= area.x0 + 2 and r.x1 >= area.x1 - 2)  # bingkai/pita selebar kolom
            ]
            for r in boxes:
                if r.x1 < area.x0 or r.x0 > area.x1 or r.y1 < area.y0 - 4 or r.y0 > area.y1 + 4:
                    continue
                if any(r.x0 < ln.x1 - 0.5 and r.x1 > ln.x0 + 0.5
                       and r.y0 < ln.base + 0.25 * ln.size and r.y1 > ln.y0 - 0.12 * ln.size
                       for ln in mine):
                    return True
        return False

    def _drawings(self, number: int) -> list[pymupdf.Rect]:
        if number not in self._draw_cache:
            self._draw_cache[number] = [
                pymupdf.Rect(d["rect"]) for d in self.doc[number].get_cdrawings()
            ]
        return self._draw_cache[number]

    def _join_continuations(self) -> None:
        """Kalimat yang terpotong kolom/halaman disatukan supaya diparafrase utuh."""
        i = 0
        while i < len(self.paras):
            a = self.paras[i]
            i += 1
            if not a.editable or not a.lines or word_count(a.text) < 8:
                continue
            if _TERMINAL_RE.search(MARK_RE.sub(lambda m: m.group(2) or "", a.text)):
                continue
            for j in range(i, min(i + 8, len(self.paras))):
                b = self.paras[j]
                if not b.editable or not b.lines or b.prefix:
                    continue
                if abs(a.size - b.size) > 0.3 or a.base_style != b.base_style:
                    continue
                if not re.match(r"[a-z(⟦]", b.text) or word_count(b.text) < 3:
                    break
                far = b.lines[0].page != a.lines[-1].page or b.lines[0].base < a.lines[-1].base
                if not far:
                    break
                joined = Para(a.lines + b.lines, prefix="")
                joined.objects = {}
                _build_text(joined, self._vocab)
                joined.prefix = a.prefix
                joined.editable = True
                self.paras[i - 1] = joined
                del self.paras[j]
                i -= 1
                break

    def editable(self) -> list[Para]:
        return [p for p in self.paras if p.editable]

    # ── Menata teks baru ────────────────────────────────────────────────────
    def _right(self, par: Para, ln: Line) -> float:
        same = [o.x1 for o in par.lines if o.page == ln.page and abs(o.x0 - ln.x0) < 4 * ln.size]
        return max(same)

    def _justified(self, par: Para) -> bool:
        body = par.lines[:-1]
        if not body:
            return False
        flush = sum(self._right(par, ln) - ln.x1 < 1.5 for ln in body)
        return flush >= 0.7 * len(body) and (len(body) > 1 or par.lines[0].x1 > par.lines[-1].x1)

    def _spare_slot(self, par: Para) -> Line | None:
        """Satu baris tambahan di bawah paragraf bila ruang di bawahnya memang kosong."""
        last = par.lines[-1]
        if len(par.lines) < 2:
            return None
        steps = [b.base - a.base for a, b in zip(par.lines, par.lines[1:], strict=False)
                 if a.page == b.page and b.base > a.base]
        if not steps:
            return None
        pitch = statistics.median(steps)
        base = last.base + pitch
        page = self.doc[last.page]
        box = pymupdf.Rect(last.x0, last.y1 + 1, self._right(par, last), base + 0.4 * last.size)
        if box.y1 > page.rect.height * 0.93:
            return None
        if any(o.page == last.page and o is not last and o.y1 > box.y0 and o.y0 < box.y1
               and o.x1 > box.x0 and o.x0 < box.x1 for o in self.lines[last.page]):
            return None
        if any(box.intersects(b) for b in self.tables[last.page]):
            return None
        for info in page.get_image_info():
            if box.intersects(pymupdf.Rect(info["bbox"])):
                return None
        return Line(last.page, last.x0, last.x1, last.y0 + pitch, last.y1 + pitch, base,
                    last.size, [])

    def _words(self, par: Para, text: str) -> list[list[tuple[str, Style]]] | None:
        """Pecah menjadi kata; satu kata bisa berisi beberapa gaya ("*term*," atau "kata[1]")."""
        pieces: list[tuple[str, Style]] = []
        pos = 0
        for m in MARK_RE.finditer(text):
            pieces.append((text[pos: m.start()], par.base_style))
            obj = par.objects.get(int(m.group(1)))
            if obj is None:
                return None
            raw = [(t, s) for t, s in obj]
            raw[0] = (raw[0][0].lstrip(), raw[0][1])
            raw[-1] = (raw[-1][0].rstrip(), raw[-1][1])
            pieces += raw
            pos = m.end()
        pieces.append((text[pos:], par.base_style))
        words: list[list[tuple[str, Style]]] = [[]]
        for chunk, st in pieces:
            for k, part in enumerate(re.split(r"\s+", chunk)):
                if k and words[-1]:
                    words.append([])
                if part:
                    words[-1].append((part, st))
        words = [w for w in words if w]
        words = [piece for w in words for piece in _hyphen_pieces(w)]
        for w in words:
            for part, st in w:
                f = _font(st.family, st.bold, st.italic)
                if any(c != _JOIN and not f.has_glyph(ord(c)) for c in part):
                    return None
        return words

    def layout(self, par: Para, text: str):
        """Susunan (baris, kata, ukuran) bila teks muat di ruang aslinya; None bila tidak."""
        words = self._words(par, one_line(text))
        if not words:
            return None
        slots = list(par.lines)
        spare = self._spare_slot(par)
        for scale, extra in ((1.0, False), (0.98, False), (1.0, True), (0.96, False),
                             (0.94, True), (0.92, False), (_MIN_SCALE, True)):
            if extra and spare is None:
                continue
            size = par.size * scale
            rows = self._fill(par, words, slots + ([spare] if extra else []), size)
            if rows is not None:
                return rows, size
        return None

    def _fill(self, par: Para, words, slots: list[Line], size: float):
        space = _font(par.base_style.family, False, False).text_length(" ", size)
        widths = [sum(_width(t, s, size) for t, s in w) for w in words]
        rows, i = [], 0
        for slot in slots:
            avail = self._right(par, slot) - slot.x0 + 0.5
            j, used = i, 0.0
            while j < len(words):
                add = widths[j] + (space if j > i and not _joined(words[j]) else 0)
                if used + add > avail:
                    break
                used += add
                j += 1
            if j == i:
                if i < len(words):
                    return None
                break
            rows.append((slot, words[i:j], widths[i:j], avail - 0.5))
            i = j
        return rows if i == len(words) else None

    # ── Menulis ke PDF ──────────────────────────────────────────────────────
    def drop_harmful(self) -> None:
        """Uji penghapusan pada salinan; paragraf yang ikut menghapus/menggeser huruf lain
        (simbol berkotak tinggi seperti σ di baris tetangga) dikembalikan ke teks aslinya."""
        self._checked = True
        pages: dict[int, list[Para]] = {}
        for par in self.paras:
            if par.new_text is not None:
                for number in {ln.page for ln in par.lines}:
                    pages.setdefault(number, []).append(par)
        with pymupdf.open(stream=self._raw, filetype="pdf") as trial:
            for number, pars in pages.items():
                before = _glyphs(trial[number])
                if not _damaged(trial, number, before, pars):
                    continue
                for par in pars:
                    if par.new_text is not None and _damaged(self._raw, number, before, [par]):
                        logger.info("halaman %d: satu paragraf dipertahankan demi simbol di "
                                    "sekitarnya", number + 1)
                        par.new_text = None

    def apply(self) -> None:
        if not self._checked:
            self.drop_harmful()
        self._xref_start = self.doc.xref_length()
        by_page: dict[int, list[tuple[Para, Line]]] = {}
        jobs = []
        for par in self.paras:
            if par.new_text is None:
                continue
            fit = self.layout(par, par.new_text)
            if fit is None:
                par.new_text = None
                continue
            jobs.append((par, *fit))
            for ln in par.lines:
                by_page.setdefault(ln.page, []).append((par, ln))
        links = {n: self._take_links(n, items) for n, items in by_page.items()}
        for number, items in by_page.items():
            page = self.doc[number]
            _erase(page, [ln for _, ln in items])
        writers: dict[tuple[int, int], pymupdf.TextWriter] = {}
        for par, rows, size in jobs:
            justify = self._justified(par)
            space = _font(par.base_style.family, False, False).text_length(" ", size)
            for k, (slot, words, widths, avail) in enumerate(rows):
                last = k == len(rows) - 1
                gap = space
                gaps = sum(not _joined(w) for w in words[1:])
                if justify and not last and gaps:
                    gap = (avail - sum(widths)) / gaps
                    if gap > _MAX_GAP * space:
                        gap = space
                x = slot.x0
                for n, (word, width) in enumerate(zip(words, widths, strict=True)):
                    glued = n + 1 < len(words) and _joined(words[n + 1])
                    self._put_word(writers, links, par, slot, x, word, size, not glued)
                    x += width + (0 if glued else gap)
        for (number, color), tw in writers.items():
            tw.write_text(self.doc[number], color=pymupdf.sRGB_to_pdf(color))
        for number, items in links.items():
            for link in items:
                if link.get("placed"):
                    self.doc[number].insert_link(link["placed"])

    def _put_word(
        self, writers, links, par: Para, slot: Line, x: float, word, size: float, spaced: bool
    ) -> None:
        start = x
        word = [(t.replace(_JOIN, ""), s) for t, s in word]
        for k, (part, st) in enumerate(word):
            key = (slot.page, st.color)
            tw = writers.get(key)
            if tw is None:
                tw = writers[key] = pymupdf.TextWriter(self.doc[slot.page].rect)
            fs = size * (0.65 if st.shift else 1)
            dy = {1: -0.35, 0: 0.0, -1: 0.15}[st.shift] * size
            tail = " " if spaced and k == len(word) - 1 else ""
            tw.append((x, slot.base + dy), part + tail,
                      font=_font(st.family, st.bold, st.italic), fontsize=fs)
            x += _width(part, st, size)
        text = "".join(p for p, _ in word)
        for link in links.get(slot.page, []):
            if link["par"] is par and not link.get("placed") and link["text"] in text:
                new = {k: v for k, v in link["raw"].items() if k not in ("xref", "id")}
                new["from"] = pymupdf.Rect(start, slot.y0, x, slot.y1)
                link["placed"] = new
                break

    def _take_links(self, number: int, items) -> list[dict]:
        """Lepas tautan di paragraf yang ditulis ulang; dipasang lagi di posisi kata yang sama."""
        page = self.doc[number]
        out = []
        for raw in page.get_links():
            box = pymupdf.Rect(raw["from"])
            mid = pymupdf.Point((box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2)
            owner = next((p for p, ln in items
                          if ln.x0 - 1 <= mid.x <= ln.x1 + 1 and ln.y0 - 2 <= mid.y <= ln.y1 + 2),
                         None)
            if owner is None:
                continue
            text = page.get_textbox(box + (0.5, 1, -0.5, -1)).strip()
            page.delete_link(raw)
            if text:
                out.append({"par": owner, "raw": raw, "text": text.split()[0]})
        return out

    def _fix_unicode_maps(self) -> None:
        """MuPDF memetakan glyph bersama ke kode terakhirnya: "-" terbaca U+00AD (tersembunyi)."""
        for xref in range(self._xref_start, self.doc.xref_length()):
            kind, ref = self.doc.xref_get_key(xref, "ToUnicode")
            if kind != "xref":
                continue
            target = int(ref.split()[0])
            raw = self.doc.xref_stream(target) or b""
            new = raw
            for bad, good in _SHARED_GLYPHS:
                new = re.sub(rb"(?i)(<[0-9a-f]{4}> )<%s>(\s*\n)" % bad,
                             rb"\1<%s>\2" % good, new)
            if new != raw:
                self.doc.update_stream(target, new)

    def save(self) -> bytes:
        self._fix_unicode_maps()
        try:
            self.doc.subset_fonts()
        except Exception:  # noqa: BLE001 - tanpa subset hanya membuat berkas lebih besar
            logger.warning("subset_fonts gagal", exc_info=True)
        return self.doc.tobytes(garbage=4, deflate=True)

    def full_text(self) -> str:
        """Seluruh teks sesuai urutan baca (paragraf yang diubah memakai teks barunya)."""
        out = []
        for p in self.paras:
            body = p.new_text if p.new_text is not None else p.text
            body = MARK_RE.sub(lambda m, p=p: _object_text(p, int(m.group(1))), body)
            t = one_line(p.prefix + body)
            if t:
                out.append(t)
        return "\n\n".join(out)


def _erase(page: pymupdf.Page, lines: list[Line]) -> None:
    for ln in lines:
        # Pita tipis setinggi badan huruf: semua huruf baris ini kena, baris tetangga aman.
        page.add_redact_annot(
            pymupdf.Rect(ln.x0 - 0.3, ln.base - 0.36 * ln.size,
                         ln.x1 + 0.3, ln.base - 0.24 * ln.size),
            fill=False,
        )
    page.apply_redactions(
        images=pymupdf.PDF_REDACT_IMAGE_NONE,
        graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
        text=pymupdf.PDF_REDACT_TEXT_REMOVE,
    )


def _glyphs(page: pymupdf.Page) -> Counter:
    return Counter(
        (c["c"], round(c["origin"][0]), round(c["origin"][1]))
        for b in page.get_text("rawdict")["blocks"] for ln in b.get("lines", [])
        for s in ln["spans"] for c in s["chars"] if not c["c"].isspace()
    )


def _damaged(source, number: int, before: Counter, pars: list[Para]) -> bool:
    """True bila menghapus baris-baris ini mengubah huruf lain, atau menyisakan hurufnya."""
    own = source if isinstance(source, pymupdf.Document) else None
    doc = own or pymupdf.open(stream=source, filetype="pdf")
    try:
        lines = [ln for p in pars for ln in p.lines if ln.page == number]
        _erase(doc[number], lines)
        after = _glyphs(doc[number])
    finally:
        if own is None:
            doc.close()

    def mine(g: tuple) -> bool:
        return any(ln.x0 - 1.5 <= g[1] <= ln.x1 + 1.5 and abs(g[2] - ln.base) < 0.6 * ln.size
                   for ln in lines)

    # Koordinat dibulatkan, jadi pergeseran pembulatan 1 pt bukan kerusakan.
    lost = [g for g in before - after if not mine(g)
            and not any((g[0], g[1] + dx, g[2] + dy) in after
                        for dx in (-1, 0, 1) for dy in (-1, 0, 1))]
    return bool(lost) or any(mine(g) for g in after) or any(g not in before for g in after)


def _object_text(par: Para, n: int) -> str:
    return "".join(t for t, _ in par.objects.get(n, [])).strip()


def _hyphen_pieces(word: list[tuple[str, Style]]) -> list[list[tuple[str, Style]]]:
    """"multi-level" boleh berganti baris setelah tanda hubung; potongan lanjutan ditandai."""
    if len(word) != 1 or not re.fullmatch(r"\W*[^\W\d_]{3,}(?:-[^\W\d_]{3,})+\W*", word[0][0]):
        return [word]
    text, st = word[0]
    parts = re.findall(r"[^-]+-?", text)
    return [[(p if i == 0 else _JOIN + p, st)] for i, p in enumerate(parts)]


def _joined(word: list[tuple[str, Style]]) -> bool:
    return word[0][0].startswith(_JOIN)


def _width(text: str, st: Style, size: float) -> float:
    text = text.replace(_JOIN, "")
    return _font(st.family, st.bold, st.italic).text_length(text, size * (0.65 if st.shift else 1))
