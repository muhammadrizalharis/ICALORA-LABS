"""Deteksi kemiripan / plagiarisme terhadap korpus.

Strategi dua lapis (seperti alat komersial):
  1. Semantik (parafrase): embed teks (bge-m3, GPU) lalu cari tetangga
     terdekat di corpus_embeddings via pgvector cosine (index HNSW).
  2. Leksikal (salinan): MinHash Jaccard antara teks masukan dan dokumen
     kandidat (dari corpus_fingerprints).

Keterbatasan MVP: fingerprint tingkat-dokumen, jadi angka leksikal adalah
kemiripan keseluruhan, bukan per-paragraf. Pencocokan tingkat-paragraf
menyusul (chunk-level).
"""

from __future__ import annotations

import hashlib
import logging
import re
import unicodedata
from datetime import datetime, timezone

from sqlalchemy import text

from app.core.clients import corpus_size, embedded_corpus_size, engine
from app.core.config import get_settings
from app.ingest.common import (
    decompress_text,
    make_minhash,
    minhash_from_bytes,
    text_metrics,
)
from app.services import user_corpus
from app.services.embedding import embed_chunks_budgeted
from app.services.llm.provider import get_llm
from app.services.textnorm import fold_for_detection

_log = logging.getLogger(__name__)
_settings = get_settings()

_SHINGLE = 5
_SENT_RE = re.compile(r"[^.!?\n]+[.!?]?", re.UNICODE)
_WORD_RE = re.compile(r"\w+", re.UNICODE)


def _words(text: str | None) -> list[str]:
    """Token kata huruf kecil dari teks yang dinormalisasi (NFKC, tanpa karakter tak terlihat,
    homoglyph -> Latin): sisipan zero-width/homoglyph tidak lagi memecah atau mengubah kata
    sehingga salinan tetap terdeteksi. Posisi kalimat tetap dihitung pada teks asli."""
    return [w.lower() for w in _WORD_RE.findall(fold_for_detection(text or ""))]

# Pencocokan char-n-gram (tahan artefak ekstraksi PDF). Ekstraksi PDF kolom
# ganda kerap menyisipkan spasi di tengah kata ("exp loration", "pat terns")
# atau menempelkan kata ("wheredenotes"), sehingga shingle KATA gagal cocok
# walau teksnya identik. N-gram KARAKTER atas teks yang dinormalisasi (huruf
# kecil, non-alfanumerik dibuang) kebal terhadap artefak spasi tersebut. 20
# karakter cukup spesifik agar frasa umum pendek tak memicu positif palsu.
_CHAR_NGRAM = 20

# Rentang teks di antara tanda kutip (minimal 10 karakter agar bukan apostrof).
_QUOTE_RE = re.compile(r'["“”„«»][^"“”„«»]{10,}?["“”„«»]', re.UNICODE)

# Penanda sitasi: (… 2020), [12]/[1-3]/[1,2], dkk./et al.
_CITATION_RE = re.compile(
    r"\([^()]*\b(?:19|20)\d{2}[a-z]?\b[^()]*\)"
    r"|\[\s*\d+(?:\s*[-,]\s*\d+)*\s*\]"
    r"|\b(?:dkk|et al)\.",
    re.UNICODE,
)

# Awal bagian daftar pustaka / referensi (judul baris).
_BIB_RE = re.compile(
    r"(?i)(?:^|\n)\s*(?:daftar pustaka|daftar rujukan|referensi|references|"
    r"bibliography|works cited)\s*(?:\n|:|$)",
    re.UNICODE,
)

# Kategori temuan — skema ORISINAL berbasis sifat & tingkat keparahan
# kecocokan (bukan model status-sitasi milik alat komersial). Urutan = dari
# paling berisiko ke paling aman.
#   salinan_langsung : teks nyaris identik, tanpa atribusi  (paling berat)
#   kemiripan_kuat   : tumpang-tindih leksikal tinggi tapi parsial/ditata ulang
#   indikasi_parafrase: mirip makna, kata diubah (leksikal rendah)
#   sumber_terkredit : dikutip & disitasi dengan benar      (tidak dihitung risiko)
_MATCH_GROUP_ORDER = [
    "salinan_langsung",
    "kemiripan_kuat",
    "indikasi_parafrase",
    "sumber_terkredit",
]

# Ambang pencocokan tingkat-kalimat (lebih sensitif agar tumpang-tindih
# parsial ikut tertangkap — penting untuk ketelitian akademik).
_MATCH_MIN = 0.30      # minimum containment shingle agar dihitung sebagai temuan
_VERBATIM_AT = 0.80    # >= ini: dianggap salinan nyaris persis
_STRUCTURAL_AT = 0.45  # >= ini: kemiripan kuat terstruktur
# Deteksi frasa (sub-kalimat): lari kata verbatim beruntun sepanjang ini atau
# lebih DI DALAM kalimat yang secara keseluruhan tak melewati ambang containment
# tetap ditandai sebagai salinan langsung (fragmen). Ini menangkap potongan
# teks yang disalin persis meski sisanya diubah — selaras dengan alat komersial
# yang menyorot fragmen pendek, tanpa menggelembungkan skor (bobot proporsional
# pada porsi kalimat yang benar-benar identik). 8 kata = ambang standar plagiat.
_PHRASE_MIN_WORDS = 8

# Dengan sumber daring, kandidat bisa mencapai ribuan. Pencocokan per-kalimat
# (apalagi + char-n-gram) atas ribuan kandidat melewati anggaran waktu. Pra-
# peringkat MURAH berbasis containment shingle-kata tingkat-DOKUMEN menyaring
# ke top-N paling relevan sebelum tahap mahal. Sumber plagiarisme nyata selalu
# beririsan tinggi dengan dokumen → lolos; ribuan kandidat tak relevan dibuang.
_MAX_MATCH_CANDIDATES = 200

# Deteksi identitas publikasi (reverse-containment): bila teks SUMBER
# (mis. abstrak dari OpenAlex) nyaris seluruhnya termuat di dokumen, dokumen
# kemungkinan adalah publikasi terbit itu sendiri (atau turunannya).
_PUBMATCH_MIN = 0.75        # >= 75% teks sumber termuat di dokumen → cocok publikasi
_PUBMATCH_MIN_WORDS = 40    # abaikan sumber terlalu pendek (judul/snippet)
_PUBMATCH_COVER_MIN = 70.0  # >= 70% isi dokumen dijelaskan SATU sumber teks-penuh OA
_CONTAIN_SHOW = 40.0        # tampilkan sumber ber-containment tinggi walau 0% tersorot

