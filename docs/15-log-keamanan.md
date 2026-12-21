# 15 — Log keamanan terpadu (JSON Lines)

Semua permintaan HTTP ICALORA dicatat dalam satu format JSON Lines yang sama dengan aplikasi
lain milik pengelola (spesifikasi "log keamanan" v1). Tujuannya melacak penyalahgunaan:
akun, IP + port sumber + waktu persis, dan pengenal perangkat.

## Berkas

- `<SECURITY_LOG_DIR>/icalora-YYYY-MM-DD.jsonl` — tanggal lokal WITA (`+08:00`), satu objek JSON
  per baris (< 4 KB), ditulis dengan `O_APPEND` (atomik; backend & frontend menulis berkas yang
  sama). Berkas dibuat mode `0640`. Rotasi = berkas baru per hari; retensi 90 hari diurus
  pengelola server.
- Docker: host `$HOME/logs/keamanan/icalora` di-bind-mount ke `/var/log/keamanan` pada container
  backend & frontend. Keduanya berjalan sebagai UID `10001`, jadi folder host dibuat dengan pemilik
  `10001`, grup = grup pemilik server, mode `2750` (setgid: berkas baru ikut grup itu sehingga
  pemilik bisa membacanya).
- Mode systemd: `install -d -m 750 ~/logs/keamanan/icalora` (unit di `deploy/systemd`).
- `SECURITY_LOG_DIR` kosong = log keamanan mati. Galat tulis tidak pernah menggagalkan
  permintaan (peringatan ke log aplikasi paling sering 1x/10 menit).

## Siapa mencatat apa

| Lapisan | Event |
|---|---|
| Frontend (`frontend/server.mjs` + `frontend/server/log-keamanan.mjs`) | `PAGE_ACCESS` (muat halaman & navigasi RSC; prefetch dilewati), `NOT_FOUND`, `SCANNER`, `SERVER_ERROR` untuk halaman; penolakan lokal proxy `/api/backend` (400/404/413/502/504) |
| Backend (`backend/app/core/seclog.py`, middleware ASGI terluar) | `API_CALL`, `LOGIN_SUCCESS`, `FAILED_LOGIN`, `ACCOUNT_DISABLED_LOGIN`, `ACCOUNT_LOCKED`, `MFA_SUCCESS`, `MFA_FAILED` (`mfa_invalid`/`mfa_replay`), `LOGOUT`, `SESSION_REVOKED`, `PASSWORD_CHANGED`, `PASSWORD_RESET_REQUESTED`, `PASSWORD_RESET_USED`, `REGISTER` (akun Google baru), `ACCESS_DENIED`, `CSRF_REJECTED`, `RATE_LIMITED`, `BAD_REQUEST`, `NOT_FOUND`, `SCANNER`, `SERVER_ERROR`, `UPLOAD`, `ADMIN_ACTION` (dari audit admin: nama aksi, uid target, kunci yang berubah — tanpa nilai) |

Satu permintaan = satu baris utama; peristiwa kedua dalam permintaan yang sama (mis.
`MFA_SUCCESS` saat login Super Admin, `ACCOUNT_LOCKED` pada kegagalan ke-10) ditulis sebagai baris
tambahan dengan `rid` yang sama.

Tidak dicatat (status < 400): aset statis (`/_next/`, gambar, font, …), health check, prefetch, dan
endpoint polling `GET /tools/job/{id}` & `GET /tools/jobs/active` (dipanggil tiap 2–3 detik).

## Kepercayaan IP klien

- cloudflared (loopback) → frontend: `CF-Connecting-IP`, `X-Client-Port`, `CF-IPCountry`,
  `CF-IPCity` hanya dipercaya bila soket berasal dari loopback; selain itu alamat & port soket.
  Header `x-icalora-*` dan `X-Request-ID` dari klien selalu dibuang lalu diisi ulang frontend.
