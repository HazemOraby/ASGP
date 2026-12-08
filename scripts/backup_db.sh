#!/usr/bin/env bash
# One PostgreSQL backup of the ASGP database, encrypted, with retention (ASGP-66, ASGP-83).
#   ASGP_BACKUP_AGE_RECIPIENT=age1... scripts/backup_db.sh   # compose.yaml, ./backups, keep 14
#   ASGP_COMPOSE="docker compose -f compose.prod.yaml --env-file deploy/prod.env" \
#   ASGP_BACKUP_AGE_RECIPIENTS_FILE=/etc/asgp/backup-recipients.txt \
#   ASGP_BACKUP_DIR=/srv/asgp-backups ASGP_BACKUP_KEEP=30 scripts/backup_db.sh
# Run it from cron or a systemd timer, or use the `backup` service (profile ops) in compose.yaml.
#
# The dump (pg_dump custom format) is made and checked with pg_restore --list inside the
# database container, then encrypted with age (https://age-encryption.org) to the operator's
# PUBLIC key before it reaches this host: only `asgp-<time>.dump.age` is written here, and this
# host never needs the private key. Restore with scripts/restore_db.sh.
#
# Without a recipient, development still writes a plain `.dump` with a warning; production
# (ASGP_ENVIRONMENT=production here or in the backend container) refuses.
set -euo pipefail

COMPOSE=${ASGP_COMPOSE:-docker compose}
DIR=${ASGP_BACKUP_DIR:-backups}
KEEP=${ASGP_BACKUP_KEEP:-14}
RECIPIENT=${ASGP_BACKUP_AGE_RECIPIENT:-}
RECIPIENTS_FILE=${ASGP_BACKUP_AGE_RECIPIENTS_FILE:-}

fail() { echo "backup_db.sh: $*" >&2; exit 1; }

age_args=()
for recipient in ${RECIPIENT//,/ }; do
  [[ $recipient == AGE-SECRET-KEY-* ]] \
    && fail "ASGP_BACKUP_AGE_RECIPIENT holds a private key. Give the public key (age1...) and keep the private key off this host."
  age_args+=(-r "$recipient")
done
if [[ -n $RECIPIENTS_FILE ]]; then
  [[ -r $RECIPIENTS_FILE ]] || fail "cannot read ASGP_BACKUP_AGE_RECIPIENTS_FILE: $RECIPIENTS_FILE"
  grep -q 'AGE-SECRET-KEY-' "$RECIPIENTS_FILE" \
    && fail "ASGP_BACKUP_AGE_RECIPIENTS_FILE holds a private key. List public keys only."
  age_args+=(-R "$RECIPIENTS_FILE")
fi

if ((${#age_args[@]})); then
  command -v age >/dev/null || fail "age is not installed (https://age-encryption.org)"
  suffix=.dump.age
else
  environment=${ASGP_ENVIRONMENT:-$($COMPOSE exec -T backend printenv ASGP_ENVIRONMENT 2>/dev/null | tr -d '\r' || true)}
  if [[ ${environment,,} == production ]]; then
    fail "refusing to write an unencrypted backup in production. Set ASGP_BACKUP_AGE_RECIPIENT (or ASGP_BACKUP_AGE_RECIPIENTS_FILE) to the backup public key; see docs/DEPLOYMENT.md, Database backups."
  fi
  echo "WARNING: no ASGP_BACKUP_AGE_RECIPIENT: writing an UNENCRYPTED backup (development only)." >&2
  suffix=.dump
fi

mkdir -p "$DIR"
file="$DIR/asgp-$(date -u +%Y%m%dT%H%M%SZ)$suffix"
trap 'rm -f -- "$file.partial"' EXIT

# Dump and check inside the database container, which already holds this data; the plain dump
# lives there only in a private temporary file. A dump pg_restore can't list is not a backup.
dump_and_check='umask 077; f=$(mktemp); trap "rm -f \"$f\"" EXIT
pg_dump -U asgp -d asgp --format=custom -f "$f" && pg_restore --list "$f" >/dev/null && cat "$f"'
if ((${#age_args[@]})); then
  $COMPOSE exec -T postgres sh -c "$dump_and_check" | age "${age_args[@]}" -o "$file.partial"
else
  $COMPOSE exec -T postgres sh -c "$dump_and_check" >"$file.partial"
fi
[[ -s $file.partial ]] || fail "the dump is empty"
mv "$file.partial" "$file"
echo "Backup written: $file ($(wc -c <"$file") bytes)"

# Retention: keep the newest $KEEP backups, encrypted or not (names sort by time).
mapfile -t backups < <(ls -1 "$DIR" | grep -E '^asgp-[0-9]{8}T[0-9]{6}Z\.dump(\.age)?$' | sort || true)
if ((${#backups[@]} > KEEP)); then
  for old in "${backups[@]:0:${#backups[@]}-KEEP}"; do
    rm -f -- "$DIR/$old"
    echo "Removed old backup: $DIR/$old"
  done
fi
