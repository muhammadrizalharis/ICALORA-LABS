#!/usr/bin/env bash
# Tarik SALINAN KEDUA backup ICALORA-LABS (sudah terenkripsi) dari Google Drive ke mesin lain.
#
# Jalankan di mesin SELAIN server aplikasi, dengan remote rclone berizin BACA-SAJA
# (scope drive.readonly). Token Drive di server yang dibobol (atau penghapusan permanen
# oleh rotasi) tidak bisa menyentuh salinan ini. Retensi salinan diatur DI SINI, bukan di server.
#
#   SRC_REMOTE  remote baca-saja, mis. gdrive-ro:ICALORA-LABS-Backups   (wajib)
#   DEST_DIR    folder tujuan lokal, mis. /srv/offsite/icalora             (wajib)
#   KEEP_DAYS   simpan salinan lokal selama N hari (bawaan 60)
#   MAX_AGE     hanya tarik berkas yang lebih muda dari ini (bawaan 14d)
#   STALE_HOURS alarm bila dump penuh terbaru lebih tua dari ini (bawaan 36)
#
# - copy (bukan sync) + --immutable: berkas yang sudah ditarik tidak pernah ditimpa/dihapus
#   meskipun berubah/hilang di Drive; perubahan isi berkas lama = galat (indikasi pemalsuan).
# - Hanya berkas terenkripsi (.age/.gpg) yang ditarik; kunci privat TIDAK diperlukan di sini.
# - Keluar dengan kode 2 (alarm) bila backup penuh terbaru basi, kosong, atau mengecil drastis.
set -euo pipefail
umask 077

SRC_REMOTE="${SRC_REMOTE:?set SRC_REMOTE (remote rclone baca-saja)}"
DEST_DIR="${DEST_DIR:?set DEST_DIR (folder tujuan)}"
RCLONE="${RCLONE:-rclone}"
KEEP_DAYS="${KEEP_DAYS:-60}"
MAX_AGE="${MAX_AGE:-14d}"
STALE_HOURS="${STALE_HOURS:-36}"
MIN_SIZE_PERCENT="${MIN_SIZE_PERCENT:-50}"

log() { echo "[offsite $(date '+%F %T')] $*"; }
alarm=0

mkdir -p "$DEST_DIR/db" "$DEST_DIR/db-core"
chmod 700 "$DEST_DIR"

for sub in db db-core; do
  log "tarik $SRC_REMOTE/$sub -> $DEST_DIR/$sub"
  "$RCLONE" copy "$SRC_REMOTE/$sub" "$DEST_DIR/$sub" --immutable --max-age "$MAX_AGE" \
    --include "icalora*_*.sql.zst.age" --include "icalora*_*.sql.zst.gpg"
done

# Berkas .age harus diawali header age; selain itu = rusak/dipalsukan.
while IFS= read -r -d '' f; do
  if [ "$(head -c 21 "$f")" != "age-encryption.org/v1" ]; then
    log "ALARM: header age tidak valid: $f"
    alarm=1
  fi
done < <(find "$DEST_DIR" -type f -name '*.sql.zst.age' -mmin -1500 -print0)

newest="$(find "$DEST_DIR/db" -type f -name 'icalora_*.sql.zst.*' -printf '%T@ %s %p\n' | sort -rn | head -n2)"
if [ -z "$newest" ]; then
  log "ALARM: belum ada backup penuh di $DEST_DIR/db"
  alarm=1
else
  read -r ts size path <<< "$(sed -n 1p <<< "$newest")"
  age_h=$(( ( $(date +%s) - ${ts%.*} ) / 3600 ))
  [ "$age_h" -le "$STALE_HOURS" ] || { log "ALARM: backup penuh terbaru berumur ${age_h} jam ($path)"; alarm=1; }
  [ "$size" -gt 0 ] || { log "ALARM: backup penuh terbaru kosong ($path)"; alarm=1; }
  prev="$(sed -n 2p <<< "$newest")"
  if [ -n "$prev" ]; then
    read -r _ psize _ <<< "$prev"
    if [ "$psize" -gt 0 ] && [ $((size * 100)) -lt $((psize * MIN_SIZE_PERCENT)) ]; then
      log "ALARM: backup penuh terbaru ($size B) < ${MIN_SIZE_PERCENT}% dari sebelumnya ($psize B)"
      alarm=1
    fi
  fi
fi

# Retensi lokal (di mesin ini, bukan di server aplikasi).
find "$DEST_DIR" -type f -name 'icalora*_*.sql.zst.*' -mtime +"$KEEP_DAYS" -print -delete \
  | sed 's/^/[offsite] hapus lama: /'

[ "$alarm" -eq 0 ] || exit 2
log "selesai"
