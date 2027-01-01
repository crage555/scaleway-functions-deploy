"""Gate for .github/workflows/deploy.yml + scripts/requirements-deploy.txt.

The tooling repo is consumed via a commit-pinned reusable workflow (@v1), so a
broken workflow or unpinned dependency here breaks every consumer. These tests
run on every PR (see .github/workflows/test.yml).
"""

import os
import re

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
WORKFLOW = open(
    os.path.join(_ROOT, ".github/workflows/deploy.yml"), encoding="utf-8"
).read()
REQUIREMENTS = open(
    os.path.join(_ROOT, "scripts/requirements-deploy.txt"), encoding="utf-8"
).read()
README = open(os.path.join(_ROOT, "README.md"), encoding="utf-8").read()
PREFLIGHT = open(
    os.path.join(_ROOT, "scripts/preflight_sdk.py"), encoding="utf-8"
).read()


def test_workflow_is_reusable_and_callable():
    assert "workflow_call:" in WORKFLOW
    # consumers pin a commit SHA in `uses:` — the workflow must check the tooling
    # out at exactly that SHA: job.workflow_sha. github.workflow_ref would be the
    # full ref path ("owner/repo/.github/workflows/deploy.yml@sha") and
    # github.action_ref the checkout action's own SHA — both invalid checkout refs
    assert "ref: ${{ job.workflow_sha }}" in WORKFLOW
    assert "github.workflow_ref" not in WORKFLOW
    assert "github.action_ref" not in WORKFLOW
    assert "repository: crage555/scaleway-functions-deploy" in WORKFLOW


def test_workflow_never_runs_on_pull_requests():
    assert "github.event_name != 'pull_request'" in WORKFLOW


def test_preflight_writes_step_summary_with_tool_sha():
    # machine-readable audit summary (namespace/region/runtime/functions/tool SHA)
    assert "GITHUB_STEP_SUMMARY" in WORKFLOW
    assert "job.workflow_sha" in WORKFLOW


def test_every_secret_checked_in_bash_preflight_is_mapped_to_env():
    # regression for #23: the bash loop checks SCW_ACCESS_KEY but the step env
    # must map it too, otherwise ${!SCW_ACCESS_KEY} is always empty and every
    # run fails "missing or empty"
    assert (
        "for s in SCW_ACCESS_KEY SCW_SECRET_KEY SCW_DEFAULT_PROJECT_ID; do" in WORKFLOW
    )
    # the legacy SCW_PROJECT_ID alias must be gone — consumers migrate to SCW_DEFAULT_PROJECT_ID
    assert "secrets.SCW_PROJECT_ID" not in WORKFLOW
    # env block of the bash preflight step (up to its run:) must map every name
    preflight_env = WORKFLOW.split("- name: Preflight\n", 1)[1].split("run:", 1)[0]
    for secret in ("SCW_ACCESS_KEY", "SCW_SECRET_KEY", "SCW_DEFAULT_PROJECT_ID"):
        assert f"{secret}: ${{{{ secrets." in preflight_env, secret


def test_preflight_probes_sdk_auth_with_access_key():
    # SCW_ACCESS_KEY must be validated by an early SDK call, before any update —
    # a wrong access key has to fail in preflight, not mid-deploy
    assert "preflight_sdk.py" in WORKFLOW
    assert "SCW_ACCESS_KEY: ${{ secrets.SCW_ACCESS_KEY }}" in WORKFLOW
    # runtime probe is folded into the SDK preflight script
    assert "list_function_runtimes" in PREFLIGHT
    assert "IAM application" in PREFLIGHT
    # deploy step must tell deploy.py the preflight already ran (no duplicate check)
    assert 'DEPLOY_PREFLIGHT_DONE: "1"' in WORKFLOW


def test_upload_concurrency_is_a_caller_input():
    # issue #34: pool size for parallel phase-1 uploads, set by the caller
    assert "upload_concurrency:" in WORKFLOW
    assert "DEPLOY_UPLOAD_CONCURRENCY: ${{ inputs.upload_concurrency }}" in WORKFLOW


def test_readme_documents_required_iam_permissions():
    # issues #44/#45: generic, public-safe IAM docs + symptom map + preflight scope
    assert "## Required IAM permissions" in README
    assert "403" in README and "update_function" in README
    assert "Preflight OK" in README  # states what preflight proves (incl. write probe)
    assert "write" in README.lower()


