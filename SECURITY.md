# Security Policy

## Reporting a Vulnerability

If you believe you found a security vulnerability in the deploy tooling, please do
**not** open a public issue. Use GitHub's private vulnerability reporting:
**Security** tab → **Advisories** → **Report a vulnerability**.

We aim to acknowledge reports within 72 hours.

## Scope

In scope:

- the reusable workflow `.github/workflows/deploy.yml`
- the deploy tooling in `scripts/`
- the hash-pinned dependency trees (`scripts/requirements-deploy.txt`,
  `requirements-test.txt`) — e.g. hash mismatches, tampered wheels,
  supply-chain issues

Out of scope:

- Scaleway account / namespace security of consumer repos — secrets live in the
  consumer repo's GitHub secrets, never in this repo
- vulnerabilities in the Scaleway platform itself or in the upstream
  [scaleway-sdk-python](https://github.com/scaleway/scaleway-sdk-python) —
  please report those upstream

## Supported versions

Supported = the protected release tags (`v1`, `v1.x`, …) — check the repo's
[tags](https://github.com/crage555/scaleway-functions-deploy/tags) for the
latest. The SDK version in use is always the pin inside
`scripts/requirements-deploy.txt` at that tag; do not read it from this file.

Consumers must always pin a commit SHA or tag in `uses:` — never `@main`.
When reporting a vulnerability, please state which tag/SHA you run, so we can
tell whether it is covered by a supported release.
