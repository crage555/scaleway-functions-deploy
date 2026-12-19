# scaleway-functions-deploy

Deploy **Scaleway Serverless Functions** (Python, stdlib-only runtime) from GitHub
Actions — **without the serverless framework CLI and without the scw CLI** — using
only the [official Scaleway Python SDK](https://github.com/scaleway/scaleway-sdk-python),
pinned and **sha256-hash-verified**.

Use it as a **reusable workflow** pinned to a commit SHA — never to a branch.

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

## How this differs from the common deploy approaches

| Approach (category) | Typical trade-off | What this repo does instead |
|---|---|---|
| Framework + vendor plugin, or cloud CLI in CI | extra toolchain to install and keep patched; see the measured issues above | official Python SDK only, no CLI binary, no npm tree |
| Infrastructure-as-code tools | state file to manage, possible drift between state and reality | stateless: deploy is a pure function of `serverless.yml` + the pinned git tag |
| Opaque marketplace actions | the deploy logic is hidden inside the action; dependencies usually not hash-pinned | the tooling is fully visible in this repo and **hash-pinned end to end**: `pip install --require-hashes` for the SDK tree, commit-SHA-pinned `actions/*` |

**Strengths of this repo:**

- **Deterministic HTTP:** the SDK's missing `requests` timeout is patched in — measured <1 s first API call; every call hard-bounded with 4× retry on network/5xx only
- **Supply-chain pinning end to end:** sha256-pinned SDK tree (`--require-hashes --only-binary=:all:`), commit-SHA-pinned actions, protected release tags (`v1.x`) and `main` via rulesets — a tampered wheel or action fails the install
- **Stable endpoints:** functions matched by name, updated by ID — no accidental re-creation, URLs never change
- **Two-phase parallel deploy:** all builds triggered first, then waited on together under one deadline — 10 functions ≈ 4 min instead of N × build time
- **Preflight that means it:** secrets present, key/project validated via REST, namespace visible **and** an early SDK probe that validates `SCW_ACCESS_KEY` before anything is mutated
- **Guard rails around the tooling itself:** unit + workflow-gate tests, ruff lint/format, CodeQL, `SECURITY.md` with private vulnerability reporting, Dependabot PRs for SDK drift
- **Auth note:** Scaleway offers no OIDC/workload-identity for CI (some other clouds do), so auth uses an IAM *application* key stored as a GitHub secret — least-privilege scoped

## What you get

- `serverless.yml` stays your **declarative single-source** (`service` /
  `provider.runtime` / `provider.scwRegion` / `package.patterns` / `functions`) —
  parsed by a small stdlib-only parser, no framework needed.
- **Runtime pre-flight:** `list_function_runtimes` verifies `python314` exists in
  the region *before* anything is deployed (same as the official CLI's
  `validateRuntime`) — clear error instead of a mid-deploy failure.
- **Two-phase deploy (parallel uploads):** create/update with all attributes → presigned zip upload →
  `redeploy=true` for **all** functions (Scaleway builds them in parallel) →
  round-robin `get_function` polling until all are ready (single 480 s deadline;
  stuck functions are named with their status in the error). The per-function
  uploads in phase 1 run in a bounded thread pool — workflow input
  `upload_concurrency` (default 4, capped at the function count).
  Measured: with 10 functions the pool cuts phase-1 wall time ~3.3× vs. serial
  in the synthetic benchmark (pool 4: 1.2 s vs. pool 1: 4.0 s for 10 × 0.4 s
  simulated uploads — `python3 tests/bench_upload_pool.py`), and the parallel
  path was validated in a real consumer deploy on `v1.4.4`. Real-world gains
  plateau at the runner's shared egress bandwidth. The default of 4 was validated
  with real consumer deploys — keep it unless your zip is large and runs show headroom.
- **Automatic `MCP_PUBLIC_BASE_URL` (RFC 9728):** each function's public domain
  (`<fn>.functions.fnc.<region>.scw.cloud`, read from the API) is set as the
  function-level env var `MCP_PUBLIC_BASE_URL` on create/update, so
  `/.well-known/oauth-protected-resource` works without manual Console entries.
  An existing function-level value is **never overwritten**; namespace env/secrets
  stay untouched. A function created in the Console has no domain until its first
  successful build — in that case the env is set by a follow-up no-op update right
  after phase 2, so the invariant holds: **set on every successful deploy** (no
  extra API calls on normal deploys). Opt out with workflow input
  `set_public_base_url: "0"` (env `DEPLOY_SET_PUBLIC_BASE_URL=0`).
- Functions are matched **by name** and updated **by ID** → **endpoint URLs stay
  stable** (no accidental re-creation).
- **Hash-pinned SDK**: `scripts/requirements-deploy.txt` contains the full transitive
  tree with sha256 hashes from PyPI; installed with
  `pip install --require-hashes --only-binary=:all:` — a tampered wheel is rejected.
  The SDK lives **only on the CI runner**, never in the function zip
  (CI/deploy files are excluded via `package.patterns`).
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

Reference this repo as a **reusable workflow**, pinned to a release tag (current:
**`v1.4.4`** — check the repo's [tags](https://github.com/crage555/scaleway-functions-deploy/tags)
for newer; always pin a tag/SHA, never `@main`):

```yaml
# .github/workflows/deploy.yml in YOUR repo
name: deploy
on:
  push:
    branches: [main]

jobs:
  deploy:
    uses: crage555/scaleway-functions-deploy/.github/workflows/deploy.yml@v1.5
    secrets: inherit   # forwards SCW_ACCESS_KEY, SCW_SECRET_KEY, SCW_DEFAULT_PROJECT_ID (+ optional SCW_ORGANIZATION_ID)
    # all inputs optional:
    # with:
    #   bundle: "owner/repo@<40-char-commit-sha>[:subdir]"  # merged into the zip root
    #   upload_concurrency: "4"      # parallel phase-1 uploads (default 4)
    #   set_public_base_url: "1"     # set MCP_PUBLIC_BASE_URL per function (default on)
```

In **your** repo you additionally need:

1. A `serverless.yml` at the repo root (see `serverless.yml.example` in this repo)
   describing service / provider / `package.patterns` / functions:

   ```yaml
   service: ns-my-project          # existing Scaleway namespace

   provider:
     name: scaleway
     runtime: python314            # verified in pre-flight before deploy
     scwRegion: fr-par             # or nl-ams / pl-waw

   package:
     patterns:
       - "!.github/**"
       - "!scripts/**"

   functions:
     hello:
       handler: handlers/hello.handler
       privacy: public             # public endpoint
     worker:
       handler: handlers/worker.handler
       privacy: private            # no public endpoint
   ```

2. A **Scaleway secret key** for an IAM *application* (not a user) with permission
   to manage Serverless Functions in your project, stored as these **repository
   secrets** (Settings → Secrets and variables → Actions):

   | Secret | Content |
   |---|---|
   | `SCW_ACCESS_KEY` | Access key of the IAM application |
   | `SCW_SECRET_KEY` | Secret key of the IAM application |
   | `SCW_DEFAULT_PROJECT_ID` | Scaleway project ID (only this name — the legacy `SCW_PROJECT_ID` alias was removed; migrate existing consumers) |
   | `SCW_ORGANIZATION_ID` | Optional — Scaleway organization ID |

   The region is **not** a secret — it comes from `scwRegion:` in `serverless.yml`
   (or the optional `namespace` / `region` workflow inputs).

Push to `main` — the workflow installs the hash-verified SDK, runs the preflight
checks, and deploys all functions. Updating the pipeline = bumping the pinned tag
(e.g. `@v1.3` → `@v1.4.2`) after reviewing the diff between the tags.

### Bundling shared code (`bundle:` input, v1.4+)

Merge additional code into the function zip root — e.g. the shared
[`scw_mcp`](https://github.com/crage555/scaleway-mcp-common) package:

```yaml
jobs:
  deploy:
    uses: crage555/scaleway-functions-deploy/.github/workflows/deploy.yml@v1.5
    secrets: inherit
    with:
      bundle: "crage555/scaleway-mcp-common@<40-char-commit-sha>"
```

- Format: `owner/repo@<40-char-commit-sha>[:subdir]`, multiple bundles
  - **`:subdir` flattens**: the subdir's *contents* land individually at the zip root
    (a `pkg/` inside it would be unpacked, not kept as a package). Use it only for
    directories meant to sit at the root — never for importable packages. A zip-root
    file shadowing a stdlib module (e.g. `http.py`) fails the build fast (#57).
  `;`-separated. **SHA-pin only** — tags/branches are rejected.
- Bundles are validated and fetched via `git` (`--depth 1` at the exact SHA)
  **before any Scaleway API call**; `GITHUB_TOKEN` is used for private repos
  (passed via `GIT_CONFIG_*`, never in argv or logs).
- `build_zip` merges each bundle into the zip root and fails fast on a path
  collision with repo files or another bundle.
- `.deploy-tooling/` and `.bundle-work/` are **always excluded** from the zip —
  so are secret-like files (`.env`, `.env.*`, `*.env`, `*.pem`, `*.key`, `*.p12`,
  `*.pfx`): an accidentally committed `.env` or key never ships in the function
  zip (function env vars come from the namespace, never from the zip).
- Every bundle is listed with its SHA in the job's step summary.

### Consumer checklist

- [ ] Pin a **release tag or commit SHA** in `uses:` (current: `@v1.5`) — never `@main`
- [ ] `serverless.yml` at your repo root (start from `serverless.yml.example`)
- [ ] Parsed fields: `service`, `provider.name` / `provider.runtime` /
  `provider.scwRegion`, `package.patterns` (double-quoted `"!…"` excludes), and per
  function: `handler` (required), `privacy`, `httpOption`, `sandbox`,
  `memoryLimit`, `minScale`, `maxScale`, `timeout`, `description`
- [ ] Secrets set: `SCW_ACCESS_KEY`, `SCW_SECRET_KEY`, `SCW_DEFAULT_PROJECT_ID` (or
  `SCW_DEFAULT_PROJECT_ID`), optional `SCW_ORGANIZATION_ID`; region comes from `scwRegion:`
- [ ] Key belongs to an IAM **application** with least-privilege scope on the
  namespace — not a user key
- [ ] Expect **stable endpoint URLs**: functions are matched by name and updated
  by ID, never re-created

### If you copy or adapt this workflow

Do not reintroduce the two reusable-workflow pitfalls — see
[Maintainer notes](#maintainer-notes-reusable-workflow-mechanics):
`hashFiles()` is not allowed in a job-level `if`, and the tooling checkout must
use `job.workflow_sha` (not `github.action_ref` / `github.workflow_ref`).

## Required IAM permissions

The deploy workflow (preflight + `scripts/deploy.py` via the `scaleway` SDK `function.v1beta1`)
needs, in the target region (e.g. `fr-par`), on the **target namespace resource**:

- **Read:** list/get namespaces, list/get functions, list runtimes — a project-wide read
  permission is enough for the preflight (it verifies the key pair + namespace visibility)
- **Write:** create/update function, upload function code (presigned PUT), trigger redeploy —
  these must be allowed **on the namespace resource**. Typical misconfiguration: a policy
  scoped to another namespace → preflight green, then `update_function` fails with
  `403 {"message":"Not authorized"}` while all read calls succeed

Exactly **3 secrets** are required in the caller repo — nothing else (`NS_NAME`/
`NS_REGION`/`NS_RUNTIME` are not secrets; the workflow derives them from
`serverless.yml` or the workflow inputs):

| Secret (caller repo) | Env var in the job | Why |
|---|---|---|
| `SCW_ACCESS_KEY` | `SCW_ACCESS_KEY` | IAM **application** access key — auth for every API call; preflight validates the pair |
| `SCW_SECRET_KEY` | `SCW_SECRET_KEY` | matching secret key of that application |
| `SCW_DEFAULT_PROJECT_ID` | `SCW_DEFAULT_PROJECT_ID` | default project of the SDK client — the namespace lives in a project. Only this name is accepted (legacy `SCW_PROJECT_ID` alias removed — migrate) |

The key must belong to an **IAM application**, not a user; values are masked in logs.

On top of the secrets, the permission is **binary**: the application needs write access
to Functions **on the target namespace resource** (e.g. `FunctionsFullAccess` scoped to
that namespace) — the preflight write-probe fails fast with 403 if it is missing.

Only in a special setup: `SCW_ORGANIZATION_ID` (→ `SCW_DEFAULT_ORGANIZATION_ID`) is
needed **only** when the IAM application is organization-scoped; project-scoped keys
(the common case) work without it. The region is not a secret at all — the workflow
sets `SCW_DEFAULT_REGION` from `scwRegion:` in serverless.yml (or the `region` input).
Note: your functions' own runtime env vars/secrets live on the Scaleway **namespace**
(Console) — the deploy never touches them. The only function-level variable it sets is
`MCP_PUBLIC_BASE_URL` (see above, opt-out available). Each additional namespace the
same IAM application should deploy to must be added to the policy resources (or a second
policy attached). Caller repo: Actions permission "Allow all actions and reusable workflows"
(this callee repo is public, so no Actions-access sharing is needed).

**Reading preflight errors:** `Preflight OK` proves the key pair + read access + runtime.
Since v1.4.5 the SDK preflight also probes the **write** permission with a no-op
`update_function(redeploy=false)` on the first function (on an empty namespace it warns
instead — the deploy then verifies write on first create/update). Symptom map:

| Symptom | Meaning |
|---|---|
| `401 denied_authentication` / `invalid_argument` | credential invalid or malformed — key must be an IAM application key |
| `403` on GET/list calls | wrong principal or policy scope |
| `403` only on PATCH/`update_function` | permission set lacks write rights on the namespace |

## How to bump the SDK safely

1. Dependabot opens a weekly PR for `scripts/requirements-deploy.txt`
   (`.github/dependabot.yml`, `directory: /scripts`) with regenerated sha256
   hashes — or bump manually.
2. Review the upstream delta (`scaleway-sdk-python` releases) — the deploy job also
   emits a warn-only release-drift warning when a newer tag exists.
3. The `test` check (ruff + pytest) must pass.
4. Merge, then tag the new release (`v1.1`, `v1.2`, … — `v1` is protected and
   stays put) and let consumers bump their pin.

## How the deploy works

1. **Preflight** — secrets present (incl. `SCW_ACCESS_KEY`, validated by an early
   SDK call via `scripts/preflight_sdk.py`), REST check that the key + project are
   valid and the namespace is visible, and `list_function_runtimes` confirms the
   runtime exists in the region.
2. **Phase 1 (parallel)** — each function is created or updated by name/ID with all
   attributes, then its zip is uploaded via a presigned URL and a build is triggered
   (`redeploy=true`).
3. **Phase 2 (single deadline)** — round-robin `get_function` polling until every
   function reports `ready` (or one overall 480 s deadline expires; stuck functions
   are named with their status in the error).

Every HTTP call runs with a hard timeout and 4× retry on network errors / HTTP 5xx;
the whole deploy is retried once after a 60 s pause.

## Public-safety rule (this repo is public)

Never put **private** data into code, docs, tests, issues, commit messages or logs:
no private namespace names (e.g. `ns-…`), consumer repo names, project/organization
IDs, access keys, or real domain names. Use generic placeholders in examples
(`owner/repo@<40-char-commit-sha>`, `shared_pkg/`, `<namespace>`). `build_zip`
hard-excludes dev artifacts (`.serverless/`, caches, root `LICENSE`/`SECURITY.md`,
`.pre-commit-config.yaml`) so stale zips can never leak into a function package.
When in doubt, scrub before pushing — issues #41–#48 were sanitized accordingly.

## Maintainer notes (reusable-workflow mechanics)

Two GitHub Actions pitfalls are encoded in `.github/workflows/deploy.yml` and
guarded by `tests/test_workflow_gate.py` — do not reintroduce them:

- **`hashFiles()` is not allowed in a job-level `if`** — the workflow fails to
  compile and every caller run dies with 0 jobs. The job-level `if` only skips
  PRs (`github.event_name != 'pull_request'`); the "no `serverless.yml` in the
  caller repo" guard lives in the first step (`if [ ! -f serverless.yml ]`).
- **The tooling checkout must use `job.workflow_sha`** — in a called
  (reusable) workflow, `github.action_ref` resolves to the checkout action's
  own SHA and `github.workflow_ref` to the full ref path
  (`owner/repo/.github/workflows/deploy.yml@sha`); both fail as a checkout
  `ref` ("not our ref" / "invalid refspec"). `job.workflow_sha` is exactly the
  commit SHA the caller pinned in `uses:`.

## Security notes

- The SDK is installed with `--require-hashes --only-binary=:all:` from
  `scripts/requirements-deploy.txt`; supply-chain tampering fails the install.
- `scripts/**` (and `.github/**`) are excluded from the function zip via
  `package.patterns` — the SDK never ships inside your functions.
- The Scaleway key belongs to an IAM **application** with least-privilege scope on the
  Functions namespace; store it only in GitHub Actions secrets.

## License

Apache-2.0 — see [LICENSE](LICENSE).


## Trademarks

Scaleway is a trademark of Scaleway SAS. This project is not affiliated with,
endorsed, or sponsored by Scaleway. "Scaleway" is used descriptively to indicate
that this project targets the Scaleway API and Scaleway Serverless Functions.