# Bobot kontribusi tiap kategori pada Indeks Integritas (salinan penuh = 1.0,
# makin "longgar" makin kecil; sumber terkredit tidak menambah risiko).
_GROUP_WEIGHT = {
    "salinan_langsung": 1.0,
    "kemiripan_kuat": 0.85,
    "indikasi_parafrase": 0.6,
    "sumber_terkredit": 0.0,
}

# TANPA BATAS: seluruh teks dokumen disimpan dan SEMUA passage yang cocok
# dikembalikan, berapa pun panjang dokumennya (puluhan/ratusan halaman).
# Membatasi akan membuat sorotan berhenti di halaman awal pada dokumen panjang,
# jadi tidak ada cap — setiap halaman yang benar-benar mirip wajib tersorot.


def _classify_match(
    sent: str,
    idx: int,
    best_ratio: float,
    quoted_spans: list[tuple[int, int]],
    cite_spans: list[tuple[int, int]],
    bib_start: int | None,
    run_words: int = 0,
) -> dict:
    """Tentukan kategori temuan berdasar atribusi + kekuatan kecocokan.

    `run_words` = panjang lari kata verbatim terpanjang di kalimat ini. Bila
    >= `_PHRASE_MIN_WORDS`, kalimat memuat fragmen yang disalin persis sehingga
    digolongkan `salinan_langsung` meski containment keseluruhannya rendah.
    """
    if idx < 0:
        quoted = cited = in_bib = False
    else:
        end = idx + len(sent)
        mid = idx + len(sent) // 2
        quoted = any(s <= mid <= e for s, e in quoted_spans)
        cited = any(s < end + 80 and e > idx for s, e in cite_spans)
        in_bib = bib_start is not None and idx >= bib_start
    # Dikutip DAN disitasi dengan benar → atribusi sah (bukan risiko).
    if cited and quoted:
        group = "sumber_terkredit"
    elif best_ratio >= _VERBATIM_AT:
        group = "salinan_langsung"
    elif run_words >= _PHRASE_MIN_WORDS:
        # Fragmen verbatim panjang di dalam kalimat = salinan langsung (parsial).
        group = "salinan_langsung"
    elif best_ratio >= _STRUCTURAL_AT:
        group = "kemiripan_kuat"
    else:
        group = "indikasi_parafrase"
    return {"quoted": quoted, "cited": cited, "in_bibliography": in_bib, "group": group}



def _shingles(words: list[str], n: int = _SHINGLE) -> set[str]:
    if len(words) < n:
        return {" ".join(words)} if words else set()
    return {" ".join(words[i : i + n]) for i in range(len(words) - n + 1)}


def _shingle_seq(words: list[str], n: int = _SHINGLE) -> list[str]:
    """Shingle BERURUTAN (list) — untuk mendeteksi lari verbatim beruntun.
    `set(_shingle_seq(w)) == _shingles(w)`.
    """
    if len(words) < n:
        return [" ".join(words)] if words else []
    return [" ".join(words[i : i + n]) for i in range(len(words) - n + 1)]


def _longest_shingle_run(seq: list[str], cset: set[str]) -> int:
    """Jumlah shingle beruntun terpanjang di `seq` yang ada di `cset`."""
    best = cur = 0
    for sh in seq:
        if sh in cset:
            cur += 1
            if cur > best:
                best = cur
        else:
            cur = 0
    return best


def _sentences(s: str) -> list[str]:
    return [m.group(0).strip() for m in _SENT_RE.finditer(s) if len(m.group(0).strip()) >= 20]


def _char_norm(s: str) -> str:
    """Normalisasi untuk pencocokan char-n-gram: NFKD, huruf kecil, hanya
    alfanumerik (buang spasi/tanda baca). Membuat 'exp loration' dan
    'exploration' identik → kebal artefak ekstraksi PDF."""
    s = unicodedata.normalize("NFKD", fold_for_detection(s or "")).lower()
    return re.sub(r"[^a-z0-9]", "", s)


def _char_ngrams(normed: str, n: int = _CHAR_NGRAM) -> set[str]:
    """Himpunan n-gram karakter dari teks yang SUDAH dinormalisasi (_char_norm)."""
    if len(normed) < n:
        return {normed} if normed else set()
    return {normed[i : i + n] for i in range(len(normed) - n + 1)}


