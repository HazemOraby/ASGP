## What and why

<!-- What does this change, and which issue does it close (for example ASGP-12)? -->

## Checklist

- [ ] Fails closed: errors, timeouts and invalid input lead to BLOCK or ESCALATE, never ALLOW.
- [ ] Owner-only access still holds; agents still cannot approve their own escalations.
- [ ] Tests added or updated; `python -m pytest -q` and `ruff check .` pass locally.
- [ ] New database columns come with an Alembic migration.
- [ ] Numbers in docs come from real runs (with the false-positive rate next to accuracy).
- [ ] No keys, tokens, personal data or emails in the code, tests or commit messages.
- [ ] `docs/plan/IMPLEMENTATION_PLAN.md` and `CHANGELOG.md` updated if this lands an item.
- [ ] Add the `run-compose` label if this changes Dockerfiles, `compose.yaml` or the demo.
