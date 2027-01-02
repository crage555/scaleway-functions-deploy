# scaleway-functions-deploy

Deploy **Scaleway Serverless Functions** (Python, stdlib-only runtime) from GitHub
Actions — **without the serverless framework CLI and without the scw CLI** — using
only the [official Scaleway Python SDK](https://github.com/scaleway/scaleway-sdk-python),
pinned and **sha256-hash-verified**.

**Current release: `v1.8.0`** — always pin this tag (or a commit SHA) in `uses:`,
never a branch. New in 1.8: optionally deploy your **Cockpit alert rules**
with the functions (see [Cockpit alert rules in the deploy path](#cockpit-alert-rules-in-the-deploy-path-opt-in)). See the repo's [tags](https://github.com/crage555/scaleway-functions-deploy/tags)
for newer releases.

> **Upgrading from `v1.6.x`:** behavior changes to be aware of —
> 1. `package.patterns` entries without `!` now form an **allowlist** (official
>    plugin semantics; previously they were ignored) and **provider-level
>    defaults** (`provider: memoryLimit` / `minScale` / `maxScale` / `timeout` /
>    `privacy` / `httpOption` / `sandbox`) are applied.
> 2. Local script runs (`preflight_sdk.py`, `deploy.py`) require **Python 3.14+**.
> 3. `--prune` requires `DEPLOY_PRUNE_CONFIRM=1` (the reusable workflow never
>    prunes — this affects CLI usage only).
> 4. Function `timeout` is validated against the official Scaleway limits
>    (10-600s; configs of 300-600s that the old validation wrongly rejected
>    are now valid).
> 5. A running deploy **queues** new runs instead of being cancelled by them.
> Consumers of `v1.6.4` need no `serverless.yml` changes for these — the
> defaults preserve the old deploy outcome unless you opted into the new
> syntax. Tested against `v1.7.0-rc2` in two consumer repos before release.
>
> **v1.8.0** adds the alert-rules capability as PURE OPT-IN — consumers that do
> not set the `alert_rules_*` inputs see zero behavior change; nothing to
> migrate. The wire format was live-tested (root-level group, HTTP 202) and the
> GET readback (namespace-keyed) verified against a real deploy.

> **Scope:** this repo covers the **deploy side only**. You write your own handlers
> (stdlib-only — see `serverless.yml.example`). The value is the battle-tested
> deploy pipeline, not a server skeleton.

## Table of contents

- [Quickstart](#quickstart)
- [Workflow inputs](#workflow-inputs)
- [Function-level env vars (`MCP_PUBLIC_BASE_URL`)](#function-level-env-vars-mcp_public_base_url)
- [Bundling shared code](#bundling-shared-code)
- [Cockpit alert rules in the deploy path (opt-in)](#cockpit-alert-rules-in-the-deploy-path-opt-in)
- [Consumer checklist](#consumer-checklist)
- [How the deploy works](#how-the-deploy-works)
- [Why not the serverless framework / scw CLI](#why-not-the-serverless-framework--scw-cli)
- [Troubleshooting](#troubleshooting)
- [Required IAM permissions](#required-iam-permissions)
- [Security notes](#security-notes)
- [Maintainer appendix](#maintainer-appendix)
  - [How to bump the SDK safely](#how-to-bump-the-sdk-safely)
  - [Reusable-workflow mechanics](#maintainer-notes-reusable-workflow-mechanics)
  - [Public-safety rule](#public-safety-rule-this-repo-is-public)
- [License](#license)
- [Trademarks](#trademarks)

## Quickstart

Reference this repo as a **reusable workflow**, pinned to the release tag above.
In **your** repo you need three things:

**1. A workflow** (`.github/workflows/deploy.yml`):

```yaml
name: deploy
on:
  push:
    branches: [main]

jobs:
  deploy:
    uses: crage555/scaleway-functions-deploy/.github/workflows/deploy.yml@v1.8.0
    # Recommended: the explicit contract (declared in workflow_call.secrets) —
    # the deploy gets exactly what it needs, never a blank check over every
    # repo secret. `secrets: inherit` still works, but we advise against it
    # (see "Secrets" below).
    secrets:
      SCW_ACCESS_KEY: ${{ secrets.SCW_ACCESS_KEY }}
      SCW_SECRET_KEY: ${{ secrets.SCW_SECRET_KEY }}
      SCW_DEFAULT_PROJECT_ID: ${{ secrets.SCW_DEFAULT_PROJECT_ID }}
    # all inputs optional — see "Workflow inputs" below:
    # with:
    #   bundle: "owner/repo@<40-char-commit-sha>[:subdir]"  # merged into the zip root
    #   upload_concurrency: "4"      # parallel phase-1 uploads (default 4)
    #   set_public_base_url: "1"     # set MCP_PUBLIC_BASE_URL per function (default on)
```

**2. A `serverless.yml`** at the repo root (see `serverless.yml.example` in this
repo) — your **declarative single source** (`service` / `provider.runtime` /
`provider.scwRegion` / `package.patterns` / `functions`), parsed with PyYAML
(`safe_load`, pinned): full YAML — comments, quoting, nested blocks, multiline
scalars — with the official plugin's `package.patterns` semantics (`!…` entries
exclude, entries without `!` form an allowlist for repo files):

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

**3. Repository secrets** (Settings → Secrets and variables → Actions). The key
belongs to a Scaleway IAM **application** (not a user) with permission to manage
Serverless Functions:

| Secret | Required | Content |
|---|---|---|
| `SCW_ACCESS_KEY` | yes | Access key of the IAM application |
| `SCW_SECRET_KEY` | yes | Secret key of the IAM application |
| `SCW_DEFAULT_PROJECT_ID` | yes | Scaleway project ID (only this name — the legacy `SCW_PROJECT_ID` alias was removed; migrate existing consumers) |
| `SCW_ORGANIZATION_ID` | only for organization-scoped IAM keys | Scaleway organization ID; project-scoped keys (the common case) work without it |

The contract is declared in the workflow's `workflow_call.secrets` block, so
callers can pass the secrets explicitly — **the recommended form** (see
[Quickstart](#quickstart)).

**`secrets: inherit` still works, but we advise against it:** it forwards
*every* repo secret to the pinned tooling revision — far more than the deploy
needs, and future secrets you add later would flow automatically without
re-consent. The explicit map keeps the exposure to exactly the three (plus
optional organization) secrets above.

The region is **not** a secret — it comes from `scwRegion:` in `serverless.yml`
(or the `region` workflow input).

Push to `main` — the workflow installs the hash-verified SDK, runs the preflight
checks, and deploys all functions. Updating the pipeline = bumping the pinned tag
(e.g. `@v1.7.0` → `@v1.8.0`) after reviewing the diff between the tags.

## Workflow inputs

All inputs are optional — defaults come from `serverless.yml`:

| Input | Default | What it does |
|---|---|---|
| `namespace` | `service:` from `serverless.yml` | Override the target namespace |
| `region` | `scwRegion:` from `serverless.yml` | Override the region (`fr-par`, `nl-ams`, `pl-waw`) |
| `bundle` | *(none)* | Extra code merged into the zip root: `owner/repo@<40-char-commit-sha>[:subdir]`, `;`-separated — SHA-pin only, tags/branches are rejected. See [Bundling shared code](#bundling-shared-code) |
| `upload_concurrency` | `4` | Parallel zip uploads in phase 1, capped at the function count. Default tuned with real consumer deploys — raise it only if your zip is small and runs show headroom |
| `set_public_base_url` | `1` | `1` sets `MCP_PUBLIC_BASE_URL` per function from its public domain; `0` disables. See [Function-level env vars](#function-level-env-vars-mcp_public_base_url) |
| `log_details` | `0` | **Opt-in** for identifying details in the deploy log: public base URLs (they carry the random slug, not derivable from your repo), namespace and function IDs. Default `0` = suppressed — safe for public consumer repos (issue #72); `1` logs them |
| `deploy_environment` | `deploy` | GitHub environment for the deploy job. Auto-created on first use; add protection rules in your repo settings (Settings → Environments → `deploy`): branch restriction to `main`, later required reviewers. Also gives deployment history in your repo's Environments view. `environment:` must live in the called workflow — that is why this is an input. Note: if your repo already has an environment named `deploy` with protection rules, the deploy goes through that gate — usually exactly what you want |

## Function-level env vars (`MCP_PUBLIC_BASE_URL`)

To make an MCP server's `/.well-known/oauth-protected-resource` (RFC 9728) work
without manual Console entries, the deploy sets one function-level env var on
every successful deploy:

- `MCP_PUBLIC_BASE_URL = https://<fn>.functions.fnc.<region>.scw.cloud` — the
  function's public domain, read from the API.
- An existing function-level value is **never overwritten**; namespace env/secrets
  stay untouched. A function without a domain yet (e.g. created in the Console)
  gets the variable in a follow-up no-op update right after its first successful
  build.
- **Opt out** with `set_public_base_url: "0"` (env `DEPLOY_SET_PUBLIC_BASE_URL=0`)
  if your functions do not need it — then the deploy touches no function-level
  env at all.
- The base URL is never logged by default — it contains the random slug of your
  namespace/function, which is not derivable from your repo. Opt in with the
  `log_details` input (`"1"`, env `DEPLOY_LOG_DETAILS=1`) if you want the URLs
  and resource IDs in the deploy log (issue #72).

## Bundling shared code

The `bundle:` input merges additional code into the function zip root — e.g. the
shared [`scw_mcp`](https://github.com/crage555/scaleway-mcp-common) package:

```yaml
jobs:
  deploy:
    uses: crage555/scaleway-functions-deploy/.github/workflows/deploy.yml@v1.8.0
    secrets:
      SCW_ACCESS_KEY: ${{ secrets.SCW_ACCESS_KEY }}
      SCW_SECRET_KEY: ${{ secrets.SCW_SECRET_KEY }}
      SCW_DEFAULT_PROJECT_ID: ${{ secrets.SCW_DEFAULT_PROJECT_ID }}
    with:
      bundle: "crage555/scaleway-mcp-common@<40-char-commit-sha>"
```

- Format: `owner/repo@<40-char-commit-sha>[:subdir]`, multiple bundles
  `;`-separated. **SHA-pin only** — tags/branches are rejected.
- Bundles are validated and fetched via `git` (`--depth 1` at the exact SHA)
  **before any Scaleway API call**; `GITHUB_TOKEN` is used for private repos
  (passed via `GIT_CONFIG_*`, never in argv or logs).
- `build_zip` merges each bundle into the zip root and fails fast on a path
  collision with repo files or another bundle. `package.patterns` and the
  always-excluded set (see [Security notes](#security-notes)) apply to bundle
  files likewise.
- Every bundle is listed with its SHA in the job's step summary.

> **Warning — `:subdir` flattens.** The subdir's *contents* land individually at
> the zip root (a `pkg/` inside it would be unpacked, not kept as a package).
> Use it only for directories meant to sit at the root — never for importable
> packages. A zip-root file shadowing a stdlib module (e.g. `http.py`) fails the
> build fast (#57).

## Consumer checklist

- [ ] Pin a **release tag or commit SHA** in `uses:` (current: `@v1.8.0`) — never `@main`
- [ ] Enable Dependabot with `package-ecosystem: github-actions` in your repo —
  it then opens bump PRs for your `uses:` pin (tag or SHA) whenever a new
  release is tagged here, so you notice releases by PR instead of by a broken
  deploy; review the diff between the tags before merging
- [ ] `serverless.yml` at your repo root (start from `serverless.yml.example`)
- [ ] Parsed fields: `service`, `provider.name` / `provider.runtime` /
  `provider.scwRegion`, `package.patterns` (`"!…"` entries exclude, entries
  without `!` form an allowlist — only matching repo paths are packed), and per
  function: `handler` (required), `privacy`, `httpOption`, `sandbox`,
  `memoryLimit`, `minScale`, `maxScale`, `timeout`, `description`
- [ ] **Provider-level defaults** (`provider: memoryLimit` / `minScale` /
  `maxScale` / `timeout` / `privacy` / `httpOption` / `sandbox`) are applied
  like the official plugin: function level overrides provider level,
  provider level overrides the built-in default. Unknown `provider:` keys
  print a warning instead of disappearing silently.
- [ ] `env:` blocks (`provider.env` or function-level, as supported by the
  official serverless plugin) are **ignored** — env/secrets live on the Scaleway
  namespace in the Console, never in the repo; the deploy prints a warning
  annotation for each ignored block (issue #81), so nothing drops silently
- [ ] Secrets set: `SCW_ACCESS_KEY`, `SCW_SECRET_KEY`, `SCW_DEFAULT_PROJECT_ID`
  (see the [secrets table](#quickstart)); region comes from `scwRegion:`
- [ ] Key belongs to an IAM **application** with least-privilege scope on the
  namespace — not a user key
- [ ] Expect **stable endpoint URLs**: functions are matched by name and updated
  by ID, never re-created
- [ ] Caller repo: Actions permission "Allow all actions and reusable workflows"
  (this repo is public, so no Actions-access sharing is needed)

## How the deploy works

1. **Preflight** — secrets present (incl. `SCW_ACCESS_KEY`, validated by an early
   SDK call via `scripts/preflight_sdk.py`), REST check that the key + project are
   valid and the namespace is visible, `list_function_runtimes` confirms the
   runtime exists in the region, and a no-op `update_function(redeploy=false)`
   probes the **write** permission before anything is mutated.
2. **Phase 1 (parallel)** — each function is created or updated by name/ID with
   all attributes, then its zip is uploaded via a presigned URL (host-allowlisted
   to `*.scw.cloud`, redirects refused) and a build is triggered (`redeploy=true`).
   Uploads run in a bounded thread pool (`upload_concurrency`, default 4 — tuned
   with real consumer deploys).
3. **Phase 2 (single deadline)** — round-robin `get_function` polling until every
   function reports `ready` (or one overall 480 s deadline expires; stuck
   functions are named with their status in the error).

Every HTTP call runs with a hard timeout (10 s connect / 60 s read — the SDK's
missing `requests` timeout is patched in) and 4× retry on network errors / HTTP
5xx only. The whole deploy is retried once after a 60 s pause (2 attempts × 14 min
hard `timeout`), with a 35 min job backstop. Logs are unbuffered and
timestamped (`python3 -u`) — a killed job never leaves an empty log.

The SDK lives **only on the CI runner**, never in the function zip: it is
installed with `pip install --require-hashes --only-binary=:all:` from
`scripts/requirements-deploy.txt` (full transitive tree, sha256 hashes), and
`scripts/**` / `.github/**` are excluded from the zip via `package.patterns`.
A warn-only **release-drift warning** fires when a newer `scaleway-sdk-python`
tag exists (bump deliberately and regenerate the hashes).

## Why not the serverless framework / scw CLI

Measured in production, not guessed:

| Approach | Problem (observed in production) | What this repo does instead |
|---|---|---|
| `serverless` v3 + `serverless-scaleway-functions` plugin | Plugin 0.5.1 is the last release (v3-only; serverless v4 requires a license key / sign-in). Its npm tree produced a rolling Dependabot advisory swamp (tar, simple-git, cross-spawn, decompress, argon2 — all transitive via serverless v3). | No `package.json`, no npm tree at all — official Python SDK only |
| `scw` CLI binary in CI | The **first API call hung for a variable 2.5–27 minutes** (warm-up/network flakiness; config prewrite and telemetry-off did not fix it). Deploy jobs took 28–30 min and failed intermittently. | First API call answers in **<1 s**: the SDK core calls `requests` without a timeout, so `deploy.py` patches `requests.request` to inject one — that is what makes the deploy deterministic |
| Framework + plugin or cloud CLI (general) | Extra toolchain to install and keep patched | Deterministic HTTP: every call hard-bounded, 4× retry on network/5xx only. Deploy of 10 functions: ~4 min, all green — two-phase parallel builds under one wait deadline |
| Infrastructure-as-code tools | State file to manage, possible drift between state and reality | Stateless: deploy is a pure function of `serverless.yml` + the pinned git tag |
| Opaque marketplace actions | Deploy logic hidden inside the action; dependencies usually not hash-pinned | Tooling fully visible and **hash-pinned end to end**: `pip install --require-hashes` for the SDK tree, commit-SHA-pinned `actions/*` |
| — | Auth: Scaleway offers no OIDC/workload-identity for CI (some other clouds do) | Auth uses an IAM *application* key stored as a GitHub secret — least-privilege scoped |

**Guard rails around the tooling itself:** unit + workflow-gate tests, ruff
lint/format, CodeQL, `SECURITY.md` with private vulnerability reporting, Dependabot
PRs for SDK drift, protected release tags (`v1.x`) and `main` via rulesets.

## Troubleshooting

`Preflight OK` proves the key pair + read access + runtime; since v1.4.5 the SDK
preflight also probes the write permission with a no-op update (on an empty
namespace it warns instead — the deploy then verifies write on first
create/update).

| Symptom | Meaning | Fix |
|---|---|---|
| `401 denied_authentication` / `invalid_argument` | Credential invalid or malformed | Key must belong to an IAM **application** (not a user) |
| `403` on GET/list calls | Wrong principal or policy scope | Check the IAM policy's principal and resource scope |
| `403` only on PATCH / `update_function` | Permission set lacks write rights on the namespace | Attach a write-level Functions permission set (e.g. `FunctionsFullAccess`) scoped to the **namespace resource** |
| `no serverless.yml in the caller repo` | Nothing to deploy | Put `serverless.yml` at the repo root |
| `Namespace … not found (region …)` / `namespace … not visible in … for this project` | Namespace not visible for this project / key (first form: deploy step, second: preflight) | Check IAM scope; the name comes from `service:` in `serverless.yml` |
| `Runtime '…' not available in …` | Runtime does not exist in the region | Fix `runtime:` in `serverless.yml` — the error lists all available runtimes |
| `::warning:: runtime '…' has status 'eol'/'eos'` | The pinned runtime is end-of-life/-support — it still deploys (warn-only, like the official serverless plugin) | Plan a runtime migration in `serverless.yml` (e.g. `python310` → `python313`) |
| `bundle collision: '…' is duplicated` | Two sources ship the same zip-root path | Scope one bundle to its package subdir via `owner/repo@<sha>:<subdir>` |
| `refusing zip upload to unexpected host '…'` | Presigned URL host is not `*.scw.cloud` (tampered API response) | Fail-fast safety check — investigate, do not bypass |
| `refusing zip upload redirect (HTTP 3xx)` | The presigned PUT was redirected — following it would forward the auth token to another host | Fail-fast safety check — investigate, do not bypass |
| `not ready after 480s: …` | One or more functions stuck in `creating`/`pending` | The error names each function with its status; check the build logs in the Console |
| `ERROR: ResolutionImpossible` at the tooling install step | The tooling's SDK lock could not be resolved (issue #68, fixed as of `v1.6.1` — the tooling's CI now blocks unresolvable locks) | Bump your `uses:` pin to the latest release tag — do not try to work around it locally |

## Required IAM permissions

The deploy workflow (preflight + `scripts/deploy.py` via the `scaleway` SDK
`function.v1beta1`) needs, in the target region (e.g. `fr-par`), on the **target
namespace resource**:

- **Read:** list/get namespaces, list/get functions, list runtimes — a
  project-wide read permission is enough for the preflight (it verifies the key
  pair + namespace visibility).
- **Write:** create/update function, upload function code (presigned PUT),
  trigger redeploy — these must be allowed **on the namespace resource**. Typical
  misconfiguration: a policy scoped to another namespace → preflight green, then
  `update_function` fails with `403 {"message":"Not authorized"}` while all read
  calls succeed.

The permission is effectively **binary**: the application needs write access to
Functions on the target namespace resource (e.g. `FunctionsFullAccess` scoped to
that namespace) — the preflight write-probe fails fast with 403 if it is missing.
Each additional namespace the same IAM application should deploy to must be added
to the policy resources (or a second policy attached). Secrets: see the
[Quickstart](#quickstart) table — exactly 3 required, plus
`SCW_ORGANIZATION_ID` only for organization-scoped keys.

Note: your functions' own runtime env vars/secrets live on the Scaleway
**namespace** (Console) — the deploy never touches them. The only function-level
variable it sets is `MCP_PUBLIC_BASE_URL` (opt-out available, see
[above](#function-level-env-vars-mcp_public_base_url)).

### If you copy or adapt this workflow

Do not reintroduce the two reusable-workflow pitfalls — see
[Reusable-workflow mechanics](#maintainer-notes-reusable-workflow-mechanics):
`hashFiles()` is not allowed in a job-level `if`, and the tooling checkout must
use `job.workflow_sha` (not `github.action_ref` / `github.workflow_ref`).

## Security notes

- **Log hygiene (issues #72 + #74):** identifying details that are not
  derivable from your repo — public base URLs (random slug), namespace IDs,
  function IDs — are **never logged by default**, on the happy path *and* on
  failure paths (no API error body dump, no project namespace inventory on a
  name mismatch, SDK error messages with resource UUIDs are redacted to
  `<uuid>`). Failed deploy logs are the ones most likely to be shared publicly
  when asking for help — they leak nothing. Opt in explicitly with the
  `log_details` input (`"1"`) when you need the full details for debugging.
- **Supply chain:** the SDK is installed with `--require-hashes
  --only-binary=:all:` from `scripts/requirements-deploy.txt`; a tampered wheel
  fails the install. `actions/*` are commit-SHA-pinned.
- **Zip contents:** `scripts/**` and `.github/**` are excluded from the function
  zip via `package.patterns` — the SDK and deploy tooling never ship inside your
  functions. `build_zip` additionally hard-excludes dev artifacts (`.serverless/`,
  caches, root `LICENSE`/`SECURITY.md`, `.pre-commit-config.yaml`) and
  secret-like files (`.env`, `.env.*`, `*.env`, `*.pem`, `*.key`, `*.p12`,
  `*.pfx`) — an accidentally committed secret never ships in a function package.
- **Secrets handling:** the Scaleway key belongs to an IAM **application** with
  least-privilege scope on the Functions namespace; store it only in GitHub
  Actions secrets. Values are masked in logs; `GITHUB_TOKEN` for bundle fetches
  is passed via `GIT_CONFIG_*`, never in argv or logs.
- **Upload hardening:** the presigned zip PUT is host-allowlisted to `*.scw.cloud`
  and refuses HTTP redirects — the secret key can never be forwarded to a
  third-party host, even via a tampered API response.

## Cockpit alert rules in the deploy path (opt-in)

Issue #96, Phase 1: ship your operational alert rules with your functions.
Set the inputs and the workflow pushes your rule YAMLs to the Scaleway
Cockpit rule APIs after a successful deploy — declarative, idempotent,
drift-checked.

```yaml
with:
  alert_rules_metrics: alerts/rules.metrics.yaml   # Mimir (metrics) rules
  alert_rules_logs: alerts/rules.logs.yaml         # Loki (logs) rules
  alert_rules_namespace: ""                        # default: your repo name
  alert_rules_prune: "0"                           # "1" = teardown removed groups
secrets:
  COCKPIT_METRICS_URL: ${{ secrets.COCKPIT_METRICS_URL }}
  COCKPIT_LOGS_URL: ${{ secrets.COCKPIT_LOGS_URL }}
  COCKPIT_TOKEN: ${{ secrets.COCKPIT_TOKEN }}     # optional
```

- **Rule format:** Prometheus-style rule-group YAML — **one group per
  file** — in the standard `groups:` wrapper (`rules:` carrying
  `alert`/`expr`; `labels.severity` restricted to `warning`/`critical`).
  Validation happens before any HTTP call. On the wire the script converts
  the single group to the **root-level rule-group shape** (name/interval/
  rules, no wrapper) that the Cockpit subset of the Mimir/Loki ruler API
  expects — a `groups:` wrapper is rejected by the API with HTTP 400; the
  root-level form returns 202 (live-proven; see Scaleway docs
  *Creating alerts programmatically*). The GET readback is parsed in both
  shapes.
  See the ready-to-copy examples in this repo:
  [`alerts/rules.metrics.example.yaml`](alerts/rules.metrics.example.yaml)
  and [`alerts/rules.logs.example.yaml`](alerts/rules.logs.example.yaml).
- **Datasource URLs:** Cockpit Console → *Data sources* → *Custom data
  sources*. Not secrets (they are useless without a token). Two SEPARATE
  values are required because Scaleway gives each data source type its own
  opaque ID — `<id>.metrics.cockpit.<region>.scw.cloud` vs
  `<id>.logs.cockpit.<region>.scw.cloud` — neither is derivable from the
  other. The secret names deliberately match the observability runtime's
  `COCKPIT_METRICS_URL` / `COCKPIT_LOGS_URL` naming, so the same value works
  as a namespace env var (runtime) and a repo secret (deploy). A consumer
  using only one rule kind sets only the matching secret.
- **Token:** set `COCKPIT_TOKEN` (least privilege: ObservabilityFullAccess) —
  or leave it unset to fall back to `SCW_SECRET_KEY` when your deploy key
  already carries observability permissions (shared-key mode).
- **Idempotency & verification:** the push overwrites the namespace's rules;
  afterwards the namespace is read back and every declared group must be
  present. A vanished group fails the job — an alert path that does not work
  must not look green.
- **Teardown:** without `alert_rules_prune: "1"` a group that exists in the
  namespace but not in your YAML produces a `::warning::` (alert rules are
  never deleted silently — same policy as `--prune`). With `"1"` it is
  deleted.
- **One-time bootstrap per project+region** (manual, not automated):
  enable the alert manager and create a contact point —
  `scw cockpit alert-manager enable ...` and
  `scw cockpit contact-point create ...` (email, `send-resolved-notifications=true`).
  A disabled alert manager or missing contact point surfaces as a readable
  error on the push, not as a silent success.

## Maintainer appendix

### How to bump the SDK safely

1. Dependabot opens a weekly PR for `scripts/requirements-deploy.txt`
   (`.github/dependabot.yml`, `directory: /scripts`) with regenerated sha256
   hashes — or bump manually.
2. **Bump `scaleway` and `scaleway-core` in lockstep** (issue #68): `scaleway`
   hard-requires the exact matching `scaleway-core` version, and Dependabot
   bumps them as separate PRs — a lone `scaleway-core` bump makes the lock
   unresolvable (`ResolutionImpossible`) and breaks every consumer deploy at
   the install step. Close the lone Dependabot PR; wait for the matching
   `scaleway` release (both are published together), then bump both lines and
   regenerate the hashes.
3. Review the upstream delta (`scaleway-sdk-python` releases) — the deploy job also
   emits a warn-only release-drift warning when a newer tag exists. Also re-check
   that the `requests.request` call is unchanged (the timeout patch in
   `scripts/deploy.py` depends on it).
4. The `test` check must pass — it now includes two gates added for issue #68:
   the lockstep test (`scaleway`/`scaleway-core` pins identical) and a
   `pip install --dry-run --require-hashes` resolve of the deploy lock.
5. Merge, then tag the new release (`v1.1`, `v1.2`, … — `v1` is protected and
   stays put) and let consumers bump their pin.

### Maintainer notes (reusable-workflow mechanics)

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

### Public-safety rule (this repo is public)

Never put **private** data into code, docs, tests, issues, commit messages or logs:
no private namespace names (e.g. `ns-…`), consumer repo names, project/organization
IDs, access keys, or real domain names. Use generic placeholders in examples
(`owner/repo@<40-char-commit-sha>`, `shared_pkg/`, `<namespace>`). When in doubt,
scrub before pushing — issues #41–#48 were sanitized accordingly.

**`--prune` requires explicit confirmation.** Pruning deletes functions that
are no longer in the `serverless.yml` — a real (non-dry-run) prune run needs
`DEPLOY_PRUNE_CONFIRM=1` set, otherwise it aborts before deleting anything.
`--dry-run` shows the delete list without confirmation.

**No real-API smoke test in this repo, by design.** CI (`test.yml`) runs on
fakes and synthetic data only; the upload-pool benchmark
(`tests/bench_upload_pool.py`) is run manually when needed, not in CI. A check against the real Scaleway API
would need real `SCW_*` credentials — in a public repo, repo secrets are
exposed to everyone with write access, and the preflight write probe would even
require write access to a production namespace. Real-API validation therefore
happens in the **consumer repos**, which hold the deploy secrets anyway: run
`python3 scripts/preflight_sdk.py` and `python3 scripts/deploy.py --dry-run` (both scripts require **Python 3.14+** — declared in `pyproject.toml`; on older interpreters they fail at import with a SyntaxError)
there (read-only apart from the no-op write probe).

## License

Apache-2.0 — see [LICENSE](LICENSE).

## Trademarks

Scaleway is a trademark of Scaleway SAS. This project is not affiliated with,
endorsed by, or sponsored by Scaleway. "Scaleway" is used descriptively to indicate
that this project targets the Scaleway API and Scaleway Serverless Functions.
