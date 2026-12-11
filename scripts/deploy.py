#!/usr/bin/env python3
"""Deploy via offiziellem Scaleway Python SDK (Issue #228) — ersetzt serverless-CLI.

Liest serverless.yml als deklarative Single-Source (kleiner Parser, kein Framework),
baut das Zip wie package.patterns, und deployed pro Function gespiegelt an den
offiziellen CLI-Flow (`scw function deploy`, scaleway-cli custom_deploy.go):
  list namespaces (by name) -> list functions -> create|update (alle Attribute)
  -> get_function_upload_url -> presigned PUT des Zip (X-Auth-Token)
  -> update_function(redeploy=true) -> Phase 2: get_function-Polling bis ready.

Warum SDK statt scw-CLI-Binary: der erste API-Call des CLI hing in CI variabel
2,5-27 Min (Run 47694719480/47700613300). Das SDK-Core ruft requests OHNE
Timeout auf (scaleway_core/api.py) — wir patchen requests.request mit festem
(connect, read)-Timeout und legen unser eigenes Retry mit Backoff drum
(call_api). Damit ist jeder HTTP-Call deterministisch begrenzt.

Auth: SCW_ACCESS_KEY / SCW_SECRET_KEY / SCW_DEFAULT_PROJECT_ID /
SCW_DEFAULT_ORGANIZATION_ID / SCW_DEFAULT_REGION (env, wie im Preflight geprueft).
Namespace-Env/Secrets werden NICHT angefasst (bleiben am Namespace in der Console).

SDK-Imports sind lazy (nur in make_api) — die Test-Suite importiert dieses Modul
ohne installiertes SDK. Nur stdlib + (im Deploy-Job) scaleway==2.12.0.
Aufruf: SCW_* gesetzt -> python3 scripts/deploy.py [--prune]
(--prune = singleSource-Ersatz: loescht Functions im Namespace, die nicht in der yml stehen)
"""

import fnmatch
import os
import re
import sys
import tempfile
import time
import urllib.request
import zipfile

# ROOT/YML defaulten auf dieses Repo — im reusable-workflow-Modus (workflow_call
# aus einem anderen Repo) zeigt DEPLOY_ROOT/DEPLOY_YML auf das CALLER-Checkout,
# damit serverless.yml und das Zip vom Zielprojekt kommen, nicht vom Tooling-Repo.
ROOT = os.environ.get("DEPLOY_ROOT") or os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))
)
YML = os.environ.get("DEPLOY_YML") or os.path.join(ROOT, "serverless.yml")

CONNECT_TIMEOUT_S = 10  # TCP/TLS-Connect
READ_TIMEOUT_S = 60  # Antwort warten (API-Calls)
UPLOAD_TIMEOUT_S = 120  # presigned PUT des Zip
MAX_ATTEMPTS = 4  # Retries pro API-Call bei transienten Fehlern
RETRY_BACKOFF_S = 5  # linearer Backoff: wait = RETRY_BACKOFF_S * attempt
# Phase 2 (Warten auf alle Functions): Gesamt-Deadline + Poll-Intervall.
# FUNCTION_TRANSIENT_STATUSES des SDK (content.py): deleting/creating/pending
TRANSIENT_STATUSES = {"deleting", "creating", "pending"}
WAIT_ALL_DEADLINE_S = 480  # eine Deadline fuer ALLE Functions (Round-Robin)
WAIT_POLL_S = 10


