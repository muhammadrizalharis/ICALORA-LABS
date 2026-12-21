#!/usr/bin/env bash
# Backup ICALORA-LABS ke Google Drive (remote rclone), TERENKRIPSI di sisi klien.
#
# 1. PENUH : pg_dump | zstd | age/gpg | rclone rcat -> $REMOTE/db/icalora_<TS>.sql.zst.age
#            Dialirkan langsung ke Drive — TIDAK ada file di disk server.
# 2. INTI  : semua tabel kecuali ISI korpus (corpus_* tetap ada skemanya) ->
#            ~/backups/icalora-core/icalora-core_<TS>.sql.zst (lokal, polos, berkas 600 di
#            folder 700; dipakai uji restore panel ICP) bila < MAX_LOCAL_MB, dan salinan
#            TERENKRIPSI ke $REMOTE/db-core/.
#
# Enkripsi WAJIB (gagal-tertutup): tanpa kunci publik penerima yang valid, skrip berhenti
# SEBELUM dump/unggah apa pun. Kunci privat disimpan offline (tidak di server, tidak di Drive).
#   BACKUP_AGE_RECIPIENT        kunci publik age "age1..." (beberapa: pisahkan koma/spasi)
#   BACKUP_AGE_RECIPIENTS_FILE  berkas kunci publik age (satu per baris; boleh "ssh-ed25519 ...")
#   BACKUP_GPG_RECIPIENT        fingerprint kunci publik GPG (40 heksadesimal, sudah di-import)
# Dibaca dari environment (mis. unit systemd) atau dari backend/.env.
#
# Integritas: SHA-256 setiap berkas terenkripsi dicatat di manifest LOKAL
# ($LOCAL_DIR/remote-manifest.sha256, bukan di Drive) dan diperiksa scripts/restore_test.sh.
#
# Rotasi (REMOTE_RETENTION=1, bawaan): setelah unggah sukses, berkas terenkripsi lama di luar
# KEEP terbaru dihapus permanen. Pengaman: rotasi DILEWATI (exit 3 = alarm di panel/systemd)
# bila ukuran dump baru < MIN_SIZE_PERCENT % dump sebelumnya, atau ada nama berkas bertanggal
# masa depan. REMOTE_RETENTION=0 bila retensi dijalankan dari mesin lain (lihat
# docs/14-backup-restore.md). Berkas lama TANPA enkripsi tidak pernah disentuh rotasi ini.
#
# DB: pg_dump berjalan di container image Postgres yang sama dengan server
# (PG_IMAGE) dengan --network host, sehingga POSTGRES_HOST=127.0.0.1 (container DB lokal)
# maupun alamat DB lain tetap terjangkau.
#
# Ramah server bersama:
# - kompresi 2 thread, nice 19, ionice idle (unit systemd juga CPUQuota=200%);
# - menunggu backup proyek lain (rclone/restic/unit backup) selesai dulu agar
#   tidak berebut jaringan, lalu unggah dengan --bwlimit.
#
# Hanya menyentuh folder milik ICALORA. TIDAK PERNAH menyentuh folder proyek lain.
set -euo pipefail
umask 077

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$ROOT/backend/.env"
RCLONE="${RCLONE:-$HOME/bin/rclone}"
REMOTE="${BACKUP_REMOTE:-gdrive:ICALORA-LABS-Backups}"
PG_IMAGE="${PG_IMAGE:-pgvector/pgvector:0.8.7-pg16-bookworm}"
KEEP="${KEEP:-7}"
KEEP_LOCAL="${KEEP_LOCAL:-7}"
LOCAL_DIR="${LOCAL_DIR:-$HOME/backups/icalora-core}"
MAX_LOCAL_MB="${MAX_LOCAL_MB:-2048}"
ZSTD_THREADS="${ZSTD_THREADS:-2}"
ZSTD_LEVEL="${ZSTD_LEVEL:-3}"
BWLIMIT="${BWLIMIT:-30M}"
WAIT_MAX_MIN="${WAIT_MAX_MIN:-240}"
REMOTE_RETENTION="${REMOTE_RETENTION:-1}"
MIN_SIZE_PERCENT="${MIN_SIZE_PERCENT:-50}"
OTHER_UNITS="computehub-backup axon-backup codeunical-backup"
MANIFEST="$LOCAL_DIR/remote-manifest.sha256"
WORK="$LOCAL_DIR/.work"
ANOMALY=0

