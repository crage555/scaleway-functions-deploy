#!/usr/bin/env python3
"""Preflight (SDK): prove the SCW_ACCESS_KEY/SCW_SECRET_KEY pair works with one
cheap SDK call BEFORE anything is updated, and verify the runtime exists.

deploy.py re-checks the runtime later (defense in depth); this probe exists so a
wrong access key fails in preflight, not mid-deploy. The SDK imports are lazy,
so the test suite can import this module without the SDK installed.
"""

import os
import sys

# shared tooling with deploy.py (same scripts dir): the requests timeout
# patch and the UUID redaction live in ONE place (review issue 11 — two
# copies of the redaction regex had started to drift apart)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import deploy

_redact = deploy._redact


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
    # import (and is idempotent — review issue 2).
    try:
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
        # review round 5 (point 3): same retry semantics as the deploy — a
        # single transient 5xx must not fail the preflight while deploy.py
        # retries the same call at the same spot four times
        runtimes = deploy.call_api(api.list_function_runtimes, region=region)
        ns_resp = deploy.call_api(api.list_namespaces, region=region)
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
    if not runtime:
        # review round 15: no provider runtime (function-level only) — there
        # is nothing to check HERE; deploy.py's _check_runtime validates
        # every effective per-function runtime before any write
        print(
            "no provider runtime set (NS_RUNTIME empty) — function-level "
            "runtimes are validated by the deploy itself"
        )
    elif runtime not in names:
        print(
            f"::error::runtime '{runtime}' not available in {region} — "
            f"available: {', '.join(names)}"
        )
        return 1
    # issue #45: a read-only permission set passes the checks above but fails later
    # at update_function with 403 — probe the write permission now with a no-op
    # update (redeploy=False, no config change) on the first function.
    ns_name = os.environ.get("NS_NAME", "")
    if not ns_name:
        # review round 5 (point 4): an unset NS_NAME must not fail the
        # preflight while the deploy would work — fall back to the SAME
        # source the deploy uses (service: via the shared parser)
        try:
            with open(deploy.YML, encoding="utf-8") as f:
                ns_name = str(deploy.parse_serverless_yml(f.read())["service"] or "")
            if ns_name:
                print(f"NS_NAME unset — using service: '{ns_name}' from {deploy.YML}")
        except OSError:
            ns_name = ""
    if not ns_name:
        print(
            "::error::no namespace to check — set NS_NAME or provide a "
            "serverless.yml with service: (DEPLOY_YML)"
        )
        return 1
    ns = next(
        (n for n in ns_resp.namespaces if getattr(n, "name", "") == ns_name), None
    )
    if ns is None:
        # review round 4: the deploy matches namespaces BY NAME — a name that
        # is not visible here fails the deploy anyway, one step later and
        # with a less actionable message. Fail HERE instead (cheap).
        print(
            f"::error::namespace '{ns_name or '<NS_NAME unset>'}' not visible in "
            f"{region} — deploy will fail at the namespace lookup; check the "
            "ns_name input, the region and the IAM scope of the key"
        )
        return 1
    # review round 4: list ALL pages — with >100 functions the probe must
    # pick the deterministic minimum over the NAMESPACE, not over one page
    fns = []
    page = 1
    while True:
        resp = deploy.call_api(
            api.list_functions,
            namespace_id=ns.id,
            region=region,
            page_size=100,
            page=page,
        )
        fns.extend(resp.functions)
        if not resp.functions:
            break  # empty page = end of the list (total_count is optional)
        page += 1
    if fns:
        # deterministic target instead of "whatever the list returns
        # first" — the probe names its function in every message, so the
        # same function is probed on every run and the log is reproducible
        probe = min(fns, key=lambda f: str(getattr(f, "name", "")))
        # update_function is PATCH semantics: ONLY fields present in the
        # request body are changed. With no config fields sent and
        # redeploy=False this is a pure write-permission probe — no config
        # change, no rebuild of the production function. If the API were
        # full-replacement, this call would reset the function's config
        # (the review's issue 4) — do not add fields here without
        # re-establishing that this holds.
        try:
            deploy.call_api(
                api.update_function,
                function_id=probe.id,
                region=region,
                redeploy=False,
            )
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
