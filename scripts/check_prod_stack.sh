#!/usr/bin/env bash
# Check a running production stack (ASGP-63): what is reachable, as which user, over what.
# Usage: scripts/check_prod_stack.sh [env-file]   (default deploy/prod.env; the stack must be up)
set -euo pipefail

ENV_FILE="${1:-deploy/prod.env}"
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a
HTTPS="https://localhost:${ASGP_HTTPS_PORT:-443}"
HTTP="http://localhost:${ASGP_HTTP_PORT:-80}"
COMPOSE=(docker compose -f compose.prod.yaml --env-file "$ENV_FILE")
key() { tr ',' '\n' <<<"$ASGP_API_KEYS" | grep "^$1:" | head -1 | cut -d: -f3; }
fail() { echo "FAIL: $*" >&2; exit 1; }
pass() { echo "ok: $*"; }

code() { curl -sk -o /dev/null -w "%{http_code}" "$@"; }

[[ $(code "$HTTPS/") == 200 ]] || fail "dashboard over https"
curl -sk "$HTTPS/" | grep -q 'id="root"' || fail "dashboard page"
[[ $(code "$HTTPS/approvals") == 200 ]] || fail "dashboard route falls back to index.html"
pass "dashboard over https"

redirect=$(curl -s -o /dev/null -w "%{http_code} %{redirect_url}" "$HTTP/approvals")
[[ $redirect == "301 https://localhost/approvals" ]] || fail "http redirect: $redirect"
pass "http only redirects to https"

# Exactly one copy of each on the dashboard and on the API (the backend sets them too).
for path in / /api/v1/health; do
  headers=$(curl -sk -D - -o /dev/null "$HTTPS$path")
  for header in Strict-Transport-Security X-Content-Type-Options X-Frame-Options Content-Security-Policy Referrer-Policy; do
    count=$(grep -ci "^$header:" <<<"$headers" || true)
    [[ $count == 1 ]] || fail "$path: $count $header header(s), expected 1"
  done
done
pass "security headers, one of each"

curl -sk "$HTTPS/api/v1/health" | grep -q '"asgp-backend"' || fail "API health through /api/"
[[ $(code "$HTTPS/api/v1/sessions") == 401 ]] || fail "API without a key must be 401"
[[ $(code -H "X-ASGP-Key: $(key user)" "$HTTPS/api/v1/sessions") == 200 ]] || fail "API with the user key"
pass "API through the edge, keys required"

curl -s -m 3 -o /dev/null http://localhost:8000/api/v1/health && fail "backend port 8000 is published"
(exec 3<>/dev/tcp/127.0.0.1/5432) 2>/dev/null && fail "PostgreSQL port 5432 is published"
(exec 3<>/dev/tcp/127.0.0.1/6379) 2>/dev/null && fail "Redis port 6379 is published"
pass "backend, database and redis not published"

"${COMPOSE[@]}" exec -T postgres sh -c 'wget -q -T 4 -O /dev/null http://1.1.1.1' 2>/dev/null \
  && fail "the database network has a route out"
pass "database network is internal"

for service in postgres redis backend edge; do
  uid=$("${COMPOSE[@]}" exec -T "$service" id -u | tr -d '\r')
  [[ $uid != 0 ]] || fail "$service runs as root"
  "${COMPOSE[@]}" exec -T "$service" sh -c 'touch /.asgp-write-test' 2>/dev/null \
    && fail "$service root filesystem is writable"
  pass "$service runs as uid $uid on a read-only root filesystem"
done

# Multi-worker backend and Redis rate-limit store (ASGP-84).
expected_workers=$("${COMPOSE[@]}" exec -T backend python -c 'from app.core.config import resolve_workers; print(resolve_workers())' | tr -d '\r')
[[ $expected_workers =~ ^[0-9]+$ && $expected_workers -ge 2 ]] \
  || fail "expected >= 2 backend workers, got '$expected_workers'"
# Uvicorn uses multiprocessing spawn: workers have spawn_main in their command line,
# not uvicorn. Count only worker children of the uvicorn supervisor, excluding its
# resource tracker and this probe.
running_procs=$("${COMPOSE[@]}" exec -T backend python -c '
import os, pathlib
me = os.getpid()
processes = {}
for p in pathlib.Path("/proc").iterdir():
    if not p.name.isdigit() or int(p.name) == me:
        continue
    try:
        command = (p / "cmdline").read_bytes()
        status = (p / "status").read_text()
        parent = int(next(line.split()[1] for line in status.splitlines() if line.startswith("PPid:")))
        processes[int(p.name)] = (parent, command)
    except (FileNotFoundError, ProcessLookupError):
        continue
supervisors = {pid for pid, (_, cmd) in processes.items() if b"uvicorn" in cmd}
workers = [pid for pid, (parent, cmd) in processes.items()
           if parent in supervisors and b"multiprocessing.spawn" in cmd]
print(len(supervisors) + len(workers) if len(supervisors) == 1 else 0)
' | tr -d '\r')
expected_procs=$((expected_workers + 1))
[[ $running_procs == "$expected_procs" ]] \
  || fail "expected $expected_procs uvicorn processes (1 supervisor + $expected_workers workers), found $running_procs"
redis_pong=$("${COMPOSE[@]}" exec -T redis redis-cli ping | tr -d '\r')
[[ $redis_pong == "PONG" ]] || fail "redis health ping returned '$redis_pong'"
pass "backend runs $expected_workers uvicorn workers sharing Redis rate limits"

echo "Production stack checks passed."
