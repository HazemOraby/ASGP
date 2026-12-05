#!/usr/bin/env bash
# Restore an ASGP database backup made by scripts/backup_db.sh, then verify every audit chain
# (ASGP-66). This REPLACES the current database contents.
#   scripts/restore_db.sh backups/asgp-20261205T020000Z.dump
#   ASGP_COMPOSE="docker compose -f compose.prod.yaml --env-file deploy/prod.env" scripts/restore_db.sh FILE
set -euo pipefail

COMPOSE=${ASGP_COMPOSE:-docker compose}
dump=${1:?usage: scripts/restore_db.sh BACKUP.dump}
[[ -s $dump ]] || { echo "No such backup: $dump" >&2; exit 1; }

# No writes while the database is replaced.
$COMPOSE stop backend
$COMPOSE exec -T postgres pg_restore -U asgp -d asgp --clean --if-exists --no-owner \
  --single-transaction <"$dump"
$COMPOSE start backend
$COMPOSE exec -T backend python -m app.ops verify-audit
echo "Restored $dump; every audit chain verified."
