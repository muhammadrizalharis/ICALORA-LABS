"""Replika LLM oportunistik: urutan terjaga, gagal -> ulang di model utama, tumpah -> berhenti."""

import threading
import time

import pytest

from app.services.llm import replica


class _LLM:
    def __init__(self, name, fail=False, delay=0.01):
        self.name, self.fail, self.delay = name, fail, delay
        self.calls = 0
        self.lock = threading.Lock()

    def chat(self, text):
        with self.lock:
            self.calls += 1
        time.sleep(self.delay)
        if self.fail:
            raise RuntimeError("replika mati")
        return f"{self.name}:{text}"


def _fn(llm, chunk):
    # Meniru helper chunk asli: galat ditelan, teks asli dikembalikan.
    try:
        return llm.chat(chunk).split(":", 1)[1].upper()
    except Exception:  # noqa: BLE001
        return chunk


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(replica, "replicas", lambda: [("http://rep", 1)])
    monkeypatch.setattr(replica.settings, "ollama_replica_min_chunks", 4)
    monkeypatch.setattr(replica, "_bad_until", {})
    state = {"healthy": True, "acquire": "http://rep"}
    monkeypatch.setattr(replica, "acquire", lambda model, num_ctx: state["acquire"])
    monkeypatch.setattr(replica, "healthy", lambda url, model: state["healthy"])
    return state


def test_short_document_never_uses_replica(env):
    main, rep = _LLM("main"), _LLM("rep")
    out = replica.map_chunks(main, list("abc"), _fn, num_ctx=8192, make_replica=lambda u: rep)
    assert out == ["A", "B", "C"]
    assert rep.calls == 0


def test_parallel_keeps_order_and_uses_both(env):
    main, rep = _LLM("main", delay=0.05), _LLM("rep", delay=0.05)
    chunks = [f"c{i}" for i in range(12)]
    out = replica.map_chunks(main, chunks, _fn, num_ctx=8192, make_replica=lambda u: rep)
    assert out == [c.upper() for c in chunks]
    assert rep.calls > 0 and main.calls > 0
    assert 12 <= main.calls + rep.calls <= 13  # maks. 1 chunk dikerjakan ganda di akhir


def test_replica_failure_is_redone_on_main_not_silently_kept(env, monkeypatch):
    marked = []
    monkeypatch.setattr(replica, "_mark_bad", lambda url, why: marked.append(url))
    main, rep = _LLM("main", delay=0.05), _LLM("rep", fail=True)
    chunks = [f"c{i}" for i in range(6)]
    out = replica.map_chunks(main, chunks, _fn, num_ctx=8192, make_replica=lambda u: rep)
    assert out == [c.upper() for c in chunks]  # tak ada chunk "asli" yang lolos
    assert marked == ["http://rep"]
    assert main.calls == 6


def test_spilled_replica_stops_after_current_chunk(env):
    env["healthy"] = False
    main, rep = _LLM("main", delay=0.05), _LLM("rep", delay=0.01)
    chunks = [f"c{i}" for i in range(8)]
    out = replica.map_chunks(main, chunks, _fn, num_ctx=8192, make_replica=lambda u: rep)
    assert out == [c.upper() for c in chunks]
    assert rep.calls == 1


def test_no_room_on_other_gpu_falls_back_to_main(env):
    env["acquire"] = None
    main, rep = _LLM("main"), _LLM("rep")
    chunks = [f"c{i}" for i in range(6)]
    out = replica.map_chunks(main, chunks, _fn, num_ctx=8192, make_replica=lambda u: rep)
    assert out == [c.upper() for c in chunks]
    assert rep.calls == 0


def test_acquire_skips_gpu_without_enough_free_vram(monkeypatch):
    monkeypatch.setattr(replica, "replicas", lambda: [("http://rep", 0)])
    monkeypatch.setattr(replica, "_bad_until", {})
    monkeypatch.setattr(replica, "_loaded", lambda url, model: (False, False))
    monkeypatch.setattr(replica, "_gpu_free_mb", lambda gpu: 3600)
    posted = []
    monkeypatch.setattr(replica.httpx, "post", lambda *a, **k: posted.append(a))
    assert replica.acquire("qwen3.6:latest", 8192) is None
    assert posted == []  # tidak mencoba memuat model sama sekali


def test_acquire_unloads_when_model_spills_after_load(monkeypatch):
    monkeypatch.setattr(replica, "replicas", lambda: [("http://rep", 1)])
    monkeypatch.setattr(replica, "_bad_until", {})
    states = iter([(False, False), (True, False)])  # sebelum muat, sesudah muat (tumpah)
    monkeypatch.setattr(replica, "_loaded", lambda url, model: next(states))
    monkeypatch.setattr(replica, "_gpu_free_mb", lambda gpu: 36000)
    monkeypatch.setattr(replica, "_gpu_util", lambda gpu: 0)
    unloaded = []
    monkeypatch.setattr(replica, "_unload", lambda url, model: unloaded.append(url))

    class _Resp:
        def raise_for_status(self):
            return None

    monkeypatch.setattr(replica.httpx, "post", lambda *a, **k: _Resp())
    assert replica.acquire("qwen3.6:latest", 8192) is None
    assert unloaded == ["http://rep"]
    assert replica._bad_until["http://rep"] > time.time()


def test_acquire_skips_gpu_busy_with_other_compute(monkeypatch):
    monkeypatch.setattr(replica, "replicas", lambda: [("http://rep", 1)])
    monkeypatch.setattr(replica, "_bad_until", {})
    monkeypatch.setattr(replica, "_loaded", lambda url, model: (False, False))
    monkeypatch.setattr(replica, "_gpu_free_mb", lambda gpu: 36000)
    monkeypatch.setattr(replica, "_gpu_util", lambda gpu: 98)
    posted = []
    monkeypatch.setattr(replica.httpx, "post", lambda *a, **k: posted.append(a))
    assert replica.acquire("qwen3.6:latest", 8192) is None
    assert posted == []


def test_slow_replica_never_delays_the_document(env):
    main, rep = _LLM("main", delay=0.02), _LLM("rep", delay=2.0)
    chunks = [f"c{i}" for i in range(6)]
    t0 = time.time()
    out = replica.map_chunks(main, chunks, _fn, num_ctx=8192, make_replica=lambda u: rep)
    assert out == [c.upper() for c in chunks]
    assert time.time() - t0 < 1.0  # tidak menunggu replika yang lambat


def test_replicas_parsing(monkeypatch):
    monkeypatch.setattr(
        replica.settings, "ollama_llm_replicas",
        "http://127.0.0.1:11435@0, http://127.0.0.1:11436/@1,salah",
    )
    assert replica.replicas() == [("http://127.0.0.1:11435", 0), ("http://127.0.0.1:11436", 1)]