- frontend → backend: konteks (`x-icalora-client-ip`, port, via, did, fp, ref, `X-Request-ID`)
  dikirim bersama `x-icalora-proxy-auth` = `ICALORA_PROXY_SECRET`. Backend hanya memercayainya bila
  soket dari loopback **dan** rahasia cocok; permintaan lain (mis. user lain di server yang
  menembak port backend langsung) dicatat dengan alamat soketnya. Pagar login & rate limit memakai
  IP yang sama.
- `ICALORA_PROXY_SECRET` kosong = perilaku lama (backend memercayai `CF-Connecting-IP`).
  Bila terisi, permintaan langsung ke backend yang membawa header IP klien (`CF-Connecting-IP`,
  `X-Forwarded-For`, `True-Client-IP`, `X-Real-IP`, `x-icalora-client-ip`) tanpa rahasia proxy yang
  cocok dicatat `SPOOF_ATTEMPT` (risk HIGH, reason `proxy_auth_missing` / `proxy_auth_invalid` /
  `proxy_peer_untrusted`, IP = peer asli; maks. 1 baris per peer per 10 detik) dan tetap dilayani.
- Port sumber klien internet butuh Transform Rule Cloudflare yang menambah header
  `X-Client-Port` dari `cf.edge.client_port`; tanpa itu kolom `port` tidak ada untuk trafik
  Cloudflare.

## Kunci asal Cloudflare (`X-Origin-Auth`)

Port frontend di server bersama bisa dijangkau akun Linux lain lewat loopback. Tanpa kunci asal,
siapa pun di server bisa mengirim `CF-Connecting-IP` palsu dan IP itu masuk ke log keamanan,
pagar login, dan rate limit. Kunci asal memastikan header klien Cloudflare hanya dipercaya bila
permintaan benar-benar lewat Cloudflare.

- Env frontend (lapis terdepan, `frontend/server.mjs`):
  - `ORIGIN_AUTH_SECRET` — rahasia bersama dengan Transform Rule Cloudflare. Kosong = perilaku
    lama (kompatibel mundur).
  - `ORIGIN_AUTH_HEADER` — nama header (bawaan `X-Origin-Auth`).
- Docker: isi `deploy/docker/origin-auth.env` (mode 600, tidak di-commit; contoh
  `origin-auth.env.example`). Hanya container frontend yang membacanya; backend tetap memakai
  `ICALORA_PROXY_SECRET` dan hanya menerima IP yang sudah lolos cek di frontend.
- Cloudflare: **Rules → Transform Rules → Modify Request Header** untuk host aplikasi:
  *Set static* `X-Origin-Auth` = nilai rahasia (menimpa header kiriman klien).
- Aturan: header klien Cloudflare (`CF-Connecting-IP`, `X-Client-Port`, `CF-IPCountry`,
  `CF-IPCity`, …) dipercaya hanya bila soket dari loopback **dan** kunci asal cocok (perbandingan
  constant-time atas SHA-256). Bila tidak cocok/tidak ada: IP = alamat soket, `via` = `local`/`lan`,
  header `CF-*`, `X-Forwarded-For`, `True-Client-IP`, `X-Real-IP`, `X-Client-Port` dibuang sebelum
  diteruskan ke Next/backend (log, pagar login, rate limit memakai IP soket). Bila permintaan
  membawa header IP klien, dicatat `SPOOF_ATTEMPT` (risk HIGH, reason `origin_auth_missing` /
  `origin_auth_invalid`; maks. 1 baris per peer per 10 detik). Permintaan tetap dilayani (akses
  lokal/LAN sah tidak diblokir).
- Header kunci asal selalu dibuang setelah dicek: tidak diteruskan ke Next/backend, tidak masuk
  log maupun `fp`.

Cara uji setelah deploy:

