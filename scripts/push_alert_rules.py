#!/usr/bin/env python3
"""Push Cockpit alert rules (Mimir metrics + Loki logs) as part of the deploy.

Issue #96 Phase 1: a repo's alert rule YAML becomes part of the deploy path —
declarative, idempotent, drift-checked. API surface per the Scaleway docs
("Creating alerts programmatically", Cockpit supported endpoints):
  metrics: POST {COCKPIT_METRICS_URL}/prometheus/config/v1/rules/{namespace}
  logs:    POST {COCKPIT_LOGS_URL}/loki/api/v1/rules/{namespace}
  readback: GET on the same path; delete: DELETE .../rules/{namespace}/{group}
Body: Prometheus-style rule-group YAML (Content-Type: application/yaml).
The <namespace> is a logical grouping INSIDE the API, separate from the
group names in the YAML.

Auth: X-Auth-Token with COCKPIT_TOKEN — falls back to SCW_SECRET_KEY when
COCKPIT_TOKEN is not set (documented shared-key mode: consumers running one
IAM key with Functions + Observability permission sets need no extra secret;
least-privilege consumers set COCKPIT_TOKEN separately).

Semantics:
- opt-in: no rule paths configured -> no-op success (exit 0)
- WIRE FORMAT (issue #117, live-proven): Scaleway's Cockpit subset of the
  Mimir/Loki ruler API expects ONE rule group at the document ROOT
  (name/interval/rules) — NOT the standard Prometheus groups: wrapper.
  Root-level payload -> HTTP 202, groups: wrapper -> HTTP 400. Consumer
  files stay in standard Prometheus form (one group per file, in the
  groups: wrapper); only the wire payload is converted.
- idempotent: POST overwrites the namespace's rules; a second run with
  unchanged YAML is a server-side no-op
- drift-checked: after the push the namespace is read back (GET) and every
  declared group must be present — a rule that vanished is an ERROR
- teardown is opt-in like --prune: ALERT_RULES_PRUNE=1 deletes groups that
  exist in the namespace but not in the YAML; without it, drift is only
  warned about. Alert rules are production safety nets — never delete
  silently.
- exit codes like deploy.py: 2 = deterministic (validation; 4xx — the
  sanitized API body is reported first, bootstrap hints follow), 1 =
  potentially transient (5xx after call_api retries, network)

Usage (all env-driven; the workflow wires the inputs):
  COCKPIT_METRICS_URL / COCKPIT_LOGS_URL  datasource URLs (no trailing /)
  ALERT_RULES_METRICS / ALERT_RULES_LOGS  paths to the rule YAMLs
  ALERT_RULES_NAMESPACE                   logical grouping (default: repo dir)
  ALERT_RULES_PRUNE=1                     enable teardown of removed groups
"""

import os
import sys

import deploy  # shared: call_api retry, _redact, _log, _retryable


def _token():
    """COCKPIT_TOKEN, documented fallback to SCW_SECRET_KEY (shared-key
    consumers); explicit error when neither is set — no silent confusion."""
    tok = os.environ.get("COCKPIT_TOKEN") or os.environ.get("SCW_SECRET_KEY")
    if not tok:
        raise RuntimeError(
            "no Cockpit token: set the COCKPIT_TOKEN secret (or fall back to "
            "SCW_SECRET_KEY by leaving COCKPIT_TOKEN unset with a key that "
            "carries ObservabilityFullAccess)"
        )
    return tok


