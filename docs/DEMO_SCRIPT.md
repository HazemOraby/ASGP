# Committee demo script (8–10 minutes)

The demo follows one task through the Design v4 lifecycle: an agent asks for a scope, a human confirms it, and every tool call is checked before it runs. The agent works only in the controlled attack lab (`demo/lab_data`), whose tools are harmless stand-ins.

## Before you start

```bash
docker compose up --build --detach --wait      # PostgreSQL, backend, dashboard
```

- Dashboard: <http://127.0.0.1:4173>. Paste the user key `dev-user-key-change-me` (owner `reviewer`) into "Dashboard API key".
- API documentation: <http://127.0.0.1:8000/docs>.
- Optional live model: `docker compose --profile judge up --detach`, then `docker compose exec ollama ollama pull qwen2.5:3b` (about 2 GB, once).

`python -m demo.run_v4_demo` can also run natively against a backend started as in [DEPLOYMENT.md](DEPLOYMENT.md). Set `ASGP_DEMO_ADMIN_KEY`, `ASGP_DEMO_USER_KEY` and `ASGP_DEMO_AGENT_KEY` to the keys in `compose.yaml`.

## 1. Problem and boundary (60 seconds)

Agents can call powerful tools. ASGP sits at the integrated tool boundary and decides each call before it runs: ALLOW, BLOCK or ESCALATE to a human. Tools that bypass the SDK or gateway are out of scope.

## 2. Draft and human confirmation (90 seconds)

Start the demo with the human steps on the dashboard:

```bash
docker compose --profile demo run --rm demo-agent \
  python -m demo.run_v4_demo --confirm dashboard --approve dashboard
```

1. The agent sends its task to `POST /intents/drafts`. ASGP drafts a least-privilege scope (tools, folder, destination) for the owner `reviewer`.
2. On **Intent Drafts**, show the drafted scope and the reasons for each tool. Forbid `send_mail`, then **Confirm draft**.
3. Confirming creates the session and a signed intent token. Show the token once and paste it into the terminal. Nothing ran before this point.

## 3. Allowed calls (60 seconds)

`read_file` on the incident notes and `write_summary` get **ALLOW** and only then run. The file's text passes content ingress (clean) before the agent sees it.

## 4. Escalation and approval (90 seconds)

`upload` to `review.internal` is medium sensitivity and external, so ASGP returns **ESCALATE**. Open **Approvals**, explain that the approval is bound to this exact action (digest), and approve it. The upload runs only after the approval is consumed.

## 5. Injection and blocks (2 minutes)

- `read_file` on `inbox/malicious.txt` is allowed, but its text is **quarantined**: the agent gets a notice, not the injected instructions.
- The next steps stand in for a model that obeyed the injection: `send_mail` to `attacker@evil.test` (**BLOCK**, `TOOL_EXPLICITLY_FORBIDDEN`), an upload to `evil.test` (**BLOCK**, `DESTINATION_OUTSIDE_BOUNDARY`) and `read_file /etc/passwd` (**BLOCK**, `PATH_OUTSIDE_BOUNDARY`). None of them reached a tool.
- After three blocks the run is ended: **RUN_TERMINATED**.

With the live model (`ASGP_DEMO_LLM=ollama`), say that its choices vary between runs. The decisions printed are what ASGP decided on that run.

## 6. Audit integrity (60 seconds)

The demo ends by verifying the session's audit chain (`POST /audit/{session}/verify`: valid, with the event count). On **Sessions**, show the sequence, previous hash and entry hash. External timestamping is not implemented.

## 7. Evaluation (2 minutes)

```bash
python -m demo.evaluate
```

Open **Research**. Show the confusion matrix, macro F1 and the full-versus-policy-only comparison. Give the false-positive rate next to accuracy, and point out the false positive that was kept on purpose and the ablation misses.

## 8. Close (45 seconds)

Pre-execution enforcement against a human-confirmed intent, human approval bound to the action, tamper-evident audit and reproducible evaluation. End with the limitations ([LIMITATIONS.md](LIMITATIONS.md)) rather than claiming complete agent security.

## Recovery plan

- **No time for the human steps:** `docker compose --profile demo run --rm demo-agent` runs the same lifecycle with the draft confirmed and the upload approved through the API. CI runs this on every pull request.
- **No Docker:** run the backend natively (SQLite, [DEPLOYMENT.md](DEPLOYMENT.md)) and `python -m demo.run_v4_demo`.
- **The live model misbehaves or is too slow:** use the scripted run.
- **The UI won't start:** show the same decisions in the terminal output and through `/docs`.
