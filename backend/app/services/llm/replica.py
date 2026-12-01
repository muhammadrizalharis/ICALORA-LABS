"""Replika LLM oportunistik di GPU kedua untuk dokumen panjang.

Model utama (qwen3.6 di ollama-heavy) hanya melayani SATU permintaan sekaligus
(Ollama 0.40: arsitektur qwen35moe tidak mendukung paralel). Untuk dokumen panjang,
chunk dibagi ke salinan kedua model di GPU lain — tetapi GPU server ini dipakai
bersama dan VRAM-nya naik-turun cepat (ComfyUI dkk.), sedangkan model yang tak muat
penuh tumpah ke CPU dan menjadi sangat lambat. Karena itu replika hanya dipakai bila:

1. GPU tujuan punya VRAM bebas >= `ollama_replica_min_free_mb` sebelum dimuat, dan
2. setelah dimuat, model 100% di VRAM (dicek via /api/ps; bila tumpah: dilepas segera
   dan replika diistirahatkan beberapa menit).

Replika dilepas cepat (`ollama_replica_keep_alive`) agar tak menahan VRAM pengguna lain.
Semua kegagalan replika jatuh kembali ke model utama tanpa memengaruhi hasil.
"""

from __future__ import annotations

import logging
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any, TypeVar

import httpx

from app.core.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

T = TypeVar("T")

_BAD_FOR_SEC = 600.0
_bad_until: dict[str, float] = {}
_warm_locks: dict[str, threading.Lock] = {}
_state_lock = threading.Lock()


def replicas() -> list[tuple[str, int]]:
    """Daftar (url, indeks_gpu) dari `ollama_llm_replicas` = "url@gpu,url@gpu"."""
    out: list[tuple[str, int]] = []
    for item in (settings.ollama_llm_replicas or "").split(","):
        item = item.strip()
        if "@" not in item:
            continue
        url, gpu = item.rsplit("@", 1)
        try:
            out.append((url.rstrip("/"), int(gpu)))
        except ValueError:
            continue
    return out


