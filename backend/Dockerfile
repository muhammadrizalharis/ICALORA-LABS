# ICALORA-LABS backend (FastAPI/uvicorn) + bot Telegram.
# Image tunggal dipakai dua service (backend & bot) dengan perintah berbeda.
# Base image dipin per digest (diperbarui Dependabot setelah masa tunggu).
FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14 AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Dependensi sistem:
# - WeasyPrint butuh pango/cairo/gdk-pixbuf/ffi + font untuk render PDF HTML
# - ffmpeg untuk faster-whisper (ASR) via PyAV
# - data bahasa Tesseract (ind+eng) untuk OCR PDF pindaian (PyMuPDF membawa mesin OCR)
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpango-1.0-0 libpangocairo-1.0-0 libcairo2 libgdk-pixbuf-2.0-0 \
    libffi-dev shared-mime-info fonts-dejavu-core fonts-liberation fonts-crosextra-carlito fonts-crosextra-caladea \
    ffmpeg curl tesseract-ocr tesseract-ocr-eng tesseract-ocr-ind \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Dependensi Python dari lock ber-hash (pip-compile --generate-hashes; lihat
# docs/dependency-lock.md): versi & hash SHA-256 persis, hanya wheel (tidak ada build sdist /
# skrip setup.py), tanpa resolusi ulang (--no-deps). Paket aplikasi sendiri TIDAK di-install:
# kode dijalankan langsung dari /app (uvicorn / python -m menambahkan direktori kerja).
COPY requirements-bootstrap.txt requirements.txt ./
RUN pip install --require-hashes --only-binary=:all: --no-deps -r requirements-bootstrap.txt \
    && pip install --require-hashes --only-binary=:all: --no-deps -r requirements.txt \
    && pip check
COPY app ./app

# Buat folder log (dipakai beberapa modul) dan user non-root.
RUN mkdir -p /app/.logs && useradd -m -u 1022 appuser && chown -R appuser /app
USER appuser

EXPOSE 58010

# Default: jalankan API. Service bot menimpa command di compose.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "58010"]