def _chunk_match(
    doc: str,
    candidates: list[dict],
    threshold: float = _MATCH_MIN,
    exclude: dict | None = None,
) -> dict:
    """Pencocokan tingkat-kalimat (tingkat kalimat) terhadap dokumen kandidat.

    Untuk tiap kalimat masukan, hitung containment shingle terhadap gabungan
    shingle tiap dokumen kandidat; kalimat dengan containment di atas ambang
    ditandai sebagai temuan dan diberi kategori sesuai kekuatan kecocokan.
    Indeks Integritas = proporsi karakter yang cocok, DIBOBOT per kategori
    (salinan penuh bobot 1.0, parsial/parafrase lebih kecil).

    `exclude` adalah pengaturan yang DIKUNCI saat cek dijalankan (dipilih user
    sebelum pengecekan): kecocokan yang dikecualikan tidak ikut menghitung
    Indeks Integritas maupun tampil sebagai temuan. Kunci yang didukung:
      - ``bibliography`` (bool): abaikan kecocokan di bagian daftar pustaka.
      - ``quotes`` (bool): abaikan kecocokan yang berada dalam tanda kutip.
      - ``min_source_percent`` (float): abaikan sumber yang kontribusinya
        kurang dari N% dokumen (0 = nonaktif).
    """
    exclude = exclude or {}
    ex_bib = bool(exclude.get("bibliography"))
    ex_quotes = bool(exclude.get("quotes"))
    min_pct = max(0.0, float(exclude.get("min_source_percent") or 0.0))

    # Pra-peringkat MURAH: hitung containment shingle-KATA tiap kandidat
    # terhadap SELURUH dokumen (satu set shingle dokumen), lalu pertahankan
    # hanya top-N untuk pencocokan per-kalimat yang mahal (termasuk char-n-gram).
    # Char-n-gram dibangun HANYA untuk yang lolos → biaya terbatas. Sumber nyata
    # (teks penuh) selalu beririsan tinggi → aman; ribuan kandidat tak relevan
    # dibuang sebelum tahap mahal.
    doc_words = _words(doc)
    doc_sh = _shingles(doc_words)
    prelim: list[tuple[dict, set[str], int]] = []
    for c in candidates:
        body = c.get("_fulltext") or ""
        if not body:
            continue
        words = _words(body)
        wsh = _shingles(words)
        prelim.append((c, wsh, len(wsh & doc_sh)))
    prelim.sort(key=lambda t: t[2], reverse=True)
    cand_shingles: list[tuple[dict, set[str], set[str], str]] = [
        (
            c,
            wsh,
            _char_ngrams(_char_norm(c.get("_fulltext") or "")),
            _char_norm(c.get("_fulltext") or ""),
        )
        for c, wsh, _ov in prelim[:_MAX_MATCH_CANDIDATES]
    ]

    sentences = _sentences(doc)
    # Basis skor = jumlah KATA dokumen (bukan panjang karakter mentah yang ikut
    # menghitung spasi/baris-baru/header antar-kalimat ~15% dokumen, sehingga
    # dokumen identik pun tak pernah mencapai ~100%). Dengan basis kata, dokumen
    # yang benar-benar sama mendekati 100%, sementara teks tak-berkaitan tetap 0.
    total_words = max(len(doc_words), 1)

    quoted_spans = [(m.start(), m.end()) for m in _QUOTE_RE.finditer(doc)]
    cite_spans = [(m.start(), m.end()) for m in _CITATION_RE.finditer(doc)]
    bib_m = _BIB_RE.search(doc)
    bib_start = bib_m.start() if bib_m else None
    low_doc = doc.lower()

    # Kumpulkan dulu seluruh kecocokan mentah; exclude diterapkan setelahnya
    # (ambang per-sumber butuh total kontribusi tiap sumber lebih dulu).
    raw: list[dict] = []
    for sent in sentences:
        words = _words(sent)
        sh_seq = _shingle_seq(words)
        sh = set(sh_seq)
        if not sh:
            continue
        sent_wc = max(len(words), 1)
        sent_norm = _char_norm(sent)
        sent_cgrams = _char_ngrams(sent_norm)
        # Kalimat PENDEK (ternormalisasi < _CHAR_NGRAM) tak bisa membentuk
        # n-gram karakter yang cocok dengan jendela 20-char sumber, sehingga
        # judul-seksi/frasa pendek yang tersalin persis luput. Untuk itu,
        # cek kemunculan SUBSTRING persis di teks sumber ternormalisasi.
        sent_short = 0 < len(sent_norm) < _CHAR_NGRAM
        best_score = 0.0
        best_ratio = 0.0
        best_run_words = 0
        best_src: dict | None = None
        for c, cset, ccgrams, cnorm in cand_shingles:
            if not cset:
                continue
            overlap = len(sh & cset)
            ratio = overlap / len(sh)
            run = _longest_shingle_run(sh_seq, cset)
            # Lari `run` shingle beruntun ≈ (run + n-1) kata verbatim, dibatasi
            # jumlah kata kalimat (kalimat pendek tak boleh dihitung berlebih).
            run_words = min(run + _SHINGLE - 1, len(words)) if run > 0 else 0
            run_cov = run_words / sent_wc
            # Containment char-n-gram: tahan artefak spasi ekstraksi PDF. Bila
            # kalimat ini (dinormalisasi) muncul di sumber meski shingle KATA
            # gagal karena spasi nyasar, rasio ini tetap tinggi.
            char_ratio = 0.0
            if sent_short:
                char_ratio = 1.0 if sent_norm in cnorm else 0.0
            elif sent_cgrams and ccgrams:
                char_ratio = len(sent_cgrams & ccgrams) / len(sent_cgrams)
            score = max(ratio, run_cov, char_ratio)
            if score > best_score:
                best_score = score
                best_ratio = max(ratio, char_ratio)
                best_run_words = run_words
                best_src = c
        qualifies = best_src is not None and (
            best_ratio >= threshold or best_run_words >= _PHRASE_MIN_WORDS
        )
        if qualifies:
            idx = doc.find(sent)
            if idx < 0:
                idx = low_doc.find(sent.lower())
            status = _classify_match(
                sent, idx, best_ratio, quoted_spans, cite_spans, bib_start,
                run_words=best_run_words,
            )
            # Porsi kalimat yang benar-benar tumpang-tindih: ambil yang lebih
            # besar antara containment keseluruhan dan cakupan fragmen verbatim,
            # agar pembobotan indeks proporsional terhadap teks yang identik.
            effective = max(best_ratio, best_run_words / sent_wc)
            skey = (best_src.get("doi") or best_src.get("title") or "").lower().strip()
            raw.append(
                {
                    "sent": sent,
                    "sent_wc": sent_wc,
                    "best_ratio": effective,
                    "verbatim_words": best_run_words,
                    "best_src": best_src,
                    "skey": skey,
                    "status": status,
                    "group": status["group"],
                }
            )

    # Terapkan exclude bibliografi/kutipan lebih dulu, lalu ambang per-sumber
    # dihitung dari sisa kecocokan (sumber yang hanya muncul di daftar pustaka
    # tak ikut terhitung).
    def _attrib_ok(m: dict) -> bool:
        if ex_bib and m["status"]["in_bibliography"]:
            return False
        if ex_quotes and m["status"]["quoted"]:
            return False
        return True

    kept = [m for m in raw if _attrib_ok(m)]

    excluded_sources: set[str] = set()
    if min_pct > 0:
        pre_words: dict[str, float] = {}
        for m in kept:
            if m["skey"]:
                pre_words[m["skey"]] = pre_words.get(m["skey"], 0.0) + m["sent_wc"]
        for key, wc in pre_words.items():
            if wc / total_words * 100 < min_pct:
                excluded_sources.add(key)
        if excluded_sources:
            kept = [m for m in kept if m["skey"] not in excluded_sources]

    # ── Indeks Kemiripan tingkat-DOKUMEN (containment char-n-gram) ───────────
    # Pencocokan tingkat-kalimat melewatkan ~15-17% teks yang dibuang pemenggal
    # kalimat (header seksi, afiliasi, daftar pustaka, fragmen terpotong di
    # singkatan/angka), sehingga dokumen IDENTIK pun tak pernah ~100%. Indeks
    # kemiripan utama memakai containment n-gram KARAKTER seluruh dokumen
    # terhadap gabungan sumber: dokumen sama → ~100%, tak-berkaitan → ~0%,
    # sebagian-tersalin → proporsional. Menghormati Exclude: buang bibliografi
    # (potong di `bib_start`) dan kutipan (kosongkan span) sebelum normalisasi.
    work = doc[:bib_start] if (ex_bib and bib_start is not None) else doc
    if ex_quotes and quoted_spans:
        chars = list(work)
        for s, e in quoted_spans:
            for i in range(s, min(e, len(chars))):
                chars[i] = " "
        work = "".join(chars)
    doc_cgrams = _char_ngrams(_char_norm(work))
    active_cands = [
        (c, ccgrams)
        for c, _cset, ccgrams, _cnorm in cand_shingles
        if (c.get("doi") or c.get("title") or "").lower().strip() not in excluded_sources
    ]
    covered: set[str] = set()
    source_coverage: dict[str, float] = {}
    for c, ccgrams in active_cands:
        if not doc_cgrams or not ccgrams:
            continue
        inter = doc_cgrams & ccgrams
        if not inter:
            continue
        covered |= inter
        skey = (c.get("doi") or c.get("title") or "").lower().strip()
        if skey:
            cov = len(inter) / len(doc_cgrams) * 100
            if cov > source_coverage.get(skey, 0.0):
                source_coverage[skey] = round(cov, 1)
    coverage_index = round(len(covered) / len(doc_cgrams) * 100, 1) if doc_cgrams else 0.0

    matched: list[dict] = []
    sim_words = 0.0
    weighted_words = 0.0
    group_words = {k: 0.0 for k in _MATCH_GROUP_ORDER}
    group_count = {k: 0 for k in _MATCH_GROUP_ORDER}
    source_contrib: dict[str, float] = {}
    for m in kept:
        sent = m["sent"]
        best_ratio = m["best_ratio"]
        sent_wc = m["sent_wc"]
        best_src = m["best_src"]
        status = m["status"]
        grp = m["group"]
        matched_words = sent_wc * best_ratio
        group_words[grp] += matched_words
        group_count[grp] += 1
        # Indeks Kemiripan (gaya Turnitin): porsi KATA dokumen yang tumpang-
        # tindih dengan sumber, TERMASUK materi terkutip/tersitasi (pengguna
        # dapat mengecualikannya lewat pengaturan Exclude). Dokumen identik →
        # mendekati 100%.
        sim_words += matched_words
        # Indeks berbobot-kategori (untuk komponen integritas): salinan penuh
        # bobot 1.0, parafrase lebih kecil, materi terkredit 0.
        weighted_words += matched_words * _GROUP_WEIGHT[grp]
        # Kontribusi per-sumber (porsi dokumen yang tersorot ke sumber ini) —
        # dipakai agar "Sumber Teratas" selaras dengan "Ringkasan Kecocokan".
        if m["skey"]:
            source_contrib[m["skey"]] = source_contrib.get(m["skey"], 0.0) + matched_words
        matched.append(
            {
                "sentence": sent[:300],
                "match_ratio": round(best_ratio * 100, 1),
                "source_title": best_src.get("title"),
                "source_doi": best_src.get("doi"),
                "doc_id": best_src.get("doc_id"),
                "char_len": len(sent),
                "verbatim_words": m.get("verbatim_words", 0),
                "quoted": status["quoted"],
                "cited": status["cited"],
                "in_bibliography": status["in_bibliography"],
                "group": grp,
            }
        )

    # Indeks Kemiripan utama = containment char-n-gram tingkat-dokumen
    # (identik → ~100%, tak-berkaitan → ~0%). Angka berbasis-kalimat disimpan
    # terpisah untuk rincian kategori/sorotan.
    similarity_index = coverage_index
    sentence_sim = round(min(100.0, sim_words / total_words * 100), 1)
    # Indeks berbobot (materi terkredit tak dihitung) untuk komponen integritas.
    weighted_index = round(min(100.0, weighted_words / total_words * 100), 1)
    matched.sort(key=lambda m: m["match_ratio"], reverse=True)
    group_percent = {
        k: round(group_words[k] / total_words * 100, 1) for k in _MATCH_GROUP_ORDER
    }
    # Selaraskan jumlah kategori dengan headline: cakupan verbatim tingkat-
    # dokumen yang melebihi pencocokan tingkat-kalimat (teks tersalin di
    # fragmen yang dibuang pemenggal kalimat — header/daftar pustaka) adalah
    # SALINAN LANGSUNG (char-n-gram = verbatim), jadi tambahkan ke kategori itu.
    extra_verbatim = max(0.0, round(similarity_index - sentence_sim, 1))
    if extra_verbatim > 0:
        group_percent["salinan_langsung"] = round(
            group_percent["salinan_langsung"] + extra_verbatim, 1
        )
    match_groups = [
        {"type": k, "count": group_count[k], "percent": group_percent[k]}
        for k in _MATCH_GROUP_ORDER
    ]
    # Kontribusi per-sumber = cakupan char-n-gram tingkat-dokumen tiap sumber
    # (selaras dengan headline), fallback ke kontribusi kalimat bila kosong.
    sent_source_percent = {
        key: round(words / total_words * 100, 1) for key, words in source_contrib.items()
    }
    source_percent = dict(sent_source_percent)
    for key, cov in source_coverage.items():
        if cov > source_percent.get(key, 0.0):
            source_percent[key] = cov
    return {
        "similarity_index": similarity_index,
        "sentence_similarity": sentence_sim,
        "weighted_index": weighted_index,
        "matched_sentences": len(matched),
        "total_sentences": len(sentences),
        "matched_passages": matched,
        "match_groups": match_groups,
        "source_percent": source_percent,
        "excluded_sources": excluded_sources,
    }