```bash
# Lewat Cloudflare: baris log via=cloudflare dengan IP publik klien.
curl -s -o /dev/null https://<host-aplikasi>/
# Dari server dengan header palsu: ip = 127.0.0.1 (bukan 203.0.113.77) + SPOOF_ATTEMPT.
curl -s -o /dev/null -H 'CF-Connecting-IP: 203.0.113.77' http://127.0.0.1:58030/
tail -n 5 "$HOME/logs/keamanan/icalora/icalora-$(date +%F).jsonl"
# Rahasia tidak boleh muncul di log (harus 0; nilai tidak dicetak).
grep -c -F -f <berkas-rahasia> "$HOME/logs/keamanan/icalora/icalora-$(date +%F).jsonl"
```

## Pengenal perangkat

- `did`: cookie `__Host-did` (22 karakter base64url acak, HttpOnly, Secure, SameSite=Lax, Path=/,
  Max-Age 34560000) dipasang frontend bila belum ada/rusak. Tidak pernah dipakai untuk
  autentikasi/otorisasi. `DID_COOKIE_INSECURE=1` (hanya pengembangan lewat HTTP biasa) memakai
  nama `did` tanpa Secure.
- `fp`: 16 heks pertama SHA-256 atas `User-Agent|Accept-Language|Accept-Encoding|Sec-CH-UA|
  Sec-CH-UA-Platform|Sec-CH-UA-Mobile`, dihitung di server.
- `fpjs`: hanya pada login email & login Super Admin (2FA) — `frontend/src/lib/deviceFp.ts`
  (modul ter-bundel, tanpa skrip inline) meng-hash ukuran/kedalaman warna layar, devicePixelRatio,
  zona waktu, bahasa, platform, jumlah inti, memori, titik sentuh → header `X-Device-FP`; backend
  hanya mencatat nilai `^[0-9a-f]{16}$`. Tanpa canvas/WebGL/audio/font.

## Tidak pernah dicatat

Query string, badan permintaan/respons, kata sandi, OTP, token, cookie (kecuali nilai `did`),
header Authorization, isi berkas, isi chat. `tried` (identitas yang dicoba saat login gagal) hanya
dicatat bila berbentuk email aman (`^[A-Za-z0-9._%+@-]{1,64}$` dan mengandung `@`), selain itu
`"(tidak valid)"` — kata sandi yang salah ketik di kolom email tidak ikut tercatat.

## Deploy (Docker)

```bash
# 1. Folder log host (pemilik = UID container 10001, grup = grup pemilik server, setgid)
sudo install -d -m 2750 -o 10001 -g <gid-pemilik> "$HOME/logs/keamanan/icalora"
# 2. Rahasia bersama proxy (sekali; jangan di-commit)
cd deploy/docker && umask 077 && printf 'ICALORA_PROXY_SECRET=%s\n' "$(openssl rand -hex 32)" > proxy.env
# 2b. Kunci asal Cloudflare (opsional; nilai = Transform Rule X-Origin-Auth) -> origin-auth.env
# 3. Build lalu recreate backend + frontend saja
docker compose -f docker-compose.app.yml build backend frontend
docker compose -f docker-compose.app.yml up -d --no-deps backend frontend
# 4. Cek
tail -n 3 "$HOME/logs/keamanan/icalora/icalora-$(date +%F).jsonl" | python3 -m json.tool
```

Container frontend kini berjalan sebagai UID 10001 (sebelumnya 10002) dan dijalankan dengan
`node server.mjs` (bukan `next start`).

## Uji

- Backend: `pytest tests/test_seclog.py` (bentuk JSON, kunci wajib, tanpa query/rahasia, aturan
  kepercayaan proxy, cookie did/fp/fpjs, X-Request-ID, event login/2FA/CSRF/pemindai/admin).
- Frontend: `npm run test:unit` (node:test; header palsu dari peer tak tepercaya diabaikan, atribut
  cookie did, fp lintas bahasa, X-Request-ID, aset statis/prefetch/proxy tidak dobel, kunci asal:
  benar → IP Cloudflare, salah/tidak ada → IP peer + `SPOOF_ATTEMPT`, rahasia tidak pernah di log).
- Backend: `SPOOF_ATTEMPT` untuk akses langsung dengan header IP palsu, pembatasnya, dan pagar
  login yang memakai IP peer.
