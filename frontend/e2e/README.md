# E2E Playwright — ICALORA-LABS

Uji end-to-end terhadap stack yang sedang berjalan (frontend Next.js + backend lewat proxy
`/api/backend`).

## Menjalankan

```bash
cd frontend
npm run test:e2e                                  # semua tes
npm run test:e2e -- e2e/tests/security.spec.ts    # satu berkas
```

Runner `e2e/run.sh` membuat cookie sesi uji (admin & pengguna biasa) dari container backend
sehingga alur terproteksi dapat diuji tanpa OAuth. Atur lewat environment: `BASE_URL`,
`ADMIN_ID`, `USER_ID`.

## Cakupan

| Berkas | Fokus |
|---|---|
| `public.spec.ts` | Halaman publik & halaman fitur: status HTTP, judul, font, konsol bersih, tautan, tema, login. |
| `security.spec.ts` | Kontrol akses: halaman & API admin menolak tamu/pengguna biasa, cookie palsu ditolak, tidak ada data berubah. |
| `admin.spec.ts` | Panel Super Admin: navigasi, tab pengguna & pengaturan, proteksi akun sendiri. |
| `dashboard.spec.ts` | Halaman alat, riwayat, dan akun memuat dengan sehat (read-only). |

> Uji bersifat **read-only** — tidak ada penghapusan, reset sandi, atau perubahan pengaturan.
