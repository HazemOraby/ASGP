# Security policy

ASGP is a security control, so we take reports about it seriously. Thank you for helping.

## Report a vulnerability privately

Please **do not open a public issue** for a vulnerability. Use GitHub's private reporting instead:
open the repository's **Security** tab and choose **Report a vulnerability**. Only the
maintainers see the report.

Include what you can:

- the component (backend, SDK, MCP gateway, dashboard, Docker setup) and the commit or version;
- what an attacker can do, and the steps or a proof of concept to reproduce it;
- any logs or configuration needed (remove real keys and personal data first).

We aim to acknowledge a report within 7 days and to agree on a fix and a disclosure date with you.
We credit reporters in the advisory unless you ask us not to.

## Supported versions

Fixes go to `main` and to the latest release. Older releases do not get security fixes.

## In scope

- A tool call that ASGP allows although it should block or escalate it (a bypass of the pipeline, a
  boundary, the intent token, request signatures or human approval).
- Fail-open behaviour: an error, timeout or invalid input that leads to ALLOW.
- Breaking owner-only access: reading or acting on another user's sessions, approvals, audit,
  risk or findings, or an agent approving its own escalation.
- Tampering with the audit chain without detection, or secrets that reach logs or the audit.
- Untrusted content that reaches the model, or the local LLM judge, without being scanned.

## Out of scope

- The development keys and passwords in `compose.yaml` and the demo (they are documented as
  development-only).
- Tools or code paths that do not go through the SDK or the gateway: ASGP does not claim to
  govern them (see [LIMITATIONS.md](docs/LIMITATIONS.md)).
- Missing hardening that is already tracked as planned work, unless you show a concrete attack.
- Denial of service that needs unrealistic resources, and social engineering.
