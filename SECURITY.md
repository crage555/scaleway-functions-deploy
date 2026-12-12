# Security Policy

## Reporting a Vulnerability

If you believe you found a security vulnerability in the deploy tooling, please do
**not** open a public issue. Use GitHub's private vulnerability reporting:
**Security** tab → **Advisories** → **Report a vulnerability**.

We aim to acknowledge reports within 72 hours.

## Scope

In scope:

- the reusable workflow `.github/workflows/deploy.yml`
- `scripts/deploy.py`
- the hash-pinned dependency tree `scripts/requirements-deploy.txt`
  (e.g. hash mismatches, tampered wheels, supply-chain issues)

Out of scope:

- Scaleway account / namespace security of consumer repos — secrets live in the
  consumer repo's GitHub secrets, never in this repo
- vulnerabilities in the Scaleway platform itself or in the upstream
  [scaleway-sdk-python](https://github.com/scaleway/scaleway-sdk-python) —
  please report those upstream

## Supported versions

| Component | Supported |
|---|---|
| Workflow | the protected tag `v1` (and later `v1.x` tags) |
| Scaleway SDK | the pin in `scripts/requirements-deploy.txt` at that tag (currently `scaleway==2.15.0`) |

Consumers must always pin a commit SHA or tag in `uses:` — never `@main`.
When reporting a vulnerability, please state which tag/SHA you run.
