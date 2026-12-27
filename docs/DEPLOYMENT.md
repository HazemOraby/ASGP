# Local deployment guide

## Prerequisites

- Docker Desktop with Docker Compose, or Python 3.11+ and Node.js 22+.
- Ports 4173, 8000, and 5432 available.

## Docker path

From the repository root:

```powershell
docker-compose up --build
```

Wait for PostgreSQL to become healthy, then open `http://127.0.0.1:4173`. API documentation is at `http://127.0.0.1:8000/docs`. Stop with `docker-compose down`; add `-v` only when deliberately deleting the demo database.

### Optional local LLM judge (`judge` profile)

To run ASGP with the local Ollama gray-zone judge in one command:

```powershell
docker compose --profile judge up --build
```

- `ollama` starts and waits until its API passes its health check (`ollama list`).
- A one-shot `ollama-pull` init service pulls `ASGP_JUDGE_MODEL` (default `qwen2.5:3b`) into the persistent `asgp_ollama_models` volume and skips the download on later starts. The model is never baked into any Docker image.
- `backend` waits for `ollama-pull` to finish and automatically enables the Ollama judge (`ASGP_JUDGE=auto`).
- Without `--profile judge`, neither `ollama` nor `ollama-pull` starts and ASGP runs without an LLM judge.
- If the pull fails (for example offline or an unknown model tag), `ollama-pull` and `backend` log the failure reason and the backend stays fail-closed: gray-zone calls return `ESCALATE` with `JUDGE_UNAVAILABLE`, never `ALLOW`.
- With `ASGP_JUDGE=auto` the backend checks Ollama again, at most every `ASGP_JUDGE_RECHECK_SECONDS` (default 60, between 5 and 3600), when a gray-zone call is about to consult the judge (ASGP-78). If Ollama starts after the backend, the judge comes on; if Ollama stops, the judge goes off and gray-zone calls wait for a human, as without a judge. Each change is logged, and `/metrics` shows the current state (`asgp_judge_state`) and the number of changes (`asgp_judge_state_changes_total`). Reading `/metrics` does not contact Ollama.

To choose a different Ollama model, set `ASGP_JUDGE_MODEL` before running `docker compose --profile judge up`.

**Timeouts must nest (ASGP-99).** The judge runs after the other stages, and intent drafting can call the same model, so one request can take up to `ASGP_JUDGE_TIMEOUT_SECONDS` (default 10) plus the injection classifier's `ASGP_INJECTION_TIMEOUT_SECONDS` (default 4) plus the rest of the pipeline. The clients wait 20 s by default: `ASGPClient(timeout_seconds=...)` in the SDK, and `asgp.timeout_seconds` in the gateway config. If you raise the judge timeout (for example on a CPU-only machine, where a call takes about 6 s or more), raise the clients' timeouts above it. A client that gives up first fails closed with `ASGP_UNAVAILABLE`, while the backend still records a decision, and may open an approval for a call the agent has already abandoned.

## Injection classifier (ASGP-6)

`ASGP_INJECTION_CLASSIFIER` chooses what scans tool arguments and ingested content for prompt injection:
- **`none` (default):** the regex detector alone, exactly as before.
- **`onnx`:** the classifier on CPU: Wolf Defender base as its makers released it (Apache-2.0). The model file is 1.2 GB and stays loaded in memory.
- **`mock`:** for tests only. Production mode refuses it.

**Running `onnx`:**
- Install the backend's `classifier` extra (`pip install -e "./backend[classifier]"`: onnxruntime, tokenizers, numpy). The Docker image already has it.
- Point `ASGP_INJECTION_MODEL_DIR` at a folder holding `model.onnx`, `tokenizer.json` and `calibration.json`.
- `calibration.json` gives the temperature, `t_review`, `t_block` and the SHA-256 of `model.onnx`, and may set `min_words`, `window` and `overlap`.
- A missing file, an invalid calibration or a hash mismatch stops the start-up.

