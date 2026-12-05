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
- **Nothing else is published.** The backend and PostgreSQL have no host ports. PostgreSQL sits on an internal Docker network (`data`) that has no route in or out; only the backend joins both networks.
- **Non-root, locked-down containers.** PostgreSQL runs as uid 70, the backend as uid 10001 and nginx as uid 101. Every container has a read-only root filesystem (writable `tmpfs` only where needed), no Linux capabilities and `no-new-privileges`.
- **Secrets are required.** `POSTGRES_PASSWORD`, `ASGP_API_KEYS`, `ASGP_INTENT_SIGNING_KEY` and `ASGP_PUBLIC_ORIGIN` have no defaults, so Compose refuses to start without them. `deploy/prod.env` and `deploy/certs/` are git-ignored. The backend runs with `ASGP_ENVIRONMENT=production` (see Production mode).
- **Pinned base images.** Every base image is pinned as `tag@sha256:<digest>`. The digest is the multi-arch index, so a re-pushed tag can't change what gets built. Dependabot (`docker` and `docker-compose` in `.github/dependabot.yml`) opens a weekly pull request when a digest changes. To bump one by hand, run `docker buildx imagetools inspect postgres:17-alpine --format '{{json .Manifest.Digest}}'` and replace the digest after `@` in `compose.yaml`, `compose.prod.yaml`, `backend/Dockerfile`, `Dockerfile.demo`, `frontend/Dockerfile` and `frontend/Dockerfile.prod`, wherever that image appears.
- **Real client addresses.** uvicorn trusts `X-Forwarded-For` only from the edge network's subnet (`FORWARDED_ALLOW_IPS=172.30.10.0/24`), never `*`. See "Running behind a reverse proxy".

Certificates: `deploy/certs/fullchain.pem` and `privkey.pem` are mounted read-only into nginx, which runs as uid 101 and must be able to read the key. `prod_setup.py cert` writes a self-signed certificate for local tests (browsers warn about it). For a real host, use a certificate from your CA or Let's Encrypt, and `sudo chown 101 deploy/certs/privkey.pem && chmod 600 deploy/certs/privkey.pem`. Restart `edge` after renewing it.

Not included: the Ollama judge (add the `ollama` service from `compose.yaml` on the `data` network if needed), and backups (ASGP-66). The production stack is checked in CI by the `Production stack` job (on `main`, and on pull requests labelled `run-compose`).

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

## Shared rate limits across workers

The default `ASGP_RATE_LIMIT_BACKEND=memory` keeps limits inside one process. Use it for a single worker. For multiple uvicorn workers, containers, or replicas, install the optional Redis dependency and point every backend instance at the same Redis server:

```powershell
.\.venv\Scripts\python.exe -m pip install -e '.\backend[redis]'
$env:ASGP_RATE_LIMIT_BACKEND = "redis"
$env:ASGP_RATE_LIMIT_REDIS_URL = "redis://redis.internal:6379/0"
```

Redis makes the sliding window atomic across workers and uses Redis server time, so host clock skew does not change a limit. If Redis is unavailable, protected requests fail closed with `503`; an already-rejected login still returns its original `401`. Keep Redis reachable only on a private network and monitor its availability.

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
