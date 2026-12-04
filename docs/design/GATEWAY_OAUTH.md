# OAuth client authentication for the Streamable-HTTP gateway (ASGP-23)

Status: implemented behind `client_auth: "oauth"`, for team review. The static bearer token stays
the default.

## Problem

In `streamable-http` mode the gateway authenticates MCP clients with one static bearer token
(`ASGP_GATEWAY_BEARER_TOKEN`). Every client shares that secret, so the gateway cannot tell
clients apart. Access cannot be expired or revoked for one client. And the token has no link to
who the client is.

## What the MCP specification asks for

The MCP *Authorization* section (protocol 2025-06-18 onwards, unchanged in 2025-11-25 and
2026-07-28) makes an HTTP MCP server an **OAuth 2.1 resource server**:

- It accepts access tokens issued by a separate **authorization server**. It does not issue
  tokens itself.
- It publishes **protected resource metadata** (RFC 9728) at
  `/.well-known/oauth-protected-resource<path>`, naming its authorization servers, so clients
  can discover where to get a token.
- It answers `401` with `WWW-Authenticate: Bearer … resource_metadata="<url>"` when a token is
  missing or invalid, and `403` (`insufficient_scope`) when the token lacks a required scope.
- It accepts only tokens issued **for itself**. The token's audience must be the server's
  resource URL (RFC 8707 resource indicators), so a token issued for another service cannot be
  replayed here.

## What `mcp` 2.3 provides, and what we add

`mcp.server.auth` provides the resource-server side:

- `TokenVerifier`, the hook that turns a token into an `AccessToken`;
- `BearerAuthBackend` and `RequireAuthMiddleware`, which give the 401/403 answers and the
  `WWW-Authenticate` header;
- `create_protected_resource_routes`, for the RFC 9728 metadata;
- binding each Streamable-HTTP session to the principal that created it, so another token
  holder cannot reuse a session ID.

It ships no verifier for JWTs from an external authorization server. We add
`asgp_gateway.oauth.JWTTokenVerifier`, which uses PyJWT (already a dependency of `mcp`).

## Design

**Where tokens come from.** From any OAuth 2.1 / OpenID Connect authorization server that issues
JWT access tokens (RFC 9068): Keycloak, Microsoft Entra ID, Auth0, Okta and so on. The gateway
is configured with:

- `issuer`: the authorization server's issuer;
- `jwks_url`: where the server publishes its signing keys;
- `resource_url`: the gateway's own public MCP URL, which every token's `aud` must contain;
- `required_scopes` (optional).

A client gets a token from that server, through any grant the server allows (for example
authorization code with PKCE for a desktop host, or client credentials for an agent service),
and sends it as `Authorization: Bearer <token>`.

**How a token is checked.** On every HTTP request, locally, with no call to the authorization
server:

| Check | Rejected with |
|---|---|
| Header present, `Bearer` scheme | 401 |
| `alg` is one of the configured asymmetric algorithms (never `none` or HMAC) | 401 |
| Signature valid with the key named by `kid` in the published key set | 401 |
| `iss` equals `issuer` | 401 |
| `aud` contains `resource_url` | 401 |
| `exp` in the future, `nbf` (if present) in the past, with `leeway_seconds` (default 30) | 401 |
| All `required_scopes` in `scope` / `scp` | 403 |

Any error while checking, including a key set that cannot be fetched, rejects the token
(fail closed).

The key set is cached for `jwks_cache_seconds` (default 300). A token signed with an unknown
`kid` triggers one early refetch, at most every 30 s, so key rotation works without a restart
and a flood of bad tokens cannot hammer the authorization server. `jwks_url` must be `https`,
except on a loopback host.

**How a token maps to an ASGP agent and session.** The OAuth token authenticates the *MCP client
to the gateway*. ASGP authorization is unchanged:

- **The ASGP agent** is still the gateway's own agent key (`ASGP_AGENT_KEY`). The authorization
  server never sees ASGP keys, and a token never becomes an ASGP key.
- **The ASGP session** is chosen as before. Either every client shares `asgp.session_id`, or,
  with `per_client_sessions`, each client names its human-confirmed session and intent token in
  the `X-ASGP-Session` / `X-ASGP-Intent-Token` headers. A token therefore never widens what a
  client may do: every tool call is still checked against a human-confirmed, signed intent.
- **The principal** (`iss`, `sub`, client ID) is bound by `mcp` to the MCP session the client
  creates. A different principal using that session ID is refused, so per-client ASGP guards,
  which are keyed by MCP session, cannot be taken over with another valid token.

Mapping token claims directly to ASGP sessions (for example a `asgp_session` claim) was left
out. It would let the authorization server, not the human who confirmed the intent, decide
which session a client uses.

**Expiry and revocation.**

- **Expiry** is enforced per request from `exp`. Once a token expires, the client must get a new
  one from the authorization server.
- **Revocation** relies on short-lived access tokens, which the authorization server's token
  lifetime controls: the gateway does not call token introspection (RFC 7662) on every request.
  Rotating or removing a signing key at the authorization server invalidates every token signed
  with it within `jwks_cache_seconds`.
- **For an immediate stop** of one client, revoke the client at the authorization server and
  keep token lifetimes short (minutes). The ASGP side can still end a session at once: block
  the session or revoke its intent in ASGP, which every call checks.

**Modes.**

- `client_auth: "static"` (default): unchanged. `ASGP_GATEWAY_BEARER_TOKEN` is checked when
  set, and a non-loopback bind is refused without it.
- `client_auth: "oauth"`: the settings above are required.
  - The static token must not also be set; the gateway refuses to start rather than guess which
    one applies.
  - A non-loopback bind is allowed, because every request is authenticated.
  - It only applies to `streamable-http`; stdio has no HTTP layer, and the host that starts the
    process is the client.

## Not in this change

- Token introspection (RFC 7662), for opaque, non-JWT tokens.
- Discovering `jwks_url` from the issuer's metadata (RFC 8414 / OpenID discovery). It is
  configured explicitly, so start-up makes no network call.
- The gateway acting as an authorization server, or proxying dynamic client registration.
- Per-scope tool filtering. Scopes gate access to the gateway as a whole; what a client may do
  is decided by ASGP.
