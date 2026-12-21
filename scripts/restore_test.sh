#!/usr/bin/env bash
# Uji restore backup ICALORA-LABS TERENKRIPSI ke Postgres sementara TANPA jaringan.
#
#   scripts/restore_test.sh <berkas.sql.zst.age|.sql.zst.gpg|.sql.zst>
#   scripts/restore_test.sh --remote db-core/icalora-core_<TS>.sql.zst.age
#
# - Kunci privat age diberikan lewat AGE_IDENTITY=/jalur/kunci.txt (simpan offline; pakai
#   sesaat lalu hapus dari server), atau kunci GPG di keyring (gpg-agent meminta passphrase).
# - SHA-256 berkas dicocokkan dengan manifest lokal (remote-manifest.sha256 yang ditulis
#   backup_to_drive.sh); beda = berhenti (backup diubah setelah diunggah).
# - Dump dimuat ke container image Postgres yang sama dengan produksi, --network none,
#   lalu container dihapus. Produksi tidak disentuh.
# - Dump PENUH bisa puluhan GB (butuh ruang disk & waktu); untuk uji rutin pakai dump INTI.
set -euo pipefail
umask 077

RCLONE="${RCLONE:-$HOME/bin/rclone}"
REMOTE="${BACKUP_REMOTE:-gdrive:ICALORA-LABS-Backups}"
PG_IMAGE="${PG_IMAGE:-pgvector/pgvector:0.8.7-pg16-bookworm}"
LOCAL_DIR="${LOCAL_DIR:-$HOME/backups/icalora-core}"
MANIFEST="${MANIFEST:-$LOCAL_DIR/remote-manifest.sha256}"
WORK="${WORK:-$HOME/backups/icalora-restore-test}"
AGE_BIN="${AGE_BIN:-$(command -v age || true)}"
[ -n "$AGE_BIN" ] || { [ -x "$HOME/bin/age" ] && AGE_BIN="$HOME/bin/age"; } || true
CT="icalora-restore-test-$$"

log() { echo "[uji-restore $(date '+%F %T')] $*"; }
die() { log "GAGAL: $*" >&2; exit 1; }

DOWNLOADED=""
if [ "${1:-}" = "--remote" ]; then
  REL="${2:-}"
  [[ "$REL" =~ ^(db|db-core)/icalora(-core)?_[0-9]{8}T[0-9]{6}Z\.sql\.zst(\.age|\.gpg)?$ ]] \
    || die "nama berkas remote tidak wajar: $REL"
  mkdir -p "$WORK"
  chmod 700 "$WORK"
  FILE="$WORK/${REL##*/}"
  DOWNLOADED="$FILE"
  log "unduh $REMOTE/$REL -> $FILE"
  "$RCLONE" copyto "$REMOTE/$REL" "$FILE"
else
  FILE="${1:-}"
  [ -n "$FILE" ] && [ -f "$FILE" ] || die "pakai: $0 <berkas> | --remote <db|db-core>/<nama>"
fi

cleanup() {
  docker rm -f -v "$CT" >/dev/null 2>&1 || true
  [ -z "$DOWNLOADED" ] || rm -f "$DOWNLOADED"
}
trap cleanup EXIT

# 1) Integritas terhadap manifest lokal (bila berkas tercatat).
BASE="$(basename "$FILE")"
SUM="$(sha256sum "$FILE" | cut -d' ' -f1)"
EXPECTED=""
if [ -r "$MANIFEST" ]; then
  EXPECTED="$(awk -v b="$BASE" '{ n = split($2, p, "/"); if (p[n] == b) print $1 }' "$MANIFEST" | tail -n1)"
fi
if [ -n "$EXPECTED" ]; then
  [ "$EXPECTED" = "$SUM" ] \
    || die "SHA-256 tidak cocok dengan manifest: berkas berubah setelah diunggah. JANGAN dipulihkan."
  log "SHA-256 cocok dengan manifest"
else
  log "PERINGATAN: berkas tidak tercatat di manifest ($MANIFEST); integritas tidak dapat dibuktikan"
fi

# 2) Dekripsi -> dekompresi (aliran, tanpa berkas polos di disk).
case "$FILE" in
  *.age)
    [ -n "${AGE_IDENTITY:-}" ] && [ -r "$AGE_IDENTITY" ] || die "set AGE_IDENTITY=<berkas kunci privat age>"
    [ -n "$AGE_BIN" ] || die "age tidak ditemukan"
    decrypt() { "$AGE_BIN" --decrypt -i "$AGE_IDENTITY" "$FILE"; } ;;
  *.gpg) decrypt() { gpg --batch --quiet --decrypt "$FILE"; } ;;
  *.sql.zst) log "PERINGATAN: berkas TIDAK terenkripsi"; decrypt() { cat "$FILE"; } ;;
  *) die "ekstensi tidak dikenal: $FILE" ;;
esac
decrypt | zstd -tq || die "dekripsi/arsip zstd rusak"
log "dekripsi + arsip zstd valid"

# 3) Muat ke Postgres sementara tanpa jaringan.
docker run -d --name "$CT" --network none -e POSTGRES_HOST_AUTH_METHOD=trust \
  -e POSTGRES_DB=restore --security-opt no-new-privileges:true "$PG_IMAGE" >/dev/null
for _ in $(seq 1 60); do
  docker exec "$CT" pg_isready -q -U postgres -d restore 2>/dev/null && break
  sleep 2
done
docker exec "$CT" pg_isready -q -U postgres -d restore || die "Postgres sementara tidak siap"
# Opsi kolom non-standar "pg_attver" (server lama) ditolak Postgres biasa -> dilewati.
decrypt | zstd -dc | sed -E '/ALTER COLUMN .* SET \(pg_attver=[0-9]+\);$/d' \
  | docker exec -i "$CT" psql -X -q -v ON_ERROR_STOP=1 -U postgres -d restore >/dev/null \
  || die "dump gagal dimuat"
log "dump termuat. Jumlah baris tabel inti:"
docker exec "$CT" psql -X -At -U postgres -d restore -c "
  SELECT format('%-28s %s', c.relname,
         (xpath('/row/n/text()', query_to_xml(format('select count(*) as n from %I.%I',
          n.nspname, c.relname), false, true, '')))[1]::text)
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relname NOT LIKE 'corpus\_%'
  ORDER BY 1"
log "✅ Uji restore BERHASIL ($BASE). Produksi tidak diubah."
