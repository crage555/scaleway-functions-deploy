# Security Policy

## Reporting a Vulnerability

This repository is currently private. If you believe you found a security
vulnerability in the deploy tooling, please do **not** open a public issue.

- Once this repo becomes public: use GitHub's private vulnerability reporting
  ("Report a vulnerability" on the **Security** tab → Advisories).
- Until then: contact the repository owner directly.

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

## Supported version

Only the protected tag `v1` is supported. Consumers must always pin a commit
SHA or tag in `uses:` — never `@main`.
