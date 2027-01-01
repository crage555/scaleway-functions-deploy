#!/usr/bin/env python3
"""Deploy via the official Scaleway Python SDK — replaces the serverless CLI.

Requires Python 3.14+ (PEP 758 syntax — older interpreters fail at IMPORT
with a SyntaxError, not at runtime; declared in pyproject.toml). Runtime deps:
stdlib + PyYAML (scaleway SDK imported lazily, hash-pinned).

Reads serverless.yml as the declarative single source (PyYAML safe_load —
pinned in requirements-deploy.txt and requirements-test.txt),
builds the zip like package.patterns, and deploys per function mirroring the
official CLI flow (`scw function deploy`, scaleway-cli custom_deploy.go):
  list namespaces (by name) -> list functions -> create|update (all attributes)
  -> get_function_upload_url -> presigned PUT of the zip (X-Auth-Token)
  -> update_function(redeploy=true) -> phase 2: get_function polling until ready.

Why SDK instead of the scw CLI binary: the CLI's first API call hung in CI for a
variable 2.5-27 min. The SDK core calls requests
WITHOUT a timeout (scaleway_core/api.py) — we patch requests.request AND
requests.Session.request with a fixed
(connect, read) timeout and add our own retry with backoff (call_api). Every HTTP
call is therefore deterministically bounded.

Auth: SCW_ACCESS_KEY / SCW_SECRET_KEY / SCW_DEFAULT_PROJECT_ID /
SCW_DEFAULT_ORGANIZATION_ID / SCW_DEFAULT_REGION (env, checked in preflight).
Namespace env/secrets are NOT touched (they stay on the namespace in the Console).

SDK imports are lazy (only in make_api) — the test suite imports this module
without the SDK installed. stdlib + PyYAML + (in the deploy job) scaleway==2.15.0.
Usage: SCW_* set -> python3 scripts/deploy.py [--prune] [--dry-run]
(--prune deletes functions not in the yml — requires DEPLOY_PRUNE_CONFIRM=1)
(--prune = singleSource replacement: deletes functions in the namespace that are
not declared in the yml)
"""

import fnmatch
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed

# ROOT/YML default to this repo — in reusable-workflow mode (workflow_call from
# another repo) DEPLOY_ROOT/DEPLOY_YML point at the CALLER checkout, so
# serverless.yml and the zip come from the target project, not the tooling repo.
ROOT = os.environ.get("DEPLOY_ROOT") or os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))
)
YML = os.environ.get("DEPLOY_YML") or os.path.join(ROOT, "serverless.yml")

# Bundles (v1.4): DEPLOY_BUNDLES = "owner/repo@<40-char-sha>[:subdir];..." —
# SHA-pin only. Validated and fetched via git BEFORE any Scaleway API call and
# merged into the zip root by build_zip (fail-fast on collision).
BUNDLE_SPEC = os.environ.get("DEPLOY_BUNDLES", "")
BUNDLE_WORK = os.environ.get("DEPLOY_BUNDLE_WORK_DIR") or os.path.join(
    ROOT, ".bundle-work"
)
# never land in the zip (tooling/bundle work dirs = leak vector). issue #48:
# dev artifacts are never runtime files — hard-excluded regardless of the
# consumer's package.patterns (root-anchored names also match bundle root
# files). Entries are anchored at the ZIP ROOT by design: a plain "LICENSE"
# excludes the root file only — a "docs/LICENSE" ships unless the consumer
# excludes it explicitly (review issue 12)
ALWAYS_EXCLUDED = [
    ".deploy-tooling/**",
    ".bundle-work/**",
    ".serverless/**",
    ".pytest_cache/**",
    ".ruff_cache/**",
    ".pre-commit-config.yaml",
    "LICENSE",
    "SECURITY.md",
    # secret-like files are never runtime files — hard-excluded like the dev
    # artifacts above, so an accidentally committed .env or key never ships
    # (function env vars come from the namespace, never from the zip)
    ".env",
    ".env.*",
    "*.env",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
]
BUNDLE_RE = re.compile(
    r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)@([0-9a-fA-F]{40})(?::([A-Za-z0-9_./-]+))?$"
)