def test_public_base_url_is_a_caller_input_and_documented():
    # issue #41: MCP_PUBLIC_BASE_URL from the function domain, opt-out input + README
    assert "set_public_base_url:" in WORKFLOW
    assert "DEPLOY_SET_PUBLIC_BASE_URL: ${{ inputs.set_public_base_url }}" in WORKFLOW
    assert "MCP_PUBLIC_BASE_URL" in README
    assert "DEPLOY_SET_PUBLIC_BASE_URL" in README


def test_deploy_job_serialized_per_caller_repo():
    # concurrent deploys in one caller repo must not interleave
    assert "concurrency:" in WORKFLOW
    assert "group: deploy-${{ github.repository }}" in WORKFLOW
    # review round 9: a started deploy ALWAYS completes — cancelling mid
    # phase 1 would leave a half-configured namespace. New runs queue.
    assert "cancel-in-progress: false" in WORKFLOW


def test_workflow_has_no_push_or_dispatch_trigger_in_tooling_repo():
    # this repo has no serverless.yml — a push trigger would only produce
    # failing runs with zero jobs (job-level `if` always skips here);
    # same for workflow_dispatch (review round 10): a manual run triggered
    # HERE always dies at the no-serverless.yml guard. Consumers trigger
    # from their own workflows (workflow_call via `uses:`)
    on_block = WORKFLOW.split("on:", 1)[1].split("\npermissions:", 1)[0]
    assert "push:" not in on_block
    assert "workflow_dispatch:" not in on_block
    assert "workflow_call:" in on_block


def test_workflow_does_not_retry_deterministic_failures():
    # review round 11: deploy.py exits 2 for deterministic failures
    # (validation, config, 4xx) — the bash loop must abort on it instead of
    # burning a full zip build + 60s on an identical second failure
    assert 'if [ "$rc" -eq 2 ]' in WORKFLOW
    assert "no retry" in WORKFLOW


def test_workflow_skips_repos_without_serverless_yml():
    # the tooling repo itself must never deploy itself; the guard must be a
    # STEP check, because hashFiles() is not allowed in a job-level `if`
    # (the workflow would fail to compile -> 0-job runs in every consumer).
    # hashFiles IS allowed inside step `with:` blocks (e.g. the pip cache key).
    pre_steps = WORKFLOW.split("steps:", 1)[0]
    assert "hashFiles(" not in pre_steps
    assert "if [ ! -f serverless.yml ]" in WORKFLOW
    assert "[ ! -f serverless.yml ]" in WORKFLOW


def test_sdk_installed_hash_verified_only_binary():
    assert "pip install --require-hashes --only-binary=:all:" in WORKFLOW
    assert "scripts/requirements-deploy.txt" in WORKFLOW
    # drift warning must compare against the pin from the requirements file,
    # not a hardcoded version (evergreen)
    assert "grep -m1" in WORKFLOW and "$PINNED" in WORKFLOW
    # SDK install is pip-cached, keyed on the requirements hash (hash check still applies)
    assert "actions/cache@" in WORKFLOW
    assert "hashFiles('.deploy-tooling/scripts/requirements-deploy.txt')" in WORKFLOW


def test_requirements_pin_versions_and_hashes():
    pins = re.findall(r"^([a-z0-9_-]+)==([0-9.]+)", REQUIREMENTS, re.MULTILINE)
    assert ("scaleway", "2.18.0") in pins
    assert REQUIREMENTS.count("--hash=sha256:") >= len(pins)
    # every pinned package has at least one hash
    for name, _ver in pins:
        block = re.search(
            rf"^{re.escape(name)}==.*?(?=^\S|\Z)",
            REQUIREMENTS,
            re.MULTILINE | re.DOTALL,
        ).group(0)
        assert "--hash=sha256:" in block, name


def test_scaleway_and_scaleway_core_pin_move_in_lockstep():
    # issue #68: dependabot bumped scaleway-core alone; scaleway==2.15.0 hard-
    # requires scaleway-core==2.15.0, so pip failed with ResolutionImpossible
    # and every consumer deploy broke at the install step. Both packages are
    # released in lockstep — identical pinned versions, no exceptions.
    pins = dict(re.findall(r"^([a-z0-9_-]+)==([0-9.]+)", REQUIREMENTS, re.MULTILINE))
    assert pins.get("scaleway") == pins.get("scaleway-core"), (
        f"scaleway=={pins.get('scaleway')} and "
        f"scaleway-core=={pins.get('scaleway-core')} must be bumped together "
        "(scaleway hard-requires the matching scaleway-core version)"
    )