def _log(msg):
    """Timestampierter Log mit flush — in CI (kein TTY) ist stdout sonst gepuffert
    und bei Kill (timeout-minutes) waere das Log leer."""
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def parse_serverless_yml(text):
    """Minimaler Parser fuer unsere serverless.yml (service/provider/package.patterns/functions)."""
    out = {
        "service": None,
        "runtime": None,
        "region": "fr-par",
        "excludes": [],
        "functions": {},
    }
    lines = text.splitlines()
    i = 0
    in_functions = False  # erst ab "functions:" sind 2-Space-Keys Function-Namen
    while i < len(lines):
        line = lines[i]
        m = re.match(r"^service:\s*(\S+)", line)
        if m:
            out["service"] = m.group(1)
        m = re.match(r"^  runtime:\s*(\S+)", line)
        if m:
            out["runtime"] = m.group(1)
        m = re.match(r"^  scwRegion:\s*(\S+)", line)
        if m:
            out["region"] = m.group(1)
        m = re.match(r'^    - "!([^"]+)"', line)
        if m:
            out["excludes"].append(m.group(1))
        if re.match(r"^functions:\s*$", line):
            in_functions = True
            i += 1
            continue
        if in_functions and re.match(r"^[A-Za-z]", line):
            in_functions = False  # naechster Top-Level-Block
        if in_functions:
            m = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
            if m:
                fn = {"name": m.group(1)}
                i += 1
                while i < len(lines) and re.match(r"^    \S", lines[i]):
                    kv = re.match(r"^    (\w+):\s*(.*)$", lines[i])
                    if kv:
                        fn[kv.group(1)] = (
                            kv.group(2).split(" #")[0].strip()
                        )  # Inline-Kommentare abschneiden
                    i += 1
                out["functions"][fn["name"]] = fn
                continue
        i += 1
    return out


def _excluded(rel, patterns):
    for pat in patterns:
        if pat.endswith("/**"):
            p = pat[:-3]
            if rel == p or rel.startswith(p + "/"):
                return True
        elif "*" in pat:
            if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(os.path.basename(rel), pat):
                return True
        elif rel == pat:
            return True
    return False


def build_zip(cfg, dest):
    """Zip wie package.patterns (nur Negationen — alles andere ist drin, inkl. mcp_common)."""
    n = 0
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        for dirpath, dirnames, filenames in os.walk(ROOT):
            dirnames[:] = [
                d for d in dirnames if d not in ("node_modules", ".git", "__pycache__")
            ]
            for f in filenames:
                full = os.path.join(dirpath, f)
                rel = os.path.relpath(full, ROOT)
                if _excluded(rel, cfg["excludes"]):
                    continue
                z.write(full, rel)
                n += 1
    return n


def _attrs(fn, cfg):
    """serverless.yml-Keys -> SDK-kwargs fuer create_function/update_function.

    Enum-Felder (runtime/privacy/http_option/sandbox) bleiben Strings: das
    generierte Marshalling reicht Werte 1:1 durch (marshalling.py) und die
    Enums sind str-Enums — json.dumps serialisiert beides gleich.
    """
    attrs = {
        "runtime": fn.get("runtime") or cfg["runtime"],
        "handler": fn["handler"],
        "privacy": fn.get("privacy", "public"),
        "http_option": fn.get("httpOption", "redirected"),
        "sandbox": fn.get("sandbox", "v2"),
        "memory_limit": int(fn.get("memoryLimit", "256")),
        "min_scale": int(fn.get("minScale", "0")),
        "max_scale": int(fn.get("maxScale", "1")),
        "timeout": fn.get("timeout", "60s"),  # API erwartet Dauer-String '60s'/'120s'
    }
    if fn.get("description"):  # optionales Feld, z. B. kev-mcp in security-mcp
        attrs["description"] = fn["description"]
    return attrs


def _retryable(exc):
    """Transient = Netzwerkfehler (requests.* erben OSError) oder HTTP >= 500.

    Duck-typing statt Import: status_code (ScalewayException) bzw. code
    (urllib.error.HTTPError). 4xx (z. B. 403 presigned PUT) ist NICHT retryable.
    """
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(exc, "code", None)
    if isinstance(status, int):
        return status >= 500
    return isinstance(exc, OSError)


def call_api(fn, *args, **kwargs):
    """API-Call mit Retry+Backoff — jeder Versuch hat dank Timeout-Patch ein Deadline."""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            if attempt == MAX_ATTEMPTS or not _retryable(exc):
                raise
            wait = RETRY_BACKOFF_S * attempt
            _log(
                f"  retry {attempt}/{MAX_ATTEMPTS - 1} nach {type(exc).__name__}"
                f" (warte {wait}s)"
            )
            time.sleep(wait)
    raise RuntimeError("unreachable")