def _gpu_free_mb(gpu: int) -> int | None:
    try:
        out = subprocess.run(
            ["nvidia-smi", "-i", str(gpu), "--query-gpu=memory.free",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5, check=True,
        ).stdout
        return int(out.strip().splitlines()[0])
    except Exception:  # noqa: BLE001 — tanpa info VRAM, jangan ambil risiko
        return None


def _gpu_util(gpu: int, samples: int = 3) -> int | None:
    """Rata-rata utilisasi komputasi GPU (%) dari beberapa sampel singkat."""
    vals: list[int] = []
    for k in range(samples):
        try:
            out = subprocess.run(
                ["nvidia-smi", "-i", str(gpu), "--query-gpu=utilization.gpu",
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=5, check=True,
            ).stdout
            vals.append(int(out.strip().splitlines()[0]))
        except Exception:  # noqa: BLE001
            return None
        if k < samples - 1:
            time.sleep(0.3)
    return sum(vals) // len(vals)


def _loaded(url: str, model: str) -> tuple[bool, bool]:
    """(dimuat?, sepenuhnya di VRAM?) untuk `model` di server `url`."""
    try:
        resp = httpx.get(f"{url}/api/ps", timeout=5)
        resp.raise_for_status()
        for m in resp.json().get("models") or []:
            if m.get("name") == model or m.get("model") == model:
                size = int(m.get("size") or 0)
                vram = int(m.get("size_vram") or 0)
                return True, size > 0 and vram >= size
    except Exception:  # noqa: BLE001
        return False, False
    return False, False


def _unload(url: str, model: str) -> None:
    try:
        httpx.post(
            f"{url}/api/generate", json={"model": model, "keep_alive": 0}, timeout=30
        )
    except Exception:  # noqa: BLE001
        logger.warning("gagal melepas replika %s", url)


def _mark_bad(url: str, why: str) -> None:
    with _state_lock:
        _bad_until[url] = time.time() + _BAD_FOR_SEC
    logger.warning("replika LLM %s diistirahatkan %ss: %s", url, int(_BAD_FOR_SEC), why)


def healthy(url: str, model: str) -> bool:
    """Replika masih dimuat penuh di VRAM? Bila tumpah/hilang: lepas & istirahatkan."""
    loaded, full = _loaded(url, model)
    if loaded and full:
        return True
    if loaded:
        _unload(url, model)
        _mark_bad(url, "model tumpah ke CPU")
    return False


def acquire(model: str, num_ctx: int) -> str | None:
    """URL replika yang siap (sudah/baru dimuat penuh di VRAM), atau None."""
    for url, gpu in replicas():
        with _state_lock:
            if _bad_until.get(url, 0) > time.time():
                continue
            lock = _warm_locks.setdefault(url, threading.Lock())
        with lock:
            loaded, full = _loaded(url, model)
            if loaded:
                if full:
                    return url
                _unload(url, model)
                _mark_bad(url, "model tumpah ke CPU")
                continue
            free = _gpu_free_mb(gpu)
            if free is None or free < settings.ollama_replica_min_free_mb:
                continue
            # GPU yang sedang sibuk dihitung proses lain membuat replika lebih lambat
            # daripada model utama — malah memperlambat dokumen secara keseluruhan.
            util = _gpu_util(gpu)
            if util is None or util > settings.ollama_replica_max_util:
                continue
            try:
                httpx.post(
                    f"{url}/api/chat",
                    json={
                        "model": model,
                        "messages": [{"role": "user", "content": "ok"}],
                        "stream": False,
                        "think": False,
                        "keep_alive": settings.ollama_replica_keep_alive,
                        "options": {"num_predict": 1, "num_ctx": num_ctx},
                    },
                    timeout=240,
                ).raise_for_status()
            except Exception as exc:  # noqa: BLE001
                _unload(url, model)
                _mark_bad(url, f"gagal memuat: {exc}")
                continue
            if healthy(url, model):
                logger.info("replika LLM aktif di %s (GPU %s, bebas %s MiB)", url, gpu, free)
                return url
    return None


class _Tracked:
    """Bungkus provider replika: catat kegagalan agar chunk diulang di model utama
    (helper chunk menelan galat dan mengembalikan teks asli secara diam-diam)."""

    def __init__(self, llm: Any):
        self._llm = llm
        self.failed = False

    def chat(self, *args: Any, **kwargs: Any) -> str:
        try:
            return self._llm.chat(*args, **kwargs)
        except Exception:
            self.failed = True
            raise


def map_chunks(
    llm: Any,
    chunks: list[str],
    fn: Callable[[Any, str], T],
    *,
    num_ctx: int,
    make_replica: Callable[[str], Any],
) -> list[T]:
    """`[fn(llm, c) for c in chunks]` dengan urutan terjaga; bila dokumen cukup panjang
    dan GPU lain longgar, sebagian chunk dikerjakan replika secara paralel."""
    n = len(chunks)
    if n < max(2, settings.ollama_replica_min_chunks) or not replicas():
        return [fn(llm, c) for c in chunks]

    results: list[Any] = [None] * n
    done = [False] * n
    queue: deque[int] = deque(range(n))
    qlock = threading.Lock()

    def take() -> int | None:
        with qlock:
            return queue.popleft() if queue else None

    def put(i: int, out: Any) -> None:
        with qlock:
            if not done[i]:
                results[i] = out
                done[i] = True

    def replica_worker() -> None:
        try:
            url = acquire(settings.ollama_model, num_ctx)
        except Exception:  # noqa: BLE001
            logger.exception("acquire replika gagal")
            return
        if not url:
            return
        rep = make_replica(url)
        while True:
            with qlock:
                if not queue:
                    return
                i = queue.popleft()
            tracked = _Tracked(rep)
            try:
                out = fn(tracked, chunks[i])
            except Exception:  # noqa: BLE001
                tracked.failed = True
            if tracked.failed:
                _mark_bad(url, "panggilan chunk gagal")
                return  # chunk ini dikerjakan model utama di putaran akhir
            put(i, out)
            if not healthy(url, settings.ollama_model):
                return

    th = threading.Thread(target=replica_worker, name="llm-replica", daemon=True)
    th.start()
    while (i := take()) is not None:
        put(i, fn(llm, chunks[i]))
    # Antrean habis: jangan menunggu replika. Chunk yang masih dipegang replika (atau
    # yang gagal di sana) dikerjakan juga oleh model utama — mana yang selesai duluan
    # dipakai, jadi replika yang lambat tidak pernah memperlambat dokumen.
    for i in range(n):
        if not done[i]:
            put(i, fn(llm, chunks[i]))
    return results