_NEAREST = text(
    """
    SELECT d.id, d.source, d.external_id, d.doi, d.title, d.pub_year,
           d.text_zstd, f.minhash,
           1 - (e.embedding <=> CAST(:qvec AS halfvec(1024))) AS cos_sim
    FROM corpus_embeddings e
    JOIN corpus_documents d ON d.id = e.doc_id
    LEFT JOIN corpus_fingerprints f ON f.doc_id = d.id
    ORDER BY e.embedding <=> CAST(:qvec AS halfvec(1024))
    LIMIT :k
    """
)

# Pencarian teks-penuh langsung berdasarkan DOI (memakai index lower(doi)).
# Menjangkau SELURUH korpus — termasuk dokumen yang belum di-embed — sehingga
# paper terbit yang DOI-nya tertera di dokumen dapat dicocokkan teks-penuh
# (bukan sekadar abstrak), menghasilkan skor yang jujur (mendekati 100% untuk
# karya sendiri yang sudah terbit & terindeks).
_BY_DOI = text(
    """
    SELECT d.id, d.source, d.external_id, d.doi, d.title, d.pub_year,
           d.text_zstd, f.minhash
    FROM corpus_documents d
    LEFT JOIN corpus_fingerprints f ON f.doc_id = d.id
    WHERE lower(d.doi) = ANY(:dois)
    LIMIT :k
    """
)

_DOI_RE = re.compile(r"10\.\d{4,9}/[-._;()/:A-Za-z0-9]+", re.UNICODE)


def _extract_dois(doc: str, limit: int = 8) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for m in _DOI_RE.finditer(doc):
        d = m.group(0).rstrip(".,);]").lower()
        if d not in seen:
            seen.add(d)
            out.append(d)
        if len(out) >= limit:
            break
    return out


