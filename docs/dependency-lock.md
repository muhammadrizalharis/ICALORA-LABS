# Lock dependensi backend (hash SHA-256)

Image backend tidak lagi menjalankan `pip install .` (resolusi bebas dari rentang `>=` di
`pyproject.toml`). Yang dipasang hanya isi lock ber-hash:

| Berkas | Isi |
|---|---|
| `backend/pyproject.toml` | sumber kebenaran: dependensi langsung + rentang versi |
| `backend/requirements.txt` | lock lengkap (langsung + transitif) dengan hash, hasil `pip-compile` |
| `backend/requirements-bootstrap.in` / `.txt` | versi `pip` yang dipakai di image (ber-hash) |

Di `backend/Dockerfile`:

```dockerfile
pip install --require-hashes --only-binary=:all: --no-deps -r requirements-bootstrap.txt
pip install --require-hashes --only-binary=:all: --no-deps -r requirements.txt
```

- `--require-hashes`: setiap berkas yang diunduh harus cocok dengan hash di lock (paket yang
  diganti di registri/mirror ditolak).
- `--only-binary=:all:`: hanya wheel; tidak ada build sdist atau `setup.py` yang dijalankan.
- `--no-deps`: tidak ada resolusi ulang; yang terpasang persis isi lock.
- Kode aplikasi dijalankan langsung dari `/app` (tanpa memasang paket proyek), jadi tidak ada
  backend build (setuptools) yang diunduh tanpa hash.

## Memperbarui lock

Jalankan dengan **Python 3.12** (sama dengan image) di venv sekali pakai:

```bash
cd backend
python3.12 -m venv .venv && .venv/bin/pip install pip-tools
.venv/bin/pip-compile --generate-hashes --strip-extras --allow-unsafe --no-emit-index-url \
  --output-file=requirements.txt pyproject.toml
.venv/bin/pip-compile --generate-hashes --allow-unsafe --no-emit-index-url \
  --output-file=requirements-bootstrap.txt requirements-bootstrap.in
# uji: pasang persis seperti image, lalu jalankan tes
.venv/bin/pip install --require-hashes --only-binary=:all: --no-deps -r requirements.txt
.venv/bin/pip install pytest ruff && .venv/bin/pytest -q && .venv/bin/ruff check .
```

Dependabot (`.github/dependabot.yml`) mengusulkan pembaruan pip/npm/Docker mingguan dengan
masa tunggu 7 hari setelah rilis (mengurangi risiko paket berbahaya yang baru diterbitkan).
Tinjau diff lock sebelum merge: paket baru di daftar transitif perlu diperiksa asal-usulnya.
