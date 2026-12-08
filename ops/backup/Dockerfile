# The `backup` service of compose.yaml (profile ops, ASGP-66/83): pg_dump plus age, so dumps
# are encrypted to the operator's public key before they are written to the backups volume.
FROM postgres:17-alpine@sha256:f9cf3e1f0066f0eb0c48707d864f0ac5941e9ff454a072077d97a4d278d07d73
RUN apk add --no-cache age
COPY backup-loop.sh /usr/local/bin/asgp-backup-loop
RUN chmod 0755 /usr/local/bin/asgp-backup-loop
ENTRYPOINT ["/usr/local/bin/asgp-backup-loop"]