log() { echo "[backup $(date '+%F %T')] $*"; }
die() { log "GAGAL: $*" >&2; exit 1; }

[ -f "$ENV_FILE" ] || die ".env tidak ditemukan: $ENV_FILE"
env_get() { grep -m1 -E "^$1=" "$ENV_FILE" | cut -d= -f2- | tr -d '\r' || true; }
PGUSER="$(env_get POSTGRES_USER)"
PGDB="$(env_get POSTGRES_DB)"
PGPASS="$(env_get POSTGRES_PASSWORD)"
PGHOST="$(env_get POSTGRES_HOST)"
PGPORT="$(env_get POSTGRES_PORT)"
PGPORT="${PGPORT:-5432}"
[ -n "$PGUSER" ] && [ -n "$PGDB" ] && [ -n "$PGHOST" ] || die "POSTGRES_USER/DB/HOST kosong di $ENV_FILE"
TS="$(date -u +%Y%m%dT%H%M%SZ)"

# ---- Enkripsi (gagal-tertutup) ----
AGE_RECIPIENT="${BACKUP_AGE_RECIPIENT:-$(env_get BACKUP_AGE_RECIPIENT)}"
AGE_RECIPIENTS_FILE="${BACKUP_AGE_RECIPIENTS_FILE:-$(env_get BACKUP_AGE_RECIPIENTS_FILE)}"
GPG_RECIPIENT="${BACKUP_GPG_RECIPIENT:-$(env_get BACKUP_GPG_RECIPIENT)}"
AGE_BIN="${AGE_BIN:-$(command -v age || true)}"
[ -n "$AGE_BIN" ] || { [ -x "$HOME/bin/age" ] && AGE_BIN="$HOME/bin/age"; } || true

ENC_CMD=()
ENC_EXT=""
if [ -n "$AGE_RECIPIENT" ] || [ -n "$AGE_RECIPIENTS_FILE" ]; then
  [ -n "$AGE_BIN" ] && [ -x "$AGE_BIN" ] \
    || die "age tidak ditemukan (pasang 'age' atau set AGE_BIN); backup dibatalkan tanpa dump/unggah."
  ENC_CMD=("$AGE_BIN" --encrypt)
  IFS=', ' read -r -a _recips <<< "$AGE_RECIPIENT"
  for r in "${_recips[@]}"; do
    [ -n "$r" ] || continue
    [[ "$r" =~ ^age1[0-9a-z]+$ ]] || die "BACKUP_AGE_RECIPIENT bukan kunci publik age (age1...)."
    ENC_CMD+=(-r "$r")
  done
  if [ -n "$AGE_RECIPIENTS_FILE" ]; then
    [ -r "$AGE_RECIPIENTS_FILE" ] || die "BACKUP_AGE_RECIPIENTS_FILE tidak terbaca: $AGE_RECIPIENTS_FILE"
    ENC_CMD+=(-R "$AGE_RECIPIENTS_FILE")
  fi
  ENC_EXT=".age"
elif [ -n "$GPG_RECIPIENT" ]; then
  [[ "$GPG_RECIPIENT" =~ ^[0-9A-Fa-f]{40}$ ]] \
    || die "BACKUP_GPG_RECIPIENT harus fingerprint lengkap 40 heksadesimal."
  command -v gpg >/dev/null || die "gpg tidak ditemukan; backup dibatalkan tanpa dump/unggah."
  ENC_CMD=(gpg --batch --yes --quiet --trust-model always --compress-algo none
           --encrypt --recipient "$GPG_RECIPIENT" --output -)
  ENC_EXT=".gpg"
else
  die "enkripsi belum dikonfigurasi (BACKUP_AGE_RECIPIENT / BACKUP_AGE_RECIPIENTS_FILE / BACKUP_GPG_RECIPIENT); tidak ada yang di-dump atau diunggah."
fi
encrypt() { "${ENC_CMD[@]}"; }
# Kunci publik salah = berhenti di sini, sebelum ada dump atau unggahan.
printf 'uji-enkripsi' | encrypt >/dev/null 2>&1 || die "uji enkripsi gagal (kunci publik tidak valid?)."
log "enkripsi: ${ENC_CMD[0]##*/} ($ENC_EXT)"

mkdir -p "$LOCAL_DIR" "$WORK"
chmod 700 "$LOCAL_DIR" "$WORK"

