> ASGP-61: production requires trusted HTTPS. The loopback-only HTTP Compose development
> dashboard works directly; set E2E_DASHBOARD_URL=http://127.0.0.1:4173 for that recipe.
> See docs/DASHBOARD_SIGN_IN.md. CI tests both HTTP Compose and trusted HTTPS.

# Dashboard end-to-end tests (Playwright)

`dashboard.spec.ts` drives the real dashboard in Chromium against the Compose stack (ASGP-69).
The Design v4 demo agent runs with `--confirm dashboard --approve dashboard`, so the human steps
happen in the browser:

1. Sign in with the user's key and confirm the agent's draft in **Intent Drafts**. Then hand the
   intent token shown there to the agent.
2. Approve the escalated `upload` in **Approvals**. The agent then finishes its run.
3. The **command center** shows the user's blocked actions (the count from the API) and a
   valid audit chain. The session page shows a verified chain and the session's blocks.
4. Sign in with **another user's key**. It sees no session, approval or draft. The API answers
   404 to that key and to the admin key for the session, its audit and its risk.

CI runs it in the `dashboard-e2e` job, on `main` and on pull requests labelled `run-compose`. When
it fails, screenshots, traces and the HTML report are uploaded as the `dashboard-e2e` artifact.
Open a trace with `pnpm exec playwright show-trace <trace.zip>`.

## Run it locally

```bash
# from the repository root: the Compose defaults plus a second user
export ASGP_API_KEYS="admin:ops:dev-admin-key-change-me,user:reviewer:dev-user-key-change-me,user:other:dev-other-key-change-me,agent:demo-agent:dev-agent-key-change-me"
docker compose up --build --detach --wait
docker compose --profile demo build demo-agent

cd frontend
pnpm install
pnpm exec playwright install chromium
pnpm exec playwright test
```

Settings (environment variables):

| Variable | Default |
|---|---|
| `E2E_DASHBOARD_URL` | `https://localhost:4173` |
| `E2E_API_URL` | `http://127.0.0.1:8000/api/v1` |
| `E2E_USER_KEY`, `E2E_ADMIN_KEY`, `E2E_OTHER_USER_KEY` | the development keys above |
| `E2E_DEMO_COMMAND` | `docker compose --profile demo run --rm -T --no-deps -e PYTHONUNBUFFERED=1 demo-agent python -m demo.run_v4_demo --base-url http://backend:8000 --confirm dashboard --approve dashboard` |

## Record the README GIF

With `E2E_RECORD` set, the owner-flow test runs slowed down in a 1280x800 window and takes
screenshots one after another, marking seven checkpoints (sign-in, the draft under review,
confirmed, the approval, approved, the command center, the verified session). Capture pauses while
the intent token is on screen, and the key is typed into a masked field, so no credential is ever in
a frame. `scripts/make_demo_gif.py` then merges identical frames, holds each checkpoint for two
seconds and writes the GIF with one palette, at full size, so the text stays sharp.

```bash
E2E_RECORD=1 pnpm exec playwright test --grep "owner confirms"
cd .. && python scripts/make_demo_gif.py frontend/e2e-results/<the owner test's folder>/frames docs/assets/asgp-demo.gif
```

Record against a fresh stack (`docker compose down -v` first) so the dashboard shows only the demo run.
