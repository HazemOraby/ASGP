> ASGP-61: browser authentication now requires trusted HTTPS for dashboard and API.
> Follow `docs/DASHBOARD_SIGN_IN.md`; the former HTTP-only Compose browser recipe below
> needs a trusted TLS reverse proxy before running. Do not bypass certificate validation.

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

The owner-flow test also captures six numbered PNG frames when E2E_RECORD is set,
before the intent token is revealed and after it is hidden by navigation. The README
animation is made from these actual UI checkpoints. Never include raw credentials or
an expanded intent token in a recording.

```bash
E2E_RECORD=1 pnpm exec playwright test   # slowed down, one video.webm per test in e2e-results/
ffmpeg -i e2e-results/dashboard-the-owner-*/video.webm \
  -vf "fps=8,scale=1100:-1:flags=lanczos,split[a][b];[a]palettegen[p];[b][p]paletteuse" \
  ../docs/assets/asgp-demo.gif
```