def test_workflow_uses_unbuffered_python_and_hard_timeouts():
    assert "python3 -u" in WORKFLOW  # unbuffered logs survive a kill
    assert "timeout -k 10 840" in WORKFLOW  # 14 min hard cap per attempt
    assert "timeout-minutes: 35" in WORKFLOW  # job backstop


def test_readme_documents_reusable_workflow_pinning():
    # pinned to a concrete release tag (v1.x), never a branch
    assert re.search(
        r"uses: crage555/scaleway-functions-deploy/\.github/workflows/deploy\.yml@v1\.\d+",
        README,
    )
    assert "never `@main`" in README
    assert "secrets: inherit" in README
    assert "serverless.yml.example" in README


def test_example_yml_parses_and_excludes_tooling():
    import sys

    sys.path.insert(0, os.path.join(_ROOT, "scripts"))
    import deploy

    cfg = deploy.parse_serverless_yml(
        open(os.path.join(_ROOT, "serverless.yml.example"), encoding="utf-8").read()
    )
    assert cfg["service"] and cfg["runtime"] and cfg["region"]
    assert cfg["functions"], "example must declare at least one function"
    assert "scripts/**" in cfg["excludes"]
    assert ".github/**" in cfg["excludes"]


def test_workflow_bundle_input_sha_pinned_and_wired(monkey=None):
    # v1.4: optionaler bundle-Input, SHA-Pin only, vor jedem Scaleway-API-Call
    assert "bundle:" in WORKFLOW
    assert "owner/repo@<40-char-sha>[:subdir]" in WORKFLOW
    # Deploy-Step reicht den Input an deploy.py durch
    deploy_step = WORKFLOW.split("- name: Deploy to Scaleway (Python SDK)", 1)[1]
    assert "DEPLOY_BUNDLES: ${{ inputs.bundle }}" in deploy_step


def test_deploy_script_validates_bundle_spec_before_api(monkey=None):
    src = open(os.path.join(_ROOT, "scripts/deploy.py"), encoding="utf-8").read()
    # parse_bundles + fetch_bundles laufen VOR make_api()/_check_runtime
    body = src.split("def deploy(", 1)[1]
    assert body.index("parse_bundles(BUNDLE_SPEC)") < body.index(
        "client, api = make_api()"
    )
    assert '".deploy-tooling/**"' in src and '".bundle-work/**"' in src
    assert "GITHUB_STEP_SUMMARY" in src  # Step-Summary pro Bundle


def test_log_details_input_defaults_off_and_wired_to_env():
    # issue #72: identifying details (base URLs with the random slug, resource
    # IDs) are opt-in ONLY — the workflow input must default to "0" and be
    # forwarded to deploy.py as DEPLOY_LOG_DETAILS
    assert "log_details:" in WORKFLOW
    input_block = WORKFLOW.split("log_details:", 1)[1].split("permissions:", 1)[0]
    assert 'default: "0"' in input_block  # default: suppressed
    deploy_step = WORKFLOW.split("- name: Deploy to Scaleway (Python SDK)", 1)[1]
    assert "DEPLOY_LOG_DETAILS: ${{ inputs.log_details }}" in deploy_step
    # no identifying detail is logged without the opt-in
    src = open(os.path.join(_ROOT, "scripts/deploy.py"), encoding="utf-8").read()
    assert "DEPLOY_LOG_DETAILS" in src
    assert "_log_detail(" in src and "_details_on()" in src


def test_preflight_failure_output_is_leak_free():
    # issue #74: failure paths must not leak identifying details by default
    # 1. no API error body dump in the bash preflight
    assert "head -c 300 /tmp/scw_ns.json" not in WORKFLOW
    # 2. the namespace name list is gated behind the log_details opt-in
    bash_step = WORKFLOW.split("- name: Preflight\n", 1)[1]
    assert "${{ inputs.log_details }}" in bash_step
    assert "namespace(s) visible in this project" in bash_step
    # 3. the SDK preflight also receives the opt-in env for its redaction
    sdk_preflight = WORKFLOW.split("- name: Preflight — SDK auth probe", 1)[1]
    assert "DEPLOY_LOG_DETAILS: ${{ inputs.log_details }}" in sdk_preflight
    # 4. deploy.py redacts UUIDs in failure output unless opted in
    src = open(os.path.join(_ROOT, "scripts/deploy.py"), encoding="utf-8").read()
    assert "_redact(" in src and "deploy failed:" in src


