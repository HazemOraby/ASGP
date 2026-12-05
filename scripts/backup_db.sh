#!/usr/bin/env bash
# One PostgreSQL backup of the ASGP database, with retention (ASGP-66).
#   scripts/backup_db.sh                      # compose.yaml, ./backups, keep 14
#   ASGP_COMPOSE="docker compose -f compose.prod.yaml --env-file deploy/prod.env" \
#   ASGP_BACKUP_DIR=/srv/asgp-backups ASGP_BACKUP_KEEP=30 scripts/backup_db.sh
# Run it from cron or a systemd timer, or use the `backup` service (profile ops) in compose.yaml.
# Writes pg_dump's custom format (compressed); restore with scripts/restore_db.sh.
set -euo pipefail

COMPOSE=${ASGP_COMPOSE:-docker compose}
DIR=${ASGP_BACKUP_DIR:-backups}
KEEP=${ASGP_BACKUP_KEEP:-14}
mkdir -p "$DIR"
file="$DIR/asgp-$(date -u +%Y%m%dT%H%M%SZ).dump"

$COMPOSE exec -T postgres pg_dump -U asgp -d asgp --format=custom >"$file.partial"
# A dump that pg_restore can't list is not a backup.
$COMPOSE exec -T postgres pg_restore --list >/dev/null <"$file.partial"
mv "$file.partial" "$file"
echo "Backup written: $file ($(wc -c <"$file") bytes)"

# Retention: keep the newest $KEEP dumps (names sort by time).
mapfile -t dumps < <(ls -1 "$DIR"/asgp-*.dump | sort)
if ((${#dumps[@]} > KEEP)); then
  for old in "${dumps[@]:0:${#dumps[@]}-KEEP}"; do
    rm -f -- "$old"
    echo "Removed old backup: $old"
  done
fi