def _validate_rules(text, source):
    """Named validation BEFORE any HTTP call (fail fast, like _validate_cfg):
    a standard Prometheus rule-group YAML — ONE group per file (the first
    consumer's design; multi-group-split support is deliberately NOT built,
    YAGNI) — every rule with alert + expr, severity labels restricted to
    warning/critical. Returns the group names (exactly one).

    The file keeps the standard Prometheus groups: wrapper; the Cockpit
    wire format is produced in _push (issue #117)."""
    import yaml

    doc = yaml.safe_load(text) or {}
    if not isinstance(doc, dict) or not isinstance(doc.get("groups"), list):
        raise RuntimeError(
            f"{source}: must be a Prometheus rule-group YAML with a top-level "
            "'groups:' list"
        )
    if len(doc["groups"]) != 1:
        raise RuntimeError(
            f"{source}: one group per file (got {len(doc['groups'])}) — split "
            "additional groups into their own file/rule kind"
        )
    names = []
    for g in doc["groups"]:
        name = str((g or {}).get("name") or "")
        if not name:
            raise RuntimeError(f"{source}: every group needs a 'name'")
        rules = (g or {}).get("rules")
        if not isinstance(rules, list) or not rules:
            raise RuntimeError(
                f"{source}: group '{name}' needs a non-empty 'rules:' list"
            )
        for r in rules:
            r = r or {}
            if not r.get("alert") or not r.get("expr"):
                raise RuntimeError(
                    f"{source}: group '{name}': every rule needs 'alert' and 'expr'"
                )
            severity = str((r.get("labels") or {}).get("severity") or "")
            if severity and severity not in ("warning", "critical"):
                raise RuntimeError(
                    f"{source}: rule '{r['alert']}': labels.severity must be "
                    f"'warning' or 'critical', got {severity!r}"
                )
        names.append(name)
    return names


def _http(method, url, token, data=None, timeout=30):
    """Plain HTTP with X-Auth-Token. Runs inside deploy.call_api, so 5xx and
    network errors retry with the deploy's backoff; the token never appears
    in error output (urllib errors carry the URL, not the header)."""

    import urllib.request

    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("X-Auth-Token", token)
    if data is not None:
        req.add_header("Content-Type", "application/yaml")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def _response_body(e):
    """Sanitized extract of an HTTPError body — the API names the rejected
    field; that is the FIRST diagnosis for a 400, not a bootstrap guess.
    Redacted (issue #74 semantics) and bounded."""
    try:
        raw = e.read() or b""
        return deploy._redact(raw.decode("utf-8", "replace").strip())[:300]
    except Exception:
        return ""


def _alert_manager_error(e, kind, namespace):
    """Readable 4xx translation. For 400 the sanitized API body leads
    („payload rejected by the API: ..."); the bootstrap checklist follows
    only as a HINT — a wrong YAML shape used to be misdiagnosed as a
    missing alert manager (issue #117). 401/403 stays the token diagnosis."""
    code = getattr(e, "code", None) or getattr(e, "status_code", None)
    if code in (401, 403):
        return (
            f"Cockpit {kind} rules: {code} — the token lacks "
            "ObservabilityFullAccess (or is wrong). Bootstrap: "
            "https://www.scaleway.com/en/docs/cockpit/api-cli/create-alerts-programmatically/"
        )
    body = _response_body(e)
    head = f"Cockpit {kind} rules namespace '{namespace}': HTTP {code}"
    if body:
        head += f" — payload rejected by the API: {body}"
    head += (
        " — hint: if the payload is valid, check that the Alert Manager is "
        "ENABLED in this project+region and a contact point exists (one-time "
        f"bootstrap, see README), and that the {kind} datasource URL is correct"
    )
    return head


def _to_wire_payload(text):
    """Convert the file's single group (standard Prometheus groups: wrapper)
    to the ROOT-LEVEL rule-group shape the Cockpit API expects on the wire
    (issue #117, live-proven). The file on disk stays Prometheus-standard;
    only the POST body is converted."""
    import yaml

    doc = yaml.safe_load(text) or {}
    group = doc["groups"][0]  # validated: exactly one group per file
    return yaml.safe_dump(group, sort_keys=False).encode("utf-8")


def _readback_groups(readback, namespace):
    """Parse the GET response. PRIMARY: the live-proven namespace-keyed
    form {namespace: [{name, rules}, ...]} (issue #117 follow-up — the
    failed live deploy's curl shows the rules keyed by namespace, e.g.
    'scaleway-observability-mcp:' -> list of groups). Fallbacks: a
    groups: wrapper, a root-level group, a bare JSON list. An UNKNOWN
    shape still reads as 'no groups' and fails as drift — never silent."""
    import yaml

    doc = yaml.safe_load(readback) or {}
    if isinstance(doc, dict):
        ns = doc.get(namespace)
        if isinstance(ns, list):
            groups = ns
        elif isinstance(doc.get("groups"), list):
            groups = doc["groups"]
        elif "name" in doc or "rules" in doc:
            groups = [doc]
        else:
            groups = []
    elif isinstance(doc, list):
        groups = doc  # bare JSON list of groups
    else:
        groups = []
    return {str((g or {}).get("name") or "") for g in groups}