def test_secret_contract_declared():
    # workflow_call.secrets: callers can only pass an explicit secret map if the
    # contract is declared here (scaleway-billing-mcp#21 hit a startup_failure
    # without it). `secrets: inherit` keeps working regardless.
    # (stdlib-only on purpose: PyYAML is not part of the pinned test runner)
    import re

    secrets_block = re.search(
        r"^    secrets:\n(.*?)(?=^permissions:)", WORKFLOW, re.MULTILINE | re.DOTALL
    )
    assert secrets_block, "workflow_call.secrets block missing"
    block = secrets_block.group(1)
    for secret in ("SCW_ACCESS_KEY", "SCW_SECRET_KEY", "SCW_DEFAULT_PROJECT_ID"):
        entry = re.search(
            rf"^      {secret}:\n(.*?)(?=^      \S|^    \S|\Z)",
            block,
            re.MULTILINE | re.DOTALL,
        )
        assert entry, secret
        assert "required: true" in entry.group(1), secret
    org = re.search(
        r"^      SCW_ORGANIZATION_ID:\n(.*?)(?=^      \S|^    \S|\Z)",
        block,
        re.MULTILINE | re.DOTALL,
    )
    assert org and "required: false" in org.group(1)
    # the optional org ID is needed by the SDK client for org-scoped keys,
    # not by the drift annotation — the description must not mislead
    assert "organization-scoped" in org.group(1)


def test_deploy_environment_input_wired_to_job():
    # issue scaleway-billing-mcp#21: environment: must live in the CALLED
    # workflow (a caller cannot inject it) — default "deploy", auto-created on
    # first use; protection rules are a consumer-side settings change
    import re

    m = re.search(
        r"^      deploy_environment:\n(.*?)(?=^    secrets:)",
        WORKFLOW,
        re.MULTILINE | re.DOTALL,
    )
    assert m, "deploy_environment input missing"
    assert "default: deploy" in m.group(1)
    assert "required: false" in m.group(1)
    assert "environment: ${{ inputs.deploy_environment || 'deploy' }}" in WORKFLOW


def test_no_input_interpolation_in_run_blocks():
    # security review W1: workflow inputs must reach bash via env indirection —
    # direct ${{ inputs.* }} in run: is a command-injection surface for callers
    # composing inputs from github.event data (e.g. branch names)
    chunks = WORKFLOW.split("run: |")
    assert len(chunks) > 1
    for chunk in chunks[1:]:
        block = chunk.split("\n      - ")[0]
        assert "${{ inputs." not in block, block.splitlines()[0]
        assert "${{ secrets." not in block, block.splitlines()[0]


def test_workflow_extracts_fields_via_the_deploy_parser():
    # review round 5: the resolve step must use `deploy.py --field` (the same
    # PyYAML parser as the deploy) — a sed on the raw yml diverges on quotes
    # and inline comments and made the preflight see a different namespace
    # than the deploy. This is the only step in the workflow that makes a
    # real decision, so it is guarded here.
    yml = WORKFLOW
    assert "--field" in yml, "resolve step must extract via deploy.py --field"
    assert "sed -n" not in yml, "no raw-yml sed extraction in the workflow"
    # the extraction needs PyYAML -> the step must run AFTER the SDK install
    resolve = yml.index("- name: Resolve namespace + region")
    install = yml.index("- name: Install Scaleway Python SDK")
    assert install < resolve, "resolve must run after the (PyYAML-providing) install"


def test_workflow_passes_the_resolved_namespace_to_the_deploy():
    # review round 5 (point 4): preflight and deploy must use the SAME
    # resolved name — the deploy step receives it via DEPLOY_NAMESPACE
    assert "DEPLOY_NAMESPACE: ${{ env.NS_NAME }}" in WORKFLOW, (
        "the deploy step must consume the resolved name (input override or "
        "service:), not re-derive it from the yml"
    )


def test_ruff_pins_line_length_and_target_version():
    # review round 5, point 5: line-length and target-version must be pinned —
    # line-length is the default most likely to drift, and the target version
    # must match the CI's Python instead of being guessed
    ruff = open(os.path.join(_ROOT, "ruff.toml"), encoding="utf-8").read()
    assert "line-length = 88" in ruff
    assert 'target-version = "py314"' in ruff


def test_environment_input_falls_back_for_manual_dispatch():
    # review round 7: input defaults apply to workflow_call only — on a
    # workflow_dispatch the deploy_environment input is EMPTY, and
    # `environment:` with an empty name is at best undefined. The expression
    # must carry its own fallback.
    assert "environment: ${{ inputs.deploy_environment || 'deploy' }}" in WORKFLOW, (
        "the environment: expression needs a || 'deploy' fallback: the input's "
        "default: does not apply to workflow_dispatch"
    )