# subdir must not contain path-traversal segments ('..', leading '/') —
# otherwise the bundle src could point outside the checkout and build_zip
# would pack foreign runner files into the function zip.
def _safe_subdir(subdir):
    if subdir is None:
        return None
    if subdir.startswith("/") or "\\" in subdir:
        return None
    parts = [p for p in subdir.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        return None
    return "/".join(parts) or None


CONNECT_TIMEOUT_S = 10  # TCP/TLS connect
READ_TIMEOUT_S = 60  # waiting for the response (API calls)
UPLOAD_TIMEOUT_S = 120  # presigned PUT of the zip
MAX_ATTEMPTS = 4  # retries per API call on transient errors
GIT_TIMEOUT_S = 60  # bounds a hanging git fetch (SHA-pinned, depth 1)
# Function timeout bounds per the official Scaleway docs (Functions
# limitations: HTTP request duration 10 seconds to 60 minutes):
# https://www.scaleway.com/en/docs/serverless-functions/reference-content/functions-limitations/
# review round 13: 300s was the official PLUGIN's default, not an API maximum —
# the old limit rejected valid configurations
TIMEOUT_MIN_S = 10
TIMEOUT_MAX_S = 600
RETRY_BACKOFF_S = 5  # linear backoff: wait = RETRY_BACKOFF_S * attempt
# Phase 2 (waiting for all functions): overall deadline + poll interval.
# FUNCTION_TRANSIENT_STATUSES of the SDK (content.py): deleting/creating/pending
TRANSIENT_STATUSES = {"deleting", "creating", "pending"}
WAIT_ALL_DEADLINE_S = 480  # one deadline for ALL functions (round-robin)
WAIT_POLL_S = 10


def _log(msg):
    """Timestamped log with flush — in CI (no TTY) stdout is otherwise buffered
    and would be empty if the job is killed (timeout-minutes)."""
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


# issue #72: identifying details — public base URLs (they carry the random
# namespace/function slug, not derivable from serverless.yml), namespace IDs
# and function IDs — are logged ONLY on explicit opt-in (DEPLOY_LOG_DETAILS=1,
# wired from the log_details workflow input). Consumers with a public deploy
# repo must not leak them into the run logs by default.
def _details_on():
    return (os.environ.get("DEPLOY_LOG_DETAILS") or "0") == "1"


def _log_detail(msg):
    """Detail line (URLs with random slugs, resource IDs) — only when opted in."""
    if _details_on():
        _log(msg)


def _fid_suf(fid):
    """Function-ID suffix for log lines — empty unless DEPLOY_LOG_DETAILS=1."""
    return f" ({fid})" if _details_on() else ""


# issue #74: SDK error messages typically embed resource UUIDs ("unknown
# resource <uuid>") — strip them in the default failure output, since failed
# deploy logs are exactly the ones people share publicly when asking for help.
_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


def _redact(msg):
    """Resource UUIDs -> '<uuid>' — unless DEPLOY_LOG_DETAILS=1."""
    if _details_on():
        return msg
    return _UUID_RE.sub("<uuid>", msg)


def parse_serverless_yml(text):
    """serverless.yml via PyYAML (safe_load — pinned in both requirements
    files): comments, quoting, nested blocks and multiline scalars are YAML's
    problem now, not ours. package.patterns keeps the official plugin's
    semantics: entries starting with '!' are excludes, entries WITHOUT '!'
    form an allowlist (only matching paths land in the zip — what migrants
    from the official serverless plugin expect)."""
    import yaml

    doc = yaml.safe_load(text) or {}
    provider = doc.get("provider") or {}
    package = doc.get("package") or {}
    out = {
        "service": doc.get("service"),
        "runtime": provider.get("runtime"),
        "region": provider.get("scwRegion") or "fr-par",
        "provider": provider,  # review round 5: provider-level DEFAULTS for
        # the per-function keys — the official plugin applies them, so
        # migrants expect a provider: timeout: 120s to reach the functions
        "provider_unknown": [
            k
            for k in provider
            if k
            not in (
                "name",
                "runtime",
                "scwRegion",
                "env",
                "memoryLimit",
                "minScale",
                "maxScale",
                "timeout",
                "privacy",
                "httpOption",
                "sandbox",
            )
        ],
        "excludes": [],
        "includes": [],
        "functions": {},
        "env_ignored": [],  # issue #81: env: blocks we do NOT apply (namespace env instead)
    }
    for pat in package.get("patterns") or []:
        pat = str(pat)
        if pat.startswith("!"):
            out["excludes"].append(pat[1:])
        else:
            out["includes"].append(pat)
    if provider.get("env"):  # issue #81: provider-level env: is ignored
        out["env_ignored"].append("provider")
    for name, spec in (doc.get("functions") or {}).items():
        fn = dict(spec or {})
        fn["name"] = name
        if fn.pop("env", None):  # issue #81: function-level env: is ignored
            out["env_ignored"].append(name)
        out["functions"][name] = fn
    return out


def _match(rel, pat):
    """glob match: 'dir/**' covers the dir itself and everything below; other
    patterns match the full rel path or the basename."""
    if pat.endswith("/**"):
        p = pat[:-3]
        return rel == p or rel.startswith(p + "/")
    if "*" in pat:
        return fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(os.path.basename(rel), pat)
    return rel == pat


def _excluded(rel, patterns):
    return any(_match(rel, pat) for pat in patterns)


def parse_bundles(spec):
    """Parse + validate DEPLOY_BUNDLES: owner/repo@<40-char-sha>[:subdir],
    ';'-separated. SHA-pin only — tags/branches are rejected."""
    bundles = []
    for part in (spec or "").split(";"):
        part = part.strip()
        if not part:
            continue
        m = BUNDLE_RE.match(part)
        if not m:
            raise RuntimeError(
                f"invalid bundle '{part}' — expected "
                "owner/repo@<40-char-commit-sha>[:subdir] (';' as separator, SHA-pin required)"
            )
        owner, repo, sha, subdir = m.groups()
        subdir = _safe_subdir(subdir)
        if m.group(4) is not None and subdir is None:
            raise RuntimeError(
                f"invalid bundle subdir in '{part}' — no '..' or absolute paths allowed"
            )
        bundles.append(
            {
                "owner": owner,
                "repo": repo,
                "sha": sha.lower(),
                "subdir": subdir,
                "src": None,
            }
        )
    return bundles


def _git_env():
    """Env for git — GITHUB_TOKEN (private repos) via GIT_CONFIG_* env vars,
    so the token lands neither in argv nor in logs."""
    env = dict(os.environ)
    token = os.environ.get("GITHUB_TOKEN", "")
    if token:
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = "http.https://github.com/.extraheader"
        env["GIT_CONFIG_VALUE_0"] = f"Authorization: Bearer {token}"
    return env


GIT_BIN = shutil.which("git") or "git"


def _run_git(args, cwd, env):
    # timeout: a hanging git fetch would otherwise block the job until the
    # WORKFLOW timeout kills it — 60s is plenty for a SHA-pinned depth-1 fetch
    try:
        proc = subprocess.run(
            [GIT_BIN, *args],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(
            f"git {' '.join(args)} timed out after {GIT_TIMEOUT_S}s "
            "(network or credential problem?)"
        ) from e
    if proc.returncode != 0:
        token = os.environ.get("GITHUB_TOKEN", "")
        err = proc.stderr
        # defense-in-depth ONLY: the token never reaches argv or the env
        # visible to git because _git_env() passes it via GIT_CONFIG_* —
        # this masking catches whatever a git error message still echoes
        if token:
            err = err.replace(token, "***")
        raise RuntimeError(
            f"git {' '.join(args)} failed (rc={proc.returncode}): {err.strip()[:500]}"
        )
    return proc.stdout


def fetch_bundles(bundles, work_dir=BUNDLE_WORK):
    """Fetch bundles via git (depth 1, exact SHA) into work_dir."""
    os.makedirs(work_dir, exist_ok=True)
    env = _git_env()
    for i, b in enumerate(bundles):
        dest = os.path.join(work_dir, f"bundle-{i}")
        if os.path.exists(dest):
            shutil.rmtree(dest)
        os.makedirs(dest)
        url = f"https://github.com/{b['owner']}/{b['repo']}.git"
        _run_git(["init", "-q"], dest, env)
        _run_git(["remote", "add", "origin", url], dest, env)
        _run_git(["fetch", "-q", "--depth", "1", "origin", b["sha"]], dest, env)
        _run_git(["checkout", "-q", "--detach", "FETCH_HEAD"], dest, env)
        # review issue 11: verify the checkout IS the pinned SHA — the fetch
        # resolves the SHA server-side; rev-parse proves what actually landed
        # in the bundle that goes into the zip
        head = (_run_git(["rev-parse", "HEAD"], dest, env) or "").strip().lower()
        if head != b["sha"]:
            raise RuntimeError(
                f"bundle {b['owner']}/{b['repo']}: fetched HEAD "
                f"'{head or '<empty>'}' does not match the pinned SHA '{b['sha']}'"
            )
        src = os.path.join(dest, b["subdir"]) if b["subdir"] else dest
        # Containment: src must stay inside the bundle checkout
        if os.path.realpath(src) != os.path.realpath(dest) and not os.path.realpath(
            src
        ).startswith(os.path.realpath(dest) + os.sep):
            raise RuntimeError(
                f"bundle {b['owner']}/{b['repo']}@{b['sha']}: subdir '{b['subdir']}' escapes the checkout"
            )
        if not os.path.isdir(src):
            raise RuntimeError(
                f"bundle {b['owner']}/{b['repo']}@{b['sha']}: subdir '{b['subdir']}' not found"
            )
        b["src"] = src
        sub = f":{b['subdir']}" if b["subdir"] else ""
        _log(f"bundle {b['owner']}/{b['repo']}@{b['sha']}{sub} gefetcht")
    return bundles


def _bundle_summary(bundles):
    """One line per bundle in the step summary (auditable on the run page)."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as f:
        f.write("## Bundles (SHA-pinned)\n")
        for b in bundles:
            sub = f" (subdir `{b['subdir']}`)" if b["subdir"] else ""
            f.write(f"- `{b['owner']}/{b['repo']}@{b['sha']}`{sub}\n")


def _check_root_shadow(rel, origin):
    """Fail fast when a zip-root entry shadows a stdlib top-level module (issue #57):
    a root-level `http.py` (or `http/`) breaks the worker at boot because the
    function root is on sys.path. Bundle ':subdir' merges the subdir CONTENTS
    into the zip root — never point it at an importable package."""
    first = rel.split("/")[0]
    mod = first[:-3] if first.endswith(".py") else first
    if mod in sys.stdlib_module_names:
        raise RuntimeError(
            f"zip root entry '{rel}' ({origin}) shadows stdlib module '{mod}' — "
            "the worker would fail to boot. A bundle ':subdir' flattens the subdir "
            "contents into the zip root; bundle the repo root instead, or move the "
            "file into a package directory"
        )


def build_zip(cfg, dest, bundles=None):
    """Zip like package.patterns: '!…' entries exclude, entries without '!'
    form an allowlist (only matching repo paths land in the zip — the official
    plugin's semantics, so migrants keep their intent). The allowlist applies
    to repo files only: bundles (DEPLOY_BUNDLES) are an explicit, separate
    intent and are governed by excludes + ALWAYS_EXCLUDED alone.
    Bundle directories are merged into the zip root, collision -> fail-fast.
    package.patterns + ALWAYS_EXCLUDED also apply to bundle files (a bundle's
    tests/** or .github/** does not land unfiltered in the zip)."""
    bundles = bundles or []
    patterns = list(cfg["excludes"]) + ALWAYS_EXCLUDED
    includes = list(cfg.get("includes") or [])
    seen = {}
    n = 0
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        for b in bundles:
            for dirpath, dirnames, filenames in os.walk(b["src"]):
                dirnames[:] = [
                    d
                    for d in dirnames
                    if d
                    not in (
                        "node_modules",
                        ".git",
                        "__pycache__",
                        ".serverless",
                        ".pytest_cache",
                        ".ruff_cache",
                    )
                ]
                for f in filenames:
                    full = os.path.join(dirpath, f)
                    rel = os.path.relpath(full, b["src"])
                    if _excluded(rel, patterns):
                        continue  # patterns gelten fuer Bundle-Dateien ebenso
                    # review round 6: the symlink check runs AFTER the
                    # exclusion — a symlink that patterns exclude never
                    # lands in the zip, so rejecting it would make the
                    # excludes useless for symlinks
                    # z.write() packs a symlink's TARGET content — a committed
                    # symlink to a system file would ship verbatim; reject
                    # (dir symlinks are not followed by os.walk and thus
                    # simply absent from the zip)
                    if os.path.islink(full):
                        raise RuntimeError(
                            f"symlink '{rel}' (bundle {b['owner']}/{b['repo']}) "
                            "rejected — the zip would contain the target's "
                            "content (e.g. a system file). Commit real files"
                        )
                    if rel in seen:
                        raise RuntimeError(
                            f"bundle collision: '{rel}' is duplicated "
                            f"({seen[rel]} vs bundle {b['owner']}/{b['repo']}) — "
                            "scope the bundle to its package subdir via "
                            "'owner/repo@<sha>:<subdir>' to ship only what the runtime needs"
                        )
                    seen[rel] = f"bundle {b['owner']}/{b['repo']}"
                    _check_root_shadow(rel, f"bundle {b['owner']}/{b['repo']}")
                    z.write(full, rel)
                    n += 1
        for dirpath, dirnames, filenames in os.walk(ROOT):
            dirnames[:] = [
                d
                for d in dirnames
                if d
                not in (
                    "node_modules",
                    ".git",
                    "__pycache__",
                    ".deploy-tooling",
                    ".bundle-work",
                    ".serverless",
                    ".pytest_cache",
                    ".ruff_cache",
                )
            ]
            for f in filenames:
                full = os.path.join(dirpath, f)
                rel = os.path.relpath(full, ROOT)
                if _excluded(rel, patterns):
                    continue
                if includes and not any(
                    _match(rel, pat) for pat in includes
                ):  # allowlist: repo paths must match a positive pattern
                    continue
                # review round 6: symlink check AFTER exclusion + allowlist —
                # a symlink the patterns filter out never lands in the zip
                if os.path.islink(full):  # same rejection as bundle files
                    raise RuntimeError(
                        f"symlink '{rel}' (repo) rejected — the zip would "
                        "contain the target's content. Commit real files"
                    )
                if rel in seen:
                    raise RuntimeError(
                        f"bundle collision: '{rel}' already exists in the repo ({seen[rel]}) — "
                        "scope the bundle to its package subdir via "
                        "'owner/repo@<sha>:<subdir>' to ship only what the runtime needs"
                    )
                seen[rel] = "repo"
                _check_root_shadow(rel, "repo")
                z.write(full, rel)
                n += 1
    return n


def _validate_cfg(cfg):
    """Validate the parsed config BEFORE any API call (review issue 12): a
    typo like memoryLimit: '256x' must fail here as a named validation error,
    not as a bare ValueError mid-deploy after the namespace was touched.
    Enum values and scale/timeout ranges are checked here too — an invalid
    value must not surface only at the API call (review round 3). Since
    review round 5 the check runs on the RESOLVED values (function >
    provider > default), so provider-level defaults are validated too."""
    if not cfg["service"]:
        raise RuntimeError("serverless.yml: 'service' (namespace name) is missing")
    for name, fn in cfg["functions"].items():
        if not fn.get("handler"):
            raise RuntimeError(f"function '{name}': 'handler' is required")
        if not (fn.get("runtime") or cfg["runtime"]):
            raise RuntimeError(
                f"function '{name}': no runtime (provider or function level)"
            )
        scales = {}
        # review round 15: validate the value that is actually SHIPPED — the
        # defaults must match _attrs (memoryLimit 256, minScale 0, maxScale 1),
        # not a phantom "0" across the board
        defaults = {"memoryLimit": "256", "minScale": "0", "maxScale": "1"}
        for key in ("memoryLimit", "minScale", "maxScale"):
            val = _pick(fn, cfg, key, defaults[key])
            try:
                scales[key] = int(val)
            except TypeError, ValueError:
                raise RuntimeError(
                    f"function '{name}': '{key}' must be an integer, got {val!r}"
                ) from None
        if scales["maxScale"] < scales["minScale"]:
            raise RuntimeError(
                f"function '{name}': maxScale {scales['maxScale']} is smaller "
                f"than minScale {scales['minScale']}"
            )
        privacy = _pick(fn, cfg, "privacy", "public")
        if privacy not in ("public", "private"):
            raise RuntimeError(
                f"function '{name}': 'privacy' must be 'public' or 'private', got {privacy!r}"
            )
        http_option = _pick(fn, cfg, "httpOption", "redirected")
        if http_option not in ("redirected", "enabled"):
            raise RuntimeError(
                f"function '{name}': 'httpOption' must be 'redirected' or "
                f"'enabled', got {http_option!r}"
            )
        sandbox = _pick(fn, cfg, "sandbox", "v2")
        if sandbox not in ("v1", "v2"):
            raise RuntimeError(
                f"function '{name}': 'sandbox' must be 'v1' or 'v2', got {sandbox!r}"
            )
        timeout = _pick(fn, cfg, "timeout", "60s")
        m = re.fullmatch(r"(\d+)s", str(timeout))
        if not m:
            raise RuntimeError(
                f"function '{name}': 'timeout' must be a duration string like "
                f"'60s', got {timeout!r}"
            )
        if not TIMEOUT_MIN_S <= int(m.group(1)) <= TIMEOUT_MAX_S:
            raise RuntimeError(
                f"function '{name}': 'timeout' must be {TIMEOUT_MIN_S}-"
                f"{TIMEOUT_MAX_S}s (Scaleway Functions limits), got {timeout!r}"
            )


def _provider_default(cfg, key, default):
    """Provider-level value or the hardcoded default (review round 5 —
    provider-level defaults like the official serverless plugin applies)."""
    p = cfg.get("provider") or {}
    val = p.get(key)
    return default if val is None else val


def _pick(fn, cfg, key, default):
    """Effective per-function value: function level > provider level >
    hardcoded default. None-checked, NOT truthiness-checked — a function-level
    minScale: 0 must not fall through to a provider-level 1."""
    val = fn.get(key)
    if val is not None:
        return val
    return _provider_default(cfg, key, default)


def _attrs(fn, cfg):
    """serverless.yml keys -> SDK kwargs for create_function/update_function.

    Enum fields (runtime/privacy/http_option/sandbox) stay strings: the generated
    marshalling passes values through 1:1 (marshalling.py) and the enums are
    str-enums — json.dumps serializes both the same.
    """
    attrs = {
        "runtime": fn.get("runtime") or cfg["runtime"],
        "handler": fn["handler"],
        "privacy": _pick(fn, cfg, "privacy", "public"),
        "http_option": _pick(fn, cfg, "httpOption", "redirected"),
        "sandbox": _pick(fn, cfg, "sandbox", "v2"),
        "memory_limit": int(_pick(fn, cfg, "memoryLimit", "256")),
        "min_scale": int(_pick(fn, cfg, "minScale", "0")),
        "max_scale": int(_pick(fn, cfg, "maxScale", "1")),
        "timeout": _pick(
            fn, cfg, "timeout", "60s"
        ),  # API expects a duration string '60s'/'120s'
    }
    if fn.get("description"):  # optional field
        attrs["description"] = fn["description"]
    return attrs


def _retryable(exc):
    """Transient = network errors (requests.* inherit OSError) or HTTP >= 500.

    Duck-typing instead of import: status_code (ScalewayException) or code
    (urllib.error.HTTPError). 4xx (e.g. 403 presigned PUT) is NOT retryable.
    """
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(exc, "code", None)
    if isinstance(status, int):
        return status >= 500
    return isinstance(exc, OSError)


def call_api(fn, *args, deadline=None, **kwargs):
    """API call with retry+backoff — each attempt has a deadline thanks to the
    timeout patch. deadline (time.monotonic() timestamp): when set, no further
    attempt or backoff sleep is STARTED once it has passed — the worst-case
    overshoot is the one in-flight attempt, bounded by the requests timeout
    pair. Used by _wait_all_ready so its overall deadline stays hard even
    though a TimeoutError is an OSError and therefore retryable."""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            if attempt == MAX_ATTEMPTS or not _retryable(exc):
                raise
            wait = RETRY_BACKOFF_S * attempt
            if deadline is not None and time.monotonic() + wait >= deadline:
                raise  # deadline reached: the failure propagates instead of retrying
            _log(
                f"  retry {attempt}/{MAX_ATTEMPTS - 1} after {type(exc).__name__}"
                f" (waiting {wait}s)"
            )
            time.sleep(wait)
    raise RuntimeError("unreachable")


def _patch_requests_timeout():
    """The SDK core calls requests.request() WITHOUT a timeout
    (scaleway_core/api.py) — we inject (connect, read), otherwise a call hangs
    forever (the scw-CLI problem).

    Coverage: requests.request is only ONE entry point. requests.get/post and
    every Session user funnel into Session.request (requests.api.request builds
    a Session and calls session.request), so we patch Session.request as well —
    together the two cover all SDK call paths, present and future. setdefault
    keeps a double pass through both wrappers harmless. Idempotent: make_api()
    may run more than once in a process, and re-wrapping would stack wrappers."""
    import requests

    if getattr(requests, "_scw_timeout_patched", False):
        return
    orig_request = requests.request
    orig_session_request = requests.Session.request

    def _wrapped(method, url, **kwargs):
        kwargs.setdefault("timeout", (CONNECT_TIMEOUT_S, READ_TIMEOUT_S))
        return orig_request(method, url, **kwargs)

    def _wrapped_session(self, method, url, **kwargs):
        kwargs.setdefault("timeout", (CONNECT_TIMEOUT_S, READ_TIMEOUT_S))
        return orig_session_request(self, method, url, **kwargs)

    requests.request = _wrapped
    requests.Session.request = _wrapped_session
    requests._scw_timeout_patched = True  # guard against double application


def make_api():
    """Official SDK (PyPI scaleway, version pinned in scripts/requirements-deploy.txt,
    installed via pip in the deploy job).

    Returns (client, FunctionV1Beta1API). Lazy import — tests don't need the SDK.
    """
    missing = [
        v
        for v in (
            "SCW_ACCESS_KEY",
            "SCW_SECRET_KEY",
            "SCW_DEFAULT_PROJECT_ID",
        )
        if not os.environ.get(v)
    ]
    if missing:
        raise RuntimeError(
            f"SCW env missing: {', '.join(missing)} (set GitHub secrets)"
        )
    from scaleway import Client
    from scaleway.function.v1beta1 import FunctionV1Beta1API

    _patch_requests_timeout()
    client = Client(
        access_key=os.environ["SCW_ACCESS_KEY"],
        secret_key=os.environ["SCW_SECRET_KEY"],
        default_organization_id=os.environ.get("SCW_DEFAULT_ORGANIZATION_ID") or None,
        default_project_id=os.environ["SCW_DEFAULT_PROJECT_ID"],
        default_region=os.environ.get("SCW_DEFAULT_REGION", "fr-par"),
    )
    api = FunctionV1Beta1API(client)
    _log(f"SDK client ready (region={client.default_region}, api_url={client.api_url})")
    return client, api


def _check_runtime(api, cfg, region):
    """Pre-flight like the scw CLI (validateRuntime in custom_deploy.go):
    every EFFECTIVE runtime must exist in the region, otherwise fail early
    with a clear error instead of mid-deploy. Effective = function level
    over provider level (review round 15): a yml that sets runtime only per
    function must not die on a phantom provider 'None'. Issue #81: an
    EOL/EOS runtime still deploys — warn (like the official plugin does)."""
    runtimes = sorted(
        {
            str(fn.get("runtime") or cfg["runtime"])
            for fn in cfg["functions"].values()
            if fn.get("runtime") or cfg["runtime"]
        }
        | ({str(cfg["runtime"])} if cfg["runtime"] else set())
    )
    if not runtimes:
        raise RuntimeError("no runtime declared (neither provider nor function level)")
    resp = call_api(api.list_function_runtimes, region=region)
    names = sorted(str(getattr(r, "name", "")) for r in resp.runtimes)
    for runtime in runtimes:
        if runtime not in names:
            raise RuntimeError(
                f"Runtime '{runtime}' not available in {region} — "
                f"available: {', '.join(names)}"
            )
        rt = next(
            (r for r in resp.runtimes if str(getattr(r, "name", "")) == runtime),
            None,
        )
        status = str(getattr(rt, "status", "") or "").lower()
        if status and status != "available":
            print(
                f"::warning::runtime '{runtime}' has status '{status}' in {region} "
                f"(EOL/EOS) — plan a runtime migration"
            )
        status_message = str(getattr(rt, "status_message", "") or "")
        if status_message:
            print(f"::warning::runtime '{runtime}': {status_message}")
    _log(f"runtime pre-flight ok: {', '.join(runtimes)} available in {region}")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP 3xx on the presigned PUT: urllib follows redirects and
    would forward the X-Auth-Token header to whatever host the redirect
    names. The host allowlist above only checks the initial URL — a redirect
    would bypass it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        host = urllib.parse.urlsplit(newurl).hostname or ""
        raise RuntimeError(
            f"refusing zip upload redirect (HTTP {code}) to '{host}' — "
            "the upload URL is expected to answer directly, and following "
            "it would forward the X-Auth-Token header to another host"
        )


def _upload_opener():
    """Opener without redirect-following — seam for the tests."""
    return urllib.request.build_opener(_NoRedirectHandler())


def _put_zip(upload_url, secret_key, zip_path, size):
    """Presigned PUT of the zip — mirrors scw-CLI DeployStepFunctionUpload:
    all uploadURL headers + X-Auth-Token, explicit Content-Length, HTTP 200 expected."""
    # never send the secret key to a non-Scaleway host, even if the API
    # response were tampered with — presigned uploads live on *.scw.cloud
    host = urllib.parse.urlsplit(upload_url.url).hostname or ""
    if host != "scw.cloud" and not host.endswith(".scw.cloud"):
        raise RuntimeError(
            f"refusing zip upload to unexpected host '{host}' (expected *.scw.cloud)"
        )
    # stream the zip from disk (file object as data) instead of reading it
    # fully into memory. Explicit Content-Length is the ONLY source of the
    # header: urllib computes it just for bytes data, not for a file object
    # whose length it cannot know — so this is not a duplicate, and reading
    # the file into bytes instead (to let urllib set it) would defeat the
    # streaming (review round 4)
    with open(zip_path, "rb") as f:
        req = urllib.request.Request(upload_url.url, data=f, method="PUT")
        req.add_header("Content-Length", str(size))
        for name, values in (upload_url.headers or {}).items():
            for v in values:
                req.add_header(name, v)
        req.add_header("X-Auth-Token", secret_key)
        with _upload_opener().open(req, timeout=UPLOAD_TIMEOUT_S) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Zip upload failed: HTTP {resp.status}")


def _upload_and_redeploy(
    api, client, function_id, zip_path, size, region, runtime, put_zip
):
    """Upload (fresh presigned URL per retry) + trigger redeploy — like `scw function deploy`."""

    def _upload():
        up = call_api(
            api.get_function_upload_url,
            function_id=function_id,
            content_length=size,
            region=region,
        )
        put_zip(up, client.secret_key, zip_path, size)

    call_api(_upload)
    # CLI deploy step: UpdateFunction(redeploy=true); waiting happens separately in phase 2
    call_api(
        api.update_function,
        function_id=function_id,
        region=region,
        runtime=runtime,
        redeploy=True,
    )


def _wait_all_ready(api, by_name, region, deadline_s=WAIT_ALL_DEADLINE_S):
    """Phase 2: poll all functions via get_function until all are non-transient
    or the overall deadline expires. Issue #83: the per-round polls run in
    parallel (small pool) — a round costs ~1x RTT instead of N x RTT, and one
    slow call no longer delays the status of all other functions.

    Replaces wait_for_function: its 300s default per call was exceeded by a slow
    function, and because TimeoutError is an OSError, call_api repeated the wait
    (a function stuck >10 min in 'pending' -> both 840s attempts died)."""
    pending = dict(by_name)
    end = time.monotonic() + deadline_s
    last_status = {}
    while pending:
        # collect the whole round before failing: with several functions
        # failing at once (the normal case for a shared cause like IAM or a
        # bad runtime), the first failure must not hide the others
        round_failed = []
        with ThreadPoolExecutor(max_workers=min(4, len(pending))) as ex:
            futs = {
                ex.submit(
                    call_api,
                    api.get_function,
                    function_id=fid,
                    region=region,
                    deadline=end,  # review issue 9: no retry/backoff beyond the overall deadline
                ): (
                    name,
                    fid,
                )
                for name, fid in list(pending.items())
            }
            for fut in as_completed(futs):
                name, fid = futs[fut]
                try:
                    fn = fut.result()  # call errors are collected, not raised
                except Exception as exc:
                    round_failed.append(
                        f"{name}{_fid_suf(fid)}: {type(exc).__name__}: {exc}"
                    )
                    continue
                status = str(getattr(fn, "status", ""))
                last_status[name] = status
                if status not in TRANSIENT_STATUSES:
                    if status == "error":
                        round_failed.append(
                            f"{name}{_fid_suf(fid)} is in status 'error' after deploy"
                        )
                        continue
                    _log(f"deployed {name} (status={status})")
                    # issue #81: surface the API's runtime_message after the build
                    # (like the official plugin's
                    # printFunctionInformationAfterDeployment)
                    runtime_message = str(getattr(fn, "runtime_message", "") or "")
                    if runtime_message:
                        print(
                            f"::warning::runtime message for {name}: {runtime_message}"
                        )
                    del pending[name]
        if round_failed:
            # every failure of the round, then the hard abort
            raise RuntimeError(
                "deploy failed for "
                f"{len(round_failed)} function(s): " + "; ".join(sorted(round_failed))
            )
        if not pending:
            break
        remaining = end - time.monotonic()
        if remaining <= 0:
            break
        # clamp the poll sleep to the remaining budget — otherwise the last
        # round could sleep WAIT_POLL_S beyond the deadline (review round 3)
        time.sleep(min(WAIT_POLL_S, remaining))
    if pending:
        raise RuntimeError(
            f"not ready after {deadline_s}s: "
            + ", ".join(f"{n}={last_status.get(n)}" for n in sorted(pending))
        )


def deploy(prune=False, api=None, client=None, put_zip=None, dry_run=False):
    """api/client/put_zip are injectable for tests (otherwise make_api()/_put_zip).
    dry_run: build the zip, run the read-only API calls and print the plan
    (zip file list, create/update per function, prune targets) — never
    writes to the namespace (review round 3)."""
    with open(YML, encoding="utf-8") as f:
        cfg = parse_serverless_yml(f.read())
    # review issue 12: config errors fail BEFORE bundles/API work starts
    _validate_cfg(cfg)
    # issue #81: env: blocks are deliberately NOT applied (env/secrets live on
    # the Scaleway namespace) — but never silently: a consumer migrating from
    # the official serverless plugin expects provider.env / function env to work
    for scope in cfg.get("env_ignored") or []:
        print(
            f"::warning::serverless.yml: env: block in '{scope}' is IGNORED by "
            "this deploy — set env vars on the Scaleway namespace in the Console"
        )
    # review round 5: provider-level defaults ARE applied (function >
    # provider > hardcoded) — anything else in provider: is unknown and
    # must not disappear silently
    for key in cfg.get("provider_unknown") or []:
        print(
            f"::warning::serverless.yml: unknown key 'provider: {key}' is IGNORED "
            "by this deploy (applied provider keys: runtime, scwRegion, env, "
            "memoryLimit, minScale, maxScale, timeout, privacy, httpOption, sandbox)"
        )
    region = cfg["region"]
    # review round 5 (point 4): ONE source for the namespace — the workflow
    # resolves the name once (input override or service:) and passes it via
    # DEPLOY_NAMESPACE, so preflight and deploy can never check/deploy two
    # different names. Fallback: service: from the yml, as before.
    ns_name = os.environ.get("DEPLOY_NAMESPACE") or cfg["service"]
    # validate + fetch bundles BEFORE any Scaleway API call (fail fast on a broken
    # spec before anything happens to the namespace)
    bundles = parse_bundles(BUNDLE_SPEC)
    if bundles:
        bundles = fetch_bundles(bundles, BUNDLE_WORK)
        _bundle_summary(bundles)
    if api is None or client is None:
        client, api = make_api()
    if put_zip is None:
        put_zip = _put_zip

    # The workflow's SDK preflight (scripts/preflight_sdk.py) already verified the
    # runtime — skip the duplicate check when it ran (DEPLOY_PREFLIGHT_DONE=1).
    # The namespace listing below is NOT skipped: it is needed for the namespace ID.
    if not os.environ.get("DEPLOY_PREFLIGHT_DONE"):
        _check_runtime(api, cfg, region)
    _log("first API call: list_namespaces ...")
    ns_resp = call_api(api.list_namespaces, region=region, name=ns_name)
    # do not trust the server-side name filter — match client-side, otherwise a
    # weak filter would deploy into the first namespace of the region
    ns_match = next((ns for ns in ns_resp.namespaces if ns.name == ns_name), None)
    if ns_match is None:
        raise RuntimeError(f"Namespace {ns_name} not found (region {region}).")
    ns_id = ns_match.id
    if _details_on():
        _log(f"namespace {ns_name} = {ns_id} ({region})")
    else:
        _log(f"namespace {ns_name} found ({region})")

    # Build the zip outside the repo root (otherwise os.walk picks up the file being created)
    fd, zip_path = tempfile.mkstemp(suffix=".zip", prefix="deploy-bundle-")
    os.close(fd)
    try:
        _log(f"zip: {build_zip(cfg, zip_path, bundles)} files -> {zip_path}")
        size = os.path.getsize(zip_path)

        # review follow-up: with positive package.patterns (allowlist) a
        # handler path can fall out of the zip — the function would build
        # nothing and fail to boot. Check every declared handler against the
        # zip CONTENTS before touching the namespace.
        with zipfile.ZipFile(zip_path) as z:
            zip_names = set(z.namelist())
        for name, fn in cfg["functions"].items():
            handler = str(fn["handler"])
            handler_file = f"{handler.rsplit('.', 1)[0]}.py"
            if handler_file not in zip_names:
                raise RuntimeError(
                    f"function '{name}': handler file '{handler_file}' is NOT in "
                    "the zip — check package.patterns: entries without '!' form "
                    "an allowlist, and the handler path must match one of them "
                    "(excludes and ALWAYS_EXCLUDED apply on top)"
                )

        by_name = {}
        domain_by_name = {}  # issue #41: public domain per function (not a secret)
        fn_obj_by_name = {}  # issue #83: full Function objects from the list call
        page = 1
        while True:
            fns_resp = call_api(
                api.list_functions,
                namespace_id=ns_id,
                region=region,
                page_size=100,
                page=page,
            )
            by_name.update({f.name: f.id for f in fns_resp.functions})
            domain_by_name.update(
                {f.name: getattr(f, "domain_name", None) for f in fns_resp.functions}
            )
            fn_obj_by_name.update({f.name: f for f in fns_resp.functions})
            total = getattr(fns_resp, "total_count", None)
            if not fns_resp.functions:
                break  # empty page = end of the list — works without total_count
            if total is not None and len(by_name) >= total:
                break
            page += 1
        # total_count is optional in responses — if it IS reported but we read
        # fewer functions than that, the deploy would silently miss functions
        # (no update, no prune) -> surface it instead of failing silently.
        total = getattr(fns_resp, "total_count", None)
        if total and len(by_name) < total:
            print(
                f"::warning::list_functions: read {len(by_name)} of "
                f"{total} reported functions — pagination ended early"
            )

        if dry_run:
            # --dry-run (review round 3): everything so far is read-only
            # (runtimes, namespaces, functions, bundle fetches, zip build);
            # print the plan and stop before phase 1 touches anything
            with zipfile.ZipFile(zip_path) as z:
                infos = z.infolist()
            _log(f"dry run: zip has {len(infos)} files ({size} bytes)")
            for info in sorted(infos, key=lambda i: i.filename):
                _log(f"  {info.file_size:>10} B  {info.filename}")
            for name in sorted(cfg["functions"]):
                action = "update" if name in by_name else "create"
                _log(f"plan: {action} {name}")
            if prune:
                doomed = sorted(n for n in by_name if n not in cfg["functions"])
                if doomed:
                    for n in doomed:
                        _log(f"plan: prune {n}")
                else:
                    _log("plan: prune — nothing to delete")
            _log("dry run complete — no changes were made")
            return

        # Phase 1: configure all functions + upload zip + trigger redeploy.
        # Per-function work is independent -> bounded thread pool
        # (DEPLOY_UPLOAD_CONCURRENCY, default 4; issue #34). Builds then run in
        # parallel at Scaleway; waiting happens together in phase 2.
        try:
            concurrency = int(os.environ.get("DEPLOY_UPLOAD_CONCURRENCY") or "4")
        except ValueError:
            concurrency = 4
        concurrency = max(1, min(concurrency, max(1, len(cfg["functions"]))))

        # issue #41: set MCP_PUBLIC_BASE_URL from the function's public domain so
        # RFC 9728 /.well-known/oauth-protected-resource works without manual env
        # (Scaleway does not pass the Host header into the function event).
        # Opt-out: DEPLOY_SET_PUBLIC_BASE_URL=0. Never overwrite an existing
        # function-level value; namespace env/secrets stay untouched.
        set_base_url = (os.environ.get("DEPLOY_SET_PUBLIC_BASE_URL") or "1") != "0"
        # issue #47: functions without a domain yet (e.g. created in the
        # Console) get MCP_PUBLIC_BASE_URL in a follow-up update after the
        # first build. Mutated from worker threads without a lock: set.add()
        # is GIL-atomic in CPython and each name is added exactly once by its
        # own worker (review issue 12)
        skipped_base_url = set()

        def _public_base_url_env(name, fid, domain):
            """Merged function-level env with MCP_PUBLIC_BASE_URL set (if absent).
            Issue #83: the list_functions response already carries the full
            Function model (incl. environment_variables) — reuse it and save one
            get_function per existing function. Safety fallback: an empty/None
            env dict from the list object triggers the detail fetch, so a server
            that strips env vars from list responses can never cause an update
            that wipes existing variables."""
            fn_obj = fn_obj_by_name.get(name)
            env = dict(getattr(fn_obj, "environment_variables", None) or {})
            if not env:
                cur = call_api(api.get_function, function_id=fid, region=region)
                env = dict(getattr(cur, "environment_variables", None) or {})
            url = f"https://{domain}"
            env.setdefault("MCP_PUBLIC_BASE_URL", url)
            _log_detail(f"public base url: {url}")
            return env

        def _deploy_one(name, fn):
            attrs = _attrs(fn, cfg)
            if name in by_name:
                fid = by_name[name]
                domain = domain_by_name.get(name)
                if set_base_url:
                    if domain:
                        attrs["environment_variables"] = _public_base_url_env(
                            name, fid, domain
                        )
                    else:
                        _log(
                            f"public base url unavailable for {name} (no domain yet)"
                            " — will be set after build"
                        )
                        skipped_base_url.add(name)
                # update_function is PATCH semantics: ONLY fields present in
                # the request body are changed. This line carries the safety
                # of the DEPLOY_SET_PUBLIC_BASE_URL=0 opt-out: with it,
                # environment_variables is deliberately NOT sent and the
                # function's existing env vars stay untouched (a
                # full-replacement API would wipe them on every deploy) —
                # review issue 6. Same guarantee underpins the write probe in
                # preflight_sdk.py (issue 4).
                call_api(api.update_function, function_id=fid, region=region, **attrs)
                _log(f"update {name}{_fid_suf(fid)}")
            else:
                created = call_api(
                    api.create_function,
                    namespace_id=ns_id,
                    region=region,
                    name=name,
                    **attrs,
                )
                fid = created.id
                # dict write from a worker thread: GIL-atomic in CPython, one
                # key per worker — no lock needed (review issue 12)
                by_name[name] = fid
                domain = getattr(created, "domain_name", None)
                domain_by_name[name] = domain
                _log(f"create {name}{_fid_suf(fid)}")
                if set_base_url:
                    if domain:
                        # domain is only known after create -> set env via update
                        attrs["environment_variables"] = {
                            "MCP_PUBLIC_BASE_URL": f"https://{domain}"
                        }
                        call_api(
                            api.update_function, function_id=fid, region=region, **attrs
                        )
                        _log_detail(f"public base url: https://{domain}")
                    else:
                        _log(
                            f"public base url unavailable for {name} (no domain yet)"
                            " — will be set after build"
                        )
                        skipped_base_url.add(name)
            _log(f"upload+redeploy {name} ...")
            _upload_and_redeploy(
                api, client, fid, zip_path, size, region, attrs["runtime"], put_zip
            )

        errors = []
        with ThreadPoolExecutor(max_workers=concurrency) as ex:
            futures = {
                ex.submit(_deploy_one, name, fn): name
                for name, fn in cfg["functions"].items()
            }
            for fut in as_completed(futures):
                try:
                    fut.result()
                except Exception as e:  # keep deploying the rest, then fail named
                    errors.append((futures[fut], e))
        if errors:
            # parallel deploys usually share one cause (IAM, runtime, quota) —
            # report every failed function, not just the first one
            summary = "; ".join(
                f"{name}: {type(err).__name__}: {err}" for name, err in errors
            )
            raise RuntimeError(
                f"deploy of {len(errors)}/{len(cfg['functions'])} "
                f"function(s) failed: {summary}"
            ) from errors[0][1]
        # Phase 2: wait for all functions (they build in parallel), one overall deadline
        _wait_all_ready(api, {name: by_name[name] for name in cfg["functions"]}, region)

        # issue #47: functions that had no domain in phase 1 (e.g. created in the
        # Console) only get one after the first successful build — set the env now
        # with a no-op update (redeploy=false -> no rebuild). Costs nothing on
        # normal deploys: this only runs for functions that were skipped above.
        if set_base_url and skipped_base_url:
            for name in sorted(skipped_base_url):
                fid = by_name[name]
                cur = call_api(api.get_function, function_id=fid, region=region)
                domain = getattr(cur, "domain_name", None)
                if not domain:
                    _log(f"public base url still unavailable for {name} — skipping")
                    continue
                url = f"https://{domain}"
                env = dict(getattr(cur, "environment_variables", None) or {})
                if "MCP_PUBLIC_BASE_URL" not in env:
                    env["MCP_PUBLIC_BASE_URL"] = url
                    call_api(
                        api.update_function,
                        function_id=fid,
                        region=region,
                        environment_variables=env,
                    )
                _log_detail(f"public base url set after build: {url}")

        if prune:
            # review round 12: pruning DELETES production functions — require an
            # explicit confirmation so a stray --prune cannot destroy anything.
            # --dry-run stays confirmation-free (it only shows the delete list)
            if os.environ.get("DEPLOY_PRUNE_CONFIRM") != "1":
                raise RuntimeError(
                    "--prune deletes functions — set DEPLOY_PRUNE_CONFIRM=1 to "
                    "confirm (or run --dry-run first to see the delete list)"
                )
            for name, fid in by_name.items():
                if name not in cfg["functions"]:
                    call_api(api.delete_function, function_id=fid, region=region)
                    _log(f"pruned {name}{_fid_suf(fid)}")
    finally:
        os.unlink(zip_path)


def _print_field(field):
    """Workflow seam (review round 5): extract a config field via the SAME
    PyYAML parser the deploy itself uses — a sed on the raw yml diverges on
    quoting and inline comments and made the preflight see a different
    namespace than the deploy. Prints the raw value; empty string if unset.
    Returns 0 on success, 2 on an unknown field name."""
    with open(YML, encoding="utf-8") as f:
        cfg = parse_serverless_yml(f.read())
    values = {
        "service": str(cfg["service"] or ""),
        "region": str(cfg["region"] or ""),
        "runtime": str(cfg["runtime"] or ""),
        "functions": ",".join(sorted(cfg["functions"])),
    }
    if field not in values:
        print(
            f"unknown --field '{field}' (known: {', '.join(sorted(values))})",
            file=sys.stderr,
        )
        return 2
    print(values[field])
    return 0


def main():
    if "--field" in sys.argv:
        i = sys.argv.index("--field")
        if len(sys.argv) <= i + 1:
            print(
                "usage: deploy.py --field service|region|runtime|functions",
                file=sys.stderr,
            )
            return 2
        return _print_field(sys.argv[i + 1])
    _log(f"deploy.py start (python {sys.version.split()[0]})")
    try:
        deploy(prune="--prune" in sys.argv, dry_run="--dry-run" in sys.argv)
    except Exception as exc:
        # issue #74: failure output must not leak resource UUIDs (SDK errors
        # embed them) unless opted in — with log_details the full traceback
        # propagates, otherwise a redacted one-liner with an opt-in hint
        if _details_on():
            raise
        _log(
            f"deploy failed: {type(exc).__name__}: {_redact(str(exc))} "
            '(rerun with log_details: "1" / DEPLOY_LOG_DETAILS=1 for details)'
        )
        # review round 11: exit code 2 = DETERMINISTIC failure (validation,
        # config, 4xx) — the workflow's second attempt would fail identically,
        # so it must not burn a full zip build + 60s on it. Exit code 1 =
        # potentially transient (5xx exhausted after call_api's retries,
        # OSError) — worth one retry.
        return 1 if _retryable(exc) else 2
    _log("deploy.py done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