def _patch_requests_timeout():
    """SDK-Core ruft requests.request() OHNE timeout (scaleway_core/api.py) —
    wir injizieren (connect, read), sonst haengt ein Call ewig (scw-CLI-Problem)."""
    import requests

    orig = requests.request

    def _wrapped(method, url, **kwargs):
        kwargs.setdefault("timeout", (CONNECT_TIMEOUT_S, READ_TIMEOUT_S))
        return orig(method, url, **kwargs)

    requests.request = _wrapped


def make_api():
    """Offizielles SDK (PyPI scaleway==2.12.0, im Deploy-Job via pip installiert).

    Liefert (client, FunctionV1Beta1API). Lazy import — Tests brauchen das SDK nicht.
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
            f"SCW-Env fehlt: {', '.join(missing)} (GitHub-Secrets setzen)"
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
    _log(
        f"SDK-Client bereit (region={client.default_region}, api_url={client.api_url})"
    )
    return client, api


def _check_runtime(api, cfg, region):
    """Pre-Flight wie die scw-CLI (validateRuntime in custom_deploy.go):
    Der konfigurierte Runtime muss in der Region existieren, sonst frueher
    klarer Fehler statt mitten im Deploy."""
    runtime = cfg["runtime"]
    resp = call_api(api.list_function_runtimes, region=region)
    names = sorted(str(getattr(r, "name", "")) for r in resp.runtimes)
    if runtime not in names:
        raise RuntimeError(
            f"Runtime '{runtime}' nicht verfuegbar in {region} — verfuegbar: {', '.join(names)}"
        )
    _log(f"runtime pre-flight ok: '{runtime}' in {region} verfuegbar")


def _put_zip(upload_url, secret_key, zip_path, size):
    """Presigned PUT des Zip — gespiegelt an scw-CLI DeployStepFunctionUpload:
    alle uploadURL-Headers + X-Auth-Token, Content-Length explizit, HTTP 200 erwartet."""
    with open(zip_path, "rb") as f:
        data = f.read()
    req = urllib.request.Request(upload_url.url, data=data, method="PUT")
    req.add_header("Content-Length", str(size))
    for name, values in (upload_url.headers or {}).items():
        for v in values:
            req.add_header(name, v)
    req.add_header("X-Auth-Token", secret_key)
    with urllib.request.urlopen(req, timeout=UPLOAD_TIMEOUT_S) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Zip-Upload fehlgeschlagen: HTTP {resp.status}")


def _upload_and_redeploy(
    api, client, function_id, zip_path, size, region, runtime, put_zip
):
    """Upload (frische presigned URL pro Retry) + redeploy anstossen — wie `scw function deploy`."""

    def _upload():
        up = call_api(
            api.get_function_upload_url,
            function_id=function_id,
            content_length=size,
            region=region,
        )
        put_zip(up, client.secret_key, zip_path, size)

    call_api(_upload)
    # CLI-Deploy-Step: UpdateFunction(redeploy=true); das Warten passiert separat in Phase 2
    call_api(
        api.update_function,
        function_id=function_id,
        region=region,
        runtime=runtime,
        redeploy=True,
    )


def _wait_all_ready(api, by_name, region, deadline_s=WAIT_ALL_DEADLINE_S):
    """Phase 2: alle Functions per get_function pollen (Round-Robin), bis alle
    non-transient oder die Gesamt-Deadline ablaeuft.

    Ersetzt wait_for_function: dessen 300s-Default pro Call wurde bei einer
    langsamen Function ueberschritten, und weil TimeoutError ein OSError ist,
    hat call_api die Wait nochmal wiederholt (Run 47919355061: fct-rfour-mailsend
    hing >10 Min in 'pending' -> beide 840s-Attempts starben)."""
    pending = dict(by_name)
    end = time.monotonic() + deadline_s
    last_status = {}
    while pending:
        for name, fid in list(pending.items()):
            fn = call_api(api.get_function, function_id=fid, region=region)
            status = str(getattr(fn, "status", ""))
            last_status[name] = status
            if status not in TRANSIENT_STATUSES:
                if status == "error":
                    raise RuntimeError(
                        f"Function {name} ({fid}) ist nach Deploy im Status 'error'"
                    )
                _log(f"deployed {name} (status={status})")
                del pending[name]
        if not pending or time.monotonic() >= end:
            break
        time.sleep(WAIT_POLL_S)
    if pending:
        raise RuntimeError(
            f"nicht ready nach {deadline_s}s: "
            + ", ".join(f"{n}={last_status.get(n)}" for n in sorted(pending))
        )


def deploy(prune=False, api=None, client=None, put_zip=None):
    """api/client/put_zip sind injizierbar fuer Tests (sonst make_api()/_put_zip)."""
    cfg = parse_serverless_yml(open(YML, encoding="utf-8").read())
    region, ns_name = cfg["region"], cfg["service"]
    if api is None or client is None:
        client, api = make_api()
    if put_zip is None:
        put_zip = _put_zip

    _check_runtime(api, cfg, region)
    _log("erster API-Call: list_namespaces ...")
    ns_resp = call_api(api.list_namespaces, region=region, name=ns_name)
    ns_list = ns_resp.namespaces
    if not ns_list:
        raise RuntimeError(f"Namespace {ns_name} nicht gefunden (region {region}).")
    ns_id = ns_list[0].id
    _log(f"namespace {ns_name} = {ns_id} ({region})")

    # Zip ausserhalb des Repo-Root bauen (sonst nimmt os.walk die entstehende Datei auf)
    fd, zip_path = tempfile.mkstemp(suffix=".zip", prefix="deploy-bundle-")
    os.close(fd)
    try:
        _log(f"zip: {build_zip(cfg, zip_path)} Dateien -> {zip_path}")
        size = os.path.getsize(zip_path)

        fns_resp = call_api(
            api.list_functions, namespace_id=ns_id, region=region, page_size=100
        )
        by_name = {f.name: f.id for f in fns_resp.functions}

        # Phase 1: alle Functions konfigurieren + Zip hochladen + redeploy anstossen.
        # Die Builds laufen bei Scaleway pro Function parallel — sequentielles Warten
        # pro Function wuerde 10x ~2 Min kosten (Run 47811439739: 14-Min-Timeout lief
        # nach 5-6 Functions ab). Das Warten passiert gesammelt in Phase 2.
        for name, fn in cfg["functions"].items():
            attrs = _attrs(fn, cfg)
            if name in by_name:
                fid = by_name[name]
                call_api(api.update_function, function_id=fid, region=region, **attrs)
                _log(f"update {name} ({fid})")
            else:
                created = call_api(
                    api.create_function,
                    namespace_id=ns_id,
                    region=region,
                    name=name,
                    **attrs,
                )
                fid = created.id
                by_name[name] = fid
                _log(f"create {name} ({fid})")
            _log(f"upload+redeploy {name} ...")
            _upload_and_redeploy(
                api, client, fid, zip_path, size, region, attrs["runtime"], put_zip
            )
        # Phase 2: auf alle Functions warten (bauen parallel), eine Gesamt-Deadline
        _wait_all_ready(api, {name: by_name[name] for name in cfg["functions"]}, region)

        if prune:
            for name, fid in by_name.items():
                if name not in cfg["functions"]:
                    call_api(api.delete_function, function_id=fid, region=region)
                    _log(f"pruned {name} ({fid})")
    finally:
        os.unlink(zip_path)


if __name__ == "__main__":
    _log(f"deploy.py start (python {sys.version.split()[0]})")
    deploy(prune="--prune" in sys.argv)
    _log("deploy.py fertig")

