"""Korpus kiriman pengguna (`source='icalora_user'`).

Teks berkas yang diunggah pengguna masuk ke korpus sebagai pembanding bagi
pengecekan berikutnya. Isinya tidak pernah ditampilkan kepada pengguna lain:
yang keluar dari API hanyalah label "Kiriman pengguna" dan persentase.
"""

from __future__ import annotations

import hashlib
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from sqlalchemy import text

from app.core.clients import engine

_log = logging.getLogger(__name__)

SOURCE = "icalora_user"
MIN_WORDS = 150
CHUNK_CHARS = 4000
MAX_SUBMISSIONS_PER_CHECK = 10
EMBED_BATCH = 16  # dokumen panjang dalam satu panggilan melewati batas waktu server embedding
SOURCE_LABEL = "Kiriman pengguna"
# Kiriman orang lain dilewati bila selisihnya sudah ada di kiriman lama milik pengecek.
OWN_CONTAINMENT_SKIP = 0.80
LABEL = "Kiriman pengguna ICALORA-LABS"

_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="user-corpus")
_SCHEMA_READY = False
_WS = re.compile(r"\s+")


def ensure_schema() -> None:
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return
    with engine.begin() as c:
        c.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS user_submissions (
                    id          bigserial PRIMARY KEY,
                    user_id     bigint NOT NULL,
                    sha256      text NOT NULL,
                    tool        text,
                    filename    text,
                    n_chunks    int NOT NULL DEFAULT 0,
                    created_at  timestamptz NOT NULL DEFAULT now(),
                    UNIQUE (user_id, sha256)
                )
                """
            )
        )
        c.execute(
            text("CREATE INDEX IF NOT EXISTS idx_user_sub_sha ON user_submissions(sha256)")
        )
    _SCHEMA_READY = True


def normalize(doc: str) -> str:
    return _WS.sub(" ", (doc or "").lower()).strip()


def fingerprint(doc: str) -> str:
    return hashlib.sha256(normalize(doc).encode("utf-8")).hexdigest()


def _title(sha: str, when: datetime) -> str:
    return f"{LABEL} · {when:%Y-%m-%d} · #{sha[:6]}"


def submit(user_id: int | None, tool: str, filename: str | None, doc: str) -> bool:
    """Jadwalkan penyimpanan teks berkas ke korpus (latar belakang, tidak memblokir)."""
    if not user_id or len((doc or "").split()) < MIN_WORDS:
        return False
    _pool.submit(_safe_store, int(user_id), tool, filename or "", doc)
    return True


def _safe_store(user_id: int, tool: str, filename: str, doc: str) -> None:
    try:
        store(user_id, tool, filename, doc)
    except Exception:  # noqa: BLE001
        _log.warning("Gagal menyimpan kiriman ke korpus", exc_info=True)


def store(user_id: int, tool: str, filename: str, doc: str) -> int:
    """Simpan kiriman. Mengembalikan jumlah potongan baru yang ditulis."""
    from app.ingest.common import compress_text, make_minhash, text_metrics
    from app.services.embedding import chunk_text
    from app.services.llm.provider import get_llm

    ensure_schema()
    doc = _WS.sub(" ", doc).strip()
    sha = fingerprint(doc)
    with engine.connect() as c:
        mine = c.execute(
            text("SELECT 1 FROM user_submissions WHERE user_id = :u AND sha256 = :s"),
            {"u": user_id, "s": sha},
        ).first()
        have = c.execute(
            text(
                "SELECT external_id FROM corpus_documents "
                "WHERE source = :src AND external_id LIKE :p"
            ),
            {"src": SOURCE, "p": sha + ":%"},
        ).all()
    if mine:
        return 0
    chunks = chunk_text(doc, size=CHUNK_CHARS, overlap=0, max_chunks=10_000)
    have_ids = {r.external_id for r in have}
    todo = [(i, ch) for i, ch in enumerate(chunks) if f"{sha}:{i}" not in have_ids]
    now = datetime.utcnow()
    title = _title(sha, now)
    wrote = 0
    if todo:
        llm = get_llm()
        vecs = []
        for lo in range(0, len(todo), EMBED_BATCH):
            vecs += llm.embed_batch([ch for _, ch in todo[lo:lo + EMBED_BATCH]])
        if len(vecs) != len(todo):
            raise RuntimeError("Embedding tidak lengkap; kiriman dicoba lagi nanti")
        with engine.begin() as c:
            for (i, ch), vec in zip(todo, vecs, strict=True):
                wc, cc = text_metrics(ch)
                row = c.execute(
                    text(
                        """
                        INSERT INTO corpus_documents
                          (source, external_id, title, word_count, char_count,
                           text_zstd, has_embedding)
                        VALUES (:src, :ext, :t, :wc, :cc, :z, TRUE)
                        ON CONFLICT (source, external_id) DO NOTHING
                        RETURNING id
                        """
                    ),
                    {
                        "src": SOURCE, "ext": f"{sha}:{i}", "t": title,
                        "wc": wc, "cc": cc, "z": compress_text(ch),
                    },
                ).first()
                if row is None:
                    continue
                lit = "[" + ",".join(f"{x:.6f}" for x in vec) + "]"
                c.execute(
                    text(
                        "INSERT INTO corpus_embeddings (doc_id, embedding) "
                        "VALUES (:d, CAST(:v AS halfvec(1024)))"
                    ),
                    {"d": row.id, "v": lit},
                )
                mh = make_minhash(ch)
                if mh:
                    c.execute(
                        text(
                            "INSERT INTO corpus_fingerprints (doc_id, num_perm, minhash) "
                            "VALUES (:d, :n, :m)"
                        ),
                        {"d": row.id, "n": len(mh) // 8, "m": mh},
                    )
                wrote += 1
    with engine.begin() as c:
        c.execute(
            text(
                """
                INSERT INTO user_submissions (user_id, sha256, tool, filename, n_chunks)
                VALUES (:u, :s, :t, :f, :n)
                ON CONFLICT (user_id, sha256) DO NOTHING
                """
            ),
            {"u": user_id, "s": sha, "t": tool, "f": filename[:200], "n": len(chunks)},
        )
    return wrote


def _full_text(conn, sha: str) -> str:
    from app.ingest.common import decompress_text

    rows = conn.execute(
        text(
            "SELECT external_id, text_zstd FROM corpus_documents "
            "WHERE source = :src AND external_id LIKE :p"
        ),
        {"src": SOURCE, "p": sha + ":%"},
    ).all()
    rows.sort(key=lambda r: int(r.external_id.rsplit(":", 1)[1]))
    return " ".join(decompress_text(r.text_zstd) for r in rows if r.text_zstd)


def others(shas: list[str], first_user: dict[str, int], user_id: int | None) -> list[str]:
    """Kiriman yang bukan milik pengecek, dibatasi SETELAH miliknya disisihkan.

    Dibatasi lebih dulu, revisi milik sendiri (paling mirip, jadi paling atas) akan menghabiskan
    jatah dan menyembunyikan kecocokan dengan kiriman orang lain.
    """
    mine = {s for s in shas if user_id and first_user.get(s) == user_id}
    return [s for s in shas if s not in mine][:MAX_SUBMISSIONS_PER_CHECK]


def build_candidates(shas: list[str], user_id: int | None) -> list[dict]:
    """Ubah tetangga korpus `icalora_user` menjadi kandidat teks-penuh per kiriman.

    Dikecualikan: kiriman yang pertama kali dikirim oleh pengecek sendiri, dan kiriman
    orang lain yang lebih baru bila hampir seluruhnya sudah ada di kiriman lama pengecek.
    """
    if not shas:
        return []
    from app.services.plagiarism import _shingles, _words

    ensure_schema()
    shas = list(dict.fromkeys(shas))
    out: list[dict] = []
    with engine.connect() as c:
        first = {
            r.sha256: (r.first_at, r.first_user)
            for r in c.execute(
                text(
                    """
                    SELECT DISTINCT ON (sha256) sha256, created_at AS first_at,
                           user_id AS first_user
                    FROM user_submissions WHERE sha256 = ANY(:s)
                    ORDER BY sha256, created_at, id
                    """
                ),
                {"s": shas},
            )
        }
        own_old: list[tuple[datetime, str]] = []
        if user_id:
            own_rows = c.execute(
                text(
                    "SELECT sha256, created_at FROM user_submissions "
                    "WHERE user_id = :u ORDER BY created_at DESC LIMIT :n"
                ),
                {"u": user_id, "n": MAX_SUBMISSIONS_PER_CHECK},
            ).all()
            own_old = [(r.created_at, r.sha256) for r in own_rows]
        own_shingles: list[tuple[datetime, set[str]]] = []
        for sha in others(shas, {k: v[1] for k, v in first.items()}, user_id):
            first_at = first.get(sha, (None, None))[0]
            if first_at is not None:
                if not own_shingles and own_old:
                    own_shingles = [
                        (at, _shingles(_words(_full_text(c, osha))))
                        for at, osha in own_old
                    ]
                older = [sh for at, sh in own_shingles if at < first_at and sh]
                body = _full_text(c, sha)
                if older:
                    ssh = _shingles(_words(body))
                    if ssh and any(
                        len(ssh & sh) / len(ssh) >= OWN_CONTAINMENT_SKIP for sh in older
                    ):
                        continue
            else:
                body = _full_text(c, sha)
            if not body:
                continue
            when = first_at or datetime.utcnow()
            out.append(
                {"sha": sha, "title": _title(sha, when), "body": body, "pub_year": when.year}
            )
    return out


def delete_user_submissions(conn, user_id: int) -> None:
    """Hapus catatan kiriman milik pengguna; potongan korpus yatim ikut dihapus."""
    ensure_schema()
    conn.execute(
        text(
            """
            DELETE FROM corpus_documents d
            WHERE d.source = :src
              AND split_part(d.external_id, ':', 1) IN (
                  SELECT sha256 FROM user_submissions WHERE user_id = :u
              )
              AND NOT EXISTS (
                  SELECT 1 FROM user_submissions o
                  WHERE o.sha256 = split_part(d.external_id, ':', 1) AND o.user_id <> :u
              )
            """
        ),
        {"src": SOURCE, "u": user_id},
    )
    conn.execute(text("DELETE FROM user_submissions WHERE user_id = :u"), {"u": user_id})
