import pytest


@pytest.fixture(autouse=True)
def _reset_login_guard():
    """Batas percobaan login & anti-replay TOTP disimpan di memori proses; mulai bersih tiap uji."""
    from app.services import login_guard

    login_guard.reset_all()
    yield
    login_guard.reset_all()


@pytest.fixture(autouse=True)
def _no_history_writes(monkeypatch):
    """Uji endpoint tidak boleh menulis riwayat ke database sungguhan."""
    from app.api import tools

    monkeypatch.setattr(tools, "_log", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _no_corpus_submissions(request, monkeypatch):
    """Uji tidak boleh menulis kiriman pengguna ke korpus sungguhan."""
    if request.module.__name__.endswith("test_user_corpus"):
        return
    from app.services import user_corpus

    monkeypatch.setattr(user_corpus, "submit", lambda *a, **k: False)


@pytest.fixture(autouse=True)
def _no_llm_replica(request, monkeypatch):
    """Uji tidak boleh memuat replika LLM sungguhan di GPU."""
    if request.module.__name__.endswith("test_llm_replica"):
        return
    from app.services.llm import replica

    monkeypatch.setattr(replica, "replicas", lambda: [])


@pytest.fixture(autouse=True)
def _no_security_log_files(monkeypatch):
    """Log keamanan mati secara bawaan saat uji (uji khusus mengarahkannya ke tmp_path)."""
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "security_log_dir", "")
    monkeypatch.setattr(get_settings(), "icalora_proxy_secret", "")
