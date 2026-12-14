# The `backup` service of compose.yaml (profile ops, ASGP-66/83): pg_dump plus age, so dumps
# are encrypted to the operator's public key before they are written to the backups volume.
FROM postgres:17-alpine@sha256:69bacad2d537e24ac7f3e54cf875c3f0c2e8a985a40db3f63d27ab777748cd67
RUN apk add --no-cache age
COPY backup-loop.sh /usr/local/bin/asgp-backup-loop
RUN chmod 0755 /usr/local/bin/asgp-backup-loop
ENTRYPOINT ["/usr/local/bin/asgp-backup-loop"]
