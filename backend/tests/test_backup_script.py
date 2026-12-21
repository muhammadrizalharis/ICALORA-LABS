"""Uji skrip backup terenkripsi (#20/#33) dengan docker/rclone tiruan dan GPG sungguhan.

Tidak menyentuh Docker, Drive, atau DB asli: `docker` & `rclone` diganti stub di PATH yang
mencatat argumen dan memetakan remote ke folder lokal. Kunci GPG dibuat di keyring sementara.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = REPO / "scripts"

pytestmark = pytest.mark.skipif(
    not all(shutil.which(b) for b in ("bash", "gpg", "gpgconf", "zstd", "python3", "numfmt")),
    reason="butuh bash, gpg, zstd, python3, numfmt",
)

DOCKER_STUB = """#!/usr/bin/env bash
echo "$*" >> "$STUB_LOG"
case "$1" in
  run)
    if [[ "$*" == *" pg_dump "* ]]; then
      printf -- '-- dump palsu %s\\nCREATE TABLE users (id int);\\n' "$*"; exit 0
    fi
    echo "ctr"; exit 0 ;;
  exec)
    if [[ "$*" == *"pg_isready"* ]]; then exit 0; fi
    if [[ "$*" == *" -i "* ]]; then cat > "$STUB_DIR/restored.sql"; exit 0; fi
    echo "users                        1"; exit 0 ;;
  rm) exit 0 ;;
