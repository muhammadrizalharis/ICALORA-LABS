"""Koreksi typo seluruh dokumen: daftar kesalahan diturunkan dari selisih asli vs koreksi.

LLM hanya menulis ulang paragraf dengan ejaan/tanda baca/spasi yang benar. Daftar kesalahan TIDAK
diambil dari pengakuan model, melainkan dari selisih token antara teks asli dan koreksinya, lalu
disaring dengan aturan ketat. Teks hasil dibuat hanya dari suntingan yang lolos, sehingga daftar
dan teks selalu cocok.
"""

from __future__ import annotations

import difflib
import json
import logging
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from app.services.docformat.common import (
    _AFTER_REFS_RE,
    is_refs_heading,
    language,
    word_count,
)

logger = logging.getLogger(__name__)

MIN_PARA_WORDS = 3
SIMILARITY = 0.6
MAX_WORDS_PER_EDIT = 3
_TOKEN_RE = re.compile(
    r"[^\W\d_]+(?:['’][^\W\d_]+)*|\d+(?:[.,]\d+)*|[ \t]+|\n|[^\w\s]|_", re.UNICODE
)
_WORD_RE = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)*", re.UNICODE)
_PUNCT_OK = set(".,;:!?'\"’‘“”…")
_SPACE_RE = re.compile(r"[ \t]+")

# Bentuk tidak baku menurut KBBI yang sering lolos dari model; berlaku di teks Indonesia saja.
_NONSTANDARD = dict(
    pair.split(">")
    for pair in (
        "mempengaruhi>memengaruhi analisa>analisis hipotesa>hipotesis sintesa>sintesis "
        "diagnosa>diagnosis resiko>risiko beresiko>berisiko praktek>praktik "
        "aktifitas>aktivitas efektifitas>efektivitas produktifitas>produktivitas "
        "kreatifitas>kreativitas obyek>objek obyektif>objektif subyek>subjek "
        "subyektif>subjektif sistim>sistem sistimatis>sistematis sistimatika>sistematika "
        "kwalitas>kualitas kwantitas>kuantitas kwalitatif>kualitatif kwantitatif>kuantitatif "
        "prosentase>persentase standarisasi>standardisasi jadual>jadwal nasehat>nasihat "
        "ijin>izin ijasah>ijazah jaman>zaman apotik>apotek atlit>atlet karir>karier "
        "konkrit>konkret kongkrit>konkret metoda>metode tehnik>teknik tehnologi>teknologi "
        "silahkan>silakan himbauan>imbauan menghimbau>mengimbau merubah>mengubah "
        "dirubah>diubah sekedar>sekadar ketrampilan>keterampilan propinsi>provinsi "
        "managemen>manajemen kuisioner>kuesioner antri>antre difahami>dipahami"
    ).split()
)
_NONSTANDARD_RE = re.compile(
    r"(?<![\w'’-])(" + "|".join(sorted(_NONSTANDARD, key=len, reverse=True))
    + r")(nya)?(?![\w'’])",
    re.IGNORECASE,
)

_SYSTEM = (
    "Kamu korektor ejaan. Tulis ulang setiap bagian dengan HANYA memperbaiki: salah ketik/ejaan "
    "kata, tanda baca, spasi, dan huruf besar-kecil.\n"
    "ATURAN KERAS:\n"
    "- JANGAN mengganti, menambah, atau menghapus kata. JANGAN mengubah susunan kalimat.\n"
    "- JANGAN mengubah angka, nama orang, istilah asing, singkatan, rumus, URL, dan kutipan "
    "referensi seperti [12] atau (Nama, 2020).\n"
    "- Bila bagian sudah benar, salin PERSIS tanpa perubahan.\n"
    "- Teksnya boleh Indonesia atau Inggris: pertahankan bahasanya, jangan menerjemahkan.\n"
    "- Teks diberi penanda [[1]], [[2]], dan seterusnya. Balas dengan penanda yang sama, urut, "
    "satu bagian per penanda, tanpa penjelasan dan tanpa markdown."
)
_RETRY_NOTE = "Perbaiki hanya ejaan, tanda baca, dan spasi. Jangan mengubah kata lain."

_VERIFY_SYSTEM = (
    "Kamu juri ejaan. Untuk setiap butir, putuskan apakah kata 'salah' di dalam kalimatnya "
    "PASTI salah ketik/ejaan dan 'benar' adalah ejaan yang tepat. Kata asing, nama, istilah "
    "teknis, dan singkatan yang sah BUKAN kesalahan. Bila ragu, jawab false. Balas HANYA JSON: "
    '{"hasil": [{"id": <nomor>, "salah": true|false}]}'
)


@dataclass
class Edit:
    start: int
    end: int
    new: str
    kind: str  # ejaan | tanda baca | spasi | huruf
    wrong: str = ""
    right: str = ""


