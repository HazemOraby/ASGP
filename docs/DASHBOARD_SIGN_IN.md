# Dashboard sign-in (ASGP-61)

Apply Alembic migration 0012 before starting the backend. Browser sessions live in the shared
SQL database, so expiry and logout work across workers and restarts. Tokens are random opaque
256-bit credentials; only their SHA-256 digests, the configured key digest and principal name/role are stored.
Sessions expire after eight hours without sliding renewal. Removing the configured key also
invalidates its sessions. There is no browser login with authentication disabled or agent keys.

The first visit checks the session and displays sign-in when absent. Enter a user/admin key;
it is sent once, never persisted or bundled. Legacy `asgp.apiKey` entries are removed from both
browser stores without reading them. Account > Change key revokes the old session before
returning to sign-in; Sign out does the same. Failed logout keeps the account visible with a
retry message. Session expiry or revocation returns the UI to sign-in.

## HTTPS transport

The `__Host-asgp-session` cookie always has Secure, HttpOnly, Path=/ and SameSite=Strict,
with no Domain. Production rejects plain HTTP even on loopback.
Outside production, HTTP is accepted only for the exact hosts localhost, 127.0.0.1
or ::1. This development path uses asgp-session (HttpOnly, SameSite=Strict, Path=/,
no Domain, not Secure), so browsers can send it on loopback HTTP. Other HTTP hosts
are rejected. HTTPS always uses the Secure __Host- cookie.

For the one-command development stack, run docker compose up --build and open
http://127.0.0.1:4173; sign in with dev-user-key-change-me. The frontend service
proxies /api/v1 to http://backend:8000, preserving the browser's loopback Host.
Use the same HTTPS origin for dashboard and API. The default API path is `/api/v1`.
Production must terminate HTTPS at a trusted reverse proxy, forward `/api` to the backend,
and set X-Forwarded-Proto=https. Configure uvicorn trusted proxy IPs to that proxy only;
never trust arbitrary client-supplied forwarded headers. The browser must trust the certificate.

For native development, issue a locally trusted localhost certificate (for example with mkcert),
set ASGP_TLS_CERT and ASGP_TLS_KEY to its PEM certificate/key paths and run `pnpm dev`.
Vite serves HTTPS and proxies `/api` to the loopback backend at port 8000, setting the HTTPS
forwarded protocol only when TLS is enabled. The same proxy is available with `pnpm preview`;
ASGP_API_PROXY_TARGET optionally selects a different backend address. Uvicorn must trust loopback proxy headers (its
default). Keep the backend bound to loopback in this setup. Certificate/private-key files are
local configuration and must never be committed. Loopback HTTP is also supported for development.

If using a separate API origin, build with VITE_API_URL pointing to its HTTPS `/api/v1`, use
HTTPS on both origins within the same site (Strict cookies will not cross sites), and configure
ASGP_ALLOWED_ORIGINS to the exact trusted dashboard origin. No wildcard origins. Requests
include credentials; API CORS permits credentials and the X-ASGP-Browser header.

## CSRF and roles

Sign-in, logout and every unsafe cookie-authenticated request require X-ASGP-Browser: 1.
HTML forms cannot supply that header; cross-origin scripts require an allowed CORS preflight.
Only trusted dashboard origins may be allowed. SameSite=Strict adds browser enforcement.
API keys remain supported for SDK/gateway clients. Browser sessions resolve to the same human
principal, preserving owner-only 404s (including admins) and agent-only verify/consume checks.
The session endpoint uses Cache-Control: no-store.

## Validation evidence

Native validation on Windows used Edge over trusted localhost HTTPS, the real FastAPI
backend and migrated SQLite (not mocked API responses). Nine Playwright tests passed:
the full draft/confirm/approval/demo/audit flow, owner isolation, session login/reload,
invalid credentials, cookie flags, browser storage, Change key and logout with stale-cookie
rejection, plus six theme combinations. The focused session/rate-limit suite passed 15 tests.
The README GIF contains six screenshots captured from that real browser flow; no intent
token or API key is shown. ASGP-68's latest branch is integrated; merge PR #110 first.

Existing valid browser cookies retain access under failed-authentication IP lockout,
just as valid API keys do. Invalid or expired cookies do not lift lockout.

The browser CI job now provisions a disposable localhost certificate, trusts it in Chromium
NSS and serves a native HTTPS Vite preview against the Compose backend. This workflow
runs separately in the labelled PR CI job. Local validation did not use Docker.
