# Deploy ICALORA-LABS dengan Docker (stack aplikasi)

Stack **aplikasi** (backend FastAPI, bot Telegram, frontend Next.js) kini bisa
dijalankan dalam container, jadi maintenance cukup satu perintah.

> Infra (Redis, SeaweedFS) tetap di `infra/docker-compose.infra.yml`.
> Postgres korpus berada di VM storage terpisah (lihat catatan di `infra/`).

## Prasyarat
- Docker + Docker Compose plugin
- Berkas rahasia `backend/.env` sudah terisi (tidak di-commit)
- Infra sudah jalan (Redis/SeaweedFS) dan Ollama aktif di host
- Log keamanan (`docs/15-log-keamanan.md`): folder host `$HOME/logs/keamanan/icalora`
  (pemilik UID 10001, grup pemilik server, mode 2750) dan `deploy/docker/proxy.env`
  (`ICALORA_PROXY_SECRET`, mode 600; contoh: `proxy.env.example`). Tanpa folder itu Docker
  membuatnya milik root dan log keamanan tidak tertulis (aplikasi tetap jalan).
- Kunci asal Cloudflare (opsional): `deploy/docker/origin-auth.env` (`ORIGIN_AUTH_SECRET`, mode
  600; contoh: `origin-auth.env.example`), hanya untuk container frontend.

## Menjalankan

```bash
cd deploy/docker

# Hentikan service systemd lama agar port 58010/58030 tidak bentrok
systemctl --user stop icalora-backend icalora-bot icalora-frontend

# Build + jalankan
docker compose -f docker-compose.app.yml up -d --build
```

Cek status & kesehatan:

```bash
docker compose -f docker-compose.app.yml ps
curl -fsS http://127.0.0.1:58010/health
curl -fsS http://127.0.0.1:58030/
```

## Kenapa `network_mode: host`?
Backend terhubung ke banyak layanan via `127.0.0.1` (Postgres, Redis, SeaweedFS/S3,
Ollama). Dengan host network, seluruh referensi di `backend/.env` bekerja apa adanya tanpa
perubahan konfigurasi. Konsekuensinya backend bisa menjangkau layanan loopback lain, karena
itu pengambil URL eksternal (teks-penuh plagiarisme) memakai penjaga SSRF
(`backend/app/services/netguard.py`): hanya http/https port 80/443 ke alamat publik, redirect
divalidasi ulang per lompatan, dan URL yang ditolak tidak diteruskan ke Crawl4AI.

## Perintah umum
```bash
docker compose -f docker-compose.app.yml logs -f backend   # ikuti log
docker compose -f docker-compose.app.yml restart frontend  # restart satu service
docker compose -f docker-compose.app.yml down              # hentikan semua
docker compose -f docker-compose.app.yml up -d --build      # rebuild setelah update kode
```

## Kembali ke systemd (rollback)
```bash
docker compose -f docker-compose.app.yml down
systemctl --user start icalora-backend icalora-bot icalora-frontend
```

> Image backend memakai **Python 3.12** (`python:3.12-slim`). Venv native lama
> (`backend/.venv`, Python 3.10) masih bisa menjalankan kode, tetapi tidak bisa
> di-`pip install` ulang dari `pyproject.toml` (`requires-python >=3.12`).
> Sebelum rebuild, tandai image lama sebagai cadangan rollback, mis.
> `docker tag icalora-backend:latest icalora-backend:py310-rollback`.

## Catatan keamanan (audit 21 Des 2026)

- **Image backend dari lock ber-hash** (`backend/requirements.txt`, `--require-hashes
  --only-binary=:all:`); base image dipin per digest. Cara memperbarui:
  [docs/dependency-lock.md](../../docs/dependency-lock.md).
- **Bot tanpa rahasia yang tidak dipakainya**: compose mengosongkan SMTP, sandi DB/Redis/S3,
  OAuth Google, sandi & TOTP admin, dan API key di container `bot` (`environment` menimpa
  `env_file`). Bot hanya memakai `TELEGRAM_*`, `SESSION_SECRET`, `BACKEND_BASE_URL`.
- **SMTP**: isi `SMTP_*` dengan akun pengirim khusus (bukan kotak surat pribadi/akun login
  admin); aplikasi tidak pernah mengirim kata sandi lewat email.
- **Cookie & CSRF**: dengan `FRONTEND_BASE_URL=https://...` cookie sesi menjadi
  `__Host-icalora_session` (Secure); permintaan pengubah dari Origin asing ditolak.
  Cookie nama lama tetap diterima lalu dipindah otomatis (tidak ada yang ter-logout).
- **Proxy frontend** (`/api/backend/*`) hanya meneruskan `auth/*`, `tools/*`, `features`,
  `ingest/status`, `health`; `/docs`, `/openapi.json`, `/health/*` tidak terjangkau dari
  internet. Header internal (`x-internal-token`) dibuang; badan permintaan dibatasi
  `PROXY_MAX_BODY_MB` (bawaan 60).
- **Backup** terenkripsi wajib: [docs/14-backup-restore.md](../../docs/14-backup-restore.md).
- **Role DB non-superuser**: [docs/08-database-security.md §2a](../../docs/08-database-security.md).

## Hemat disk (opsional)
Setelah yakin Docker stabil, salinan native lama bisa dibuang:
- `backend/.venv/` (~950 MB) dan `frontend/node_modules/` (~690 MB)
Bersihkan cache build Docker: `docker image prune` / `docker builder prune`.