others_busy() {
  pgrep -u "$USER" -x rclone >/dev/null && return 0
  pgrep -u "$USER" -x restic >/dev/null && return 0
  # shellcheck disable=SC2086
  systemctl --user is-active --quiet $OTHER_UNITS 2>/dev/null && return 0
  return 1
}

waited=0
while others_busy && [ "$waited" -lt "$WAIT_MAX_MIN" ]; do
  [ "$waited" -eq 0 ] && log "backup lain sedang berjalan; menunggu …"
  sleep 60
  waited=$((waited + 1))
done
[ "$waited" -gt 0 ] && log "menunggu $waited menit"

dump() {  # $@ = opsi pg_dump tambahan
  # --network host: pg_dump di container memakai jaringan host, jadi POSTGRES_HOST=127.0.0.1
  # (DB lokal di loopback) maupun alamat lain tetap terjangkau.
  # --log-driver none: stdout sudah di-pipe ke zstd; tanpa ini Docker json-file
  # menyalin seluruh dump mentah (~ratusan GB) ke /var/lib/docker sampai container exit.
  # Sandi lewat env: `-e PGPASSWORD` tanpa nilai menyalin nilainya dari env docker CLI -> tidak muncul di argv (`ps`).
  PGPASSWORD="$PGPASS" docker run --rm --network host --log-driver none \
    --cap-drop ALL --security-opt no-new-privileges:true --user postgres \
    -e PGPASSWORD "$PG_IMAGE" \
    pg_dump -h "$PGHOST" -p "$PGPORT" -U "$PGUSER" -d "$PGDB" \
    --no-owner --no-privileges "$@"
}
compress() { nice -n 19 ionice -c3 zstd -q -T"$ZSTD_THREADS" -"$ZSTD_LEVEL"; }
upload() {  # stdin -> $1/$2 (nama .partial dulu, diganti setelah sukses)
  "$RCLONE" rcat "$1/.partial-$2" --bwlimit "$BWLIMIT" --drive-chunk-size 64M
  "$RCLONE" moveto "$1/.partial-$2" "$1/$2"
}
hash_through() {  # stdin -> stdout tanpa diubah; SHA-256 seluruh aliran ditulis ke $1
  python3 -c 'import hashlib, sys
h = hashlib.sha256()
src, dst = sys.stdin.buffer, sys.stdout.buffer
while True:
    chunk = src.read(1 << 20)
    if not chunk:
        break
    h.update(chunk)
    dst.write(chunk)
dst.flush()
with open(sys.argv[1], "w") as f:
    f.write(h.hexdigest())' "$1"
}
encrypt_upload() {  # stdin (polos) -> enkripsi -> $1/$2; SHA-256 ciphertext dicatat di manifest
  local dir=$1 name=$2 sum
  rm -f "$WORK/sha-$name"
  encrypt | hash_through "$WORK/sha-$name" | upload "$dir" "$name"
  sum="$(cat "$WORK/sha-$name")"
  rm -f "$WORK/sha-$name"
  [ ${#sum} -eq 64 ] || die "SHA-256 $name tidak terhitung"
  printf '%s  %s\n' "$sum" "${dir#"$REMOTE"/}/$name" >> "$MANIFEST"
}
remote_size() { "$RCLONE" lsf "$1" --include "$2" --format s 2>/dev/null | head -n1; }
past_backups() {  # $1=folder $2=prefix: berkas terenkripsi bernama wajar, TS <= sekarang, terbaru dulu
  local f ts
  "$RCLONE" lsf "$1" --include "$2_*.sql.zst$ENC_EXT" | sort -r | while IFS= read -r f; do
    ts="${f#"$2"_}"; ts="${ts%%.*}"
    [[ "$ts" =~ ^[0-9]{8}T[0-9]{6}Z$ ]] && ! [[ "$ts" > "$TS" ]] && printf '%s\n' "$f"
  done
  return 0
}
check_size() {  # $1=folder $2=prefix $3=berkas baru: alarm bila turun drastis dari sebelumnya
  local new prev prev_name
  new="$(remote_size "$1" "$3")"
  [ -n "$new" ] || { log "PERINGATAN: $1/$3 tidak terlihat di Drive setelah unggah"; ANOMALY=1; return 1; }
  prev_name="$(past_backups "$1" "$2" | grep -vxF "$3" | head -n1 || true)"
  [ -n "$prev_name" ] || return 0
  prev="$(remote_size "$1" "$prev_name")"
  if [ -n "$prev" ] && [ "$prev" -gt 0 ] && [ $((new * 100)) -lt $((prev * MIN_SIZE_PERCENT)) ]; then
    log "PERINGATAN: $3 = $new B, < ${MIN_SIZE_PERCENT}% dari $prev_name ($prev B); rotasi $1 dilewati"
    ANOMALY=1
    return 1
  fi
  return 0
}
rotate_remote() {  # $1=folder $2=prefix: simpan KEEP terbaru (berkas terenkripsi saja)
  [ "$REMOTE_RETENTION" = "1" ] || { log "  retensi Drive dimatikan (REMOTE_RETENTION=$REMOTE_RETENTION)"; return 0; }
  "$RCLONE" delete "$1" --include ".partial-*" --drive-use-trash=false 2>/dev/null || true
  local all f ts suspicious=0
  mapfile -t all < <("$RCLONE" lsf "$1" --include "$2_*.sql.zst$ENC_EXT" | sort -r)
  local -a valid=()
  for f in "${all[@]}"; do
    [ -n "$f" ] || continue
    ts="${f#"$2"_}"; ts="${ts%%.*}"
    if [[ ! "$ts" =~ ^[0-9]{8}T[0-9]{6}Z$ ]] || [[ "$ts" > "$TS" ]]; then
      log "PERINGATAN: nama berkas tak wajar/bertanggal masa depan di $1: $f"
      suspicious=1
      continue
    fi
    valid+=("$f")
  done
  if [ "$suspicious" -ne 0 ]; then
    # Berkas asing bisa berarti folder diutak-atik: jangan hapus apa pun sampai diperiksa.
    log "PERINGATAN: rotasi $1 dilewati seluruhnya"
    ANOMALY=1
    return 0
  fi
  for f in "${valid[@]:$KEEP}"; do
    log "  hapus lama: $1/$f"
    "$RCLONE" deletefile "$1/$f" --drive-use-trash=false
  done
}

# 1) Inti (kecil): lokal (polos, 600) + Drive (terenkripsi)
CORE="icalora-core_${TS}.sql.zst"
log "dump inti (tanpa isi corpus_*) -> $LOCAL_DIR/$CORE"
dump --exclude-table-data='corpus_*' | compress > "$LOCAL_DIR/.partial-$CORE"
mv "$LOCAL_DIR/.partial-$CORE" "$LOCAL_DIR/$CORE"
size_mb=$(( $(stat -c %s "$LOCAL_DIR/$CORE") / 1048576 ))
encrypt_upload "$REMOTE/db-core" "$CORE$ENC_EXT" < "$LOCAL_DIR/$CORE"
if [ "$size_mb" -gt "$MAX_LOCAL_MB" ]; then
  log "inti ${size_mb} MB > ${MAX_LOCAL_MB} MB: tidak disimpan di server (hanya Drive)"
  rm -f "$LOCAL_DIR/$CORE"
fi
rm -f "$LOCAL_DIR"/.partial-*
mapfile -t old_local < <(ls -1 "$LOCAL_DIR"/icalora-core_*.sql.zst 2>/dev/null | sort -r | tail -n +"$((KEEP_LOCAL + 1))")
for f in "${old_local[@]}"; do [ -n "$f" ] && rm -f "$f"; done
if check_size "$REMOTE/db-core" icalora-core "$CORE$ENC_EXT"; then
  rotate_remote "$REMOTE/db-core" icalora-core
fi
log "inti selesai (${size_mb} MB)"

# 2) Penuh: dialirkan langsung ke Drive (tanpa disk lokal), terenkripsi
FULL="icalora_${TS}.sql.zst$ENC_EXT"
log "dump penuh -> $REMOTE/db/$FULL (streaming, bwlimit $BWLIMIT)"
dump | compress | encrypt_upload "$REMOTE/db" "$FULL"
log "unggah selesai: $("$RCLONE" lsf "$REMOTE/db/" --include "$FULL" --format s | numfmt --to=iec)B"
if check_size "$REMOTE/db" icalora "$FULL"; then
  rotate_remote "$REMOTE/db" icalora
fi

if [ "$ANOMALY" -ne 0 ]; then
  log "selesai-dengan-peringatan $TS: periksa log di atas (rotasi sebagian dilewati)"
  exit 3
fi
log "selesai $TS"
