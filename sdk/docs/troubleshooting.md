# Troubleshooting ASGP SDK integrations

Start with the guard's reason codes and the session owner's audit trail. The backend validates
the current session, registration and policies independently of any local intent-token check.
Keep API keys, tokens and raw tool content out of logs.

| Reason or symptom | What to check |
| --- | --- |
| `UNKNOWN_SESSION`, `SESSION_NOT_ACTIVE` | Use the active session created from the confirmed draft. A revoked session needs a new human-confirmed session. |
| `UNREGISTERED_TOOL`, `UNKNOWN_TOOL` | Match the registered tool name and the adapter's dispatch name, including any prefix. |
| `TOOL_OUTSIDE_SCOPE`, `TOOL_EXPLICITLY_FORBIDDEN` | Review the confirmed intent and the proposed action with the session owner. Only the owner can authorize a scope change, subject to policy. |
| `SESSION_AGENT_MISMATCH` | The session is bound to another agent key (the one that drafted it, or the one the owner named). Use that key, or draft a new session with this one. |
| `PATH_NOT_ABSOLUTE` | Pass absolute paths to tools with path parameters. A relative path depends on the tool's working directory, which ASGP can't see. |
| `PATH_OUTSIDE_BOUNDARY`, `DESTINATION_OUTSIDE_BOUNDARY` | Check the actual argument against the approved paths or destinations. Use a permitted target or ask the owner to review the scope. |
| `INTENT_TOKEN_MISSING`, `INTENT_TOKEN_UNAVAILABLE` | Pass the signed token returned on confirmation, or check the token file or provider. The agent must not use the human API key. |
| `INTENT_TOKEN_MALFORMED`, `INTENT_TOKEN_INVALID_SIGNATURE`, `INTENT_TOKEN_SESSION_MISMATCH` | Confirm the token came from the same trusted backend and belongs to this session. Check the public key used for local verification. |
| `INTENT_TOKEN_EXPIRED`, `INTENT_TOKEN_STALE` | Have the owner reissue via `POST /api/v1/intents/sessions/{session_id}/token`. Refresh the token provider and the client anchor hash if the confirmed intent changed. |
| `SIGNATURE_FIELDS_MISSING`, `INVALID_SIGNATURE`, `INTENT_ANCHOR_MISMATCH` | Check the configured request signer, registered agent public key and the latest session's anchor hash. The request signature and the intent token are separate. |
| `APPROVAL_TIMEOUT`, `APPROVAL_EXPIRED`, `APPROVAL_CONSUMED` | Open the session owner's approvals view. If still needed and intended, request the action again as a fresh call, then have the owner review it. |
| `APPROVAL_REJECTED` | Respect the decision. Ask the human to clarify before attempting a different action. |
| `ASGP_RATE_LIMITED` | Wait for the retry interval where available and reduce request concurrency. Treat the tool as blocked until successful verification. |
| `ASGP_UNAVAILABLE`, `ASGP_VERIFICATION_ERROR` | Check the backend URL, connectivity and server logs. The sync client's `check_backend()` can confirm reachability and version at startup. |
| `ASGP_REQUEST_REJECTED`, HTTP `401` / `403` | Check the API key and its role. Use the agent key to verify and consume approvals; use the session owner's human key to resolve them. |
| `RUN_TERMINATED`, `RUN_TERMINATED_ASGP_UNAVAILABLE` | Stop the run. Inspect the repeated blocks or transport failures before starting another run. |
| Result withheld or quarantined | Check the findings and source. Use a clean replacement, or fix scanner availability and retry only when safe. Never hand the original to the model. |
