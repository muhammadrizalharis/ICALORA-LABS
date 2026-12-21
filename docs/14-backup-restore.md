# 14 — Backup terenkripsi, uji restore & salinan offsite

Skrip: [`scripts/backup_to_drive.sh`](../scripts/backup_to_drive.sh) (unit
`icalora-backup.service`, timer harian 04:00), [`scripts/restore_test.sh`](../scripts/restore_test.sh),
[`scripts/offsite_pull.sh`](../scripts/offsite_pull.sh).

| Salinan | Lokasi | Isi | Enkripsi |
|---|---|---|---|
| Dump PENUH | `gdrive:ICALORA-LABS-Backups/db/icalora_<TS>.sql.zst.age` | semua tabel (dialirkan, tanpa berkas lokal) | age/GPG (wajib) |
| Dump INTI | `gdrive:ICALORA-LABS-Backups/db-core/icalora-core_<TS>.sql.zst.age` | semua tabel kecuali isi `corpus_*` | age/GPG (wajib) |
| Dump INTI lokal | `~/backups/icalora-core/icalora-core_<TS>.sql.zst` | idem, untuk uji restore panel | polos, berkas `600` di folder `700` |
| Manifest | `~/backups/icalora-core/remote-manifest.sha256` | SHA-256 setiap berkas terenkripsi saat diunggah | — (tetap di server) |

## 1. Prinsip

- **Gagal-tertutup.** Tanpa kunci publik penerima yang valid, skrip berhenti **sebelum** dump
  atau unggahan apa pun (unit systemd gagal → terlihat di panel/journal). Tidak ada lagi dump
  polos yang naik ke Drive.
- **Kunci privat offline.** Server hanya memegang kunci PUBLIK. Pencurian token Drive, akun
  Google, atau server tidak cukup untuk membaca isi backup.
- **Integritas.** age mengautentikasi isi berkas (perubahan = gagal dekripsi). Karena kunci
  publik bukan rahasia, berkas palsu yang dienkripsi ulang dideteksi lewat manifest SHA-256
  lokal yang dicek `restore_test.sh`.
- **`pg_dump` dengan `--network host`** di container image Postgres yang sama dengan server
  (`PG_IMAGE`, bawaan `pgvector/pgvector:0.8.7-pg16-bookworm`), sehingga `POSTGRES_HOST=127.0.0.1`
  (DB di container lokal) maupun alamat DB lain tetap terjangkau. Sandi DB lewat environment,
  tidak muncul di argumen proses.

## 2. Kunci (sekali, di perangkat OFFLINE — bukan server)

```bash
age-keygen -o icalora-backup-1.key        # kunci PRIVAT utama -> simpan offline
age-keygen -o icalora-backup-2.key        # kunci PRIVAT cadangan -> simpan terpisah
age-keygen -y icalora-backup-1.key        # cetak kunci PUBLIK age1...
age-keygen -y icalora-backup-2.key
```

Dua penerima = backup tetap bisa dibuka bila satu kunci hilang. Kunci privat jangan pernah
disalin ke server, Drive, atau repo.

Di server cukup biner `age` (paket `age`) dan kunci publik di `backend/.env`:

```bash
BACKUP_AGE_RECIPIENT=age1...utama,age1...cadangan
# atau: BACKUP_AGE_RECIPIENTS_FILE=/jalur/penerima.txt   (satu kunci per baris; boleh ssh-ed25519)
# atau GPG: BACKUP_GPG_RECIPIENT=<fingerprint 40 heks>   (kunci publik sudah di-import)
```

## 3. Opsi skrip backup

| Variabel | Bawaan | Arti |
|---|---|---|
| `KEEP` | 7 | jumlah backup terenkripsi terbaru yang disimpan di Drive |
| `REMOTE_RETENTION` | 1 | `0` = jangan hapus apa pun di Drive (retensi dari mesin lain, §6) |
| `MIN_SIZE_PERCENT` | 50 | dump baru < N % dump sebelumnya → rotasi dilewati, exit 3 |
| `PG_IMAGE` | `pgvector/pgvector:0.8.7-pg16-bookworm` | image klien `pg_dump` (samakan versi server) |
| `BACKUP_REMOTE` | `gdrive:ICALORA-LABS-Backups` | folder remote rclone |

