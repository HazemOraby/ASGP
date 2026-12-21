# The `backup` service of compose.yaml (profile ops, ASGP-66/83): pg_dump plus age, so dumps
# are encrypted to the operator's public key before they are written to the backups volume.
FROM postgres:17-alpine@sha256:84962f84a57fd2e6333de040999ad81cb6497e10bbf428579955fec06c5db325
RUN apk add --no-cache age
COPY backup-loop.sh /usr/local/bin/asgp-backup-loop
RUN chmod 0755 /usr/local/bin/asgp-backup-loop
ENTRYPOINT ["/usr/local/bin/asgp-backup-loop"]