@dataclass
class TypoReport:
    items: list[dict] = field(default_factory=list)
    paragraphs_total: int = 0
    paragraphs_checked: int = 0


def checkable(texts: list[str]) -> list[bool]:
    """Paragraf mana yang diperiksa: bukan daftar pustaka, cukup panjang, ada huruf."""
    out = []
    in_refs = False
    for t in texts:
        if is_refs_heading(t):
            in_refs = True
            out.append(False)
            continue
        if in_refs and _AFTER_REFS_RE.match(t):
            in_refs = False
            out.append(False)
            continue
        out.append(not in_refs and word_count(t) >= MIN_PARA_WORDS)
    return out


def _tokens(text: str) -> list[tuple[str, int]]:
    return [(m.group(0), m.start()) for m in _TOKEN_RE.finditer(text)]


def _is_space(tok: str) -> bool:
    return bool(tok) and tok.strip(" \t") == ""


def _is_word(tok: str) -> bool:
    return bool(_WORD_RE.fullmatch(tok))


def _ratio(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a.lower(), b.lower()).ratio()


def _sentence_start(text: str, pos: int) -> bool:
    before = text[:pos].rstrip(" \t\"'“‘(")
    return not before or before[-1] in ".!?\n:" or before.endswith("\t")


def _lower_forms(texts: list[str]) -> set[str]:
    seen: set[str] = set()
    for t in texts:
        seen.update(w for w in _WORD_RE.findall(t) if w.islower())
    return seen


def _word_edit_ok(orig: list[str], new: list[str]) -> bool:
    if len(orig) > MAX_WORDS_PER_EDIT or len(new) > MAX_WORDS_PER_EDIT:
        return False
    a, b = "".join(orig), "".join(new)
    if not a or not b or (len(orig) == len(new) and a == b):
        return False
    if (a.isupper() or b.isupper()) and len(a) > 1:
        return False  # singkatan
    if len(orig) == len(new):
        return all(_ratio(x, y) >= SIMILARITY for x, y in zip(orig, new, strict=True))
    if min(len(orig), len(new)) == 1:  # "dimana" -> "di mana"
        return _ratio(a, b) >= 0.85
    return False


def derive_edits(orig: str, fixed: str, lower_forms: set[str]) -> list[Edit]:
    """Selisih token asli vs koreksi, hanya yang memenuhi aturan ketat."""
    ta, tb = _tokens(orig), _tokens(fixed)
    sa, sb = [t for t, _ in ta], [t for t, _ in tb]
    edits: list[Edit] = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, sa, sb, autojunk=False).get_opcodes():
        if op == "equal":
            continue
        a, b = sa[i1:i2], sb[j1:j2]
        if op == "replace" and len(a) == len(b) > 1:
            pieces = [
                ([x], [y], i1 + k, i1 + k + 1) for k, (x, y) in enumerate(zip(a, b, strict=True))
            ]
        else:
            pieces = [(a, b, i1, i2)]
        for pa, pb, k1, k2 in pieces:
            start = ta[k1][1] if k1 < len(ta) else len(orig)
            end = (ta[k2 - 1][1] + len(ta[k2 - 1][0])) if k2 > k1 else start
            if any(re.search(r"\d", t) for t in pa + pb) or "\n" in pa + pb:
                continue
            edit = _classify(orig, start, end, pa, pb, lower_forms)
            if edit:
                edits.append(edit)
    return edits


def _classify(
    orig: str, start: int, end: int, a: list[str], b: list[str], lower_forms: set[str]
) -> Edit | None:
    aw, bw = [t for t in a if _is_word(t)], [t for t in b if _is_word(t)]
    other_a = [t for t in a if not _is_word(t) and not _is_space(t)]
    other_b = [t for t in b if not _is_word(t) and not _is_space(t)]
    new = "".join(b)
    if aw or bw:
        if other_a != other_b or aw == bw:
            return None
        if len(aw) == len(bw):
            if [t for t in a if _is_space(t)] != [t for t in b if _is_space(t)]:
                return None
            if all(x.lower() == y.lower() for x, y in zip(aw, bw, strict=True)):
                return _case_edit(orig, start, a, b, aw, bw, lower_forms)
        elif "".join(aw).lower() != "".join(bw).lower():
            return None  # pisah/gabung kata hanya boleh bila hurufnya sama persis
        if not _word_edit_ok(aw, bw):
            return None
        if any(x[0].isupper() and not _sentence_start(orig, start) for x in aw):
            return None  # nama/istilah di tengah kalimat
        return Edit(start, end, new, "ejaan", " ".join(aw), " ".join(bw))
    if other_a == other_b:
        before = orig[start - 1:start]
        after = orig[end:end + 1]
        if before.isalnum() and after.isalnum() and " " not in new:
            return None  # menggabung dua kata
        return Edit(start, end, new, "spasi", repr_ws("".join(a)), repr_ws(new))
    if all(t in _PUNCT_OK for t in other_a + other_b):
        return Edit(start, end, new, "tanda baca", "".join(other_a) or "∅", "".join(other_b) or "∅")
    return None