Kode keluar: `0` sukses · `1` gagal (termasuk enkripsi belum disetel) · `3` sukses unggah
tetapi ada **anomali** (ukuran turun drastis, berkas asing/bertanggal masa depan di folder
backup, atau berkas tak terlihat setelah unggah) — rotasi folder itu dilewati. Berkas lama
tanpa enkripsi (`*.sql.zst`) tidak pernah dihapus otomatis.

## 4. Uji restore (wajib setelah perubahan kunci, lalu berkala)

```bash
# Kunci privat dibawa sementara (USB), dipakai, lalu dihapus dari server.
AGE_IDENTITY=/media/usb/icalora-backup-1.key \
  scripts/restore_test.sh --remote db-core/icalora-core_<TS>.sql.zst.age
```

Skrip mengunduh berkas, mencocokkan SHA-256 dengan manifest, mendekripsi & mendekompresi
secara streaming, memuatnya ke container Postgres sementara **`--network none`**, mencetak
jumlah baris tabel inti, lalu menghapus container & unduhan. Dump PENUH bisa diuji dengan cara
sama tetapi butuh ruang disk dan waktu (puluhan GB).

## 5. Bersihkan salinan POLOS lama di Drive (sekali)

Setelah ada ≥1 backup terenkripsi sukses **dan** uji restore §4 berhasil:

```bash
~/bin/rclone lsf gdrive:ICALORA-LABS-Backups/db --include 'icalora_*.sql.zst'          # tinjau dulu
~/bin/rclone delete gdrive:ICALORA-LABS-Backups/db --include 'icalora_*.sql.zst' --drive-use-trash=false
~/bin/rclone delete gdrive:ICALORA-LABS-Backups/db-core --include 'icalora-core_*.sql.zst' --drive-use-trash=false
```

Pola `*.sql.zst` tidak cocok dengan berkas `*.sql.zst.age`. Pastikan juga folder Drive tidak
dibagikan "siapa pun yang punya link".

## 6. Salinan kedua tanpa hak hapus (offsite)

Token Drive di server bisa menghapus semua backup (pola ransomware/wiper). Karena itu:

1. Di **mesin lain** (bukan server aplikasi), buat remote rclone berizin baca-saja
   (`rclone config` → Google Drive → scope `drive.readonly`, mis. bernama `gdrive-ro`).
2. Jadwalkan harian:
   ```bash
   SRC_REMOTE=gdrive-ro:ICALORA-LABS-Backups DEST_DIR=/srv/offsite/icalora \
     KEEP_DAYS=60 scripts/offsite_pull.sh
   ```
   Hanya berkas terenkripsi yang ditarik (kunci privat tidak diperlukan di sana); berkas yang
   sudah ditarik tidak pernah ditimpa/dihapus karena perubahan di Drive; keluar kode 2 bila
   backup penuh terbaru basi, kosong, atau mengecil drastis.
3. Lebih kuat lagi: target immutable (bucket S3 dengan Object Lock, atau restic rest-server
   `--append-only`) yang hanya bisa ditambah oleh mesin penarik.
4. Bila retensi Drive dipindah ke mesin lain, set `REMOTE_RETENTION=0` di unit backup server.

## 7. Restore produksi (darurat)

1. Ambil berkas terenkripsi (Drive atau salinan offsite) dan verifikasi SHA-256 terhadap
   manifest (atau salinan manifest di catatan operator).
2. `age --decrypt -i <kunci> berkas.sql.zst.age | zstd -dc | psql ...` ke DB kosong (bersihkan
   opsi kolom non-standar `pg_attver` seperti `restore_test.sh` bila muncul).
3. Jalankan ulang `infra/postgres/least-privilege.sql` (pemilik objek → role aplikasi).