# Heading daftar pustaka (EN/ID). DOI setelah heading ini adalah DOI REFERENSI
# yang dikutip — bukan identitas dokumen.
_REF_HEADING_RE = re.compile(
    r"(?im)^\s*(references|reference|bibliography|works\s+cited|literature\s+cited"
    r"|daftar\s+pustaka|daftar\s+rujukan|referensi|kepustakaan)\s*:?\s*$"
)
# Perkiraan panjang "halaman depan" (judul+penulis+abstrak). DOI milik makalah
# sendiri hampir selalu tercetak di sini.
_FRONT_MATTER_CHARS = 5000
# Zona JUDUL: judul dokumen sendiri tercetak di awal halaman pertama. Zona front-matter yang
# lebih lebar (5000) bisa memuat entri DAFTAR PUSTAKA bila potongan naskah tak menyertakan
# judul bab "References", sehingga paper yang hanya DIKUTIP dikira judul dokumen (regresi nyata).
_TITLE_ZONE_CHARS = 2500
# Banner berdasar JUDUL butuh bukti pendukung bahwa isi dokumen memang cocok dengan sumber.
_TITLE_PUB_MIN_COVERAGE = 5.0  # % isi dokumen yang dijelaskan sumber itu
_TITLE_PUB_MIN_CONTAINMENT = 20.0  # % teks sumber yang termuat di dokumen


def _extract_own_dois(doc: str) -> list[str]:
    """DOI milik dokumen SENDIRI (identitas publikasi), bukan DOI referensi.

    Hanya mengambil DOI dari front-matter: sebelum heading daftar pustaka DAN
    dalam ~halaman pertama. Ini mencegah salah-tandai ketika dokumen mengutip
    paper lain (yang DOI-nya ada di korpus) sebagai "publikasi terindeks".
    """
    m = _REF_HEADING_RE.search(doc)
    cut = m.start() if m else len(doc)
    front = doc[: min(cut, _FRONT_MATTER_CHARS)]
    return _extract_dois(front, limit=3)


def _front_matter(doc: str) -> str:
    """Potongan 'halaman depan' (judul+penulis+abstrak), sebelum daftar pustaka."""
    m = _REF_HEADING_RE.search(doc)
    cut = m.start() if m else len(doc)
    return doc[: min(cut, _FRONT_MATTER_CHARS)]


def _title_in_front_matter(source_title: str, front_shingles: set[str]) -> float:
    """Porsi (0..1) shingle-3 JUDUL sumber yang muncul di front-matter dokumen.

    Judul dokumen SENDIRI tercetak di halaman depan; judul paper yang hanya
    DIRUJUK muncul di daftar pustaka (di luar front-matter). Jadi kecocokan
    judul di front-matter = bukti kuat dokumen ADALAH publikasi itu, bukan
    sekadar mengutipnya. Tahan terhadap pemenggalan baris/hyphenation karena
    dibandingkan pada level shingle kata, bukan substring mentah.
    """
    tw = _words(source_title)
    if len(tw) < 6:
        return 0.0
    tsh = _shingles(tw, 3)
    if not tsh or not front_shingles:
        return 0.0
    return len(tsh & front_shingles) / len(tsh)


# Ambang kecocokan judul di front-matter untuk menyatakan identitas publikasi.
_TITLE_IDENTITY_MIN = 0.70


def _pick_publication(
    doi_pub: dict | None,
    title_pub: dict | None,
    contain_pub: dict | None,
    contrib: dict,
) -> dict | None:
    """Pilih bukti identitas paper terbit (prioritas: DOI sendiri > judul > containment).

    Judul saja TIDAK cukup: sumber harus juga menjelaskan sebagian isi dokumen, termuat
    cukup banyak teksnya, atau berupa teks penuh OA. Kalau tidak, paper yang sekadar
    disebut di awal teks (mis. entri daftar pustaka pada naskah tanpa judul bab
    "References") ikut dituduh sebagai dokumen itu sendiri.
    """
    if title_pub is not None:
        tkey = (title_pub.get("doi") or title_pub.get("title") or "").lower().strip()
        corroborated = (
            contrib.get(tkey, 0.0) >= _TITLE_PUB_MIN_COVERAGE
            or float(title_pub.get("containment", 0.0)) >= _TITLE_PUB_MIN_CONTAINMENT
            or bool(title_pub.get("_fulltext_oa"))
        )
        if corroborated:
            private = ("_overlap", "_fulltext_oa")
            title_pub = {k: v for k, v in title_pub.items() if k not in private}
        else:
            title_pub = None
    return doi_pub or title_pub or contain_pub


def _vec_literal(vec: list[float]) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in vec) + "]"


# Perluas cakupan pencarian HNSW: semakin tinggi ef_search, semakin banyak
# kandidat dari seluruh korpus (1,2 juta+) yang ditelusuri sebelum memilih
# yang paling mirip — recall mendekati pemindaian penuh, bukan sekadar 10.
_EF_SEARCH = 500

# Saat dokumen panjang dicari per-jendela, kita menjalankan banyak pencarian
# (satu per jendela) lalu menggabungkan hasilnya. Gabungan antar-jendela sudah
# memperluas recall, jadi tiap pencarian cukup memakai ef_search lebih kecil
# agar total tetap cepat.
_EF_SEARCH_MULTI = 200

# Cakupan embedding dokumen untuk tahap semantik. Dulu hanya 12 jendela yang
# disampel merata — pada tesis/artikel panjang, mayoritas isi tak ter-embed
# sehingga kandidat sumber terlewat dan skor terlalu rendah (bukan "teks penuh").
# Dengan 64 jendela (×2000 char) seluruh isi dokumen hingga ~128rb karakter
# ter-embed penuh; dokumen lebih panjang tetap disampel merata namun 5× lebih
# rapat. Uji live: 160 jendela ter-embed ~2 dtk, jadi 64 sangat aman.
_FULLTEXT_WINDOWS = 64


def _set_ef_search(conn, value: int = _EF_SEARCH) -> None:
    """Atur ef_search untuk transaksi ini agar menelusuri korpus lebih luas."""
    conn.execute(text(f"SET LOCAL hnsw.ef_search = {value}"))


_corpus_cache: dict[str, object] = {"size": 0, "ts": 0.0}


def _corpus_size() -> int:
    """Jumlah dokumen korpus (cache 5 menit) untuk cakupan laporan yang jujur."""
    return corpus_size()