def repr_ws(s: str) -> str:
    return s.replace(" ", "␣").replace("\t", "⇥") if s else "∅"


def _case_edit(orig, start, a, b, aw, bw, lower_forms) -> Edit | None:
    if len(aw) != 1 or len(a) != len(b):
        return None
    end = start + len("".join(a))
    x, y = aw[0], bw[0]
    if x[0].islower() and y[0].isupper() and x[1:] == y[1:] and _sentence_start(orig, start):
        return Edit(start, end, "".join(b), "huruf", x, y)
    if x[0].isupper() and y[0].islower() and x[1:] == y[1:] and y in lower_forms \
            and not _sentence_start(orig, start):
        return Edit(start, end, "".join(b), "huruf", x, y)
    return None


def _local(text: str, e: Edit) -> tuple[str, str]:
    """Cuplikan pendek di sekitar suntingan (satu kata kiri-kanan) sebelum dan sesudah."""
    left = re.search(r"\S*$", text[:e.start]).group(0)[-20:]
    right = re.match(r"\S*", text[e.end:]).group(0)[:20]
    return left + text[e.start:e.end] + right, left + e.new + right


def apply_edits(text: str, edits: list[Edit]) -> str:
    out, pos = [], 0
    for e in sorted(edits, key=lambda e: e.start):
        if e.start < pos:
            continue
        out.append(text[pos:e.start])
        out.append(e.new)
        pos = e.end
    out.append(text[pos:])
    return "".join(out)


def non_overlapping(edits: list[Edit]) -> list[Edit]:
    keep, pos = [], 0
    for e in sorted(edits, key=lambda e: (e.start, e.end)):
        if e.start >= pos:
            keep.append(e)
            pos = max(pos, e.end)
    return keep


def _context(text: str, start: int, end: int) -> str:
    lo = max(0, start - 50)
    hi = min(len(text), end + 50)
    body = re.sub(r"\s+", " ", text[lo:hi]).strip()
    return ("…" if lo else "") + body + ("…" if hi < len(text) else "")


def _unfixes_standard(wrong: str, right: str) -> bool:
    """Model kadang mengubah bentuk baku menjadi tidak baku (standardisasi -> standarisasi)."""
    a, b = wrong.lower(), right.lower()
    return any(good in a and bad in b and good not in b for bad, good in _NONSTANDARD.items())


def nonstandard_edits(text: str) -> list[Edit]:
    """Kata tidak baku yang bentuk bakunya pasti (tanpa LLM)."""
    if language(text) != "id":
        return []
    out = []
    for m in _NONSTANDARD_RE.finditer(text):
        w = m.group(0)
        r = _NONSTANDARD[m.group(1).lower()] + (m.group(2) or "").lower()
        if w.isupper():
            r = r.upper()
        elif w[0].isupper():
            if not _sentence_start(text, m.start()):
                continue  # bagian dari nama
            r = r[0].upper() + r[1:]
        out.append(Edit(m.start(), m.end(), r, "ejaan", w, r))
    return out


def _verify(pairs: dict[tuple[str, str], str], budget_end: float) -> set[tuple[str, str]]:
    """Kirim sekali lagi pasangan ejaan unik; yang tidak dipastikan salah dibuang."""
    from app.services.llm.provider import get_llm
    from app.services.llm.tasks import _TRANSFORM_NUM_CTX, _extract_json

    if not pairs:
        return set()
    keys = list(pairs)
    ok: set[tuple[str, str]] = set()
    llm = get_llm()
    for lo in range(0, len(keys), 25):
        if time.monotonic() > budget_end:
            break
        chunk = keys[lo:lo + 25]
        lines = [
            {"id": i, "salah": w, "benar": r, "kalimat": pairs[(w, r)]}
            for i, (w, r) in enumerate(chunk)
        ]
        try:
            raw = llm.chat(
                [{"role": "system", "content": _VERIFY_SYSTEM},
                 {"role": "user", "content": json.dumps(lines, ensure_ascii=False)}],
                temperature=0.0, max_tokens=900,
                num_ctx=_TRANSFORM_NUM_CTX,  # berbeda dari panggilan lain = model dimuat ulang
                timeout=min(150.0, max(20.0, budget_end - time.monotonic())),
            )
            data = _extract_json(raw)
            for item in data.get("hasil", []) if isinstance(data, dict) else []:
                if item.get("salah") is True and isinstance(item.get("id"), int) \
                        and 0 <= item["id"] < len(chunk):
                    ok.add(chunk[item["id"]])
        except Exception:  # noqa: BLE001 - tanpa putusan juri, pasangan itu dibuang
            logger.warning("verifikasi ejaan gagal", exc_info=True)
    return ok


