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
