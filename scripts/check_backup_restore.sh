#!/usr/bin/env bash
# CI check (ASGP-66, ASGP-83): back up a running Compose stack that has audit events, encrypted
# to a fresh age key, destroy the database, start an empty one, restore the encrypted dump with
# the private key and verify every audit chain.
# Usage: scripts/check_backup_restore.sh   (compose.yaml stack up, with audited sessions; needs age)
set -euo pipefail

COMPOSE=${ASGP_COMPOSE:-docker compose}
export ASGP_BACKUP_DIR=${ASGP_BACKUP_DIR:-$(mktemp -d)}
keys=$(mktemp -d)
trap 'rm -rf "$keys"' EXIT
age-keygen -o "$keys/backup.key" 2>/dev/null
ASGP_BACKUP_AGE_RECIPIENT=$(age-keygen -y "$keys/backup.key")
export ASGP_BACKUP_AGE_RECIPIENT
export ASGP_BACKUP_AGE_IDENTITY="$keys/backup.key"

before=$($COMPOSE exec -T backend python -m app.ops verify-audit | tail -1)
echo "Before: $before"
[[ $before =~ ^([1-9][0-9]*)\ audited\ session\(s\),\ 0\ problem\(s\)$ ]] \
  || { echo "FAIL: expected audited sessions and no problems" >&2; exit 1; }

scripts/backup_db.sh
dump=$(ls -1 "$ASGP_BACKUP_DIR"/asgp-*.dump.age | sort | tail -1)
# Only ciphertext reached this host: no pg_dump header, no plain dump next to it.
[[ $(head -c 21 "$dump") == "age-encryption.org/v1" ]] || { echo "FAIL: backup is not age-encrypted" >&2; exit 1; }
! grep -q PGDMP "$dump" || { echo "FAIL: plain dump bytes in the backup" >&2; exit 1; }
[[ -z $(ls -1 "$ASGP_BACKUP_DIR" | grep -v '\.dump\.age$') ]] || { echo "FAIL: unencrypted file in the backup folder" >&2; exit 1; }

$COMPOSE down --volumes
$COMPOSE up --detach --wait
empty=$($COMPOSE exec -T backend python -m app.ops verify-audit | tail -1)
[[ $empty == "0 audited session(s), 0 problem(s)" ]] || { echo "FAIL: not empty: $empty" >&2; exit 1; }

scripts/restore_db.sh "$dump"
for _ in $(seq 1 30); do
  $COMPOSE exec -T backend python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health')" 2>/dev/null && break
  sleep 2
done
after=$($COMPOSE exec -T backend python -m app.ops verify-audit | tail -1)
echo "After restore: $after"
[[ $after == "$before" ]] || { echo "FAIL: restored database differs: $after" >&2; exit 1; }
# The `backup` service (profile ops) encrypts too: one run of its loop, then decrypt and list it.
mkdir -p backups
before_files=$(ls -1 backups)
$COMPOSE --profile ops build backup
$COMPOSE --profile ops run --rm -e ASGP_BACKUP_ONCE=1 -e ASGP_BACKUP_AGE_RECIPIENT="$ASGP_BACKUP_AGE_RECIPIENT" backup
service_dump=$(comm -13 <(echo "$before_files") <(ls -1 backups) | grep '\.dump\.age$' | tail -1)
[[ -n $service_dump ]] || { echo "FAIL: the backup service wrote no encrypted dump" >&2; exit 1; }
# The service writes as root with mode 600, so read and remove it through the container.
$COMPOSE --profile ops run --rm -T --no-deps --entrypoint cat backup "/backups/$service_dump" \
  >"$keys/service.dump.age"
age -d -i "$ASGP_BACKUP_AGE_IDENTITY" -o "$keys/service.dump" "$keys/service.dump.age"
$COMPOSE exec -T postgres pg_restore --list >/dev/null <"$keys/service.dump"
$COMPOSE --profile ops run --rm -T --no-deps --entrypoint rm backup -f "/backups/$service_dump"
echo "The backup service wrote an encrypted dump that decrypts and lists."
echo "Backup and restore check passed."