esac
"""

RCLONE_STUB = '''#!/usr/bin/env python3
import fnmatch, os, shutil, sys
root = os.environ["STUB_DRIVE"]
def loc(remote):
    assert remote.startswith("gdrive:"), remote
    return os.path.join(root, remote.split(":", 1)[1])
args = sys.argv[1:]
cmd, rest = args[0], args[1:]
pos = [a for a in rest if not a.startswith("--")]
inc = [rest[i + 1] for i, a in enumerate(rest) if a == "--include"]
fmt = next((rest[i + 1] for i, a in enumerate(rest) if a == "--format"), "p")
with open(os.environ["STUB_LOG"], "a") as log:
    log.write("rclone " + " ".join(args) + "\\n")
if cmd == "rcat":
    dst = loc(pos[0]); os.makedirs(os.path.dirname(dst), exist_ok=True)
    with open(dst, "wb") as f:
        shutil.copyfileobj(sys.stdin.buffer, f)
elif cmd == "moveto":
    os.replace(loc(pos[0]), loc(pos[1]))
elif cmd == "copyto":
    shutil.copyfile(loc(pos[0]), pos[1])
elif cmd == "lsf":
    d = loc(pos[0])
    names = sorted(os.listdir(d)) if os.path.isdir(d) else []
    for n in names:
        if inc and not any(fnmatch.fnmatch(n, p) for p in inc):
            continue
        size = os.path.getsize(os.path.join(d, n))
        print(str(size) if fmt == "s" else n)
elif cmd == "delete":
    d = loc(pos[0])
    for n in os.listdir(d) if os.path.isdir(d) else []:
        if any(fnmatch.fnmatch(n, p) for p in inc):
            os.remove(os.path.join(d, n))
elif cmd == "deletefile":
    os.remove(loc(pos[0]))
else:
    sys.exit("perintah rclone tak dikenal: " + cmd)
'''


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    (root / "backend").mkdir()
    for name in ("backup_to_drive.sh", "restore_test.sh"):
        shutil.copy(SCRIPTS / name, root / "scripts" / name)
    (root / "backend" / ".env").write_text(textwrap.dedent("""\
        POSTGRES_HOST=127.0.0.1
        POSTGRES_PORT=54432
        POSTGRES_USER=icalora_app
        POSTGRES_PASSWORD=sandi-uji
        POSTGRES_DB=icalora
        """))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text(DOCKER_STUB)
    (bin_dir / "rclone").write_text(RCLONE_STUB)
    (bin_dir / "systemctl").write_text("#!/bin/sh\nexit 3\n")
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    gnupg = tmp_path / "gnupg"
    gnupg.mkdir(mode=0o700)
    home = tmp_path / "home"
    home.mkdir()
    e = {
        **os.environ,
        "HOME": str(home),
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "GNUPGHOME": str(gnupg),
        "RCLONE": str(bin_dir / "rclone"),
        "STUB_DRIVE": str(tmp_path / "drive"),
        "STUB_LOG": str(tmp_path / "stub.log"),
        "STUB_DIR": str(tmp_path),
        "LOCAL_DIR": str(tmp_path / "local"),
        "WAIT_MAX_MIN": "0",
        "KEEP": "3",
    }
    for k in ("BACKUP_AGE_RECIPIENT", "BACKUP_AGE_RECIPIENTS_FILE", "BACKUP_GPG_RECIPIENT"):
        e.pop(k, None)
    yield {"root": root, "tmp": tmp_path, "env": e}
    subprocess.run(["gpgconf", "--kill", "gpg-agent"], env=e, check=False)


def _gpg_key(env) -> str:
    e = env["env"]
    subprocess.run(
        ["gpg", "--batch", "--passphrase", "", "--quick-gen-key", "Uji Backup <uji@contoh.invalid>",
         "default", "default", "never"],
        env=e, check=True, capture_output=True,
    )
    out = subprocess.run(["gpg", "--batch", "--with-colons", "--list-keys"], env=e, check=True,
                         capture_output=True, text=True).stdout
    return re.search(r"^fpr:+([0-9A-F]{40}):", out, re.M).group(1)


def _run(env, *args, extra=None):
    e = {**env["env"], **(extra or {})}
    return subprocess.run(["bash", str(env["root"] / "scripts" / args[0]), *args[1:]], env=e,
                          capture_output=True, text=True, timeout=120)


def test_refuses_to_run_without_encryption(env):
    r = _run(env, "backup_to_drive.sh")
    assert r.returncode == 1
    assert "enkripsi belum dikonfigurasi" in r.stdout + r.stderr
    assert not Path(env["env"]["STUB_LOG"]).exists()  # tidak ada dump/unggah sama sekali


def test_refuses_invalid_age_recipient(env):
    r = _run(env, "backup_to_drive.sh", extra={"BACKUP_AGE_RECIPIENT": "bukan-kunci",
                                               "AGE_BIN": "/bin/cat"})
    assert r.returncode == 1 and "bukan kunci publik age" in r.stdout + r.stderr
    assert not Path(env["env"]["STUB_LOG"]).exists()


def test_encrypted_backup_manifest_rotation_and_restore(env):
    fpr = _gpg_key(env)
    drive = env["tmp"] / "drive" / "ICALORA-LABS-Backups"
    (drive / "db").mkdir(parents=True)
    for day in ("01", "02", "03", "04"):
        (drive / "db" / f"icalora_202612{day}T040000Z.sql.zst.gpg").write_bytes(b"x" * 10)
    (drive / "db" / "icalora_20261201T040000Z.sql.zst").write_bytes(b"polos-lama")
    extra = {"BACKUP_GPG_RECIPIENT": fpr}
    r = _run(env, "backup_to_drive.sh", extra=extra)
    assert r.returncode == 0, r.stdout + r.stderr
    log = r.stdout
    stub = Path(env["env"]["STUB_LOG"]).read_text()
    assert "run --rm --network host" in stub and "pg_dump -h 127.0.0.1 -p 54432" in stub
    assert "sandi-uji" not in stub  # sandi tidak lewat argumen
    ts = re.search(r"selesai (\d{8}T\d{6}Z)$", log.strip()).group(1)
    # Format log yang dibaca skrip migrasi operator tetap cocok.
    assert re.search(rf"dump penuh -> [^ ]*/db/icalora_{ts}\.sql\.zst", log)
    assert "unggah selesai:" in log
    full = drive / "db" / f"icalora_{ts}.sql.zst.gpg"
    core = drive / "db-core" / f"icalora-core_{ts}.sql.zst.gpg"
    assert full.exists() and core.exists()
    assert b"CREATE TABLE" not in full.read_bytes()  # terenkripsi
    plain = subprocess.run(["gpg", "--batch", "--quiet", "--decrypt", str(full)],
                           env=env["env"], capture_output=True, check=True).stdout
    assert b"CREATE TABLE users" in subprocess.run(["zstd", "-dc"], input=plain,
                                                   capture_output=True, check=True).stdout
    manifest = (env["tmp"] / "local" / "remote-manifest.sha256").read_text()
    for path, rel in ((full, f"db/{full.name}"), (core, f"db-core/{core.name}")):
        assert f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {rel}" in manifest
    local_core = env["tmp"] / "local" / f"icalora-core_{ts}.sql.zst"
    assert local_core.exists() and oct(local_core.stat().st_mode & 0o777) == "0o600"
    # Rotasi KEEP=3: hanya 3 berkas terenkripsi terbaru; berkas polos lama tidak disentuh.
    remaining = sorted(p.name for p in (drive / "db").iterdir())
    assert f"icalora_{ts}.sql.zst.gpg" in remaining
    assert "icalora_20261201T040000Z.sql.zst.gpg" not in remaining
    assert "icalora_20261201T040000Z.sql.zst" in remaining
    assert len([n for n in remaining if n.endswith(".gpg")]) == 3

    # Uji restore: cocok manifest -> dimuat; berkas diubah -> ditolak.
    r2 = _run(env, "restore_test.sh", str(core), extra={"LOCAL_DIR": str(env["tmp"] / "local")})
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert "SHA-256 cocok" in r2.stdout and "--network none" in Path(
        env["env"]["STUB_LOG"]).read_text()
    assert b"CREATE TABLE users" in (env["tmp"] / "restored.sql").read_bytes()
    with core.open("ab") as f:
        f.write(b"\0")
    r3 = _run(env, "restore_test.sh", str(core))
    assert r3.returncode == 1 and "tidak cocok dengan manifest" in r3.stdout + r3.stderr


def test_size_drop_skips_rotation(env):
    fpr = _gpg_key(env)
    drive = env["tmp"] / "drive" / "ICALORA-LABS-Backups" / "db"
    drive.mkdir(parents=True)
    for day in ("01", "02", "03", "04"):
        (drive / f"icalora_202612{day}T040000Z.sql.zst.gpg").write_bytes(b"x" * 5_000_000)
    r = _run(env, "backup_to_drive.sh", extra={"BACKUP_GPG_RECIPIENT": fpr})
    assert r.returncode == 3, r.stdout + r.stderr  # alarm (systemd/ICP menandai gagal)
    assert "rotasi" in r.stdout and "dilewati" in r.stdout
    assert "selesai-dengan-peringatan" in r.stdout and not re.search(r"\] selesai \d", r.stdout)
    assert len(list(drive.iterdir())) == 5  # tidak ada yang dihapus


def test_future_dated_names_block_rotation(env):
    fpr = _gpg_key(env)
    drive = env["tmp"] / "drive" / "ICALORA-LABS-Backups" / "db"
    drive.mkdir(parents=True)
    for day in ("01", "02", "03", "04"):
        (drive / f"icalora_202612{day}T040000Z.sql.zst.gpg").write_bytes(b"x" * 10)
    future = drive / "icalora_29991231T000000Z.sql.zst.gpg"
    future.write_bytes(b"x" * 10)
    r = _run(env, "backup_to_drive.sh", extra={"BACKUP_GPG_RECIPIENT": fpr})
    assert r.returncode == 3, r.stdout + r.stderr
    assert "bertanggal masa depan" in r.stdout
    assert future.exists() and len(list(drive.iterdir())) == 6  # tidak ada yang dihapus
