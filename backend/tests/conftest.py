import pytest


@pytest.fixture(autouse=True)
def _no_history_writes(monkeypatch):
    """Uji endpoint tidak boleh menulis riwayat ke database sungguhan."""
    from app.api import tools

    monkeypatch.setattr(tools, "_log", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _no_llm_replica(request, monkeypatch):
    """Uji tidak boleh memuat replika LLM sungguhan di GPU."""
    if request.module.__name__.endswith("test_llm_replica"):
        return
    from app.services.llm import replica

    monkeypatch.setattr(replica, "replicas", lambda: [])
