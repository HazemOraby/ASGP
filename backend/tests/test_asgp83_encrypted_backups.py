"""ASGP-83: database backups are encrypted to the operator's public key.

The scripts run against a stub ``docker compose`` (no Docker needed); CI runs the real cycle
encrypted end to end in ``scripts/check_backup_restore.sh``.
"""

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
BACKUP = ROOT / "scripts" / "backup_db.sh"
RESTORE = ROOT / "scripts" / "restore_db.sh"
LOOP = ROOT / "ops" / "backup" / "backup-loop.sh"
SECRET = b"PGDMP fake dump: session alice intent 'send the Q3 salaries'"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
needs_age = pytest.mark.skipif(
    shutil.which("age") is None or shutil.which("age-keygen") is None, reason="needs age"
)

STUB = """#!/usr/bin/env bash
# Stub of `docker compose`: logs each call and fakes the containers.
echo "$*" >>"$STUB_LOG"
case "$*" in
  "exec -T postgres sh -c "*) cat "$STUB_DUMP" ;;
  "exec -T backend printenv ASGP_ENVIRONMENT") echo "${STUB_ENVIRONMENT:-development}" ;;
  "exec -T postgres pg_restore "*) cat >"$STUB_RESTORED" ;;
  "exec -T backend python -m app.ops verify-audit") echo "1 audited session(s), 0 problem(s)" ;;
  "stop backend"|"start backend") ;;
  *) echo "unexpected: $*" >&2; exit 2 ;;
esac
"""


def _executable(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    stub = _executable(tmp_path / "compose", STUB)
    dump = tmp_path / "plain.dump"
    dump.write_bytes(SECRET)
    environment = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "ASGP_COMPOSE": str(stub),
        "ASGP_BACKUP_DIR": str(tmp_path / "backups"),
        "STUB_LOG": str(tmp_path / "calls.log"),
        "STUB_DUMP": str(dump),
        "STUB_RESTORED": str(tmp_path / "restored.dump"),
    }
    return environment


def _keypair(tmp_path: Path, name: str = "backup") -> tuple[str, Path]:
    identity = tmp_path / f"{name}.key"
    subprocess.run(["age-keygen", "-o", str(identity)], check=True, capture_output=True)
    public = subprocess.run(
        ["age-keygen", "-y", str(identity)], check=True, capture_output=True, text=True
    ).stdout.strip()
    return public, identity


def _run(script: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(script), *args], env=env, capture_output=True, text=True, timeout=60
    )


def _backups(env: dict[str, str]) -> list[Path]:
    folder = Path(env["ASGP_BACKUP_DIR"])
    return sorted(folder.iterdir()) if folder.exists() else []


@needs_age
def test_backup_is_encrypted_and_restores_with_the_private_key(
    tmp_path: Path, env: dict[str, str]
) -> None:
    public, identity = _keypair(tmp_path)
    backup = _run(BACKUP, {**env, "ASGP_BACKUP_AGE_RECIPIENT": public})
    assert backup.returncode == 0, backup.stderr
    [written] = _backups(env)
    assert written.name.endswith(".dump.age")
    data = written.read_bytes()
    assert data.startswith(b"age-encryption.org/v1")
    assert b"PGDMP" not in data and b"salaries" not in data  # nothing readable on this host

    restore = _run(RESTORE, {**env, "ASGP_BACKUP_AGE_IDENTITY": str(identity)}, str(written))
    assert restore.returncode == 0, restore.stderr
    assert Path(env["STUB_RESTORED"]).read_bytes() == SECRET
    calls = Path(env["STUB_LOG"]).read_text().splitlines()
    assert calls[-4:] == [
        "stop backend",
        calls[-3],
        "start backend",
        "exec -T backend python -m app.ops verify-audit",
    ]
    assert calls[-3].startswith("exec -T postgres pg_restore ")


@needs_age
def test_a_wrong_key_stops_before_the_backend_is_touched(
    tmp_path: Path, env: dict[str, str]
) -> None:
    public, _ = _keypair(tmp_path, "right")
    _, wrong = _keypair(tmp_path, "wrong")
    assert _run(BACKUP, {**env, "ASGP_BACKUP_AGE_RECIPIENT": public}).returncode == 0
    [written] = _backups(env)
    Path(env["STUB_LOG"]).write_text("")

    restore = _run(RESTORE, {**env, "ASGP_BACKUP_AGE_IDENTITY": str(wrong)}, str(written))
    assert restore.returncode != 0
    assert "nothing was changed" in restore.stderr
    assert Path(env["STUB_LOG"]).read_text() == ""  # backend never stopped
    assert not Path(env["STUB_RESTORED"]).exists()


