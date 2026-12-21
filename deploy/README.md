# Deploy ICALORA-LABS

Dua cara menjalankan aplikasi di server sendiri:

- **Docker Compose** (disarankan) — [`docker/`](docker/README.md): backend, frontend, bot, dan
  layanan pendukung dalam container.
- **systemd user services** — contoh unit di [`systemd/`](systemd/): backend, frontend, bot,
  worker ingest korpus, dan backup terjadwal. Sesuaikan path, port, dan berkas environment
  dengan server Anda sebelum memasang.

```bash
cp deploy/systemd/*.service deploy/systemd/*.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now <nama-unit>
```

Prinsip umum:

- Layanan hanya mendengarkan di loopback dan diekspos ke publik lewat reverse-proxy.
- Rahasia dibaca dari berkas environment (`backend/.env` dan sejenisnya) yang **tidak** di-commit.
- Worker ingest bersifat resumable (cursor tersimpan di DB), aman di-restart.
