# Contributor notes

## Dependency vulnerabilities

CI publishes a `pip-audit` report for the installed backend, SDK and gateway dependencies and a
`pnpm audit` report for the frontend. The CI policy is deliberately narrow: **high and critical**
vulnerabilities fail a pull request; low and moderate findings remain visible in the uploaded
reports and must be assessed before release. The pull-request dependency review enforces the same
threshold for dependency changes.

Dependabot checks Python manifests, the pnpm frontend and GitHub Actions every week and opens an
update pull request when a supported dependency can be upgraded. Do not silently dismiss an audit
finding: document the reason and an expiry for any accepted risk in the pull request.