@needs_age
def test_restore_of_an_encrypted_backup_needs_the_identity(
    tmp_path: Path, env: dict[str, str]
) -> None:
    public, _ = _keypair(tmp_path)
    _run(BACKUP, {**env, "ASGP_BACKUP_AGE_RECIPIENT": public})
    [written] = _backups(env)
    restore = _run(RESTORE, env, str(written))
    assert restore.returncode != 0
    assert "ASGP_BACKUP_AGE_IDENTITY" in restore.stderr


def test_production_refuses_an_unencrypted_backup(env: dict[str, str]) -> None:
    from_container = _run(BACKUP, {**env, "STUB_ENVIRONMENT": "production"})
    from_host = _run(BACKUP, {**env, "ASGP_ENVIRONMENT": "production"})
    for result in (from_container, from_host):
        assert result.returncode != 0
        assert "refusing to write an unencrypted backup in production" in result.stderr
    assert _backups(env) == []


def test_development_without_a_key_warns_and_writes_a_plain_dump(env: dict[str, str]) -> None:
    result = _run(BACKUP, env)
    assert result.returncode == 0, result.stderr
    assert "UNENCRYPTED" in result.stderr
    [written] = _backups(env)
    assert written.name.endswith(".dump") and written.read_bytes() == SECRET
    restore = _run(RESTORE, env, str(written))
    assert restore.returncode == 0, restore.stderr
    assert Path(env["STUB_RESTORED"]).read_bytes() == SECRET


def test_a_private_key_given_as_recipient_is_refused(tmp_path: Path, env: dict[str, str]) -> None:
    secret = "AGE-SECRET-KEY-1QQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQ"
    inline = _run(BACKUP, {**env, "ASGP_BACKUP_AGE_RECIPIENT": secret})
    recipients = tmp_path / "recipients.txt"
    recipients.write_text(f"# key\n{secret}\n")
    from_file = _run(BACKUP, {**env, "ASGP_BACKUP_AGE_RECIPIENTS_FILE": str(recipients)})
    for result in (inline, from_file):
        assert result.returncode != 0
        assert "private key" in result.stderr
    assert _backups(env) == []


def test_retention_counts_encrypted_and_plain_backups(env: dict[str, str]) -> None:
    folder = Path(env["ASGP_BACKUP_DIR"])
    folder.mkdir()
    for day in range(1, 5):
        (folder / f"asgp-2026110{day}T020000Z.dump").write_bytes(b"x")
        (folder / f"asgp-2026110{day}T030000Z.dump.age").write_bytes(b"x")
    (folder / "notes.txt").write_text("not a backup")
    result = _run(BACKUP, {**env, "ASGP_BACKUP_KEEP": "3"})
    assert result.returncode == 0, result.stderr
    names = [path.name for path in _backups(env)]
    assert "notes.txt" in names
    kept = [name for name in names if name.startswith("asgp-")]
    assert len(kept) == 3
    assert kept[:2] == ["asgp-20261104T020000Z.dump", "asgp-20261104T030000Z.dump.age"]


# The `backup` service of compose.yaml (ops/backup/backup-loop.sh), with stub pg_dump/pg_restore.

PG_STUBS = {
    "pg_dump": '#!/bin/sh\nwhile [ "$1" != "-f" ]; do shift; done; cat "$STUB_DUMP" >"$2"\n',
    "pg_restore": "#!/bin/sh\nexit 0\n",
}


def _loop_env(tmp_path: Path, env: dict[str, str]) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, text in PG_STUBS.items():
        _executable(bin_dir / name, text)
    return {
        **env,
        "PATH": f"{bin_dir}{os.pathsep}{env['PATH']}",
        "ASGP_BACKUP_ONCE": "1",
        "TMPDIR": str(tmp_path),
    }


@needs_age
def test_compose_backup_service_encrypts(tmp_path: Path, env: dict[str, str]) -> None:
    public, identity = _keypair(tmp_path)
    loop_env = {**_loop_env(tmp_path, env), "ASGP_BACKUP_AGE_RECIPIENT": public}
    Path(env["ASGP_BACKUP_DIR"]).mkdir()
    result = subprocess.run(["sh", str(LOOP)], env=loop_env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    [written] = _backups(env)
    assert written.name.endswith(".dump.age") and b"PGDMP" not in written.read_bytes()
    plain = subprocess.run(
        ["age", "-d", "-i", str(identity), str(written)], check=True, capture_output=True
    ).stdout
    assert plain == SECRET
    assert not [p for p in tmp_path.iterdir() if p.name.startswith("tmp.")]  # temp dump removed


def test_compose_backup_service_refuses_production_without_a_key(
    tmp_path: Path, env: dict[str, str]
) -> None:
    loop_env = {**_loop_env(tmp_path, env), "ASGP_ENVIRONMENT": "production"}
    result = subprocess.run(["sh", str(LOOP)], env=loop_env, capture_output=True, text=True)
    assert result.returncode != 0
    assert "Refusing to write unencrypted backups in production" in result.stderr
    assert _backups(env) == []