def _push(kind, base_url, namespace, token, text, group_names):
    url = (
        f"{base_url}/prometheus/config/v1/rules/{namespace}"
        if kind == "metrics"
        else f"{base_url}/loki/api/v1/rules/{namespace}"
    )
    body = _to_wire_payload(text)
    deploy.call_api(_http, "POST", url, token, data=body)
    deploy._log(
        f"{kind} alert rules pushed: {len(group_names)} group(s) -> namespace '{namespace}'"
    )
    readback = deploy.call_api(_http, "GET", url, token)
    present = _readback_groups(readback, namespace)
    missing = [n for n in group_names if n not in present]
    if missing:
        raise RuntimeError(
            f"{kind} rules drift: pushed but not readable back: {', '.join(missing)} "
            f"(namespace '{namespace}') — the API accepted the POST; verify the "
            "datasource URL and the alert manager state"
        )
    return present


def _prune(kind, base_url, namespace, token, present, declared):
    """Teardown, opt-in like --prune: delete groups that exist in the
    namespace but are not declared in the YAML. Without ALERT_RULES_PRUNE=1
    the drift is only warned about — alert rules are safety nets."""
    extra = sorted(present - set(declared))
    if not extra:
        return
    base = (
        f"{base_url}/prometheus/config/v1/rules/{namespace}"
        if kind == "metrics"
        else f"{base_url}/loki/api/v1/rules/{namespace}"
    )
    if os.environ.get("ALERT_RULES_PRUNE") != "1":
        for name in extra:
            print(
                f"::warning::{kind} rules drift: group '{name}' exists in "
                f"namespace '{namespace}' but not in the YAML — set "
                'alert_rules_prune: "1" to remove it (or delete it manually)'
            )
        return
    for name in extra:
        # NOTE: a 204 (no content) passes _http cleanly — resp.read() on an
        # empty body returns b"", no forced read problem
        deploy.call_api(_http, "DELETE", f"{base}/{name}", token)
        deploy._log(f"{kind} rules pruned: '{name}'")


def main():
    metrics_path = os.environ.get("ALERT_RULES_METRICS") or ""
    logs_path = os.environ.get("ALERT_RULES_LOGS") or ""
    if not metrics_path and not logs_path:
        deploy._log("no alert rule paths configured (opt-in) — nothing to push")
        return 0
    namespace = (
        os.environ.get("ALERT_RULES_NAMESPACE")
        or os.path.basename(os.path.abspath(os.environ.get("DEPLOY_ROOT") or "."))
        or "default"
    )
    token = _token()

    for kind, path, url_env in (
        ("metrics", metrics_path, "COCKPIT_METRICS_URL"),
        ("logs", logs_path, "COCKPIT_LOGS_URL"),
    ):
        if not path:
            continue
        base_url = (os.environ.get(url_env) or "").rstrip("/")
        if not base_url:
            raise RuntimeError(
                f"{kind} rules configured ({path}) but {url_env} is not set — "
                "configure the datasource secret (Cockpit > Data sources)"
            )
        try:
            text = open(path, encoding="utf-8").read()
        except OSError as e:
            raise RuntimeError(f"cannot read {kind} rule file {path!r}: {e}") from None
        group_names = _validate_rules(text, path)
        try:
            present = _push(kind, base_url, namespace, token, text, group_names)
        except Exception as e:
            if deploy._retryable(e):
                raise
            code = getattr(e, "code", None) or getattr(e, "status_code", None)
            if isinstance(code, int) and 400 <= code < 500:
                raise RuntimeError(_alert_manager_error(e, kind, namespace)) from e
            raise
        _prune(kind, base_url, namespace, token, present, group_names)
    deploy._log(f"alert rules OK: namespace '{namespace}' in sync with the YAML")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"::error::{deploy._redact(str(exc))}")
        sys.exit(1 if deploy._retryable(exc) else 2)
