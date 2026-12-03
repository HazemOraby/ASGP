# Limitations and honest security claims

ASGP is a graduation-project prototype, not a universal agent sandbox.

- It only governs tool calls routed through its SDK adapters or MCP gateway. Direct code execution, an unwrapped tool, or a custom LangGraph node that calls tools itself is outside its control. The MCP gateway is bypass-resistant only if upstream servers are reachable solely through it.
- `check_coverage` (one per SDK adapter) reports unwrapped tools, hosted tools, MCP servers attached to an agent, permission settings that skip the ASGP callback, and custom LangGraph nodes it cannot see into. It is advisory: it reads the configuration, not the code, so a node or callback that calls a tool directly, or a tool added after the check, is not caught. "Nothing found" is not a proof that there is no bypass.
- The start-of-run intent check (`ToolGuard.check_intent` / `require_intent`, and `ASGPMiddleware(require_intent=True)`) only reads the token: it catches a missing, unreadable, expired or other-session token (and a bad signature when given the public key) before the model starts. It cannot know whether the session was revoked or its intent changed since; the backend still checks every call. It is built into the LangChain middleware only; with the other adapters, call `guard.require_intent()` before starting the run.
- Prompt-injection detection is deterministic and pattern-based. It can miss paraphrases and can flag benign quotations.
- The default intent-alignment provider is a local lexical mock. The hashing and sentence-transformers embedding providers use **untuned** calibration thresholds; they have not been evaluated on the dataset yet.
- The local LLM judge (Ollama) has not been evaluated; no accuracy or latency numbers are claimed for it. It only runs in the gray zone and fails closed to ESCALATE.
- Risk thresholds and sensitivity weights are design choices validated on the included lab, not calibrated on real incident prevalence.
- Session risk is simple accumulated state; it is not user identity, reputation, or forensic attribution.
- Signatures prove request origin and integrity, not that an action is safe.
- Authentication is static API keys with three roles (admin, user, agent). There are no individual user accounts, key rotation endpoint or SSO; the dashboard stores its key in the browser's localStorage.
- Ownership is the **name** in the API key entry (`role:name:key`), not an account. Two keys with the same name are the same owner, whatever their role, so every person needs a unique name. Renaming a key's name cuts its holder off from the sessions, rules and pre-approvals created under the old name.
- Sessions created before migration 0008 have no owner. The migration revokes the active ones, and no key can open them through the API any more (they answer 404); their data stays in the database.
- Owner-only access is enforced by the API. Whoever can read the database or the server still sees everything, and `ASGP_AUTH_MODE=disabled` (development and tests only, refused in production) treats every caller as one built-in principal.
- An administrator cannot see or resolve another user's approvals. If the owner is away, the approval expires and the tool does not run.
- An intent draft belongs to the human it names (`owner`): only that user key can read, confirm or reject it, and the agent key that created it can read its status. An agent names the owner by the key's **name**, so an agent key can draft for any configured user; nothing ties an agent to particular users. Drafts created before migration 0009 have no owner: pending ones are expired by the migration, and no key can open any of them (404).
- Policies, user rules and pre-approvals can be created and listed but not edited, disabled or deleted through the API. A pre-approval ends only at its expiry, and there is no upper limit on how far in the future that expiry may be.
- Pre-approvals reach only escalations that the high-impact floor alone caused. With the current risk table that means a low-sensitivity tool in the `external` category; a tool registered as medium or high sensitivity escalates by score first and is not relaxed.
- Registering a tool again (the MCP gateway does this at start-up when `register_tools` is on) replaces the whole definition, so it clears a `preapprovable` flag that was set earlier.
- Policy names are unique across all users, so a "name already exists" answer shows that someone uses that name.
- One destination value is matched as a whole. The session boundary check accepts a string that ends in an allowed domain, so a tool that splits one string into several recipients (`"x@evil.test,y@allowed.test"`) can be misled; tools should take recipients as a list. Pre-approval matching refuses such values.
- Intent tokens are bearer tokens bound to one session and anchor version. If `ASGP_INTENT_SIGNING_KEY` is not set, an ephemeral key is generated and tokens die with the process.
- An expired or stale intent token blocks every call but, by design, does not count toward ending the session or raise its risk (ASGP-28), so an agent left running with an expired token keeps receiving blocks until the owner renews the token or revokes the session. Renewal needs the owner; with a fixed `ASGP_INTENT_TOKEN` the gateway also needs a restart (a token file does not).
- The rule-based scope drafter is a heuristic; the human must read the drafted scope (including any folders or destinations the agent proposed) before confirming.
- Fail-closed defaults cost usability: a parameter named like a destination (`email`, `to`, `url`, …) is blocked when the session has no allowed destinations, even when it is only a lookup key. Tools can declare `destination_parameters` / `path_parameters` explicitly.
- PostgreSQL, local CORS, and Docker defaults are for a private demonstration environment.
- Hash chaining makes detectable changes evident where continuity is available; it does not provide an external immutable timestamp or prevent database deletion.
- The 19-seed (95-case) dataset is too small to support broad statistical claims, and seven seeds were written after the branch changes to exercise them. Reported rates apply only to the included labeled scenarios.
- Tool results are scanned only when result scanning is enabled in an adapter or the gateway; scanning uses the same pattern-based detector.
- The SDK retries a verification after a connection error. If the connection drops after ASGP has already received and recorded the request (for example, it is reset while the reply is being read), the retry is a new signed request. The audit log then shows two verified decisions for one tool call. Nothing runs without a decision; only the audit count is off by one.

These constraints are part of the final result and should be stated during the defense.