def find_corrections(
    texts: list[str], budget_seconds: float = 900.0, skip: frozenset[str] = frozenset()
) -> tuple[list[list[Edit]], TypoReport]:
    """Untuk tiap paragraf: suntingan yang lolos. Pasangan ejaan berlaku di semua kemunculan.
    `skip`: paragraf yang teksnya tidak bisa dipercaya (rumus dari PDF) dan tidak diperiksa."""
    from app.services.llm.tasks import rewrite_units

    flags = [ok and t.strip() not in skip for t, ok in zip(texts, checkable(texts), strict=True)]
    idx = [i for i, f in enumerate(flags) if f]
    report = TypoReport(paragraphs_total=sum(1 for t in texts if t.strip()))
    per_para: list[list[Edit]] = [[] for _ in texts]
    if not idx:
        return per_para, report
    started = time.monotonic()
    units = [texts[i] for i in idx]

    def ok_len(i: int, out: str) -> bool:
        a, b = len(units[i]), len(out)
        return a > 0 and 0.85 <= b / a <= 1.15 and "[[" not in out

    fixed = rewrite_units(
        _SYSTEM, units, temperature=0.05, check=ok_len,
        budget_seconds=budget_seconds * 0.8, retry_note=_RETRY_NOTE,
    )
    report.paragraphs_checked = sum(f is not None for f in fixed)
    lower = _lower_forms(texts)

    cand: dict[int, list[Edit]] = {}
    for n, i in enumerate(idx):
        if fixed[n] is not None:
            cand[i] = [e for e in derive_edits(texts[i], fixed[n], lower)
                       if not _unfixes_standard(e.wrong, e.right)]

    pairs: dict[tuple[str, str], str] = {}
    for i, edits in cand.items():
        for e in edits:
            if e.kind == "ejaan":
                pairs.setdefault((e.wrong, e.right), _context(texts[i], e.start, e.end))
    verified = _verify(pairs, started + budget_seconds)

    for i, edits in cand.items():
        per_para[i] = [e for e in edits if e.kind != "ejaan" or (e.wrong, e.right) in verified]
    # Pasangan yang lolos diterapkan juga pada kemunculan lain yang tak disentuh model.
    if verified:
        for i, t in enumerate(texts):
            if not flags[i]:
                continue
            extra = []
            for w, r in verified:
                if " " in w or " " in r:
                    continue
                for m in re.finditer(rf"(?<![\w'’]){re.escape(w)}(?![\w'’])", t):
                    extra.append(Edit(m.start(), m.end(), r, "ejaan", w, r))
            per_para[i] = non_overlapping(per_para[i] + extra) if extra else non_overlapping(
                per_para[i]
            )
    for i, t in enumerate(texts):
        if flags[i]:
            per_para[i] = non_overlapping(nonstandard_edits(t) + per_para[i])

    counts: Counter = Counter()
    first: dict[tuple, str] = {}
    for i, edits in enumerate(per_para):
        for e in edits:
            if e.kind != "ejaan":
                e.wrong, e.right = _local(texts[i], e)
            key = (e.kind, e.wrong, e.right)
            counts[key] += 1
            first.setdefault(key, _context(texts[i], e.start, e.end))
    grouped: dict[str, list[dict]] = defaultdict(list)
    for (kind, w, r), n in counts.items():
        grouped[kind].append({"kind": kind, "wrong": w, "suggestion": r, "count": n,
                              "context": first[(kind, w, r)]})
    order = ["ejaan", "tanda baca", "spasi", "huruf"]
    report.items = [it for k in order for it in sorted(grouped[k], key=lambda d: -d["count"])]
    return per_para, report


def _wrapped_blocks(text: str) -> list[str]:
    """Satukan baris yang terputus di tengah kalimat (teks salinan dari PDF); tanpa ini tiap
    awal baris dikira awal kalimat. "\\n".join(hasil) selalu sama dengan teks masukan."""
    blocks: list[str] = []
    for line in text.split("\n"):
        prev = blocks[-1].rstrip() if blocks else ""
        if prev and prev[-1] not in ".!?:;" and line.lstrip()[:1].islower():
            blocks[-1] += "\n" + line
        else:
            blocks.append(line)
    return blocks


def correct_text(text: str) -> tuple[str, TypoReport]:
    """Teks tempel: kembalikan teks hasil (susunan baris tetap) dan laporan."""
    blocks = _wrapped_blocks(text)
    per_para, report = find_corrections(blocks)
    fixed = "\n".join(apply_edits(t, e) for t, e in zip(blocks, per_para, strict=True))
    return fixed, report
