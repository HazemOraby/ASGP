# Contributor notes

## Dependency vulnerabilities

CI publishes a `pip-audit` report for the installed backend, SDK and gateway dependencies and a
`pnpm audit` report for the frontend. Trivy enforces the project-wide rule: **high and critical**
known vulnerabilities fail CI; low and moderate findings remain visible in the uploaded reports
and must be assessed before release. The `pip-audit` step is report-only (it never fails the
build); `pnpm audit` and Trivy fail it on high or critical findings.

Dependabot checks the Python manifests, the pnpm frontend and GitHub Actions every Monday. It
opens one grouped pull request per ecosystem (Python, frontend, Actions), so at most three a
week. Security fixes still arrive as soon as an advisory is published. Review a grouped pull
request like any other: CI must pass, and major-version jumps need a look at their changelog. Do not silently dismiss an audit
finding: document the reason and an expiry for any accepted risk in the pull request.

Third-party actions are pinned to a full commit SHA with the tag in a comment, so a moved tag
cannot change what CI runs; Dependabot still updates the pin.
