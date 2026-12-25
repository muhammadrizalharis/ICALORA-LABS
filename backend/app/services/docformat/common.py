"""Aturan bersama: penanda objek, bagian yang boleh diubah, dan validasi hasil LLM.

Objek di dalam kalimat (sitasi, istilah miring, rumus, gambar) dikirim ke LLM sebagai penanda
``⟦k⟧`` atau ``⟦k:teks⟧`` lalu dikembalikan dari dokumen asli, sehingga isinya tak pernah berubah.
"""

from __future__ import annotations

import re
from collections import Counter

MIN_WORDS = 12

MARK_RE = re.compile(r"⟦\s*(\d+)\s*(?::([^⟦⟧]*))?⟧")
_WORD_RE = re.compile(r"[^\W\d_]{2,}", re.UNICODE)
_NUM_RE = re.compile(r"\d+(?:[.,]\d+)*")
_BRACKET_CITE_RE = re.compile(r"\[\s*\d+(?:\s*[-–,;]\s*\d+)*\s*\]")

_REFS_RE = re.compile(
    r"^\s*(?:(?:bab\s+)?[ivxlc\d]+[.)]?\s+)?(?:daftar\s+(?:pustaka|rujukan|referensi)|referensi|"
    r"references?|bibliography|works\s+cited|literature\s+cited|kepustakaan)\s*:?\s*$",
    re.IGNORECASE,
)
_AFTER_REFS_RE = re.compile(
    r"^\s*(?:(?:daftar\s+)?lampiran|appendix|appendices|bab\s+[ivxlc\d]+)\b.{0,80}$", re.IGNORECASE
)
_ABSTRACT_RE = re.compile(r"^\s*(?:abstra(?:k|ct)|ringkasan|summary|intisari)\b", re.IGNORECASE)
_CAPTION_RE = re.compile(
    r"^\s*(?:gambar|tabel|table|figure|fig\.|grafik|bagan|algoritma|algorithm|diagram|sumber|"
    r"source|catatan|note)\s*(?::|\(|[\dIVX]+(?:[.\-]\d+)*(?P<stop>\s*[.:|])?)",
    re.IGNORECASE,
)
_CAPTION_MAX_WORDS = 20
_META_RE = re.compile(
    r"^\s*(?:kata\s+kunci|keywords?|index\s+terms|e-?mail|corresponding|received|accepted|"
    r"published|diterima|disetujui|copyright|doi|how\s+to\s+cite|to\s+cite)\b",
    re.IGNORECASE,
)
_CONTACT_RE = re.compile(r"\S+@\S+\.\w+|orcid\.org|©", re.IGNORECASE)


def plain(text: str) -> str:
    """Teks tampil: penanda diganti isinya."""
    return MARK_RE.sub(lambda m: m.group(2) or "", text)


def without_marks(text: str) -> str:
    return MARK_RE.sub(" ", text)


def word_count(text: str) -> int:
    return len(_WORD_RE.findall(text))


def is_refs_heading(text: str) -> bool:
    return bool(_REFS_RE.match(text))


class SectionTracker:
    """Lacak bagian yang isinya tidak boleh diubah: halaman judul dan daftar pustaka."""

    def __init__(self, texts: list[str], front_limit: int = 80) -> None:
        self._start = 0
        for i, t in enumerate(texts[:front_limit]):
            if _ABSTRACT_RE.match(t) and len(t) < 4000:
                self._start = i
                break
        self._i = -1
        self.in_refs = False

    def allowed(self, text: str) -> bool:
        """Panggil berurutan untuk tiap blok; True bila isinya boleh diubah."""
        self._i += 1
        if is_refs_heading(text):
            self.in_refs = True
            return False
        if self.in_refs and _AFTER_REFS_RE.match(text):
            self.in_refs = False
            return False
        return not self.in_refs and self._i >= self._start


def _is_caption(shown: str) -> bool:
    """"Gambar 1. Alur …" adalah keterangan; "Gambar 1 menunjukkan bahwa …" kalimat biasa."""
    m = _CAPTION_RE.match(shown)
    return bool(m) and (bool(m.group("stop")) or word_count(shown) < _CAPTION_MAX_WORDS)


def is_prose(text: str) -> bool:
    """Paragraf isi: cukup panjang, dominan huruf, bukan keterangan gambar/kontak."""
    body = without_marks(text).strip()
    if word_count(body) < MIN_WORDS:
        return False
    shown = plain(text).strip()
    if _is_caption(shown) or _META_RE.match(shown) or _CONTACT_RE.search(shown):
        return False
    visible = [c for c in body if not c.isspace()]
    letters = sum(c.isalpha() for c in visible)
    return letters / max(1, len(visible)) >= 0.7


def marks_match(src: str, out: str) -> bool:
    """Setiap penanda muncul tepat satu kali; urutannya boleh mengikuti kalimat baru."""
    return Counter(m.group(1) for m in MARK_RE.finditer(src)) == Counter(
        m.group(1) for m in MARK_RE.finditer(out)
    )


def facts_kept(src: str, out: str) -> bool:
    """Semua angka dan sitasi bernomor pada teks asli masih ada di hasil."""
    a, b = without_marks(src), without_marks(out)
    if Counter(re.sub(r"\s", "", x) for x in _BRACKET_CITE_RE.findall(a)) - Counter(
        re.sub(r"\s", "", x) for x in _BRACKET_CITE_RE.findall(b)
    ):
        return False
    need = {n for n in _NUM_RE.findall(a) if len(n) > 1}
    return need <= set(_NUM_RE.findall(b))


_ID_WORDS = frozenset(
    "yang dan di ke dari pada untuk dengan dalam adalah ini itu tidak oleh sebagai akan dapat "
    "telah atau juga karena bahwa secara antara lebih sehingga tersebut serta terhadap".split()
)
_EN_WORDS = frozenset(
    "the and of to in is are was were for with that this by as on at from be which an or not "
    "have has it these their can than into between".split()
)


def language(text: str) -> str | None:
    """"id", "en", atau None bila tidak jelas (bahasa lain/teks terlalu pendek)."""
    words = re.findall(r"[a-z]+", without_marks(text).lower())
    a = sum(w in _ID_WORDS for w in words)
    b = sum(w in _EN_WORDS for w in words)
    if max(a, b) < 2 or max(a, b) < 1.5 * min(a, b):
        return None
    return "id" if a > b else "en"


def paraphrase_ok(src: str, out: str) -> bool:
    """Hasil layak dipakai: objek dan angka utuh, panjang wajar, dan benar-benar berubah."""
    if not out or "[[" in out or not marks_match(src, out) or not facts_kept(src, out):
        return False
    leftover = MARK_RE.sub("", out)
    if "⟦" in leftover or "⟧" in leftover:
        return False
    want, got = language(src), language(out)
    if want and got and want != got:
        return False
    a, b = word_count(without_marks(src)), word_count(without_marks(out))
    if not 0.55 <= b / max(1, a) <= 1.5:
        return False
    return re.sub(r"\W+", "", src).lower() != re.sub(r"\W+", "", out).lower()


def one_line(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()
