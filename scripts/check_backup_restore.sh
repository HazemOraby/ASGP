#!/usr/bin/env bash
# CI check (ASGP-66): back up a running Compose stack that has audit events, destroy the
# database, start an empty one, restore the dump and verify every audit chain.
# Usage: scripts/check_backup_restore.sh   (compose.yaml stack up, with audited sessions)
set -euo pipefail

COMPOSE=${ASGP_COMPOSE:-docker compose}
export ASGP_BACKUP_DIR=${ASGP_BACKUP_DIR:-$(mktemp -d)}

before=$($COMPOSE exec -T backend python -m app.ops verify-audit | tail -1)
echo "Before: $before"
[[ $before =~ ^([1-9][0-9]*)\ audited\ session\(s\),\ 0\ problem\(s\)$ ]] \
  || { echo "FAIL: expected audited sessions and no problems" >&2; exit 1; }

scripts/backup_db.sh
dump=$(ls -1 "$ASGP_BACKUP_DIR"/asgp-*.dump | sort | tail -1)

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
echo "Backup and restore check passed."
