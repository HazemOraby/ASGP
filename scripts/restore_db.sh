#!/usr/bin/env bash
# Restore an ASGP database backup made by scripts/backup_db.sh, then verify every audit chain
# (ASGP-66, ASGP-83). This REPLACES the current database contents.
#   ASGP_BACKUP_AGE_IDENTITY=/secure/asgp-backup.key scripts/restore_db.sh backups/asgp-20261205T020000Z.dump.age
#   scripts/restore_db.sh backups/asgp-20261205T020000Z.dump        # an unencrypted (development) backup
#   ASGP_COMPOSE="docker compose -f compose.prod.yaml --env-file deploy/prod.env" scripts/restore_db.sh FILE
# An encrypted backup is decrypted with the age private key (ASGP_BACKUP_AGE_IDENTITY) and
# streamed into pg_restore: the plain dump is never written to disk.
set -euo pipefail

COMPOSE=${ASGP_COMPOSE:-docker compose}
dump=${1:?usage: scripts/restore_db.sh BACKUP.dump.age}
[[ -s $dump ]] || { echo "No such backup: $dump" >&2; exit 1; }

if [[ $dump == *.age ]]; then
  identity=${ASGP_BACKUP_AGE_IDENTITY:?set ASGP_BACKUP_AGE_IDENTITY to the age private key file}
  command -v age >/dev/null || { echo "age is not installed (https://age-encryption.org)" >&2; exit 1; }
  # Decrypt the whole file once first: a wrong key or a damaged backup stops here, before the
  # backend is stopped (age authenticates every chunk and the end of the file).
  age -d -i "$identity" "$dump" >/dev/null \
    || { echo "Cannot decrypt $dump with $identity; nothing was changed." >&2; exit 1; }
  read_backup=(age -d -i "$identity" "$dump")
else
  read_backup=(cat -- "$dump")
fi

# No writes while the database is replaced. The restore is one transaction, so on failure the
# database is unchanged and the backend is started again either way.
$COMPOSE stop backend
trap '$COMPOSE start backend >/dev/null' EXIT
"${read_backup[@]}" | $COMPOSE exec -T postgres pg_restore -U asgp -d asgp --clean --if-exists \
  --no-owner --single-transaction
trap - EXIT
$COMPOSE start backend
$COMPOSE exec -T backend python -m app.ops verify-audit
echo "Restored $dump; every audit chain verified."
