# scaleway-functions-deploy

Deploy **Scaleway Serverless Functions** (Python, stdlib-only runtime) from GitHub
Actions — **without the serverless framework CLI and without the scw CLI** — using
only the [official Scaleway Python SDK](https://github.com/scaleway/scaleway-sdk-python),
pinned and **sha256-hash-verified**.

Use it as a **template** ("Use this template" → vendored copy, no live dependency,
recommended) or as a **reusable workflow** pinned to a commit SHA.

> **Scope:** this repo covers the **deploy side only**. You write your own handlers
> (stdlib-only — see `serverless.yml.example`). The value is the battle-tested
> deploy pipeline, not a server skeleton.

## Why not the serverless framework / scw CLI?

| Approach | Problem (observed in production) |
|---|---|
| `serverless` v3 + `serverless-scaleway-functions` plugin | Plugin 0.5.1 is the last release (v3-only; serverless v4 requires a license key / sign-in). Its npm tree produced a rolling Dependabot advisory swamp (tar, simple-git, cross-spawn, decompress, argon2 — all transitive via serverless v3). Removing `package.json` entirely eliminates the whole class. |
| `scw` CLI binary in CI | The **first API call hung for a variable 2.5–27 minutes** (warm-up/network flakiness; config prewrite and telemetry-off did not fix it). Deploy jobs took 28–30 min and failed intermittently. |
| **This repo: official Python SDK + `scripts/deploy.py`** | First API call answers in **<1 s**. Every HTTP call has a hard timeout (10 s connect / 60 s read) plus a 4× retry with backoff (only on network errors / HTTP 5xx). Deploy of **10 functions: ~4 min, all green** — two-phase (all builds triggered in parallel, then waited on together), with an overall wait deadline and per-function status in the error message. |

All of the above is reproducible: the SDK core calls `requests` **without** a timeout,
so `deploy.py` patches `requests.request` to inject one — that is what makes the
deploy deterministic.

## What you get

- `serverless.yml` stays your **declarative single-source** (service / runtime /
  region / `package.patterns` / functions) — parsed by a small stdlib-only parser,
  no framework needed.
- **Runtime pre-flight:** `list_function_runtimes` verifies `python314` exists in
  the region *before* anything is deployed (same as the official CLI's
  `validateRuntime`) — clear error instead of a mid-deploy failure.
- **Two-phase deploy:** create/update with all attributes → presigned zip upload →
  `redeploy=true` for **all** functions (Scaleway builds them in parallel) →
  round-robin `get_function` polling until all are ready (single 480 s deadline;
  stuck functions are named with their status in the error).
- Functions are matched **by name** and updated **by ID** → **endpoint URLs stay
  stable** (no accidental re-creation).
- **Hash-pinned SDK**: `scripts/requirements-deploy.txt` contains the full transitive
  tree with sha256 hashes from PyPI; installed with
  `pip install --require-hashes --only-binary=:all:` — a tampered wheel is rejected.
  The SDK lives **only on the CI runner**, never in the function zip
  (`scripts/**` is excluded via `package.patterns`).
- **Unbuffered, timestamped logs** (`python3 -u`): every step (`update`,
  `upload+redeploy`, `deployed … (status=ready)`) is visible live; a killed job
  never leaves an empty log.
- **Retry at two levels:** per API call (4×, backoff, network/5xx only) and whole
  deploy (2 attempts × 14 min hard `timeout`, 60 s pause), plus a 35 min job backstop.
- **Preflight:** repo secrets present → Scaleway key valid → namespace visible in
  the region — with actionable error messages (key belongs to an IAM *application*,
  not a user; check IAM scope).
- **Release-drift warning** when a newer `scaleway-sdk-python` tag exists (warn-only;
  bump deliberately and regenerate the hashes).

## Usage

### Mode 1 — vendor (recommended)

Copy these files into your repo:

```
.github/workflows/deploy.yml      # the workflow, run on push to main (adjust trigger)
scripts/deploy.py                 # the deploy script
scripts/requirements-deploy.txt   # hash-pinned SDK tree
serverless.yml.example            # rename to serverless.yml and edit
```

Then:

1. Create a **Scaleway secret key** for an IAM *application* (not a user) with
   permission to manage Serverless Functions in your project.
2. Add these **repository secrets** (Settings → Secrets and variables → Actions):

   | Secret | Content |
   |---|---|
   | `SCW_ACCESS_KEY` | Access key of the IAM application |
   | `SCW_SECRET_KEY` | Secret key of the IAM application |
   | `SCW_DEFAULT_PROJECT_ID` | Scaleway project ID |
   | `SCW_DEFAULT_REGION` | e.g. `fr-par` |

3. Rename `serverless.yml.example` to `serverless.yml` and describe your functions:

   ```yaml
   service: my-service
   runtime: python314
   region: fr-par
   package:
     patterns:
       - '!scripts/**'
       - '!.github/**'
   functions:
     hello:
       handler: handlers/hello.handler
       url: true          # public endpoint
     worker:
       handler: handlers/worker.handler
       # url omitted → private function
   ```

4. Push to `main` — the workflow installs the hash-verified SDK, runs the preflight
   checks, and deploys all functions.

### Mode 2 — reusable workflow (pinned to a commit SHA)

Reference this repo directly instead of vendoring. Pin to a commit SHA — never to a
branch:

```yaml
# .github/workflows/deploy.yml in YOUR repo
name: deploy
on:
  push:
    branches: [main]

jobs:
  deploy:
    uses: crage555/scaleway-functions-deploy/.github/workflows/deploy.yml@<commit-sha>
    secrets: inherit   # forwards SCW_ACCESS_KEY, SCW_SECRET_KEY, SCW_DEFAULT_PROJECT_ID, SCW_DEFAULT_REGION
```

Updating the pipeline = bumping the SHA after reviewing the diff.

## How the deploy works

1. **Preflight** — secrets present, `list_namespaces` shows your namespace in the
   region, `list_function_runtimes` confirms the runtime exists.
2. **Phase 1 (parallel)** — each function is created or updated by name/ID with all
   attributes, then its zip is uploaded via a presigned URL and a build is triggered
   (`redeploy=true`).
3. **Phase 2 (single deadline)** — round-robin `get_function` polling until every
   function reports `ready` (or one overall 480 s deadline expires; stuck functions
   are named with their status in the error).

Every HTTP call runs with a hard timeout and 4× retry on network errors / HTTP 5xx;
the whole deploy is retried once after a 60 s pause.

## Security notes

- The SDK is installed with `--require-hashes --only-binary=:all:` from
  `scripts/requirements-deploy.txt`; supply-chain tampering fails the install.
- `scripts/**` (and `.github/**`) are excluded from the function zip via
  `package.patterns` — the SDK never ships inside your functions.
- The Scaleway key belongs to an IAM **application** with least-privilege scope on the
  Functions namespace; store it only in GitHub Actions secrets.

## License

Apache-2.0 — see [LICENSE](LICENSE).