def _report_id(doc: str, generated_at: datetime) -> str:
    """ID laporan reproducible: teks sama + tanggal sama → ID sama (dapat diverifikasi)."""
    h = hashlib.sha256(doc.encode("utf-8")).hexdigest()
    return f"ICL-{generated_at:%Y%m%d}-{h[:10].upper()}"


def _normalize_exclude(exclude: dict | None) -> dict:
    """Bakukan pengaturan Exclude yang dipilih user sebelum cek (dikunci)."""
    exclude = exclude or {}
    try:
        min_pct = max(0.0, min(100.0, float(exclude.get("min_source_percent") or 0.0)))
    except (TypeError, ValueError):
        min_pct = 0.0
    return {
        "bibliography": bool(exclude.get("bibliography")),
        "quotes": bool(exclude.get("quotes")),
        "min_source_percent": round(min_pct, 2),
    }


def _coverage_publication(online_sources: list[dict]) -> dict | None:
    """Sumber teks-penuh OA yang menjelaskan >= _PUBMATCH_COVER_MIN% isi dokumen."""
    best: dict | None = None
    for s in online_sources:
        cov = float(s.get("match_percent", 0.0) or 0.0)
        if (
            s.get("fulltext_oa")
            and cov >= _PUBMATCH_COVER_MIN
            and (best is None or cov > best["doc_coverage"])
        ):
            best = {
                "title": s.get("title"),
                "doi": s.get("doi"),
                "url": s.get("url"),
                "source": s.get("source"),
                "containment": s.get("source_containment", 0.0),
                "online": True,
                "by_doi": False,
                "by_title": False,
                "by_coverage": True,
                "doc_coverage": cov,
            }
    return best


def embed_query_vectors(doc: str, llm=None) -> tuple[list[list[float]], int]:
    """Vektor jendela dokumen untuk pencarian korpus lokal: (vektor, total_jendela).

    Aman dipanggil PARALEL dengan fase pencarian daring (jaringan) agar waktu embedding
    tersembunyi. Tidak pernah melempar; gagal/lambat -> hasil parsial atau kosong.
    """
    doc = (doc or "").strip()
    if not doc:
        return [], 0
    llm = llm or get_llm()
    vecs, total = embed_chunks_budgeted(
        llm,
        doc,
        max_chunks=_FULLTEXT_WINDOWS,
        budget_seconds=_settings.local_embed_budget_seconds,
        batch_size=_settings.local_embed_batch,
        call_timeout=_settings.local_embed_call_timeout,
    )
    if not vecs and total == 1:  # dokumen sangat pendek: satu jendela, coba sekali lagi
        try:
            return [llm.embed(doc[:2000])], 1
        except Exception:  # noqa: BLE001
            _log.warning("Embedding dokumen pendek gagal", exc_info=True)
    return vecs, total


