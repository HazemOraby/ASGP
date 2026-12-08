#!/bin/sh
# The `backup` service (ASGP-66, ASGP-83): a dump every ASGP_BACKUP_INTERVAL_SECONDS into
# /backups, checked with pg_restore --list, encrypted with age to ASGP_BACKUP_AGE_RECIPIENT
# (the operator's public key), keeping the newest ASGP_BACKUP_KEEP. Without a recipient,
# development writes a plain dump with a warning and production refuses to start.
# ASGP_BACKUP_ONCE=1 makes one backup and exits (used by the tests).
set -u
DIR=${ASGP_BACKUP_DIR:-/backups}
KEEP=${ASGP_BACKUP_KEEP:-14}
INTERVAL=${ASGP_BACKUP_INTERVAL_SECONDS:-86400}
RECIPIENT=${ASGP_BACKUP_AGE_RECIPIENT:-}
ENVIRONMENT=$(printf '%s' "${ASGP_ENVIRONMENT:-development}" | tr '[:upper:]' '[:lower:]')

case "$RECIPIENT" in
  *AGE-SECRET-KEY-*)
    echo "ASGP_BACKUP_AGE_RECIPIENT holds a private key; give the public key (age1...)." >&2
    exit 1 ;;
esac
if [ -n "$RECIPIENT" ]; then
  suffix=.dump.age
elif [ "$ENVIRONMENT" = production ]; then
  echo "Refusing to write unencrypted backups in production: set ASGP_BACKUP_AGE_RECIPIENT." >&2
  exit 1
else
  echo "WARNING: no ASGP_BACKUP_AGE_RECIPIENT: writing UNENCRYPTED backups (development only)." >&2
  suffix=.dump
fi

backup_once() {
  umask 077
  out="$DIR/asgp-$(date -u +%Y%m%dT%H%M%SZ)$suffix"
  plain=$(mktemp) || return 1
  ok=1
  if pg_dump --format=custom -f "$plain" && pg_restore --list "$plain" >/dev/null; then
    if [ -n "$RECIPIENT" ]; then
      # shellcheck disable=SC2086  # one or more recipients, separated by commas or spaces
      set -- $(printf '%s' "$RECIPIENT" | tr ',' ' ')
      args=""
      for r in "$@"; do args="$args -r $r"; done
      # shellcheck disable=SC2086
      age $args -o "$out.partial" "$plain" && ok=0
    else
      cp "$plain" "$out.partial" && ok=0
    fi
  fi
  rm -f "$plain"
  if [ "$ok" -eq 0 ] && [ -s "$out.partial" ]; then
    mv "$out.partial" "$out" && echo "Backup written: $out"
    ls -1 "$DIR" | grep -E '^asgp-[0-9]{8}T[0-9]{6}Z\.dump(\.age)?$' | sort -r \
      | tail -n +$((KEEP + 1)) | while read -r old; do rm -f "$DIR/$old"; done
    return 0
  fi
  rm -f "$out.partial"
  echo "BACKUP FAILED at $(date -u)" >&2
  return 1
}

if [ "${ASGP_BACKUP_ONCE:-0}" = 1 ]; then
  backup_once
  exit $?
fi
while true; do
  backup_once || true
  sleep "$INTERVAL"
done
