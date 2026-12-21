# Deploy ICALORA-LABS dengan Docker

`docker-compose.app.yml` menjalankan stack aplikasi: **backend** (FastAPI), **bot** Telegram,
**binoculars** (skor AI detector pelengkap, opsional), dan **frontend** (Next.js).
Infrastruktur data (Redis, SeaweedFS, PostgreSQL + pgvector) disiapkan terpisah, lihat
`infra/docker-compose.infra.yml`.

## Prasyarat

- Docker + plugin Docker Compose.
- `backend/.env` terisi (salin dari `backend/.env.example`; tidak di-commit).
- Infrastruktur data dan server Ollama sudah berjalan.
- Opsional, berkas environment tambahan (mode `600`, tidak di-commit):
  - `deploy/docker/proxy.env` — `ICALORA_PROXY_SECRET`: rahasia bersama proxy frontend → backend
    agar backend hanya memercayai IP klien yang diteruskan frontend. Contoh: `proxy.env.example`.
  - `deploy/docker/origin-auth.env` — `ORIGIN_AUTH_SECRET` (dan opsional `ORIGIN_AUTH_HEADER`,
    bawaan `X-Origin-Auth`): nilai header rahasia yang ditambahkan CDN/reverse-proxy di depan
    aplikasi. Hanya dibaca container frontend; header IP klien dari proxy hanya dipercaya bila
    nilainya cocok. Kosong = fitur nonaktif. Contoh: `origin-auth.env.example`.
- `SECURITY_LOG_DIR`: folder log keamanan (JSON Lines) yang di-bind-mount ke container
  backend & frontend; sesuaikan path host di compose.

## Menjalankan

```bash
cd deploy/docker
docker compose -f docker-compose.app.yml up -d --build
docker compose -f docker-compose.app.yml ps
```

Perintah umum:

```bash
docker compose -f docker-compose.app.yml logs -f backend
docker compose -f docker-compose.app.yml restart frontend
docker compose -f docker-compose.app.yml down
```

## Catatan keamanan

- Image backend dibangun dari lock dependensi ber-hash; cara memperbarui:
  [docs/dependency-lock.md](../../docs/dependency-lock.md).
- Container bot hanya menerima variabel yang dibutuhkannya; rahasia lain dikosongkan.
- Proxy frontend hanya meneruskan rute API publik; dokumentasi API mati kecuali
  `ENABLE_API_DOCS=true`.
- Gunakan akun SMTP khusus pengirim (bukan kotak surat pribadi).