def check_plagiarism(
    doc: str,
    top_k: int = 30,
    extra_candidates: list[dict] | None = None,
    exclude: dict | None = None,
    query_vectors: tuple[list[list[float]], int] | None = None,
    user_id: int | None = None,
) -> dict:
    """Bandingkan `doc` dengan korpus; kembalikan laporan kemiripan.

    `extra_candidates` adalah kandidat sumber tambahan (mis. hasil Cek Sumber
    Daring tanpa-unduh) yang digabungkan ke pencocokan teks tingkat-kalimat
    sehingga Indeks Integritas mencakup korpus lokal + sumber daring sekaligus.
    Tiap kandidat minimal memuat `_fulltext` dan `title` (opsional `doi`,
    `url`, `source`, `pub_year`).

    `exclude` adalah pengaturan Exclude yang dipilih user SEBELUM pengecekan
    dan DIKUNCI pada hasil (tanpa daftar pustaka / tanpa kutipan / kecualikan
    sumber di bawah N%). Diterapkan di sisi server agar Indeks Integritas,
    daftar sumber, dan laporan konsisten di mana pun dibuka.
    """
    exclude_settings = _normalize_exclude(exclude)
    doc = doc.strip()
    wc, cc = text_metrics(doc)
    if cc == 0:
        return {"overall_similarity": 0.0, "sources": [], "word_count": 0, "char_count": 0}

    llm = get_llm()
    q_mh_bytes = make_minhash(doc)
    q_mh = minhash_from_bytes(q_mh_bytes) if q_mh_bytes else None

    # Embed SELURUH dokumen per-jendela, lalu cari tetangga terdekat untuk tiap
    # jendela dan gabungkan — agar penyalinan di bagian mana pun (bukan hanya
    # pembuka) ikut tertangkap. Jumlah sumber akhir tetap `top_k` teratas.
    # Server embedding bersama bisa kewalahan. Jangan gagalkan job yang sudah bekerja berpuluh
    # menit: pakai vektor yang sempat jadi (parsial) atau, bila kosong, lanjut tanpa korpus lokal
    # dan beri tahu pengguna lewat laporan.
    if query_vectors is None:
        query_vectors = embed_query_vectors(doc, llm)
    qvecs, embed_total = query_vectors
    local_corpus_unavailable = not qvecs
    local_corpus_partial = bool(qvecs) and len(qvecs) < embed_total
    if local_corpus_unavailable:
        _log.warning("Embedding dokumen gagal/habis anggaran; lanjut tanpa korpus lokal")
    elif local_corpus_partial:
        _log.warning("Embedding dokumen parsial: %d/%d jendela", len(qvecs), embed_total)
    # Satu jendela: pakai ef_search penuh. Banyak jendela: ef_search lebih kecil
    # per pencarian karena gabungan antar-jendela sudah memperluas recall.
    ef = _EF_SEARCH if len(qvecs) <= 1 else _EF_SEARCH_MULTI
    per_k = max(top_k, 15)
    best: dict[int, dict] = {}
    # DOI yang tertera di dokumen (mis. header paper terbit) + DOI dari kandidat
    # daring → pencocokan teks-penuh langsung ke korpus lokal (seluruh korpus,
    # termasuk yang belum di-embed).
    doi_wanted = set(_extract_dois(doc))
    for c in extra_candidates or []:
        d = (c.get("doi") or "").strip().lower()
        if d:
            doi_wanted.add(d)
    with engine.connect() as conn:
        _set_ef_search(conn, ef)
        for qv in qvecs:
            rows = conn.execute(_NEAREST, {"qvec": _vec_literal(qv), "k": per_k}).all()
            for r in rows:
                cs = float(r.cos_sim) if r.cos_sim is not None else 0.0
                cur = best.get(r.id)
                if cur is None or cs > cur["cos"]:
                    best[r.id] = {"row": r, "cos": cs}
        doi_rows = []
        if doi_wanted:
            doi_rows = conn.execute(
                _BY_DOI, {"dois": list(doi_wanted), "k": 50}
            ).all()
    ranked_all = sorted(best.values(), key=lambda x: x["cos"], reverse=True)
    # Kiriman pengguna: potongan dikumpulkan per kiriman menjadi satu kandidat teks-penuh.
    user_shas = [
        r["row"].external_id.split(":", 1)[0]
        for r in ranked_all
        if r["row"].source == user_corpus.SOURCE
    ]
    ranked = [r for r in ranked_all if r["row"].source != user_corpus.SOURCE][:top_k]
    user_sources: list[dict] = []
    if user_shas:
        try:
            cands = user_corpus.build_candidates(user_shas, user_id)
        except Exception:  # noqa: BLE001
            _log.warning("Kandidat kiriman pengguna gagal dimuat", exc_info=True)
            cands = []
        for cand in cands:
            user_sources.append(
                {
                    "doc_id": None,
                    "source": user_corpus.SOURCE,
                    "external_id": None,
                    "doi": None,
                    "title": cand["title"],
                    "pub_year": cand["pub_year"],
                    "semantic_similarity": 0.0,
                    "lexical_similarity": 0.0,
                    "similarity": 0.0,
                    "snippet": "",
                    "_fulltext": cand["body"],
                }
            )
    # Dokumen hasil pencocokan DOI dimasukkan sebagai kandidat teks-penuh.
    # Skor semantiknya tidak dipalsukan (cos=0); copy_index tingkat-kalimat,
    # MinHash, dan reverse-containment yang menilai kemiripan sebenarnya.
    for r in doi_rows:
        if r.id not in best:
            ranked.append({"row": r, "cos": 0.0})

    sources: list[dict] = []
    for item in ranked:
        r = item["row"]
        cos_sim = item["cos"]
        lexical = 0.0
        if q_mh is not None and r.minhash is not None:
            lexical = float(q_mh.jaccard(minhash_from_bytes(bytes(r.minhash))))
        fulltext = decompress_text(r.text_zstd) if r.text_zstd else ""
        sources.append(
            {
                "doc_id": r.id,
                "source": r.source,
                "external_id": r.external_id,
                "doi": r.doi,
                "title": r.title,
                "pub_year": r.pub_year,
                "semantic_similarity": round(cos_sim * 100, 1),
                "lexical_similarity": round(lexical * 100, 1),
                "similarity": round(max(cos_sim, lexical) * 100, 1),
                "snippet": fulltext[:320].strip(),
                "_fulltext": fulltext,
            }
        )

    sources.extend(user_sources)

    # Kandidat sumber daring (tanpa-unduh) digabungkan ke pencocokan teks.
    online_sources: list[dict] = []
    for c in extra_candidates or []:
        body = c.get("_fulltext") or ""
        if not body or not c.get("title"):
            continue
        online_sources.append(
            {
                "doc_id": None,
                "source": c.get("source") or "daring",
                "external_id": None,
                "doi": c.get("doi"),
                "url": c.get("url"),
                "title": c.get("title"),
                "pub_year": c.get("pub_year"),
                "semantic_similarity": 0.0,
                "lexical_similarity": 0.0,
                "similarity": 0.0,
                "snippet": body[:320].strip(),
                "_fulltext": body,
                "online": True,
                "fulltext_oa": bool(c.get("fulltext_oa")),
            }
        )

    # Pencocokan tingkat-kalimat (korpus lokal + sumber daring) untuk indeks.
    chunk = _chunk_match(doc, sources + online_sources, exclude=exclude_settings)

    # ── Deteksi Identitas Publikasi (reverse-containment + DOI) ──────────────
    # Indeks kemiripan mengukur "berapa % DOKUMEN termuat di sumber". Untuk
    # sumber daring yang hanya memaparkan ABSTRAK, angka itu kecil walau
    # dokumen adalah paper terbit itu sendiri. Dua sinyal identitas terpisah:
    #   1) reverse-containment: % teks SUMBER yang termuat di dokumen (abstrak
    #      paper sendiri ≈100% termuat), dan
    #   2) DOI-identity: dokumen MENYATAKAN DOI yang sama dengan sumber terbit —
    #      bukti kuat bahwa dokumen ADALAH karya terbit itu (atau duplikatnya).
    doc_words = _words(doc)
    doc_sh = _shingles(doc_words)
    doc_dois = set(_extract_own_dois(doc))
    front_words = _words(_front_matter(doc)[:_TITLE_ZONE_CHARS])
    front_sh = _shingles(front_words, 3)
    doi_pub: dict | None = None
    title_pub: dict | None = None
    contain_pub: dict | None = None
    for s in sources + online_sources:
        sdoi = (s.get("doi") or "").strip().lower()
        body = s.get("_fulltext") or ""
        swords = _words(body)
        containment = 0.0
        if len(swords) >= _PUBMATCH_MIN_WORDS:
            ssh = _shingles(swords)
            containment = len(ssh & doc_sh) / len(ssh) if ssh else 0.0
        s["source_containment"] = round(containment * 100, 1)
        s["doi_identity"] = bool(sdoi and sdoi in doc_dois)
        # Kecocokan judul sumber di front-matter dokumen = identitas publikasi.
        title_overlap = _title_in_front_matter(s.get("title") or "", front_sh)
        s["title_identity"] = bool(title_overlap >= _TITLE_IDENTITY_MIN)
        if s["doi_identity"] and doi_pub is None:
            doi_pub = {
                "title": s.get("title"),
                "doi": s.get("doi"),
                "url": s.get("url"),
                "source": s.get("source"),
                "containment": s["source_containment"],
                "online": bool(s.get("online")),
                "by_doi": True,
                "by_title": False,
            }
        if s["title_identity"] and (
            title_pub is None or title_overlap > title_pub["_overlap"]
        ):
            title_pub = {
                "title": s.get("title"),
                "doi": s.get("doi"),
                "url": s.get("url"),
                "source": s.get("source"),
                "containment": s["source_containment"],
                "online": bool(s.get("online")),
                "by_doi": False,
                "by_title": True,
                "_overlap": title_overlap,
                "_fulltext_oa": bool(s.get("fulltext_oa")),
            }
        # Reverse-containment tinggi HANYA dihitung sebagai identitas bila judul
        # sumber juga ada di front-matter — mencegah paper yang sekadar dirujuk
        # (abstraknya banyak dikutip) salah ditandai sebagai publikasi.
        # sumber juga ada di front-matter — ATAU sumber itu teks-PENUH OA.
        # Teks penuh yang ~separuhnya termuat di dokumen tak mungkin berasal
        # dari paper yang sekadar dirujuk (hanya abstraknya yang akan cocok),
        # jadi containment-tinggi atas teks penuh = identitas publikasi yang
        # andal meski judul tak terekstrak dari PDF (mis. header hilang).
        if (
            containment >= _PUBMATCH_MIN
            and (s["title_identity"] or s.get("fulltext_oa"))
            and (contain_pub is None or containment > contain_pub["containment"] / 100)
        ):
            contain_pub = {
                "title": s.get("title"),
                "doi": s.get("doi"),
                "url": s.get("url"),
                "source": s.get("source"),
                "containment": round(containment * 100, 1),
                "online": bool(s.get("online")),
                "by_doi": False,
                "by_title": bool(s["title_identity"]),
            }
    # Skor tampilan tiap sumber = KONTRIBUSI NYATA ke dokumen (porsi tersorot),
    # BUKAN kemiripan topik (cosine). Ini membuat "Sumber Teratas" selaras
    # dengan "Ringkasan Kecocokan" dan menghapus angka 76% yang menyesatkan.
    contrib = chunk.get("source_percent", {})

    def _skey(s: dict) -> str:
        return (s.get("doi") or s.get("title") or "").lower().strip()

    for s in sources + online_sources:
        s["match_percent"] = contrib.get(_skey(s), 0.0)
        s["similarity"] = s["match_percent"]

    publication_match = _pick_publication(doi_pub, title_pub, contain_pub, contrib)

    # Sinyal CAKUPAN: satu sumber teks-PENUH open-access yang menjelaskan sebagian
    # besar isi DOKUMEN berarti dokumen itu adalah paper tersebut (atau bagiannya,
    # mis. diunggah mulai dari Pendahuluan tanpa judul/abstrak, sehingga porsi
    # teks sumber yang termuat kecil). Dipakai bila sinyal DOI/judul/containment
    # tak terpenuhi.
    if publication_match is None:
        publication_match = _coverage_publication(online_sources)
    if publication_match is not None and "doc_coverage" not in publication_match:
        pkey = (publication_match.get("doi") or publication_match.get("title") or "")
        publication_match["doc_coverage"] = contrib.get(pkey.lower().strip(), 0.0)

    # Komponen parafrase/leksikal dihitung dari SELURUH kandidat (termasuk yang
    # nanti disembunyikan) agar deteksi parafrase tak hilang saat memfilter.
    all_local = [s for s in sources if not s.get("online")]
    lexical_doc = max((s["lexical_similarity"] for s in all_local), default=0.0)
    paraphrase = max((s["semantic_similarity"] for s in all_local), default=0.0)

    # Gabungkan & bersihkan, lalu HANYA tampilkan sumber yang benar-benar punya
    # kecocokan teks ( >0% ) atau teridentifikasi sebagai publikasi (DOI/abstrak
    # termuat). Sumber yang sekadar setopik (0% kecocokan) tidak ditampilkan.
    sources.extend(online_sources)
    for s in sources:
        s.pop("_fulltext", None)
        if s.get("source") == user_corpus.SOURCE:
            s["source"] = user_corpus.SOURCE_LABEL
    sources = [
        s
        for s in sources
        if s.get("match_percent", 0.0) > 0
        or s.get("doi_identity")
        or s.get("title_identity")
        or s.get("source_containment", 0.0) >= _CONTAIN_SHOW
    ]
    sources.sort(
        key=lambda s: (
            s.get("match_percent", 0.0),
            1.0 if (s.get("doi_identity") or s.get("title_identity")) else 0.0,
            s.get("source_containment", 0.0),
            s.get("semantic_similarity", 0.0),
        ),
        reverse=True,
    )
    # Komponen integritas:
    #  - copy_index     : tumpang-tindih teks berbobot tingkat-kalimat (sensitif,
    #                     mencakup salinan penuh + parsial + indikasi parafrase;
    #                     kini juga mencakup sumber daring).
    #  - lexical_doc    : kemiripan leksikal tingkat-dokumen (MinHash Jaccard,
    #                     korpus lokal saja — sumber daring lewat copy_index).
    #  - paraphrase     : kemiripan semantik tertinggi (parafrase kata diubah).
    copy_index = chunk["similarity_index"]
    # lexical_doc & paraphrase sudah dihitung di atas dari SELURUH kandidat
    # (sebelum sumber 0% disembunyikan) agar deteksi parafrase tetap utuh.
    # Kontribusi parafrase dikalibrasi konservatif: hanya kemiripan semantik
    # sangat tinggi yang menambah indeks, agar dokumen yang sekadar SETOPIK
    # tidak ikut terangkat (menghindari tuduhan palsu). cos 80%→0, 100%→~18%.
    paraphrase_component = round(max(0.0, paraphrase - 80.0) / 20.0 * 18.0, 1)
    # Indeks Integritas (gabungan) = tumpang-tindih teks + kontribusi parafrase.
    integrity_index = round(
        min(100.0, max(copy_index, lexical_doc) + paraphrase_component), 1
    )
    generated_at = datetime.now(timezone.utc)
    total_docs = _corpus_size()
    embedded_docs = embedded_corpus_size()
    semantic_coverage = round(embedded_docs / total_docs * 100, 1) if total_docs else 0.0
    return {
        "overall_similarity": integrity_index,
        "integrity_index": integrity_index,
        "exclude_settings": exclude_settings,
        "copy_similarity": copy_index,
        "document_lexical_similarity": lexical_doc,
        "paraphrase_similarity": paraphrase,
        "paraphrase_component": paraphrase_component,
        "publication_match": publication_match,
        "local_corpus_unavailable": local_corpus_unavailable,
        "local_corpus_partial": (
            {"embedded": len(qvecs), "total": embed_total} if local_corpus_partial else None
        ),
        "similarity_index": chunk["similarity_index"],
        "matched_sentences": chunk["matched_sentences"],
        "total_sentences": chunk["total_sentences"],
        "matched_passages": chunk["matched_passages"],
        "match_groups": chunk["match_groups"],
        "document_text": doc,
        "document_truncated": False,
        "word_count": wc,
        "char_count": cc,
        "sources": sources,
        "report_id": _report_id(doc, generated_at),
        "content_sha256": hashlib.sha256(doc.encode("utf-8")).hexdigest(),
        "corpus_size": total_docs,
        "lexical_coverage": total_docs,
        "semantic_coverage_docs": embedded_docs,
        "semantic_coverage_pct": semantic_coverage,
        "coverage_note": (
            "Deteksi salinan (leksikal) mencakup seluruh korpus akses-terbuka "
            "(penuh). Deteksi parafrase (semantik) mencakup bagian korpus yang "
            "telah di-embed; skor parafrase adalah batas bawah."
        ),
        "generated_at": generated_at.isoformat(timespec="seconds"),
    }