**Getting the model:**
- `python scripts/fetch_model.py` installs it in `ai/models/injection-classifier/release/`. It checks the zip and every file against the SHA-256s in `ai/config/model_release.json`, and installs nothing on a mismatch.
- The release is not published yet (`"published": false`): the zip (1.15 GB) still has to be uploaded, together with the model's LICENSE file. Until then, get the zip from the team and run `python scripts/fetch_model.py --zip asgp-injection-classifier.zip`.
- **Compose:** both stacks mount that folder read-only at `/models/injection-classifier`. Set `ASGP_INJECTION_CLASSIFIER=onnx` to use it, or `ASGP_INJECTION_MODEL_HOST_DIR` to mount another folder.

**What the classifier does to a decision:**
- At or above `t_block`: adds 80 (BLOCK).
- Between `t_review` and `t_block`: adds 45 (ESCALATE).
- Failure, or slower than `ASGP_INJECTION_TIMEOUT_SECONDS` (default 4; about 2,000 tokens on a laptop CPU): adds 45, and a human decides.
- Text beyond the scan limits: adds 45.
- **Short text is scored too** (`min_words` is 1 in this model's `calibration.json`; without that value the backend skips text under 16 words). On text under 16 words the classifier can only add a finding, never weaken a regex hit.
- The LLM judge cannot relax a call whose scan failed or was truncated.
- `/content/scan` and `/content/ingress` use the same detector. Ingress quarantines anything with a finding.

## Production stack

`compose.yaml` is the development stack: it publishes PostgreSQL, the backend and the dashboard, and uses development keys. For a shared or exposed host use `compose.prod.yaml`:

```bash
python scripts/prod_setup.py env --origin https://asgp.example.org   # deploy/prod.env, random secrets
python scripts/prod_setup.py cert --host asgp.example.org            # or put your own certificate in deploy/certs/
docker compose -f compose.prod.yaml --env-file deploy/prod.env up --build --detach --wait
bash scripts/check_prod_stack.sh                                     # optional: check the running stack
```

What it changes:

- **One entry point.** An nginx container (`edge`, the unprivileged nginx image) serves the built dashboard and terminates TLS (1.2 and 1.3) on `ASGP_HTTPS_PORT` (443). It proxies `/api/` to the backend on the same origin, so agents and the SDK use `https://<host>/api/v1`. Plain http on `ASGP_HTTP_PORT` (80) only redirects to https on 443. It sends HSTS, CSP, `X-Frame-Options: DENY`, `X-Content-Type-Options` and `Referrer-Policy` headers.
- **Nothing else is published.** The backend, PostgreSQL and Redis have no host ports. PostgreSQL and Redis sit on an internal Docker network (`data`) that has no route in or out; only the backend joins both networks.
- **Multiple backend workers with shared rate limits.** The backend runs `ASGP_WORKERS` uvicorn worker processes (default based on the host CPU count, `max(2, min(cpus, 4))`), backed by Redis (`ASGP_RATE_LIMIT_BACKEND=redis`) for atomic shared rate limiting across workers. More than one worker needs `ASGP_INTENT_SIGNING_KEY` in every environment, because each worker would otherwise sign intent tokens with its own ephemeral key.
- **Non-root, locked-down containers.** PostgreSQL runs as uid 70, Redis as uid 999, the backend as uid 10001 and nginx as uid 101. Every container has a read-only root filesystem (writable `tmpfs` only where needed), no Linux capabilities and `no-new-privileges`.
- **Secrets are required.** `POSTGRES_PASSWORD`, `ASGP_API_KEYS`, `ASGP_INTENT_SIGNING_KEY` and `ASGP_PUBLIC_ORIGIN` have no defaults, so Compose refuses to start without them. `deploy/prod.env` and `deploy/certs/` are git-ignored. The backend runs with `ASGP_ENVIRONMENT=production` (see Production mode).
- **Pinned base images.** Every base image is pinned as `tag@sha256:<digest>`. The digest is the multi-arch index, so a re-pushed tag can't change what gets built. Dependabot (`docker` and `docker-compose` in `.github/dependabot.yml`) opens a weekly pull request when a digest changes. To bump one by hand, run `docker buildx imagetools inspect postgres:17-alpine --format '{{json .Manifest.Digest}}'` and replace the digest after `@` in `compose.yaml`, `compose.prod.yaml`, `backend/Dockerfile`, `Dockerfile.demo`, `frontend/Dockerfile` and `frontend/Dockerfile.prod`, wherever that image appears.
- **Real client addresses.** uvicorn trusts `X-Forwarded-For` only from the edge network's subnet (`FORWARDED_ALLOW_IPS=172.30.10.0/24`), never `*`. See "Running behind a reverse proxy".

Certificates: `deploy/certs/fullchain.pem` and `privkey.pem` are mounted read-only into nginx, which runs as uid 101 and must be able to read the key. `prod_setup.py cert` writes a self-signed certificate for local tests (browsers warn about it). For a real host, use a certificate from your CA or Let's Encrypt, and `sudo chown 101 deploy/certs/privkey.pem && chmod 600 deploy/certs/privkey.pem`. Restart `edge` after renewing it.

Not included: the Ollama judge (add the `ollama` service from `compose.yaml` on the `data` network if needed), and the backup and audit-monitor services. Run those from `compose.yaml`'s `ops` profile, or schedule `scripts/backup_db.sh` with `ASGP_COMPOSE` set to this stack (see "Backups and audit checks"). The production stack is checked in CI by the `Production stack` job (on `main`, and on pull requests labelled `run-compose`).

## Backups and audit checks

### Database backups

`scripts/backup_db.sh` makes one `pg_dump` backup (custom format, compressed), checks that `pg_restore` can read it, and **encrypts it with [age](https://age-encryption.org) to your backup public key** (ASGP-83). The dump is made and checked inside the database container, which already holds the data, and only the encrypted file `asgp-<time>.dump.age` reaches the backup host. The backup host needs only the public key, so someone who copies the backups, or takes over that host, cannot read them. The script writes to `ASGP_BACKUP_DIR` (default `./backups`) and keeps the newest `ASGP_BACKUP_KEEP` (default 14). Run it from cron or a systemd timer. For example, daily at 02:00:

```cron
0 2 * * * cd /srv/asgp && ASGP_BACKUP_AGE_RECIPIENT=age1... scripts/backup_db.sh >>/var/log/asgp-backup.log 2>&1
```

**The backup key.** Make it once, **on the machine you will restore from, not on the database or backup host**:

```bash
age-keygen -o asgp-backup.key        # the PRIVATE key: keep it offline (password manager, hardware token, safe)
age-keygen -y asgp-backup.key        # prints the PUBLIC key, age1...: this is ASGP_BACKUP_AGE_RECIPIENT
```

- Give the backup job only the public key: `ASGP_BACKUP_AGE_RECIPIENT=age1...`, or `ASGP_BACKUP_AGE_RECIPIENTS_FILE` with one public key per line (for example two people who can each restore). The scripts refuse a private key (`AGE-SECRET-KEY-...`) given in either place.
- The private key must not live on the database host, the backup host, or next to the backups, and never in the repository or `deploy/prod.env`. Whoever holds it can read every backup. If it is lost, the backups cannot be restored, so keep two copies in separate places.
- To change keys: make a new pair, switch `ASGP_BACKUP_AGE_RECIPIENT`, and keep the old private key until the last backup made with it has aged out of retention.
- **Without a recipient:** development writes a plain `.dump` and prints a warning. With `ASGP_ENVIRONMENT=production` (in the shell, or in the backend container that the script asks) the script refuses to write an unencrypted backup.

Or let Compose do it: `docker compose --profile ops up -d backup` runs the `backup` service (`ops/backup`: the database image plus `age`). It dumps every `ASGP_BACKUP_INTERVAL_SECONDS` (default one day) into `./backups`, encrypted to `ASGP_BACKUP_AGE_RECIPIENT`, with the same retention and the same refusal in production. For another Compose file, set `ASGP_COMPOSE`, for example `ASGP_COMPOSE="docker compose -f compose.prod.yaml --env-file deploy/prod.env"`. Copy the backups to another machine or to object storage: a backup on the database host is lost with that host.

### Restore

```bash
ASGP_BACKUP_AGE_IDENTITY=/path/to/asgp-backup.key scripts/restore_db.sh backups/asgp-20261205T020000Z.dump.age
```

Run it from a machine that has the private key for the duration of the restore (for example an operator laptop with `ASGP_COMPOSE` pointing at the stack). The script first decrypts the whole file once: a wrong key or a damaged backup stops there, before anything is changed. It then stops the backend, streams the decrypted dump into `pg_restore` (`--clean --if-exists`, one transaction, so the plain dump is never written to disk), starts the backend again (also when the restore fails, since the database is then unchanged) and verifies every audit chain. A plain `.dump` from development is restored without a key. CI does the whole cycle, encrypted, on every run of the Compose job (`scripts/check_backup_restore.sh`). It makes a fresh key pair, backs up a stack with audit events, checks that only ciphertext was written, destroys the database volume, starts an empty database, restores with the private key, and requires the same sessions with no problems. It also runs the `backup` service once and decrypts its output.

### Scheduled audit-chain check and checkpoints

Before, a broken audit chain was found only when someone called `POST /audit/{session}/verify`. The audit head was kept only in the database it protects, so someone able to rewrite the database could recompute every hash and the chain would still verify.

`python -m app.ops` (in the backend image) adds:

- `verify-audit`: verifies every session's chain once. It exits with status 1 and logs `AUDIT ALERT` lines when any chain is broken.
- `checkpoint --checkpoint-dir DIR`: if every chain verifies, writes a **signed checkpoint**, a JSON file with each session's audit head (sequence, entry hash, event count), signed with Ed25519.
- `monitor --checkpoint-dir DIR --interval SECONDS`: runs both on a schedule. Every run verifies every chain, checks the database against every kept checkpoint (a recorded event that is gone, changed or rewritten is reported), and writes a new checkpoint only if nothing failed, so a tampered chain is never signed as good. Failures are logged at `ERROR` as `AUDIT ALERT: ...`; point your log alerting at that text.
- `public-key`: prints the checkpoint public key.

`docker compose --profile ops up -d audit-monitor` runs the monitor (default every hour, `ASGP_AUDIT_CHECK_INTERVAL_SECONDS`) and writes checkpoints to `./audit-checkpoints`.

- **The checkpoint key:** set `ASGP_CHECKPOINT_SIGNING_KEY`, base64 of a 32-byte seed: `python -c "import base64, os; print(base64.b64encode(os.urandom(32)).decode())"`. Use a different key from `ASGP_INTENT_SIGNING_KEY`, and keep it out of the database. Without it, the monitor refuses to start.
- **Outside the database:** keep the checkpoint folder on another disk or host, or sync it to write-once storage. An attacker who can rewrite both the database and the checkpoints, and who holds the key, is not detected.
- **Checking with only the public key:** an auditor can run `ASGP_CHECKPOINT_PUBLIC_KEY=<key> python -m app.ops verify-audit --checkpoint-dir DIR` without the signing key.
- **After restoring an older backup:** checkpoints newer than the backup report the events that the restore removed. Move those checkpoints aside once you have confirmed the restore was intended.

### Audit export and retention

**Export (ASGP-86).** `GET /api/v1/audit/{session_id}/export` returns one session's audit trail as a JSON file. It holds every event with its chain hashes, the audit head, and the retention record if older events were removed. It is signed with the backend's current intent signing key (`signature.kid`). Like the rest of the session API, only the session's owner can export it; every other key gets 404, administrators included. Anyone can check an export without the database:

```bash
python -m app.ops verify-export asgp-audit-<session>.json \
  --public-key "$(curl -s https://<host>/api/v1/intents/public-key | jq -r .public_key)" \
  [--checkpoint-public-key <ASGP_CHECKPOINT_PUBLIC_KEY>]   # only if retention removed events
```

It checks the signature against the key you give, not the key inside the file. It then recomputes every entry hash and the chain links, and compares the result with the head. A changed event, a removed event or a re-signed file is reported, and the command exits 1. Get the public key from the server you trust (or keep a copy). After rotating the intent key (`ASGP_INTENT_PREVIOUS_SIGNING_KEYS`), older exports verify with the key in the matching `kid` entry of `keys`.

**Retention (ASGP-86).** Audit events are kept forever unless you set `ASGP_AUDIT_RETENTION_DAYS`. With it, `python -m app.ops prune --checkpoint-dir DIR` (or every run of the `audit-monitor` service) removes the events of **ended (revoked) sessions** that are older than that many days. Active sessions are never pruned. In order, it:

1. Verifies every chain and every kept checkpoint. If anything fails, it stops and deletes nothing.
2. Writes a signed checkpoint of the current heads.
3. For each session, removes the oldest events (a prefix of the chain) and, in the same transaction, stores a **retention record**: where the remaining chain starts, the hash of the last removed event, and how many were removed. The record is signed with the checkpoint key (`ASGP_CHECKPOINT_SIGNING_KEY`), which is not in the database.
4. Verifies each shortened chain again.

The remaining chain is verified from the retention record, so it still verifies. Older checkpoints still match, and exports carry the record. Someone with only database access cannot hide removed events behind a forged record, because they don't have the checkpoint key. To verify shortened chains, the backend needs the checkpoint **public** key: set `ASGP_CHECKPOINT_PUBLIC_KEY` (from `python -m app.ops public-key`). Without it, `POST /audit/{session}/verify` reports that the chain can't be checked, instead of calling it valid. Retention removes audit events only. Decisions, approvals, findings and risk history stay in the database.

## Native developer path

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
$env:ASGP_DATABASE_URL = "sqlite+pysqlite:///./asgp.db"
cd backend
..\.venv\Scripts\python.exe -m alembic upgrade head
..\.venv\Scripts\python.exe -m uvicorn app.main:app --reload
```

In a second terminal:

```powershell
cd frontend
pnpm install
pnpm dev
```

Open `http://127.0.0.1:5173`. For a non-default API location set `VITE_API_URL` before building the frontend. Never expose the prototype directly to the public internet; production authentication and hardened secret management are intentionally outside MVP scope.

## Production mode

`ASGP_ENVIRONMENT` is `development` by default. Set `ASGP_ENVIRONMENT=production` for any shared or exposed deployment. The backend then refuses to start while an insecure default is set, and prints every problem it found:

| Setting | Refused in production |
|---|---|
| `ASGP_API_KEYS` | empty; any `dev-*-key-change-me` or `replace-with-*` placeholder; any key shorter than 32 characters |
| `ASGP_INTENT_SIGNING_KEY` | missing (an ephemeral key would invalidate every intent token on restart) |
| `ASGP_DATABASE_URL` | SQLite; the default password `change-me` |
| `ASGP_ALLOWED_ORIGINS` | `*` or any wildcard; plain `http://` except `localhost`, `127.0.0.1` and `[::1]` |
| `ASGP_AUTH_MODE` | `disabled` |
| `ASGP_REQUIRE_INTENT_TOKEN` | `false` (it is `true` by default in production) |
| `ASGP_RATE_LIMIT_BACKEND` | `memory` when `ASGP_WORKERS > 1` and rate limiting is enabled (use `redis` so limits are shared across workers) |

Generate the secrets with:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"                 # one per API key
python -c "import base64, os; print(base64.b64encode(os.urandom(32)).decode())"  # ASGP_INTENT_SIGNING_KEY
```

In production the interactive API docs (`/docs`, `/redoc`, `/openapi.json`) are off. Set `ASGP_EXPOSE_DOCS=true` to serve them anyway.

In development nothing changes: the same problems are logged as warnings and the backend starts. The bundled `compose.yaml` is a development stack and keeps its development keys.

## Key rotation

### Rotating the intent-token signing key

`ASGP_INTENT_SIGNING_KEY` accepts one key or a comma-separated list of `kid:base64_seed` entries (the first entry signs new tokens; the rest verify existing tokens). You can also supply previous verify-only keys in `ASGP_INTENT_PREVIOUS_SIGNING_KEYS`. Every issued token carries its `kid`, and `GET /api/v1/intents/public-key` returns all active public keys with their `kid`s.

To rotate without invalidating active sessions:

1. **Add the new key** as a verify-only key while leaving the existing bare key unchanged (`ASGP_INTENT_SIGNING_KEY=<old_seed>` and `ASGP_INTENT_PREVIOUS_SIGNING_KEYS=k2:<new_seed>`), then roll the backend. Legacy tokens and tokens issued with the derived old key ID keep verifying.
2. **Switch signing** by putting the new key first and keeping the old key active (`ASGP_INTENT_SIGNING_KEY=k2:<new_seed>,<old_seed>`). New tokens are signed with `k2`; active old tokens keep verifying under their derived key ID.
3. **Retire the old key** once the maximum TTL of tokens issued by that key has elapsed since the last instance stopped signing with it: remove the bare old seed and clear previous-key settings (`ASGP_INTENT_SIGNING_KEY=k2:<new_seed>`). Tokens referencing the old derived ID are refused. Refresh SDK public-key results after configuration changes.

Before switching signing keys on a pre-kid deployment, wait for legacy tokens to expire or have their owners reissue them while the old key is still current. Legacy tokens have no key ID and verify against the current key only. Keep an already named old key's ID unchanged throughout overlap.

### Rotating API keys

`ASGP_API_KEYS` is loaded at startup. Names identify principals; changing a name creates a new identity, not a credential alias.

Rotating an API key changes the principal identity because sessions, approvals and audit records belong to the configured `name`. Finish or close that principal's active sessions before changing its name, then update callers and restart/roll the backend with the new `role:new-name:<new_key>` entry. Removing the old entry invalidates the old credential; it does not transfer existing data to the new name.

## Running behind a reverse proxy

API rate limiting (`ASGP_RATE_LIMIT_*`) keys its failed-authentication limit on the **client IP**, taken from the address that connects to uvicorn. ASGP itself never reads `X-Forwarded-For`, because any client can send that header.

Behind a reverse proxy (nginx, Traefik, Caddy, a cloud load balancer) every request connects from the proxy, so all clients would share one auth-failure limit. Let uvicorn restore the real client address, but only for requests that come from the proxy:

```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips=10.0.0.5
# or: FORWARDED_ALLOW_IPS=10.0.0.5 uvicorn app.main:app ...
```

- uvicorn already enables proxy headers by default but trusts only `127.0.0.1` and `::1`. A proxy on the same host therefore works with no flags; a proxy in another container or on another host needs its address (or subnet, e.g. `172.18.0.0/16` for a Docker network) in `--forwarded-allow-ips`.
- The proxy must set `X-Forwarded-For` (nginx: `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;`).
- **Never use `--forwarded-allow-ips='*'`** on a backend that clients can reach without going through the proxy: anyone could then pick their own IP and dodge the limit.
- Requests that present a valid API key are never blocked by the per-IP limit, so a shared address only affects unauthenticated or wrongly authenticated callers.

The bundled `compose.yaml` publishes the backend directly on port 8000 with no proxy in front, so no change is needed there. Depending on the Docker networking mode, connections through a published port can appear to come from a Docker gateway address; if that happens, every host client shares one auth-failure limit, and the valid-key rule above still keeps legitimate callers working.

## HTTP hardening, body limits and timeouts

- **Security headers:** every HTTP response carries `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, and `X-Frame-Options: DENY`. JSON responses also carry `Content-Security-Policy: default-src 'none'; frame-ancestors 'none'`. When `ASGP_ENVIRONMENT=production` (or `ASGP_ENV=production`), every response adds `Strict-Transport-Security: max-age=31536000; includeSubDomains`.
- **Request body limit (`413`) and timeout (`504`):** `ASGP_MAX_REQUEST_BODY_BYTES` (default `1048576`, 1 MB) rejects oversized payloads—including streaming bodies without `Content-Length`—with `413` before JSON/Pydantic parsing; tool parameters and scanned content (`100_000` characters) keep their own domain limits. `ASGP_REQUEST_TIMEOUT_SECONDS` (default `30`) bounds total request duration and returns `504` on slow or stalled requests.
- **Uvicorn connection defaults:** `backend/Dockerfile` runs uvicorn with `--timeout-keep-alive` (`ASGP_UVICORN_TIMEOUT_KEEP_ALIVE`, default `5`), `--limit-concurrency` (`ASGP_UVICORN_LIMIT_CONCURRENCY`, default `100`), `--timeout-graceful-shutdown` (`ASGP_UVICORN_TIMEOUT_GRACEFUL_SHUTDOWN`, default `15`), and `--proxy-headers --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-127.0.0.1}"` (never `*`).

## Shared rate limits across workers

The default `ASGP_RATE_LIMIT_BACKEND=memory` keeps limits inside one process. Use it for a single worker. For multiple uvicorn workers, containers, or replicas, install the optional Redis dependency and point every backend instance at the same Redis server:

```powershell
.\.venv\Scripts\python.exe -m pip install -e '.\backend[redis]'
$env:ASGP_RATE_LIMIT_BACKEND = "redis"
$env:ASGP_RATE_LIMIT_REDIS_URL = "redis://redis.internal:6379/0"
```

Redis makes the sliding window atomic across workers and uses Redis server time, so host clock skew does not change a limit. If Redis is unavailable, protected requests fail closed with `503`; an already-rejected login still returns its original `401`. Keep Redis reachable only on a private network and monitor its availability.

## Observability, metrics, and alerts

### Structured logging and request IDs

- Set `ASGP_LOG_FORMAT=json` (default: `text`) to emit single-line JSON logs containing `timestamp`, `level`, `logger`, `message`, `request_id`, `session_id`, `decision`, and `deciding_layer`.
- Logs never include API keys, intent tokens, tool arguments, or scanned content.
- Every HTTP response includes `X-Request-ID` (echoing a valid incoming `X-Request-ID` or generating a UUIDv4). Both `asgp_sdk.ASGPClient` and `asgp_gateway.ASGPGateway` send and log `X-Request-ID` so a single tool call can be traced from the gateway through the SDK to the backend.

### Prometheus metrics

Both `GET /api/v1/metrics` and `GET /metrics` expose Prometheus text format (`text/plain; version=0.0.4; charset=utf-8`) and require an **admin** API key (`X-ASGP-Key`).

| Metric | Type | Labels | Description |
| :--- | :--- | :--- | :--- |
| `asgp_decisions_total` | Counter | `outcome` (`allow`, `block`, `escalate`) | Total verification decisions by outcome |
| `asgp_pipeline_latency_seconds` | Histogram | `le` | Verification pipeline latency in seconds |
| `asgp_approvals_pending` | Gauge | — | Current number of active pending approvals |
| `asgp_approvals_expired` | Gauge | — | Current number of expired approvals |
| `asgp_rate_limit_rejections_total` | Counter | `bucket` (`verify`, `auth_fail`) | Total HTTP 429 rejections by limiter bucket |
| `asgp_audit_check_failures_total` | Counter | — | Total failed audit hash-chain verification checks |
| `asgp_approval_webhook_deliveries_total` | Counter | `result` (`sent`, `failed`, `dropped`) | Approval webhook events (ASGP-87) |

`asgp_rate_limit_rejections_total` and `asgp_audit_check_failures_total` are buffered in each backend process and flushed as coalesced deltas every 5 seconds and on graceful shutdown. This keeps database and Redis writes off the request path. A forced process termination can lose up to one flush interval of increments. The flushed values are shared across workers. With the database backend, they survive application restarts as long as the database data is retained. With `ASGP_RATE_LIMIT_BACKEND=redis`, Redis persistence must be enabled for counters to survive Redis restarts; deleting or resetting Redis loses its counters. `asgp_approval_webhook_deliveries_total` uses atomic database counters. Scrape one backend target for each shared value; do not sum these counters across workers. Decision and approval metrics are also database-backed. The judge state gauge and state-change counter describe the local judge instance in each worker.

### Suggested alerts

- **Audit chain integrity failure (Critical / Page):** `increase(asgp_audit_check_failures_total[5m]) > 0` — indicates possible tampering or corruption in the append-only audit log.
- **Auth-failure rate-limit spike (High):** `rate(asgp_rate_limit_rejections_total{bucket="auth_fail"}[5m]) > 1` — indicates credential guessing or misconfigured client keys.
- **Action rate-limit rejections (Warning):** `rate(asgp_rate_limit_rejections_total{bucket="verify"}[5m]) > 0` — an agent may be looping or hitting configured verify quotas.
- **High block ratio (Warning):** `rate(asgp_decisions_total{outcome="block"}[10m]) / clamp_min(rate(asgp_decisions_total[10m]), 1) > 0.25` — indicates elevated policy violations or prompt-injection attempts.
- **Approval backlog / expirations (Warning):** `asgp_approvals_pending > 20` or `increase(asgp_approvals_expired[15m]) > 5` — human approvers are not resolving escalations in time.
- **Approval webhook failing (Warning):** `increase(asgp_approval_webhook_deliveries_total{result!="sent"}[15m]) > 0` — approvers are not being told that approvals wait.
- **Pipeline p95 latency (Warning):** `histogram_quantile(0.95, sum(rate(asgp_pipeline_latency_seconds_bucket[5m])) by (le)) > 2.0` — check local embedding/Ollama judge health and DB latency.

## Approval notifications (webhook)

ASGP can tell an approver that an approval is waiting (ASGP-87). Set:

- `ASGP_APPROVAL_WEBHOOK_URL`: where to POST the event (https; production mode refuses plain http).
- `ASGP_APPROVAL_WEBHOOK_SECRET`: shared secret for the signature (required with a URL; at least 32 characters in production).
- `ASGP_APPROVAL_WEBHOOK_TIMEOUT_SECONDS`: per-delivery timeout (default 3).

Each new approval sends one `POST` with `X-ASGP-Event: approval.pending`, `X-ASGP-Timestamp` (Unix seconds) and `X-ASGP-Signature: sha256=<hex>`, the HMAC-SHA256 of `<timestamp>.<body>` with the secret. The receiver should recompute it with a constant-time comparison and reject old timestamps. The JSON body has `event`, `approval_id`, `session_id`, `owner` (the key name), `tool_name`, `reason_codes` and `expires_at`, and nothing else: no tool arguments, intent text or tool results. Route it to the owner (for example a chat message pointing at the dashboard); the owner still decides in the dashboard.

Delivery runs on a background thread and never changes or delays a decision. It does not follow redirects and does not retry: a failure is logged and counted in `asgp_approval_webhook_deliveries_total`, and the approval still waits in the dashboard until it expires. Each backend process sends the events for the decisions it made.

## Verification

```powershell
.\.venv\Scripts\python.exe -m pytest backend\tests sdk\tests
.\.venv\Scripts\python.exe -m ruff check backend sdk
cd frontend
pnpm build
pnpm lint
```

### The same checks on PostgreSQL

Production runs `alembic upgrade head` on PostgreSQL, so CI also runs the migrations and the Python test suite there (the `Backend on PostgreSQL` job). To run it locally, start a throw-away PostgreSQL 16 (Docker shown; any local server works), then:

```powershell
docker run --rm -d --name asgp-pg -p 5432:5432 -e POSTGRES_USER=asgp -e POSTGRES_PASSWORD=asgp -e POSTGRES_DB=asgp_test postgres:16
docker exec asgp-pg createdb -U asgp asgp_migrate

# migrations: empty database -> head -> base -> head, then compare models with the migrated schema
$env:ASGP_DATABASE_URL = "postgresql+psycopg://asgp:asgp@localhost:5432/asgp_migrate"
cd backend
..\.venv\Scripts\python.exe -m alembic upgrade head
..\.venv\Scripts\python.exe -m alembic downgrade base
..\.venv\Scripts\python.exe -m alembic upgrade head
..\.venv\Scripts\python.exe -m alembic check
cd ..

# the test suite: every app the tests create uses this database, reset before each test
$env:ASGP_TEST_DATABASE_URL = "postgresql+psycopg://asgp:asgp@localhost:5432/asgp_test"
.\.venv\Scripts\python.exe -m pytest -q backend\tests sdk\tests gateway\tests
docker stop asgp-pg
```

`ASGP_TEST_DATABASE_URL` must point at a database you can throw away: the test run drops and recreates its `public` schema before every test. The Alembic migration tests keep using their own SQLite files; the `alembic` commands above cover PostgreSQL.
