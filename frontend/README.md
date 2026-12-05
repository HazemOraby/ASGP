# ASGP dashboard

The React dashboard shows session risk, audit events, pending human approvals and the local evaluation report. It runs locally and does not call an external AI API. See `../docs/DASHBOARD_UI_DECISION.md` for the UI library choice.

## Run

```bash
pnpm install --frozen-lockfile
pnpm dev
```

Start the backend on loopback port 8000. Configure a locally trusted HTTPS certificate with `ASGP_TLS_CERT` and `ASGP_TLS_KEY` before `pnpm dev`, then sign in with your own user/admin key. The browser stores only an expiring HttpOnly session cookie; it never saves the API key in web storage. Account offers Change key and Sign out, which revoke the session server-side. The default API path is `/api/v1` through the local proxy. See [HTTPS transport and production setup](../docs/DASHBOARD_SIGN_IN.md), including optional `VITE_API_URL` and `ASGP_API_PROXY_TARGET` settings.

## Navigation and states

- `/` shows the command center.
- `/sessions` and `/sessions/<session-id>` show sessions and their audit events.
- `/events/<event-id>` opens an event's detail drawer.
- `/approvals` and `/approvals/<approval-id>` show pending approvals; an Approve button stays disabled when the matching audit event, safe arguments and escalation reasons cannot be loaded.
- `/intent-drafts` lists drafts owned by the current user. Review the proposed scope, edit the permissions, then confirm or reject. Confirmation creates a session and shows its intent token on request.
- `/policies` lists global and personal policies. Create personal deny rules or pre-approvals with a registered eligible tool, destination pattern and expiry. Your own rules can be disabled, or deleted after a second click (ASGP-10); global rules are changed by an administrator through the API.
- `/research` shows the locally generated evaluation report.

Each view has an empty state and shows loading and API errors. Drafts and policies have their own refresh controls. Session and audit data refresh every 30 seconds and on tab return. The light and dark palettes follow the system preference. No remote font request is needed.

## Verify

```bash
pnpm build
pnpm lint
pnpm test
```

`pnpm test` runs the Vitest suite (`src/**/*.test.tsx`, jsdom, the API mocked at `fetch`). It covers the behaviour that is part of the security model: Approve stays disabled until the action details load, only redacted arguments are shown, decisions go to the exact approval, unauthorized answers are shown, and the approval queue refreshes every 5 s. CI runs it in the frontend job.

`pnpm exec playwright test` runs the end-to-end suite in a real browser against the Compose stack: sign in, confirm the demo's draft, approve the upload, check the command center's blocks and audit chain, and check that another user's key sees none of it. See [e2e/README.md](e2e/README.md). CI runs it in the `dashboard-e2e` job.
