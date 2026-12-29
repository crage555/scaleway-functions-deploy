#!/usr/bin/env python3
"""Preflight (SDK): prove the SCW_ACCESS_KEY/SCW_SECRET_KEY pair works with one
cheap SDK call BEFORE anything is updated, and verify the runtime exists.

deploy.py re-checks the runtime later (defense in depth); this probe exists so a
wrong access key fails in preflight, not mid-deploy. The SDK imports are lazy,
so the test suite can import this module without the SDK installed.
"""

import os
import re
import sys

# issue #74: SDK error messages can embed resource UUIDs; the failure output
# is exactly what consumers share when asking for help — strip them by default.
# Opt-in (mirrors deploy.py): DEPLOY_LOG_DETAILS=1 keeps the raw message.
_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


def _redact(msg):
    if (os.environ.get("DEPLOY_LOG_DETAILS") or "0") == "1":
        return msg
    return _UUID_RE.sub("<uuid>", msg)


def main():
    missing = [
        v
        for v in ("SCW_ACCESS_KEY", "SCW_SECRET_KEY", "SCW_DEFAULT_PROJECT_ID")
        if not os.environ.get(v)
    ]
    if missing:
        print(f"::error::GitHub secret(s) missing or empty: {', '.join(missing)}")
        return 1
    region = os.environ.get("NS_REGION", "fr-par")
    runtime = os.environ.get("NS_RUNTIME", "python314")

    # Same time limits as deploy.py: patch requests with a (connect, read)
    # timeout pair instead of the old module-level socket.setdefaulttimeout —
    # a socket default is a process-wide side effect for every socket (also
    # unrelated ones) and bounds the connection setup, not a hanging read on
    # an open connection. The patch is applied HERE, at call time, not at
    # import.
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        import deploy

        deploy._patch_requests_timeout()
    except ImportError:
        # the requests layer is unavailable in the SDK-less test environment
        pass

    from scaleway import Client
    from scaleway.function.v1beta1 import FunctionV1Beta1API

    client = Client(
        access_key=os.environ["SCW_ACCESS_KEY"],
        secret_key=os.environ["SCW_SECRET_KEY"],
        default_project_id=os.environ["SCW_DEFAULT_PROJECT_ID"],
        default_region=region,
    )
    api = FunctionV1Beta1API(client)
    try:
        runtimes = api.list_function_runtimes(region=region)
        ns_resp = api.list_namespaces(region=region)
    except Exception as e:
        code = getattr(e, "status_code", None)
        if code in (401, 403):
            print(
                f"::error::SCW_ACCESS_KEY/SCW_SECRET_KEY pair invalid (HTTP {code}) — "
                "the key must belong to an IAM application, not a user; check IAM scope"
            )
        else:
            print(
                f"::error::SDK preflight call failed: {type(e).__name__}: {_redact(str(e))}"
            )
        return 1
    names = sorted(str(getattr(r, "name", "")) for r in runtimes.runtimes)
    if runtime not in names:
        print(
            f"::error::runtime '{runtime}' not available in {region} — "
            f"available: {', '.join(names)}"
        )
        return 1
    # issue #45: a read-only permission set passes the checks above but fails later
    # at update_function with 403 — probe the write permission now with a no-op
    # update (redeploy=False, no config change) on the first function.
    ns_name = os.environ.get("NS_NAME", "")
    ns = next(
        (n for n in ns_resp.namespaces if getattr(n, "name", "") == ns_name), None
    )
    if ns is None:
        print(
            f"::warning::namespace '{ns_name}' not visible in {region} — "
            "deploy will fail if it does not exist"
        )
    else:
        # page_size=100 (single page): enough for every realistic namespace;
        # beyond that, the probe is still valid — it just picks the
        # deterministic minimum of the first page
        fns = api.list_functions(namespace_id=ns.id, region=region, page_size=100)
        if fns.functions:
            # deterministic target instead of "whatever the list returns
            # first" — the probe names its function in every message, so the
            # same function is probed on every run and the log is reproducible
            probe = min(fns.functions, key=lambda f: str(getattr(f, "name", "")))
            # update_function is PATCH semantics: ONLY fields present in the
            # request body are changed. With no config fields sent and
            # redeploy=False this is a pure write-permission probe — no config
            # change, no rebuild of the production function. If the API were
            # full-replacement, this call would reset the function's config
            # (the review's issue 4) — do not add fields here without
            # re-establishing that this holds.
            try:
                api.update_function(function_id=probe.id, region=region, redeploy=False)
            except Exception as e:
                code = getattr(e, "status_code", None)
                if code == 403:
                    print(
                        f"::error::write permission missing on namespace '{ns_name}' "
                        f"(403 on no-op update_function of '{probe.name}') — attach a "
                        "write-level Functions permission set (e.g. FunctionsFullAccess) "
                        "scoped to this namespace resource"
                    )
                    return 1
                print(
                    f"::error::SDK write probe failed: {type(e).__name__}: {_redact(str(e))}"
                )
                return 1
            print(
                f"write probe OK on '{probe.name}' (no-op update_function, redeploy=false)"
            )
        else:
            print(
                "::warning::namespace visible but empty — write permission not probed "
                "(no function yet); the deploy verifies it on first create/update"
            )
    print(
        f"Preflight OK (SDK): key pair valid, runtime '{runtime}' available in {region}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