def test_python_requirement_is_declared():
    # review round 14: the tooling is 3.14-only (PEP 758 syntax) — the
    # requirement must be declared in pyproject.toml so tooling (and humans)
    # can read it, instead of failing with a bare SyntaxError on 3.12
    pyproject = open(os.path.join(_ROOT, "pyproject.toml"), encoding="utf-8").read()
    assert 'requires-python = ">=3.14"' in pyproject
    # both workflows must run the declared version
    test_yml = open(
        os.path.join(_ROOT, ".github/workflows/test.yml"), encoding="utf-8"
    ).read()
    assert 'python-version: "3.14"' in test_yml
    assert 'python-version: "3.14"' in WORKFLOW


def test_lock_files_are_single_line_and_cross_consistent():
    # review round 16: (1) NO backslash continuations in either lock — the
    # continuation format is what broke Dependabot's manifest parsing
    # (billing PR #76: version bumped, stale hash kept). (2) the "same pinned
    # version + hashes" claim in the headers is verified, not just asserted.
    import re

    def pins(path):
        text = open(os.path.join(_ROOT, path), encoding="utf-8").read()
        assert not re.search(r"\\\n", text), f"{path} must be single-line format"
        out = {}
        for line in text.splitlines():
            m = re.match(r"^([A-Za-z0-9_.-]+)==([0-9A-Za-z.]+)\s", line)
            if m:
                out[m.group(1)] = sorted(re.findall(r"--hash=sha256:([0-9a-f]+)", line))
        return out

    test_pins = pins("requirements-test.txt")
    deploy_pins = pins("scripts/requirements-deploy.txt")
    shared = set(test_pins) & set(deploy_pins)
    assert shared, "the locks share packages by design (PyYAML, requests, ...)"
    for name in sorted(shared):
        assert test_pins[name] == deploy_pins[name], (
            f"{name}: test and deploy locks must pin identical hashes"
        )


def test_regen_tool_exists_and_is_documented():
    # review round 16: the documented regeneration path must point at a real
    # tool that reproduces the file format (the old pip-hash one-liner did not)
    assert os.path.exists(os.path.join(_ROOT, "scripts", "regen_requirements.py"))
    test_txt = open(
        os.path.join(_ROOT, "requirements-test.txt"), encoding="utf-8"
    ).read()
    deploy_txt = open(
        os.path.join(_ROOT, "scripts", "requirements-deploy.txt"), encoding="utf-8"
    ).read()
    assert "regen_requirements.py" in test_txt
    assert "regen_requirements.py" in deploy_txt


def test_alert_rules_step_is_opt_in_and_env_indirected():
    # issue #96: the alert rule push must be OPT-IN (no inputs set -> the step
    # never runs, zero behavior change) and env-indirected like every other
    # step — no ${{ }} interpolation in run:
    assert "Push Cockpit alert rules (opt-in)" in WORKFLOW
    assert (
        "if: inputs.alert_rules_metrics != '' || inputs.alert_rules_logs != ''"
        in WORKFLOW
    )
    step = WORKFLOW.split("Push Cockpit alert rules (opt-in)", 1)[1].split("run: |", 1)[
        0
    ]
    assert "${{ secrets.COCKPIT_TOKEN }}" in step
    assert "${{ secrets.COCKPIT_METRICS_URL }}" in step
    assert "${{ secrets.COCKPIT_LOGS_URL }}" in step
    run = WORKFLOW.split("Push Cockpit alert rules (opt-in)", 1)[1].split("run: |", 1)[
        1
    ]
    run_block = run.split("\n      -", 1)[0]
    assert "${{" not in run_block, "run: must use env indirection only"


def test_alert_rules_inputs_and_secrets_declared():
    # opt-in defaults: empty paths, prune off — backward compatible
    for key, _default in (
        ("alert_rules_metrics", '""'),
        ("alert_rules_logs", '""'),
        ("alert_rules_prune", '"0"'),
    ):
        assert f"{key}:" in WORKFLOW, f"input {key} missing"
    for sec in ("COCKPIT_METRICS_URL", "COCKPIT_LOGS_URL", "COCKPIT_TOKEN"):
        assert f"{sec}:" in WORKFLOW, f"secret {sec} not declared"
    # the script must exist and be pinned in the same repo (tooling checkout)
    assert os.path.exists(os.path.join(_ROOT, "scripts", "push_alert_rules.py"))
