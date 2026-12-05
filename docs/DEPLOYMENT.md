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

To choose a different Ollama model, set `ASGP_JUDGE_MODEL` before running `docker compose --profile judge up`.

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
