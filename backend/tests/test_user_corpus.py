import pytest

from app.services import user_corpus


def test_fingerprint_ignores_case_and_whitespace():
    a = user_corpus.fingerprint("Halo  Dunia\n ini teks")
    b = user_corpus.fingerprint("halo dunia ini   TEKS")
    assert a == b
    assert a != user_corpus.fingerprint("halo dunia ini teks lain")


def test_short_text_and_anonymous_are_not_submitted(monkeypatch):
    calls = []
    monkeypatch.setattr(user_corpus._pool, "submit", lambda *a, **k: calls.append(a))
    assert user_corpus.submit(1, "t", "a.pdf", "terlalu pendek") is False
    assert user_corpus.submit(None, "t", "a.pdf", "kata " * 400) is False
    assert user_corpus.submit(1, "t", "a.pdf", "kata " * 400) is True
    assert len(calls) == 1


def test_own_revisions_do_not_hide_other_peoples_submissions():
    mine = [f"m{i}" for i in range(15)]
    first = {**dict.fromkeys(mine, 7), "lain": 8}
    assert user_corpus.others([*mine, "lain"], first, 7) == ["lain"]
    assert user_corpus.others(["lain"], first, None) == ["lain"]
    # Pengirim kedua tetap melihat kecocokan dengan pengirim pertama.
    assert user_corpus.others(["lain"], first, 7) == ["lain"]


def test_long_documents_are_embedded_in_small_batches(monkeypatch):
    sizes = []

    class _LLM:
        def embed_batch(self, texts):
            sizes.append(len(texts))
            raise RuntimeError("cukup sampai di sini")

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, *a, **k):
            return self

        def first(self):
            return None

        def all(self):
            return []

    class _Engine:
        def connect(self):
            return _Conn()

    monkeypatch.setattr(user_corpus, "ensure_schema", lambda: None)
    monkeypatch.setattr(user_corpus, "engine", _Engine())
    monkeypatch.setattr("app.services.llm.provider.get_llm", lambda: _LLM())
    with pytest.raises(RuntimeError):
        user_corpus.store(1, "t", "a.pdf", "kata panjang " * 20000)
    assert sizes == [user_corpus.EMBED_BATCH]
