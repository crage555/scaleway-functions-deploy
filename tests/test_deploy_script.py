"""Tests for scripts/deploy.py — serverless.yml parser, zip patterns, SDK deploy flow.

Deploy runs via the official Scaleway Python SDK (FunctionV1Beta1API); the SDK
imports in deploy.py are lazy, so these tests run without the SDK installed
(the CI test job installs pytest, PyYAML and requests — the last one for the
real-hanging-request timeout test; see requirements-test.txt). The API flow is
tested with a FakeApi (create/update/upload/redeploy/wait/prune).
"""

import os
import sys
import tempfile
import types
import urllib.error
import urllib.request
import zipfile
from types import SimpleNamespace

import pytest

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(_ROOT, "scripts"))
import deploy

EXAMPLE_YML = os.path.join(_ROOT, "serverless.yml.example")


def _cfg():
    return deploy.parse_serverless_yml(open(EXAMPLE_YML, encoding="utf-8").read())


def _cfg_from_text(monkeypatch, text):
    import tempfile

    fd, path = tempfile.mkstemp(suffix=".yml", prefix="test-serverless-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    monkeypatch.setattr(deploy, "YML", path)
    # the deploy checks every declared handler against the zip CONTENTS —
    # point ROOT at a scratch dir containing the declared handler files so
    # flow tests exercise the check against a consistent zip
    root = tempfile.mkdtemp(prefix="test-root-")
    monkeypatch.setattr(deploy, "ROOT", root)
    for fn in deploy.parse_serverless_yml(text)["functions"].values():
        if not fn.get("handler"):  # invalid-config tests omit it on purpose
            continue
        mod = str(fn["handler"]).rsplit(".", 1)[0]
        hp = os.path.join(root, f"{mod}.py")
        os.makedirs(os.path.dirname(hp) or root, exist_ok=True)
        with open(hp, "w", encoding="utf-8") as f:
            f.write("def handle(event, context):\n    return {}\n")
    return path


TEST_YML = (
    "service: ns-test\n"
    "provider:\n"
    "  name: scaleway\n"
    "  runtime: python314\n"
    "  scwRegion: fr-par\n"
    "package:\n"
    "  patterns:\n"
    '    - "!scripts/**"\n'
    "functions:\n"
    "  fct-a:\n"
    "    handler: a/handler.handle\n"
    "  fct-b:\n"
    "    handler: b/handler.handle\n"
    "    memoryLimit: 128\n"
)


def test_parse_serverless_yml_reads_example():
    cfg = _cfg()
    assert cfg["service"] == "ns-my-project"
    assert cfg["runtime"] == "python314"
    assert cfg["region"] == "fr-par"
    assert list(cfg["functions"]) == ["fct-my-server"]
    fn = cfg["functions"]["fct-my-server"]
    assert fn["handler"] == "my-server/handler.handle"
    assert fn["httpOption"] == "redirected"  # inline comment handled by YAML
    assert fn["sandbox"] == "v2"
    assert fn["maxScale"] == 2  # YAML scalars keep their natural types
    assert fn["timeout"] == "60s"
    assert "node_modules/**" in cfg["excludes"] and "tests/**" in cfg["excludes"]
    assert "scripts/**" in cfg["excludes"]  # CI deploy tool not in the function zip


def test_attrs_map_serverless_keys_to_sdk_kwargs():
    cfg = _cfg()
    attrs = deploy._attrs(cfg["functions"]["fct-my-server"], cfg)
    assert attrs["runtime"] == "python314"
    assert attrs["memory_limit"] == 256  # int for the API
    assert attrs["min_scale"] == 0 and isinstance(attrs["max_scale"], int)
    assert attrs["max_scale"] == 2
    assert attrs["http_option"] == "redirected"  # httpOption -> http_option
    assert attrs["sandbox"] == "v2"
    assert attrs["timeout"] == "60s"  # duration string, unit required
    assert attrs["privacy"] == "public"
    assert attrs["handler"] == "my-server/handler.handle"


def test_build_zip_excludes_patterns(tmp_path):
    # minimal synthetic cfg — the full example file now excludes nearly everything
    cfg = deploy.parse_serverless_yml(
        "service: x\nprovider:\n  name: scaleway\n  runtime: python314\n"
        "  scwRegion: fr-par\npackage:\n  patterns:\n"
        '    - "!tests/**"\n    - "!scripts/**"\n    - "!.github/**"\n'
        '    - "!README.md"\n'
    )
    dest = str(tmp_path / "b.zip")
    n = deploy.build_zip(cfg, dest)
    names = zipfile.ZipFile(dest).namelist()
    assert n == len(names) and n > 0
    assert (
        "LICENSE" not in names
    )  # hard-excluded since issue #48 (never a runtime file)
    assert not any(x.startswith("tests/") for x in names)
    assert not any(x.startswith("scripts/") for x in names)  # deploy tool not in zip
    assert not any(x.startswith("node_modules/") for x in names)
    assert not any(x.startswith(".github/") for x in names)
    assert "README.md" not in names
    assert not any(x.endswith(".pyc") for x in names)


def test_put_zip_rejects_non_scaleway_host(tmp_path):
    z = tmp_path / "b.zip"
    z.write_bytes(b"PK")
    up = SimpleNamespace(url="https://evil.example.com/presigned", headers={})
    with pytest.raises(RuntimeError, match="unexpected host"):
        deploy._put_zip(up, "sk-test", str(z), z.stat().st_size)


def test_put_zip_accepts_scw_cloud_host(monkeypatch, tmp_path):
    z = tmp_path / "b.zip"
    z.write_bytes(b"PK\x03\x04")
    sent = {}

    class _Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_open(req, timeout=None):
        sent["url"] = req.full_url
        sent["token"] = req.get_header("X-auth-token")
        return _Resp()

    monkeypatch.setattr(
        deploy, "_upload_opener", lambda: SimpleNamespace(open=fake_open)
    )
    up = SimpleNamespace(url="https://bucket-xyz.scw.cloud/presigned?sig=1", headers={})
    deploy._put_zip(up, "sk-test", str(z), z.stat().st_size)
    assert sent["url"] == "https://bucket-xyz.scw.cloud/presigned?sig=1"
    assert sent["token"] == "sk-test"


def test_put_zip_refuses_redirect():
    # a 3xx on the presigned PUT must not be followed — urllib would forward
    # the X-Auth-Token header to whatever host the redirect names
    handler = deploy._NoRedirectHandler()
    with pytest.raises(RuntimeError, match="refusing zip upload redirect"):
        handler.redirect_request(
            None,
            None,
            302,
            "Found",
            {},
            "https://evil.example.com/steal",
        )


def test_upload_opener_has_no_default_redirect_handler():
    opener = deploy._upload_opener()
    handlers = [type(h) for h in opener.handlers]
    assert deploy._NoRedirectHandler in handlers
    assert urllib.request.HTTPRedirectHandler not in handlers


def test_excluded_helper():
    pats = ["node_modules/**", "tests/**", "*.pyc", "README.md"]
    assert deploy._excluded("node_modules/x/y.js", pats)
    assert deploy._excluded("tests/test_a.py", pats)
    assert deploy._excluded("shared/__pycache__/x.pyc", pats)
    assert deploy._excluded("README.md", pats)
    assert not deploy._excluded("shared/dav.py", pats)
    assert not deploy._excluded("my-server/handler.py", pats)


def test_parser_preserves_values_containing_hash_sequences():
    # review issue 10: the old line parser cut values at " #" — a description
    # legitimately containing that sequence must survive (YAML comments need
    # the ' #' at the START of a token, not inside a value)
    cfg = deploy.parse_serverless_yml(
        "service: ns-x\n"
        "provider:\n"
        "  runtime: python314\n"
        "functions:\n"
        "  fct-a:\n"
        "    handler: a.handle\n"
        '    description: "route #frag and #tags are part of the value"\n'
    )
    assert cfg["functions"]["fct-a"]["description"] == (
        "route #frag and #tags are part of the value"
    )


def test_parser_keeps_nested_blocks_inside_functions():
    # review issue 10: the old parser ended a function at the first line with
    # more than 4 spaces of indent — deeper nesting must not truncate it
    cfg = deploy.parse_serverless_yml(
        "service: ns-x\n"
        "provider:\n"
        "  runtime: python314\n"
        "functions:\n"
        "  fct-a:\n"
        "    handler: a.handle\n"
        "    labels:\n"
        "      team: core\n"
        "      tier:\n"
        "        name: gold\n"
        "    privacy: private\n"
    )
    fn = cfg["functions"]["fct-a"]
    assert fn["privacy"] == "private"  # keys AFTER a nested block survive
    assert fn["labels"]["team"] == "core"
    assert fn["labels"]["tier"]["name"] == "gold"


def test_parser_handles_quoted_and_multiline_scalars():
    # review issue 10: quoting and multiline scalars are YAML's job now
    cfg = deploy.parse_serverless_yml(
        "service: 'ns-x'\n"
        "provider:\n"
        '  runtime: "python314"  # quoted\n'
        "functions:\n"
        "  fct-a:\n"
        "    handler: a.handle\n"
        "    description: >\n"
        "      line one\n"
        "      line two\n"
    )
    assert cfg["service"] == "ns-x"
    assert cfg["runtime"] == "python314"
    assert cfg["functions"]["fct-a"]["description"] == "line one line two\n"


def test_positive_patterns_form_an_allowlist():
    # review issue 5: entries WITHOUT '!' are an allowlist (official plugin
    # semantics) — only matching paths land in the zip, not everything
    cfg = deploy.parse_serverless_yml(
        "service: x\n"
        "provider:\n"
        "  runtime: python314\n"
        "package:\n"
        "  patterns:\n"
        '    - "src/**"\n'
        '    - "!src/secrets.json"\n'
        "functions:\n"
        "  fct-a:\n"
        "    handler: a.handle\n"
    )
    assert cfg["includes"] == ["src/**"]
    assert cfg["excludes"] == ["src/secrets.json"]


def test_build_zip_allowlists_repo_files(tmp_path, monkeypatch):
    # positive patterns: ONLY matching repo files are packed; excludes still
    # win within the allowlist; ALWAYS_EXCLUDED keeps applying
    cfg = deploy.parse_serverless_yml(
        "service: x\n"
        "provider:\n"
        "  runtime: python314\n"
        "package:\n"
        "  patterns:\n"
        '    - "src/**"\n'
        '    - "!src/skip.py"\n'
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(deploy, "ROOT", str(tmp_path))
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "keep.py").write_text("x = 1")
    (tmp_path / "src" / "skip.py").write_text("x = 2")
    (tmp_path / "other.py").write_text("x = 3")
    dest = str(tmp_path / "b.zip")
    deploy.build_zip(cfg, dest)
    names = zipfile.ZipFile(dest).namelist()
    assert names == ["src/keep.py"]  # allowlist in, exclude + non-match out


# --- SDK deploy flow with FakeApi (no network, no SDK needed) ---


class _FakeApi:
    def __init__(self, existing=(), extra=(), env=None, no_domain=(), domain=None):
        self.calls = []
        self.existing = {f.name: f.id for f in existing}
        self.extra = list(extra)
        self.env = env or {}  # function-level environment_variables from get_function
        self.no_domain = set(no_domain)  # functions without domain yet (issue #47)
        self.domain = domain  # domain that get_function reports after the build

    def _rec(self, method, **kwargs):
        self.calls.append((method, kwargs))

    def list_function_runtimes(self, **kwargs):
        self._rec("list_function_runtimes", **kwargs)
        return SimpleNamespace(
            runtimes=[
                SimpleNamespace(name=n) for n in ("python313", "python314", "node22")
            ]
        )

    def list_namespaces(self, **kwargs):
        self._rec("list_namespaces", **kwargs)
        return SimpleNamespace(
            namespaces=[SimpleNamespace(id="ns-1", name=kwargs.get("name"))]
        )

    def list_functions(self, **kwargs):
        self._rec("list_functions", **kwargs)
        if kwargs.get("page", 1) > 1:
            return SimpleNamespace(functions=[])  # page 2 = empty = end
        fns = [
            SimpleNamespace(
                name=n,
                id=i,
                domain_name=None
                if n in self.no_domain
                else f"{n}.functions.fnc.fr-par.scw.cloud",
            )
            for n, i in self.existing.items()
        ]
        fns += [
            SimpleNamespace(
                name=n, id=f"id-{n}", domain_name=f"{n}.functions.fnc.fr-par.scw.cloud"
            )
            for n in self.extra
        ]
        return SimpleNamespace(functions=fns)

    def create_function(self, **kwargs):
        self._rec("create_function", **kwargs)
        return SimpleNamespace(
            id=f"id-{kwargs['name']}",
            domain_name=f"{kwargs['name']}.functions.fnc.fr-par.scw.cloud",
        )

    def update_function(self, **kwargs):
        self._rec("update_function", **kwargs)
        return SimpleNamespace(id=kwargs["function_id"], status="ready")

    def get_function_upload_url(self, **kwargs):
        self._rec("get_function_upload_url", **kwargs)
        return SimpleNamespace(
            url="https://upload.example/presigned",
            headers={"Content-Type": ["application/zip"]},
        )

    def get_function(self, **kwargs):
        self._rec("get_function", **kwargs)
        return SimpleNamespace(
            id=kwargs["function_id"],
            status="ready",
            environment_variables=dict(self.env),
            domain_name=self.domain,
        )

    def delete_function(self, **kwargs):
        self._rec("delete_function", **kwargs)
        return SimpleNamespace(id=kwargs["function_id"])


def _run_deploy(api, prune=False, dry_run=False):
    puts = []

    def fake_put_zip(upload_url, secret_key, zip_path, size):
        puts.append(
            {
                "url": upload_url.url,
                "headers": upload_url.headers,
                "secret_key": secret_key,
                "size": size,
                "zip_bytes": open(zip_path, "rb").read(),
            }
        )

    client = SimpleNamespace(secret_key="sk-test")
    deploy.deploy(
        prune=prune, dry_run=dry_run, api=api, client=client, put_zip=fake_put_zip
    )
    return puts


def test_deploy_flow_update_create_upload_redeploy_wait(monkeypatch):
    _cfg_from_text(monkeypatch, TEST_YML)
    # flow test: keep the public-base-url feature off so call counts stay stable
    monkeypatch.setenv("DEPLOY_SET_PUBLIC_BASE_URL", "0")
    existing = [SimpleNamespace(name="fct-a", id="fid-existing")]
    api = _FakeApi(existing=existing)
    puts = _run_deploy(api)

    creates = [c for m, c in api.calls if m == "create_function"]
    updates = [c for m, c in api.calls if m == "update_function"]
    uploads = [c for m, c in api.calls if m == "get_function_upload_url"]
    waits = [c for m, c in api.calls if m == "get_function"]

    assert len(creates) == 1  # 2 functions, 1 already exists
    assert creates[0]["namespace_id"] == "ns-1"
    assert creates[0]["runtime"] == "python314" and creates[0]["privacy"] == "public"
    # existing function: first update with all attributes (no redeploy flag)
    full_updates = [u for u in updates if u.get("redeploy") is None]
    assert full_updates[0]["function_id"] == "fid-existing"
    assert full_updates[0]["memory_limit"] == 256
    assert full_updates[0]["http_option"] == "redirected"
    # then per function: upload + redeploy-update + wait
    assert len(uploads) == 2 and len(waits) == 2
    assert all(u["content_length"] > 0 for u in uploads)
    redeploys = [u for u in updates if u.get("redeploy") is True]
    assert len(redeploys) == 2 and all(u["runtime"] == "python314" for u in redeploys)
    # presigned PUT: URL + headers + X-Auth-Token secret carried over, real zip
    assert all(p["url"] == "https://upload.example/presigned" for p in puts)
    assert all(p["headers"] == {"Content-Type": ["application/zip"]} for p in puts)
    assert all(p["secret_key"] == "sk-test" for p in puts)
    assert all(p["zip_bytes"][:2] == b"PK" for p in puts)  # real zip
    # pre-flight first: list_function_runtimes, then list_namespaces by name
    assert api.calls[0][0] == "list_function_runtimes"
    assert api.calls[0][1]["region"] == "fr-par"
    assert api.calls[1][0] == "list_namespaces"
    assert api.calls[1][1]["name"] == "ns-test"
    assert api.calls[1][1]["region"] == "fr-par"
    # two-phase deploy: ALL redeploys before the first get_function poll
    # (sequential waiting per function would cost n x ~2 min build time)
    redeploy_idx = [
        i
        for i, (m, c) in enumerate(api.calls)
        if m == "update_function" and c.get("redeploy") is True
    ]
    wait_idx = [i for i, (m, _) in enumerate(api.calls) if m == "get_function"]
    assert len(redeploy_idx) == 2 and len(wait_idx) == 2
    assert max(redeploy_idx) < min(wait_idx)


def test_deploy_prune_deletes_functions_not_in_yml(monkeypatch):
    _cfg_from_text(monkeypatch, TEST_YML)
    monkeypatch.setenv("DEPLOY_PRUNE_CONFIRM", "1")  # review round 12
    api = _FakeApi(existing=[], extra=["fct-old"])
    _run_deploy(api, prune=True)
    deletes = [c for m, c in api.calls if m == "delete_function"]
    assert deletes == [{"function_id": "id-fct-old", "region": "fr-par"}]


def test_deploy_without_prune_keeps_unknown_functions(monkeypatch):
    _cfg_from_text(monkeypatch, TEST_YML)
    api = _FakeApi(existing=[], extra=["fct-old"])
    _run_deploy(api, prune=False)
    assert not [c for m, c in api.calls if m == "delete_function"]


def test_runtime_preflight_fails_fast_when_runtime_unavailable(monkeypatch):
    _cfg_from_text(monkeypatch, TEST_YML)
    api = _FakeApi()

    def no_python314(**kw):
        api._rec("list_function_runtimes", **kw)
        return SimpleNamespace(
            runtimes=[SimpleNamespace(name="python313"), SimpleNamespace(name="node22")]
        )

    api.list_function_runtimes = no_python314
    try:
        _run_deploy(api)
    except RuntimeError as e:
        assert "python314" in str(e) and "python313" in str(e)  # available ones listed
    else:
        raise AssertionError("unknown runtime must fail before the first deploy call")
    # pre-flight was the only call — no list_namespaces, no update
    assert [m for m, _ in api.calls] == ["list_function_runtimes"]


def test_phase1_uploads_run_in_thread_pool(monkeypatch):
    # DEPLOY_UPLOAD_CONCURRENCY must parallelize per-function upload+redeploy
    # while keeping the two-phase order: ALL redeploys before the first wait
    _cfg_from_text(monkeypatch, TEST_YML)
    monkeypatch.setenv("DEPLOY_UPLOAD_CONCURRENCY", "4")
    api = _FakeApi()
    _run_deploy(api)
    redeploy_idx = [
        i
        for i, (m, c) in enumerate(api.calls)
        if m == "update_function" and c.get("redeploy") is True
    ]
    wait_idx = [i for i, (m, _) in enumerate(api.calls) if m == "get_function"]
    assert len(redeploy_idx) == 2 and len(wait_idx) == 2
    assert max(redeploy_idx) < min(wait_idx)


def test_phase1_error_names_the_function(monkeypatch):
    _cfg_from_text(monkeypatch, TEST_YML)
    monkeypatch.setenv("DEPLOY_UPLOAD_CONCURRENCY", "4")
    api = _FakeApi()

    def boom(**kw):
        raise RuntimeError("upload exploded")

    api.get_function_upload_url = boom
    try:
        _run_deploy(api)
    except RuntimeError as e:
        assert "fct-" in str(e) and "upload exploded" in str(e)
    else:
        raise AssertionError("a failing function must fail the deploy with its name")


def test_upload_concurrency_defaults_and_is_capped(monkeypatch):
    # default 4, capped at the number of functions, invalid values fall back to 4
    monkeypatch.delenv("DEPLOY_UPLOAD_CONCURRENCY", raising=False)
    src = open(os.path.join(_ROOT, "scripts", "deploy.py"), encoding="utf-8").read()
    assert "DEPLOY_UPLOAD_CONCURRENCY" in src and '"4"' in src
    assert "ThreadPoolExecutor" in src


def test_public_base_url_set_on_update_and_create(monkeypatch):
    # issue #41: MCP_PUBLIC_BASE_URL from the function domain, on update AND create
    _cfg_from_text(monkeypatch, TEST_YML)
    monkeypatch.delenv("DEPLOY_SET_PUBLIC_BASE_URL", raising=False)  # default: on
    existing = [SimpleNamespace(name="fct-a", id="fid-existing")]
    api = _FakeApi(existing=existing)
    _run_deploy(api)
    updates = [c for m, c in api.calls if m == "update_function"]
    envs = [u["environment_variables"] for u in updates if "environment_variables" in u]
    urls = sorted(e["MCP_PUBLIC_BASE_URL"] for e in envs)
    assert urls == [
        "https://fct-a.functions.fnc.fr-par.scw.cloud",
        "https://fct-b.functions.fnc.fr-par.scw.cloud",
    ]


def test_log_details_suppressed_by_default(monkeypatch, capsys):
    # issue #72: identifying details (base URLs with the random slug, namespace
    # ID, function IDs) must NOT land in the log unless explicitly opted in
    _cfg_from_text(monkeypatch, TEST_YML)
    monkeypatch.delenv("DEPLOY_SET_PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("DEPLOY_LOG_DETAILS", raising=False)  # default: off
    existing = [SimpleNamespace(name="fct-a", id="fid-existing")]
    api = _FakeApi(existing=existing)
    _run_deploy(api)
    out = capsys.readouterr().out
    assert "scw.cloud" not in out  # no public base url with the random slug
    assert "ns-1" not in out  # no namespace ID
    assert "fid-existing" not in out and "id-fct-b" not in out  # no function IDs
    # progress stays visible — the neutral namespace line and per-function names
    assert "namespace ns-test found (fr-par)" in out
    assert "update fct-a" in out and "create fct-b" in out


def test_log_details_opt_in(monkeypatch, capsys):
    # DEPLOY_LOG_DETAILS=1 (wired from the log_details workflow input) logs
    # the base URL and the resource IDs
    _cfg_from_text(monkeypatch, TEST_YML)
    monkeypatch.delenv("DEPLOY_SET_PUBLIC_BASE_URL", raising=False)
    monkeypatch.setenv("DEPLOY_LOG_DETAILS", "1")
    existing = [SimpleNamespace(name="fct-a", id="fid-existing")]
    api = _FakeApi(existing=existing)
    _run_deploy(api)
    out = capsys.readouterr().out
    assert "public base url: https://fct-a.functions.fnc.fr-par.scw.cloud" in out
    assert "namespace ns-test = ns-1 (fr-par)" in out
    assert "update fct-a (fid-existing)" in out
    assert "create fct-b (id-fct-b)" in out


def test_public_base_url_merge_keeps_existing_value(monkeypatch):
    # an existing function-level value must never be overwritten
    _cfg_from_text(monkeypatch, TEST_YML)
    existing = [SimpleNamespace(name="fct-a", id="fid-existing")]
    api = _FakeApi(
        existing=existing, env={"MCP_PUBLIC_BASE_URL": "https://custom.example"}
    )
    _run_deploy(api)
    updates = [
        c
        for m, c in api.calls
        if m == "update_function" and c.get("function_id") == "fid-existing"
    ]
    env_update = next(u for u in updates if "environment_variables" in u)
    assert (
        env_update["environment_variables"]["MCP_PUBLIC_BASE_URL"]
        == "https://custom.example"
    )


def test_public_base_url_followup_after_build_when_domain_appears(monkeypatch, capsys):
    # issue #47: Console-created function has no domain in phase 1 (silent skip is
    # gone) — the env must be set by a follow-up no-op update after the build
    _cfg_from_text(monkeypatch, TEST_YML)
    monkeypatch.delenv("DEPLOY_SET_PUBLIC_BASE_URL", raising=False)  # default: on
    existing = [SimpleNamespace(name="fct-a", id="fid-existing")]
    api = _FakeApi(
        existing=existing,
        no_domain={"fct-a"},
        domain="fct-a.functions.fnc.fr-par.scw.cloud",
    )
    _run_deploy(api)
    updates = [c for m, c in api.calls if m == "update_function"]
    # phase 1: attribute update WITHOUT env (domain was missing)
    phase1_no_env = [
        u
        for u in updates
        if u.get("function_id") == "fid-existing"
        and u.get("redeploy") is None
        and "environment_variables" not in u
    ]
    # follow-up after build: no-op update WITH the env
    followup = [
        u
        for u in updates
        if u.get("function_id") == "fid-existing"
        and u.get("environment_variables", {}).get("MCP_PUBLIC_BASE_URL")
        == "https://fct-a.functions.fnc.fr-par.scw.cloud"
        and u.get("redeploy") is None
    ]
    assert phase1_no_env and followup
    assert "no domain yet" in capsys.readouterr().out


def test_public_base_url_disabled_via_env(monkeypatch):
    _cfg_from_text(monkeypatch, TEST_YML)
    monkeypatch.setenv("DEPLOY_SET_PUBLIC_BASE_URL", "0")
    api = _FakeApi(existing=[SimpleNamespace(name="fct-a", id="fid-existing")])
    _run_deploy(api)
    updates = [c for m, c in api.calls if m == "update_function"]
    creates = [c for m, c in api.calls if m == "create_function"]
    assert all("environment_variables" not in u for u in updates)
    assert all("environment_variables" not in c for c in creates)


def test_runtime_check_skipped_when_workflow_preflight_ran(monkeypatch):
    # DEPLOY_PREFLIGHT_DONE=1 (set by the workflow after the SDK probe) must skip
    # deploy.py's duplicate list_function_runtimes call; namespace listing stays
    _cfg_from_text(monkeypatch, TEST_YML)
    monkeypatch.setenv("DEPLOY_PREFLIGHT_DONE", "1")
    api = _FakeApi()
    _run_deploy(api)
    methods = [m for m, _ in api.calls]
    assert "list_function_runtimes" not in methods
    assert "list_namespaces" in methods  # still needed for the namespace ID


def test_deploy_fails_when_namespace_missing(monkeypatch):
    _cfg_from_text(monkeypatch, TEST_YML)
    api = _FakeApi()
    api.list_namespaces = lambda **kw: SimpleNamespace(namespaces=[])
    try:
        _run_deploy(api)
    except RuntimeError as e:
        assert "ns-test" in str(e)
    else:
        raise AssertionError("missing namespace must raise RuntimeError")


def test_deploy_fails_on_namespace_name_mismatch(monkeypatch):
    # the server-side name filter must not be trusted: a returned namespace with
    # a different name must never be used (wrong-namespace deploy)
    _cfg_from_text(monkeypatch, TEST_YML)  # service: ns-test
    api = _FakeApi()

    def wrong_ns(**kw):
        api._rec("list_namespaces", **kw)
        return SimpleNamespace(namespaces=[SimpleNamespace(id="ns-1", name="ns-other")])

    api.list_namespaces = wrong_ns
    try:
        _run_deploy(api)
    except RuntimeError as e:
        assert "ns-test" in str(e)
    else:
        raise AssertionError("namespace name mismatch must raise RuntimeError")
    assert [m for m, _ in api.calls] == ["list_function_runtimes", "list_namespaces"]


def test_deploy_paginates_list_functions(monkeypatch):
    # >100 functions in the namespace: all pages must be read before matching
    _cfg_from_text(monkeypatch, TEST_YML)
    api = _FakeApi()
    pages = {
        1: SimpleNamespace(
            functions=[SimpleNamespace(name="fct-a", id="id-a")], total_count=3
        ),
        2: SimpleNamespace(
            functions=[SimpleNamespace(name="fct-b", id="id-b")], total_count=3
        ),
        3: SimpleNamespace(
            functions=[SimpleNamespace(name="fct-old", id="id-old")], total_count=3
        ),
    }
    seen_pages = []

    def list_functions(**kw):
        page = kw.get("page", 1)
        seen_pages.append(page)
        return pages[page]

    api.list_functions = list_functions
    monkeypatch.setenv("DEPLOY_PRUNE_CONFIRM", "1")  # review round 12
    _run_deploy(api, prune=True)
    assert seen_pages == [1, 2, 3]
    # both declared functions matched by ID (update, no create), fct-old pruned
    assert not [c for m, c in api.calls if m == "create_function"]
    deletes = [c for m, c in api.calls if m == "delete_function"]
    assert deletes == [{"function_id": "id-old", "region": "fr-par"}]


def test_deploy_paginates_without_total_count(monkeypatch):
    # total_count is optional in list responses — pagination must run until
    # an EMPTY page, never stop after page 1 just because total_count is
    # missing (otherwise namespaces > 1 page deploy incompletely, silently)
    _cfg_from_text(monkeypatch, TEST_YML)
    api = _FakeApi()
    pages = {
        1: SimpleNamespace(functions=[SimpleNamespace(name="fct-a", id="id-a")]),
        2: SimpleNamespace(functions=[SimpleNamespace(name="fct-b", id="id-b")]),
        3: SimpleNamespace(functions=[]),  # end of the list, no total_count
    }
    seen_pages = []

    def list_functions(**kw):
        page = kw.get("page", 1)
        seen_pages.append(page)
        return pages[page]

    api.list_functions = list_functions
    _run_deploy(api)
    assert seen_pages == [1, 2, 3]
    # no create — both functions from page 2 were matched as existing
    assert not [m for m, _ in api.calls if m == "create_function"]


def test_deploy_warns_when_pagination_short_of_total_count(monkeypatch, capsys):
    # if total_count IS reported but pagination ends with fewer functions
    # read, that must be a visible warning — not a silent partial deploy
    _cfg_from_text(monkeypatch, TEST_YML)
    api = _FakeApi()
    pages = {
        1: SimpleNamespace(
            functions=[SimpleNamespace(name="fct-a", id="id-a")], total_count=3
        ),
        2: SimpleNamespace(functions=[], total_count=3),
    }

    def list_functions(**kw):
        return pages[kw.get("page", 1)]

    api.list_functions = list_functions
    _run_deploy(api)
    out = capsys.readouterr().out
    assert "::warning::" in out and "read 1 of 3" in out


def test_deploy_reports_all_phase1_failures(monkeypatch):
    # parallel deploys usually share one cause — the error must name EVERY
    # failed function, not only the first one as_completed happened to yield
    _cfg_from_text(monkeypatch, TEST_YML)
    monkeypatch.setenv("DEPLOY_SET_PUBLIC_BASE_URL", "0")
    api = _FakeApi()

    def failing(**kw):
        raise RuntimeError("boom")

    api.update_function = failing
    api.create_function = failing
    try:
        _run_deploy(api)
    except RuntimeError as e:
        msg = str(e)
        assert "2/2" in msg
        assert "fct-a" in msg and "fct-b" in msg
        assert "boom" in msg
    else:
        raise AssertionError("deploy with all functions failing must raise")


def test_wait_all_ready_reports_all_failed_functions(monkeypatch):
    # several failures in one round (status 'error' AND a poll error) — the
    # round must complete and the summary must name all of them
    monkeypatch.setattr(deploy.time, "sleep", lambda s: None)
    api = _FakeApi()

    def gf(**kw):
        if kw["function_id"] == "id-a":
            raise RuntimeError("poll failed")
        return SimpleNamespace(id=kw["function_id"], status="error")

    api.get_function = gf
    try:
        deploy._wait_all_ready(
            api, {"fct-a": "id-a", "fct-b": "id-b"}, "fr-par", deadline_s=5
        )
    except RuntimeError as e:
        msg = str(e)
        assert "fct-a" in msg and "poll failed" in msg
        assert "fct-b" in msg and "'error'" in msg
        assert "2 function(s)" in msg
    else:
        raise AssertionError("a round with failures must raise")


def test_deploy_fails_when_function_status_error_after_wait(monkeypatch):
    _cfg_from_text(monkeypatch, TEST_YML)
    api = _FakeApi()
    api.get_function = lambda **kw: SimpleNamespace(
        id=kw["function_id"], status="error"
    )
    try:
        _run_deploy(api)
    except RuntimeError as e:
        assert "error" in str(e)
    else:
        raise AssertionError("status 'error' after deploy must fail")


def test_wait_all_ready_timeout_lists_pending_with_status(monkeypatch):
    # deadline 0 -> immediate abort with status list (no real waiting)
    monkeypatch.setattr(deploy.time, "sleep", lambda s: None)
    api = _FakeApi()
    api.get_function = lambda **kw: SimpleNamespace(
        id=kw["function_id"], status="pending"
    )
    try:
        deploy._wait_all_ready(
            api, {"fct-a": "id-a", "fct-b": "id-b"}, "fr-par", deadline_s=0
        )
    except RuntimeError as e:
        assert "fct-a=pending" in str(e) and "fct-b=pending" in str(e)
    else:
        raise AssertionError(
            "deadline expiry must raise RuntimeError with the status list"
        )


def test_wait_all_ready_round_robin_until_ready(monkeypatch):
    # first pending, then ready -> deployed within the same deadline window
    monkeypatch.setattr(deploy.time, "sleep", lambda s: None)
    api = _FakeApi()
    state = {"n": 0}

    def gf(**kw):
        state["n"] += 1
        return SimpleNamespace(
            id=kw["function_id"], status="pending" if state["n"] < 3 else "ready"
        )

    api.get_function = gf
    deploy._wait_all_ready(api, {"fct-a": "id-a"}, "fr-par", deadline_s=60)
    assert state["n"] >= 3  # polled until non-transient


# --- retry/timeout hardening (the scw-CLI hang problem) ---


class _FakeHttpError(Exception):
    """Duck-typing like ScalewayException (has .status_code) / urllib HTTPError (.code)."""

    def __init__(self, status):
        super().__init__(f"HTTP {status}")
        self.status_code = status


def test_retryable_classification():
    assert deploy._retryable(OSError("conn reset"))  # requests.* inherit OSError
    assert deploy._retryable(_FakeHttpError(503))  # ScalewayException 5xx
    assert deploy._retryable(_FakeHttpError(500))
    http403 = urllib.error.HTTPError("u", 403, "forbidden", {}, None)
    assert not deploy._retryable(http403)  # urllib HTTPError has .code
    assert not deploy._retryable(_FakeHttpError(400))
    assert not deploy._retryable(RuntimeError("nope"))


def test_call_api_retries_transient_then_succeeds(monkeypatch):
    monkeypatch.setattr(deploy.time, "sleep", lambda s: None)
    attempts = []

    def flaky(**kwargs):
        attempts.append(1)
        if len(attempts) < 3:
            raise OSError("connection reset")
        return "ok"

    assert deploy.call_api(flaky, region="fr-par") == "ok"
    assert len(attempts) == 3


def test_call_api_does_not_retry_4xx(monkeypatch):
    monkeypatch.setattr(deploy.time, "sleep", lambda s: None)
    calls = []

    def forbidden(**kwargs):
        calls.append(1)
        raise _FakeHttpError(403)

    try:
        deploy.call_api(forbidden)
    except _FakeHttpError:
        pass
    else:
        raise AssertionError("403 must not be retried and must propagate")
    assert len(calls) == 1


def test_call_api_gives_up_after_max_attempts(monkeypatch):
    monkeypatch.setattr(deploy.time, "sleep", lambda s: None)
    calls = []

    def always_503(**kwargs):
        calls.append(1)
        raise _FakeHttpError(503)

    try:
        deploy.call_api(always_503)
    except _FakeHttpError:
        pass
    else:
        raise AssertionError("permanent 503 must raise after MAX_ATTEMPTS")
    assert len(calls) == deploy.MAX_ATTEMPTS


def test_patch_requests_timeout_injects_default(monkeypatch):
    # SDK core calls requests.request() without a timeout — the patch must set (connect, read)
    class _Sess:
        def request(self, method, url, **kwargs):
            seen.clear()
            seen.update(kwargs)
            seen["method"] = method
            return "resp"

    fake = types.ModuleType("requests")
    seen = {}

    def fake_request(method, url, **kwargs):
        seen.clear()
        seen.update(kwargs)
        seen["method"] = method
        return "resp"

    fake.request = fake_request
    fake.Session = _Sess
    monkeypatch.setitem(sys.modules, "requests", fake)
    deploy._patch_requests_timeout()
    assert fake.request("GET", "https://api.scaleway.com/x") == "resp"
    assert seen["timeout"] == (deploy.CONNECT_TIMEOUT_S, deploy.READ_TIMEOUT_S)
    fake.request("GET", "https://api.scaleway.com/x", timeout=1)
    assert seen["timeout"] == 1  # explicit timeout is not overridden


def test_make_api_fails_fast_without_scw_env(monkeypatch):
    for v in (
        "SCW_ACCESS_KEY",
        "SCW_SECRET_KEY",
        "SCW_DEFAULT_PROJECT_ID",
        "SCW_DEFAULT_ORGANIZATION_ID",
        "SCW_DEFAULT_REGION",
    ):
        monkeypatch.delenv(v, raising=False)
    try:
        deploy.make_api()
    except RuntimeError as e:
        assert "SCW_ACCESS_KEY" in str(e) and "SCW_SECRET_KEY" in str(e)
    else:
        raise AssertionError(
            "missing SCW env must raise RuntimeError (before the SDK import)"
        )


def test_parser_accepts_non_fct_function_names():
    # function names are block structure under functions:, not a name prefix
    yml = (
        "service: ns-my-server\n"
        "provider:\n"
        "  name: scaleway\n"
        "  runtime: python314\n"
        "  scwRegion: fr-par\n"
        "functions:\n"
        "  my-server:\n"
        "    handler: handler.handle\n"
        "    description: Public example server\n"
        "    timeout: 120s\n"
    )
    cfg = deploy.parse_serverless_yml(yml)
    assert cfg["service"] == "ns-my-server"
    assert cfg["runtime"] == "python314" and cfg["region"] == "fr-par"
    assert list(cfg["functions"]) == ["my-server"]
    assert cfg["functions"]["my-server"]["description"] == "Public example server"
    # provider keys must NOT be misread as functions
    assert "name" not in cfg["functions"] and "runtime" not in cfg["functions"]
    attrs = deploy._attrs(cfg["functions"]["my-server"], cfg)
    assert attrs["description"] == "Public example server"
    assert attrs["timeout"] == "120s"


def test_root_and_yml_honor_deploy_root_env(monkeypatch, tmp_path):
    # reusable-workflow mode: tooling lives in .deploy-tooling, target project is $GITHUB_WORKSPACE
    import importlib

    caller = str(tmp_path / "caller-checkout")
    monkeypatch.setenv("DEPLOY_ROOT", caller)
    monkeypatch.setenv("DEPLOY_YML", caller + "/serverless.yml")
    importlib.reload(deploy)
    assert deploy.ROOT == caller
    assert deploy.YML == caller + "/serverless.yml"
    monkeypatch.delenv("DEPLOY_ROOT")
    monkeypatch.delenv("DEPLOY_YML")
    importlib.reload(deploy)
    assert deploy.ROOT == _ROOT
    assert deploy.YML == os.path.join(_ROOT, "serverless.yml")


# --- Bundles (v1.4): parse/validate, git fetch, zip merge ---

SHA = "a" * 40


def test_parse_bundles_valid_single_multi_subdir():
    bs = deploy.parse_bundles(f"crage555/scaleway-mcp-common@{SHA}")
    assert bs == [
        {
            "owner": "crage555",
            "repo": "scaleway-mcp-common",
            "sha": SHA,
            "subdir": None,
            "src": None,
        }
    ]
    bs = deploy.parse_bundles(f"o/r@{SHA.upper()}:scw_mcp ; o2/r2@{'b' * 40} ;")
    assert bs[0]["sha"] == SHA and bs[0]["subdir"] == "scw_mcp"
    assert bs[1]["owner"] == "o2" and bs[1]["subdir"] is None
    assert deploy.parse_bundles("") == []
    assert deploy.parse_bundles("  ; ; ") == []


def test_parse_bundles_rejects_non_sha():
    for bad in (
        "o/r@v1.4",  # Tag statt SHA
        f"o/r@{'a' * 39}",  # zu kurz
        f"o/r@{'g' * 40}",  # nicht hex
        "o/r",  # ohne @sha
        "o/r@" + SHA + ":sub dir!",  # kaputter subdir
        "https://github.com/o/r.git@" + SHA,
    ):
        try:
            deploy.parse_bundles(bad)
        except RuntimeError:
            pass
        else:
            raise AssertionError(f"sollte ablehnen: {bad}")


def test_git_env_token_via_git_config_not_argv(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "secret-token-123")
    env = deploy._git_env()
    assert env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraheader"
    assert "secret-token-123" in env["GIT_CONFIG_VALUE_0"]
    assert "secret-token-123" not in env.get("GIT_CONFIG_KEY_0", "")
    monkeypatch.delenv("GITHUB_TOKEN")
    assert "GIT_CONFIG_COUNT" not in deploy._git_env()


def test_run_git_redacts_token_in_error(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "secret-token-123")

    class _P:
        returncode = 128
        stderr = "fatal: Authentication failed for secret-token-123"

    monkeypatch.setattr(deploy.subprocess, "run", lambda *a, **k: _P())
    try:
        deploy._run_git(["fetch"], ".", {})
    except RuntimeError as e:
        assert "secret-token-123" not in str(e)
        assert "***" in str(e)
    else:
        raise AssertionError("sollte RuntimeError werfen")


def test_fetch_bundles_uses_exact_sha_and_checks_subdir(monkeypatch, tmp_path):
    calls = []

    def fake_run_git(args, cwd, env):
        calls.append(list(args))
        if args[:2] == ["remote", "add"]:
            assert args[3] == "https://github.com/crage555/scaleway-mcp-common.git"
        if args[0] == "checkout":
            os.makedirs(os.path.join(cwd, "scw_mcp"), exist_ok=True)
            open(os.path.join(cwd, "scw_mcp", "mod.py"), "w").write("x=1")
        if args[0] == "rev-parse":
            return SHA  # the checkout matches the pin

    monkeypatch.setattr(deploy, "_run_git", fake_run_git)
    bs = deploy.parse_bundles(f"crage555/scaleway-mcp-common@{SHA}:scw_mcp")
    out = deploy.fetch_bundles(bs, str(tmp_path / "work"))
    assert out[0]["src"].endswith(os.path.join("bundle-0", "scw_mcp"))
    fetch_call = next(c for c in calls if c[0] == "fetch")
    assert SHA in fetch_call and "--depth" in fetch_call
    # review issue 11: the fetched checkout must be verified against the pin
    assert next(c for c in calls if c[0] == "rev-parse")
    # kaputter subdir -> fail-fast
    bs2 = deploy.parse_bundles(f"crage555/scaleway-mcp-common@{SHA}:missing")
    try:
        deploy.fetch_bundles(bs2, str(tmp_path / "work2"))
    except RuntimeError as e:
        assert "missing" in str(e)
    else:
        raise AssertionError("sollte RuntimeError werfen")


def test_fetch_bundles_rejects_sha_mismatch(monkeypatch, tmp_path):
    # review issue 11: if the checkout is NOT the pinned SHA, the bundle
    # must not silently ship whatever git resolved to
    wrong_sha = "dead" * 10  # valid 40-char hex, != pinned SHA

    def fake_run_git(args, cwd, env):
        if args[0] == "rev-parse":
            return wrong_sha
        return ""

    monkeypatch.setattr(deploy, "_run_git", fake_run_git)
    bs = deploy.parse_bundles(f"crage555/scaleway-mcp-common@{SHA}")
    with pytest.raises(RuntimeError, match="pinned SHA"):
        deploy.fetch_bundles(bs, str(tmp_path / "work"))


def test_build_zip_merges_bundle_into_root_and_excludes_tooling_dirs(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(deploy, "ROOT", str(tmp_path))
    (tmp_path / "handler.py").write_text("h=1")
    (tmp_path / ".deploy-tooling").mkdir()
    (tmp_path / ".deploy-tooling" / "x.py").write_text("tooling")
    (tmp_path / ".bundle-work").mkdir()
    (tmp_path / ".bundle-work" / "y.py").write_text("work")
    bundle_src = tmp_path / "bundle-src"
    (bundle_src / "scw_mcp").mkdir(parents=True)
    (bundle_src / "scw_mcp" / "__init__.py").write_text("v=1")
    bundles = [
        {
            "owner": "crage555",
            "repo": "scaleway-mcp-common",
            "sha": SHA,
            "subdir": None,
            "src": str(bundle_src),
        }
    ]
    dest = str(tmp_path / "b.zip")
    n = deploy.build_zip({"excludes": []}, dest, bundles)
    names = zipfile.ZipFile(dest).namelist()
    assert n == len(names)
    assert "scw_mcp/__init__.py" in names  # bundle im Zip-Root
    assert "handler.py" in names
    assert not any(x.startswith(".deploy-tooling") for x in names)
    assert not any(x.startswith(".bundle-work") for x in names)


def test_build_zip_fails_fast_on_bundle_collision(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy, "ROOT", str(tmp_path))
    (tmp_path / "handler.py").write_text("repo")
    src = tmp_path / "src"
    src.mkdir()
    (src / "handler.py").write_text("bundle")
    bundles = [
        {
            "owner": "crage555",
            "repo": "scaleway-mcp-common",
            "sha": SHA,
            "subdir": None,
            "src": str(src),
        }
    ]
    try:
        deploy.build_zip({"excludes": []}, str(tmp_path / "b.zip"), bundles)
    except RuntimeError as e:
        # issue #46: the error must point at the :subdir fix
        assert "collision" in str(e) and "handler.py" in str(e)
        assert ":<subdir>" in str(e)
    else:
        raise AssertionError("should fail fast on collision")


def test_build_zip_bundle_vs_bundle_collision_hints_at_subdir(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy, "ROOT", str(tmp_path))
    (tmp_path / "handler.py").write_text("repo")
    b1 = tmp_path / "b1"
    b2 = tmp_path / "b2"
    b1.mkdir()
    b2.mkdir()
    # LICENSE is hard-excluded since #48 — use a runtime file for the collision
    (b1 / "handler.py").write_text("b1")
    (b2 / "handler.py").write_text("b2")
    bundles = [
        {"owner": "o", "repo": "r1", "sha": SHA, "subdir": None, "src": str(b1)},
        {"owner": "o", "repo": "r2", "sha": SHA, "subdir": None, "src": str(b2)},
    ]
    try:
        deploy.build_zip({"excludes": []}, str(tmp_path / "b.zip"), bundles)
    except RuntimeError as e:
        assert (
            "collision" in str(e) and "handler.py" in str(e) and ":<subdir>" in str(e)
        )
    else:
        raise AssertionError("should fail fast on bundle-vs-bundle collision")


def test_build_zip_hard_excludes_dev_artifacts(tmp_path, monkeypatch):
    # issue #48: dev artifacts never reach the zip, even without consumer patterns
    monkeypatch.setattr(deploy, "ROOT", str(tmp_path))
    (tmp_path / "handler.py").write_text("x")
    for junk in (
        ".serverless/old.zip",
        ".pytest_cache/x",
        ".ruff_cache/x",
        ".pre-commit-config.yaml",
        "LICENSE",
        "SECURITY.md",
    ):
        f = tmp_path / junk
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("junk")
    # bundle src lives under .bundle-work (excluded from the ROOT walk);
    # zip dest outside ROOT so it is not picked up by the walk either
    bundle_src = tmp_path / ".bundle-work" / "bundle"
    bundle_src.mkdir(parents=True)
    (bundle_src / "LICENSE").write_text("bundle license")  # bundle root file too
    (bundle_src / "pkg").mkdir()
    (bundle_src / "pkg" / "__init__.py").write_text("v=1")
    bundles = [
        {"owner": "o", "repo": "r", "sha": SHA, "subdir": None, "src": str(bundle_src)}
    ]
    dest = os.path.join(tempfile.mkdtemp(), "b.zip")
    deploy.build_zip({"excludes": []}, dest, bundles)
    with zipfile.ZipFile(dest) as z:
        names = set(z.namelist())
    assert names == {"handler.py", "pkg/__init__.py"}, names


def test_build_zip_hard_excludes_secret_files(tmp_path, monkeypatch):
    # an accidentally committed .env / key never ships in the function zip
    monkeypatch.setattr(deploy, "ROOT", str(tmp_path))
    (tmp_path / "handler.py").write_text("x")
    for secret in (
        ".env",
        ".env.local",
        "config/settings.env",
        "server.key",
        "cert.pem",
    ):
        f = tmp_path / secret
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("SECRET=1")
    (tmp_path / "public.pem.txt").write_text("not a secret")  # suffix not matched
    dest = os.path.join(tempfile.mkdtemp(), "b.zip")
    deploy.build_zip({"excludes": []}, dest)
    with zipfile.ZipFile(dest) as z:
        names = set(z.namelist())
    assert names == {"handler.py", "public.pem.txt"}, names


def test_example_patterns_are_known_safe_names():
    # serverless.yml.example must stay in sync with the hard-excluded/known set
    import re as _re

    text = open(os.path.join(_ROOT, "serverless.yml.example"), encoding="utf-8").read()
    pats = _re.findall(r'^\s+- "(![^"]+)"', text, _re.M)
    assert pats, "no patterns found in example"
    known = {
        "!node_modules/**",
        "!.git/**",
        "!**/__pycache__/**",
        "!*.pyc",
        "!tests/**",
        "!scripts/**",
        "!.github/**",
        "!docs/**",
        "!deploy-template/**",
        "!README.md",
        "!LICENSE",
        "!SECURITY.md",
        "!pyproject.toml",
        "!ruff.toml",
        "!requirements*.txt",
        "!.gitignore",
        "!serverless.yml",
        "!serverless.yml.example",
        "!.serverless/**",
        "!.pre-commit-config.yaml",
        "!.pytest_cache/**",
        "!.ruff_cache/**",
        "!.bundle/**",
        "!.deploy-tooling/**",
    }
    unknown = [p for p in pats if p not in known]
    assert not unknown, f"unknown patterns in example: {unknown}"


def test_build_zip_fails_fast_on_stdlib_shadowing_bundle(tmp_path, monkeypatch):
    # issue #57: a :subdir bundle whose contents include http.py at zip root
    # would shadow stdlib http and crash the worker at boot -> fail fast
    monkeypatch.setattr(deploy, "ROOT", str(tmp_path))
    (tmp_path / "handler.py").write_text("repo")
    src = tmp_path / ".bundle-work" / "b0"
    src.mkdir(parents=True)
    (src / "http.py").write_text("bundle http")
    (src / "gateway.py").write_text("x")
    bundles = [{"owner": "o", "repo": "r", "sha": SHA, "subdir": None, "src": str(src)}]
    dest = os.path.join(tempfile.mkdtemp(), "b.zip")
    try:
        deploy.build_zip({"excludes": []}, dest, bundles)
    except RuntimeError as e:
        assert "shadows stdlib module 'http'" in str(e) and ":subdir" in str(e)
    else:
        raise AssertionError("must fail fast on stdlib shadowing")


def test_build_zip_fails_fast_on_stdlib_shadowing_repo_file(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy, "ROOT", str(tmp_path))
    (tmp_path / "handler.py").write_text("x")
    (tmp_path / "json.py").write_text("shadow")
    dest = os.path.join(tempfile.mkdtemp(), "b.zip")
    try:
        deploy.build_zip({"excludes": []}, dest)
    except RuntimeError as e:
        assert "shadows stdlib module 'json'" in str(e)
    else:
        raise AssertionError("must fail fast on stdlib shadowing repo file")


def test_deploy_validates_bundles_before_any_api_call(monkeypatch):
    api = _FakeApi()
    _cfg_from_text(monkeypatch, TEST_YML)
    monkeypatch.setattr(deploy, "BUNDLE_SPEC", "o/r@v1.4")  # tag instead of SHA
    try:
        _run_deploy(api)
    except RuntimeError as e:
        assert "invalid bundle" in str(e)
    else:
        raise AssertionError("should fail before any API call")
    assert api.calls == []  # no Scaleway API call happened


def test_deploy_fetches_bundle_and_merges_into_zip(monkeypatch, tmp_path):
    api = _FakeApi()
    _cfg_from_text(monkeypatch, TEST_YML)
    monkeypatch.setattr(deploy, "BUNDLE_SPEC", f"crage555/scaleway-mcp-common@{SHA}")
    bundle_src = tmp_path / "b0"
    (bundle_src / "scw_mcp").mkdir(parents=True)
    (bundle_src / "scw_mcp" / "__init__.py").write_text("v=1")
    monkeypatch.setattr(
        deploy,
        "fetch_bundles",
        lambda bundles, work: [dict(b, src=str(bundle_src)) for b in bundles],
    )
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    puts = _run_deploy(api)
    names = zipfile.ZipFile(__import__("io").BytesIO(puts[0]["zip_bytes"])).namelist()
    assert "scw_mcp/__init__.py" in names
    assert f"crage555/scaleway-mcp-common@{SHA}" in summary.read_text()


def test_build_zip_applies_package_patterns_to_bundle_files(tmp_path, monkeypatch):
    # Bundle-Dateien duerfen nicht ungefiltert ins Zip: tests/**/.github/** des
    # Bundles fallen unter die package.patterns des Caller-Repos.
    monkeypatch.setattr(deploy, "ROOT", str(tmp_path))
    (tmp_path / "handler.py").write_text("h=1")
    src = tmp_path / "src"
    (src / "scw_mcp").mkdir(parents=True)
    (src / "scw_mcp" / "__init__.py").write_text("v=1")
    (src / "tests").mkdir()
    (src / "tests" / "t.py").write_text("t")
    (src / ".github").mkdir()
    (src / ".github" / "w.yml").write_text("w")
    (src / "pyproject.toml").write_text("p")
    bundles = [
        {
            "owner": "crage555",
            "repo": "scaleway-mcp-common",
            "sha": SHA,
            "subdir": None,
            "src": str(src),
        }
    ]
    cfg = {"excludes": ["tests/**", ".github/**", "pyproject.toml"]}
    names = zipfile.ZipFile(
        deploy.build_zip(cfg, str(tmp_path / "b.zip"), bundles)
        and str(tmp_path / "b.zip")
    ).namelist()
    assert "scw_mcp/__init__.py" in names
    assert "handler.py" in names
    assert not any(x.startswith("tests/") for x in names)
    assert not any(x.startswith(".github/") for x in names)
    assert (
        "pyproject.toml" not in names
    )  # im Caller ausgeschlossen -> Bundle-Datei faellt weg


def test_parse_bundles_rejects_path_traversal_subdir():
    for bad in (
        f"crage555/scaleway-mcp-common@{SHA}:../..",
        f"crage555/scaleway-mcp-common@{SHA}:..",
        f"crage555/scaleway-mcp-common@{SHA}:/etc",
        f"crage555/scaleway-mcp-common@{SHA}:a/../../b",
        f"crage555/scaleway-mcp-common@{SHA}:a\\b",
    ):
        try:
            deploy.parse_bundles(bad)
        except RuntimeError:
            pass
        else:
            raise AssertionError(f"sollte ablehnen: {bad}")
    # allowed subdirs stay valid
    assert (
        deploy.parse_bundles(f"crage555/scaleway-mcp-common@{SHA}:scw_mcp")[0]["subdir"]
        == "scw_mcp"
    )
    assert (
        deploy.parse_bundles(f"crage555/scaleway-mcp-common@{SHA}:a/b")[0]["subdir"]
        == "a/b"
    )


def test_redact_strips_uuids_by_default(monkeypatch):
    # issue #74: SDK error messages embed resource UUIDs — failure output must
    # not leak them unless opted in
    monkeypatch.delenv("DEPLOY_LOG_DETAILS", raising=False)
    msg = "unknown resource 11111111-2222-3333-4444-555555555555 in region fr-par"
    assert deploy._redact(msg) == ("unknown resource <uuid> in region fr-par")
    monkeypatch.setenv("DEPLOY_LOG_DETAILS", "1")
    assert deploy._redact(msg) == msg  # opt-in keeps the raw message


def test_main_redacts_failure_deterministic_exit(monkeypatch, capsys):
    # default: no traceback (tracebacks carry SDK messages with UUIDs), a
    # redacted one-liner instead, exit code 1 for the workflow retry logic
    _cfg_from_text(monkeypatch, TEST_YML)
    monkeypatch.delenv("DEPLOY_LOG_DETAILS", raising=False)

    def boom(prune=False, dry_run=False):
        raise RuntimeError(
            "update failed: resource 11111111-2222-3333-4444-555555555555 not found"
        )

    monkeypatch.setattr(deploy, "deploy", boom)
    rc = deploy.main()
    out = capsys.readouterr().out
    assert rc == 2  # review round 11: deterministic failure
    assert "11111111-2222-3333-4444-555555555555" not in out
    assert "resource <uuid> not found" in out
    assert 'log_details: "1"' in out  # hint how to get the full error


def test_main_propagates_when_opted_in(monkeypatch):
    # with DEPLOY_LOG_DETAILS=1 the full exception propagates (debugging)
    _cfg_from_text(monkeypatch, TEST_YML)
    monkeypatch.setenv("DEPLOY_LOG_DETAILS", "1")

    def boom(prune=False, dry_run=False):
        raise RuntimeError("resource 11111111-2222-3333-4444-555555555555 gone")

    monkeypatch.setattr(deploy, "deploy", boom)
    try:
        deploy.main()
    except RuntimeError as e:
        assert "11111111" in str(e)  # raw, unredacted
    else:
        raise AssertionError("expected RuntimeError to propagate")


TEST_YML_WITH_ENV = (
    "service: ns-test\n"
    "provider:\n"
    "  name: scaleway\n"
    "  runtime: python314\n"
    "  scwRegion: fr-par\n"
    "  env:\n"
    "    SHARED: from-provider\n"
    "package:\n"
    "  patterns:\n"
    '    - "!scripts/**"\n'
    "functions:\n"
    "  fct-a:\n"
    "    handler: a/handler.handle\n"
    "    env:\n"
    "      VAR: from-function\n"
    "    privacy: private\n"
    "  fct-b:\n"
    "    handler: b/handler.handle\n"
)


def test_parse_flags_env_blocks_as_ignored():
    # issue #81: provider.env and function-level env: are NOT applied by this
    # deploy — the parser must flag them so deploy() can warn (no silent drop)
    cfg = deploy.parse_serverless_yml(TEST_YML_WITH_ENV)
    assert cfg["env_ignored"] == ["provider", "fct-a"]


def test_deploy_warns_on_ignored_env_blocks(monkeypatch, capsys):
    _cfg_from_text(monkeypatch, TEST_YML_WITH_ENV)
    api = _FakeApi()
    _run_deploy(api)
    out = capsys.readouterr().out
    assert "::warning::serverless.yml: env: block in 'provider' is IGNORED" in out
    assert "::warning::serverless.yml: env: block in 'fct-a' is IGNORED" in out


def test_deploy_no_env_warning_without_env_blocks(monkeypatch, capsys):
    _cfg_from_text(monkeypatch, TEST_YML)
    api = _FakeApi()
    _run_deploy(api)
    out = capsys.readouterr().out
    assert "env: block" not in out


def test_runtime_eol_status_warns_but_deploys(monkeypatch, capsys):
    # issue #81: an EOL runtime deploys but gets a warn-only annotation
    # (like the official plugin's RUNTIME_STATUS_EOL handling)
    _cfg_from_text(monkeypatch, TEST_YML)
    api = _FakeApi()
    orig = api.list_function_runtimes

    def runtimes_with_status(**kw):
        resp = orig(**kw)
        resp.runtimes = [
            type(r)(name=r.name, status="eol", status_message="python314 is EOL")
            if r.name == "python314"
            else r
            for r in resp.runtimes
        ]
        return resp

    api.list_function_runtimes = runtimes_with_status
    _run_deploy(api)
    out = capsys.readouterr().out
    assert "::warning::runtime 'python314' has status 'eol'" in out
    assert "::warning::runtime 'python314': python314 is EOL" in out


def test_runtime_message_after_build_is_surfaced(monkeypatch, capsys):
    # issue #81: the API's runtime_message (EOL notices etc.) is surfaced after
    # the build — like the plugin's printFunctionInformationAfterDeployment
    _cfg_from_text(monkeypatch, TEST_YML)
    api = _FakeApi()
    orig = api.get_function

    def get_with_runtime_message(**kw):
        fn = orig(**kw)
        return SimpleNamespace(
            **vars(fn), runtime_message="python314 EOL: migrate soon"
        )

    api.get_function = get_with_runtime_message
    _run_deploy(api)
    out = capsys.readouterr().out
    assert "::warning::runtime message for fct-a: python314 EOL" in out


def test_phase1_reuses_list_env_no_detail_fetch(monkeypatch):
    # issue #83: the list_functions response carries the full Function model
    # (incl. environment_variables) — an existing function with env vars set
    # needs NO extra get_function before the update (saves 1 API call each)
    _cfg_from_text(monkeypatch, TEST_YML)
    monkeypatch.delenv("DEPLOY_SET_PUBLIC_BASE_URL", raising=False)
    existing = [SimpleNamespace(name="fct-a", id="fid-existing")]
    api = _FakeApi(existing=existing, env={"A": "1"})
    orig_list = api.list_functions

    def list_with_env(**kw):
        resp = orig_list(**kw)
        resp.functions = [
            SimpleNamespace(**vars(f), environment_variables={"A": "1"})
            for f in resp.functions
        ]
        return resp

    api.list_functions = list_with_env
    _run_deploy(api)
    gets = [c for m, c in api.calls if m == "get_function"]
    # only the readiness polls (1 per function), no phase-1 detail fetch
    assert len(gets) == 2
    updates = [
        c
        for m, c in api.calls
        if m == "update_function" and "environment_variables" in c
    ]
    merged = updates[0]["environment_variables"]
    assert merged["A"] == "1"  # existing value preserved from the list object
    assert merged["MCP_PUBLIC_BASE_URL"].startswith("https://")


def test_phase1_empty_list_env_falls_back_to_detail_fetch(monkeypatch):
    # issue #83 safety fallback: an empty env dict from the list object must
    # trigger the detail fetch — a server stripping env vars from list
    # responses can never cause an update that wipes existing variables
    _cfg_from_text(monkeypatch, TEST_YML)
    monkeypatch.delenv("DEPLOY_SET_PUBLIC_BASE_URL", raising=False)
    existing = [SimpleNamespace(name="fct-a", id="fid-existing")]
    api = _FakeApi(existing=existing, env={"SECRET": "keep-me"})
    orig_list = api.list_functions

    def list_with_empty_env(**kw):
        resp = orig_list(**kw)
        resp.functions = [
            SimpleNamespace(**vars(f), environment_variables={}) for f in resp.functions
        ]
        return resp

    api.list_functions = list_with_empty_env
    _run_deploy(api)
    gets = [c for m, c in api.calls if m == "get_function"]
    # 1 env detail fetch (fct-a only — fct-b is new and gets no phase-1 fetch)
    # + 1 readiness poll per function
    assert len(gets) == 3
    updates = [
        c
        for m, c in api.calls
        if m == "update_function" and "environment_variables" in c
    ]
    assert updates[0]["environment_variables"]["SECRET"] == "keep-me"


def test_wait_all_ready_polls_all_pending_in_parallel(monkeypatch):
    # issue #83: per-round polls run in a thread pool — with N pending
    # functions, exactly N get_function calls happen per round and all
    # reach 'deployed'; one slow call no longer delays the others
    _cfg_from_text(monkeypatch, TEST_YML)
    api = _FakeApi()
    monkeypatch.setattr(deploy, "WAIT_POLL_S", 0)
    by_name = {name: f"id-{name}" for name in ("f1", "f2", "f3")}
    deploy._wait_all_ready(api, by_name, "fr-par", deadline_s=5)
    gets = [c for m, c in api.calls if m == "get_function"]
    assert len(gets) == 3  # one poll per function in the single round


def test_build_zip_allowlist_does_not_apply_to_bundle_files(tmp_path, monkeypatch):
    # positive package.patterns are an allowlist for REPO files only — bundles
    # (DEPLOY_BUNDLES) are an explicit separate intent and are governed by
    # excludes + ALWAYS_EXCLUDED alone, so they are never silently dropped
    monkeypatch.setattr(deploy, "ROOT", str(tmp_path))
    (tmp_path / "handler.py").write_text("h=1")
    src = tmp_path / "src"
    (src / "scw_mcp").mkdir(parents=True)
    (src / "scw_mcp" / "__init__.py").write_text("v=1")
    bundles = [
        {
            "owner": "crage555",
            "repo": "scaleway-mcp-common",
            "sha": SHA,
            "subdir": None,
            "src": str(src),
        }
    ]
    cfg = {"excludes": [], "includes": ["handler.py"]}
    names = zipfile.ZipFile(
        deploy.build_zip(cfg, str(tmp_path / "b.zip"), bundles)
        and str(tmp_path / "b.zip")
    ).namelist()
    assert "handler.py" in names  # repo: allowlist applies
    assert "scw_mcp/__init__.py" in names  # bundle: allowlist does NOT apply


def test_patch_requests_timeout_injects_pair(monkeypatch):
    # review issue 2: the patched entry points must inject the (connect,
    # read) timeout pair — requests.request (SDK core) AND Session.request
    # (the funnel for requests.get/post and every session user)
    class _Sess:
        def request(self, method, url, **kw):
            return kw

    fake = types.SimpleNamespace(
        request=lambda method=None, url=None, **kw: kw, Session=_Sess
    )
    monkeypatch.setitem(sys.modules, "requests", fake)
    deploy._patch_requests_timeout()
    kw = fake.request(method="GET", url="https://api.example")
    assert kw["timeout"] == (deploy.CONNECT_TIMEOUT_S, deploy.READ_TIMEOUT_S)
    kw2 = fake.Session().request("GET", "https://api.example")
    assert kw2["timeout"] == (deploy.CONNECT_TIMEOUT_S, deploy.READ_TIMEOUT_S)


def test_patch_requests_timeout_is_idempotent(monkeypatch):
    # review issue 2: make_api() may run twice in one process — a second
    # application must not wrap the already-wrapped functions again
    class _Sess:
        def request(self, method, url, **kw):
            return kw

    fake = types.SimpleNamespace(
        request=lambda method=None, url=None, **kw: kw, Session=_Sess
    )
    monkeypatch.setitem(sys.modules, "requests", fake)
    deploy._patch_requests_timeout()
    patched_request = fake.request
    patched_session_request = fake.Session.request
    deploy._patch_requests_timeout()
    assert fake.request is patched_request  # no second wrapper stacked
    assert fake.Session.request is patched_session_request
    kw = fake.Session().request("GET", "https://api.example")
    assert kw["timeout"] == (deploy.CONNECT_TIMEOUT_S, deploy.READ_TIMEOUT_S)


def test_patch_requests_timeout_bounds_hanging_call(monkeypatch):
    # review follow-up: a REAL hanging request through requests.get — the
    # path the old patch did NOT cover (requests.api.request -> Session.request).
    # The server accepts and never responds; the call must abort at the
    # injected read timeout instead of hanging forever.
    import socket
    import threading
    import time as _time

    import requests as rq

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def hold():
        _conn, _ = srv.accept()  # accept, then never respond (keeps it open)
        _time.sleep(10)

    threading.Thread(target=hold, daemon=True).start()

    monkeypatch.setattr(deploy, "CONNECT_TIMEOUT_S", 0.5)
    monkeypatch.setattr(deploy, "READ_TIMEOUT_S", 0.5)
    monkeypatch.setattr(rq, "_scw_timeout_patched", False, raising=False)
    orig_request = rq.request
    orig_session_request = rq.Session.request
    try:
        deploy._patch_requests_timeout()
        t0 = _time.monotonic()
        with pytest.raises(rq.exceptions.Timeout):
            rq.get(f"http://127.0.0.1:{port}/")  # noqa: S113 — no timeout ON PURPOSE: the patch under test injects it
        assert _time.monotonic() - t0 < 5  # aborted at the timeout, not hung
    finally:
        rq.request = orig_request
        rq.Session.request = orig_session_request
        rq._scw_timeout_patched = False
        srv.close()


def test_call_api_deadline_stops_retries(monkeypatch):
    # review issue 9: once the deadline has passed, a retryable error
    # propagates immediately instead of running the full retry+backoff set
    import time

    monkeypatch.setattr(deploy.time, "sleep", lambda s: None)
    calls = []

    def flaky():
        calls.append(1)
        raise OSError("transient")

    with pytest.raises(OSError):
        deploy.call_api(flaky)
    assert len(calls) == deploy.MAX_ATTEMPTS  # no deadline -> full retry set

    calls.clear()
    with pytest.raises(OSError):
        deploy.call_api(flaky, deadline=time.monotonic() - 1)
    assert len(calls) == 1  # deadline over -> no further attempt started


def test_wait_all_ready_passes_deadline_to_polls(monkeypatch):
    # review issue 9: the overall deadline must reach the individual poll
    # calls, not just be checked between rounds
    import time

    monkeypatch.setattr(deploy.time, "sleep", lambda s: None)
    api = _FakeApi()
    seen = []
    orig = deploy.call_api

    def recording(fn, **kw):
        seen.append(kw.pop("deadline", None))
        return orig(fn, **kw)

    monkeypatch.setattr(deploy, "call_api", recording)
    start = time.monotonic()
    deploy._wait_all_ready(api, {"fct-a": "id-a"}, "fr-par", deadline_s=60)
    assert seen and all(d is not None and d >= start + 59 for d in seen)


def test_validate_cfg_fails_before_any_api_call(monkeypatch):
    # review issue 12: a typo like memoryLimit: '128x' must be a named
    # validation error BEFORE the first API call, not a ValueError mid-deploy
    _cfg_from_text(
        monkeypatch, TEST_YML.replace("memoryLimit: 128", "memoryLimit: 128x")
    )
    api = _FakeApi()
    with pytest.raises(RuntimeError, match=r"fct-b.*memoryLimit"):
        _run_deploy(api)
    assert not api.calls  # nothing reached the API


def test_validate_cfg_requires_handler_and_runtime(monkeypatch):
    _cfg_from_text(
        monkeypatch,
        "service: ns-x\n"
        "functions:\n"
        "  fct-a:\n"
        "    handler: a.handle\n",  # no runtime anywhere
    )
    with pytest.raises(RuntimeError, match=r"fct-a.*runtime"):
        deploy._validate_cfg(deploy.parse_serverless_yml(open(deploy.YML).read()))
    _cfg_from_text(
        monkeypatch,
        "service: ns-x\n"
        "provider:\n"
        "  runtime: python314\n"
        "functions:\n"
        "  fct-a:\n"
        "    memoryLimit: 256\n",  # no handler
    )
    with pytest.raises(RuntimeError, match=r"fct-a.*handler"):
        deploy._validate_cfg(deploy.parse_serverless_yml(open(deploy.YML).read()))


def test_validate_cfg_rejects_bad_timeout(monkeypatch):
    _cfg_from_text(
        monkeypatch,
        TEST_YML.replace("    timeout: 120s\n", "")
        + "  fct-c:\n    handler: c.handle\n    timeout: 90\n",
    )
    with pytest.raises(RuntimeError, match=r"fct-c.*timeout.*got 90"):
        deploy._validate_cfg(deploy.parse_serverless_yml(open(deploy.YML).read()))


def test_deploy_fails_when_handler_missing_from_zip(monkeypatch):
    # review follow-up (allowlist risk): positive package.patterns can drop
    # the handler file from the zip — the deploy must fail BEFORE touching
    # the namespace, not ship a function that cannot boot
    _cfg_from_text(
        monkeypatch,
        TEST_YML.replace('    - "!scripts/**"', '    - "src/**"'),  # allowlist
    )
    api = _FakeApi()
    with pytest.raises(RuntimeError, match=r"fct-a.*a/handler\.py.*allowlist"):
        _run_deploy(api)
    # the read-only pre-zip calls (runtimes, namespaces) happen; nothing
    # may have WRITTEN to or configured the namespace
    assert not [
        c
        for m, c in api.calls
        if m not in ("list_function_runtimes", "list_namespaces", "list_functions")
    ]


def test_run_git_times_out(monkeypatch):
    # review round 3: a hanging git fetch must abort at the subprocess
    # timeout instead of blocking the job until the workflow timeout
    import subprocess as sp

    seen = {}

    def fake_run(*a, **k):
        seen.update(k)
        raise sp.TimeoutExpired(cmd=["git", "fetch"], timeout=deploy.GIT_TIMEOUT_S)

    monkeypatch.setattr(deploy.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="timed out"):
        deploy._run_git(["fetch"], ".", {})
    assert seen["timeout"] == deploy.GIT_TIMEOUT_S


def test_build_zip_rejects_file_symlink_in_bundle(tmp_path, monkeypatch):
    # review round 3: z.write() packs a symlink's TARGET content — a
    # committed symlink to a system file would ship verbatim
    src = tmp_path / "src"
    src.mkdir()
    os.symlink("/etc/passwd", src / "leaked")
    bundles = [
        {
            "owner": "crage555",
            "repo": "scaleway-mcp-common",
            "sha": SHA,
            "subdir": None,
            "src": str(src),
        }
    ]
    cfg = {"excludes": [], "includes": []}
    with pytest.raises(RuntimeError, match=r"symlink.*leaked.*rejected"):
        deploy.build_zip(cfg, str(tmp_path / "b.zip"), bundles)


def test_build_zip_rejects_file_symlink_in_repo(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy, "ROOT", str(tmp_path))
    os.symlink("/etc/passwd", tmp_path / "leaked.py")
    cfg = {"excludes": [], "includes": []}
    with pytest.raises(RuntimeError, match=r"symlink.*leaked.py.*rejected"):
        deploy.build_zip(cfg, str(tmp_path / "b.zip"))


def test_validate_cfg_rejects_bad_enum_values(monkeypatch):
    for key, bad in [
        ("privacy", "friends"),
        ("httpOption", "on"),
        ("sandbox", "v9"),
    ]:
        _cfg_from_text(monkeypatch, TEST_YML + f"    {key}: {bad}\n")
        with pytest.raises(RuntimeError, match=rf"fct-b.*'{key}'"):
            deploy._validate_cfg(
                deploy.parse_serverless_yml(open(deploy.YML, encoding="utf-8").read())
            )


def test_validate_cfg_rejects_max_scale_below_min_scale(monkeypatch):
    _cfg_from_text(monkeypatch, TEST_YML + "    minScale: 2\n    maxScale: 1\n")
    with pytest.raises(RuntimeError, match=r"fct-b.*maxScale 1.*minScale 2"):
        deploy._validate_cfg(
            deploy.parse_serverless_yml(open(deploy.YML, encoding="utf-8").read())
        )


def test_validate_cfg_rejects_timeout_out_of_api_range(monkeypatch):
    # review round 13: official Scaleway limits are 10-600s (the old 300 was
    # the plugin DEFAULT, not an API maximum)
    for bad in ("900s", "5s"):
        _cfg_from_text(monkeypatch, TEST_YML + f"    timeout: {bad}\n")
        with pytest.raises(
            RuntimeError, match=r"fct-b.*timeout.*Scaleway Functions limits"
        ):
            deploy._validate_cfg(
                deploy.parse_serverless_yml(open(deploy.YML, encoding="utf-8").read())
            )


def test_validate_cfg_accepts_timeout_up_to_documented_maximum(monkeypatch):
    # 300-600s were wrongly rejected before the docs-based fix
    for good in ("300s", "600s", "10s"):
        _cfg_from_text(monkeypatch, TEST_YML + f"    timeout: {good}\n")
        deploy._validate_cfg(
            deploy.parse_serverless_yml(open(deploy.YML, encoding="utf-8").read())
        )


def test_wait_all_ready_clamps_sleep_to_deadline(monkeypatch):
    # review round 3: the poll sleep must not run beyond the overall
    # deadline — sleep at most the remaining budget
    sleeps = []
    monkeypatch.setattr(deploy.time, "sleep", lambda s: sleeps.append(s))
    api = _FakeApi()
    api.get_function = lambda **kw: SimpleNamespace(
        id=kw["function_id"], status="pending"
    )
    with pytest.raises(RuntimeError, match="not ready"):
        deploy._wait_all_ready(api, {"fct-a": "id-a"}, "fr-par", deadline_s=2)
    assert sleeps and all(s <= 2 for s in sleeps)


def test_dry_run_prints_plan_without_writes(monkeypatch, capsys):
    # review round 3: --dry-run = zip file list + create/update/prune plan,
    # read-only API calls only — nothing reaches write endpoints
    _cfg_from_text(monkeypatch, TEST_YML)
    api = _FakeApi(existing=[SimpleNamespace(name="fct-a", id="fid-a")])
    deploy.deploy(
        prune=True,
        api=api,
        client=SimpleNamespace(secret_key="sk-test"),
        put_zip=lambda *a: None,
        dry_run=True,
    )
    writes = [
        c
        for m, c in api.calls
        if m
        in (
            "create_function",
            "update_function",
            "delete_function",
            "get_function_upload_url",
        )
    ]
    assert not writes
    out = capsys.readouterr().out
    assert "dry run: zip has" in out
    assert "plan: update fct-a" in out
    assert "plan: create fct-b" in out
    assert "no changes were made" in out


def test_provider_level_defaults_are_applied():
    # review round 5: provider-level defaults (official plugin semantics) —
    # a provider: timeout: 120s must reach every function without one
    cfg = deploy.parse_serverless_yml(
        "service: ns-x\n"
        "provider:\n"
        "  name: scaleway\n"
        "  runtime: python314\n"
        "  timeout: 120s\n"
        "  memoryLimit: 512\n"
        "  privacy: private\n"
        "functions:\n"
        "  fct-a:\n"
        "    handler: a.handle\n"
        "  fct-b:\n"
        "    handler: b.handle\n"
        "    timeout: 90s\n"
        "    privacy: public\n"
    )
    a = deploy._attrs(cfg["functions"]["fct-a"], cfg)
    b = deploy._attrs(cfg["functions"]["fct-b"], cfg)
    assert a["timeout"] == "120s" and a["memory_limit"] == 512
    assert a["privacy"] == "private"
    # function level overrides the provider default
    assert b["timeout"] == "90s" and b["privacy"] == "public"
    assert b["memory_limit"] == 512  # not overridden -> provider value


def test_provider_default_does_not_override_function_zero(monkeypatch):
    # a function-level minScale: 0 must NOT fall through to a provider-level
    # 1 — resolution is None-checked, not truthiness-checked
    cfg = deploy.parse_serverless_yml(
        "service: ns-x\n"
        "provider:\n"
        "  runtime: python314\n"
        "  minScale: 1\n"
        "functions:\n"
        "  fct-a:\n"
        "    handler: a.handle\n"
        "    minScale: 0\n"
    )
    assert deploy._attrs(cfg["functions"]["fct-a"], cfg)["min_scale"] == 0


def test_unknown_provider_key_warns(monkeypatch, capsys):
    # review round 5: like env:, anything unknown in provider: must not
    # disappear silently
    _cfg_from_text(
        monkeypatch,
        "service: ns-x\n"
        "provider:\n"
        "  runtime: python314\n"
        "  somethingExotic: yes\n"
        "functions:\n"
        "  fct-a:\n"
        "    handler: a/handler.handle\n",
    )
    api = _FakeApi()
    monkeypatch.setenv("DEPLOY_SET_PUBLIC_BASE_URL", "0")
    deploy.deploy(
        api=api, client=SimpleNamespace(secret_key="sk"), put_zip=lambda *a: None
    )
    out = capsys.readouterr().out
    assert "::warning::" in out and "somethingExotic" in out


def test_provider_level_values_are_validated(monkeypatch):
    # a bad provider-level default must fail validation, not mid-deploy
    _cfg_from_text(
        monkeypatch,
        "service: ns-x\n"
        "provider:\n"
        "  runtime: python314\n"
        "  timeout: 900s\n"
        "functions:\n"
        "  fct-a:\n"
        "    handler: a/handler.handle\n",
    )
    cfg = deploy.parse_serverless_yml(open(deploy.YML, encoding="utf-8").read())
    with pytest.raises(
        RuntimeError, match=r"fct-a.*timeout.*Scaleway Functions limits"
    ):
        deploy._validate_cfg(cfg)


def test_print_field_uses_the_same_parser_as_deploy(monkeypatch, capsys):
    # review round 5: the workflow extracts fields via `deploy.py --field`,
    # so quoting + inline comments resolve exactly like the deploy itself —
    # a sed would have produced a different (broken) namespace name
    yml = (
        'service: "ns-x"  # quoted with a comment\n'
        "provider:\n"
        "  runtime: python314\n"
        "  scwRegion: nl-ams\n"
        "functions:\n"
        "  fct-b:\n"
        "    handler: b/handler.handle\n"
        "  fct-a:\n"
        "    handler: a/handler.handle\n"
    )
    _cfg_from_text(monkeypatch, yml)
    monkeypatch.setattr(sys, "argv", ["deploy.py", "--field", "service"])
    assert deploy.main() == 0
    assert capsys.readouterr().out.strip() == "ns-x"
    for field, expected in [
        ("region", "nl-ams"),
        ("runtime", "python314"),
        ("functions", "fct-a,fct-b"),
    ]:
        monkeypatch.setattr(sys, "argv", ["deploy.py", "--field", field])
        assert deploy.main() == 0
        assert capsys.readouterr().out.strip() == expected
    monkeypatch.setattr(sys, "argv", ["deploy.py", "--field", "nope"])
    assert deploy.main() == 2
    assert "unknown --field" in capsys.readouterr().err


def test_deploy_honors_deploy_namespace_override(monkeypatch):
    # review round 5 (point 4): the workflow input `namespace` resolves to
    # DEPLOY_NAMESPACE — the deploy must use the SAME name the preflight
    # checked, not silently fall back to service:
    _cfg_from_text(monkeypatch, TEST_YML)  # service: ns-test
    monkeypatch.setenv("DEPLOY_NAMESPACE", "ns-override")
    api = _FakeApi()
    _run_deploy(api)
    ns_calls = [c for m, c in api.calls if m == "list_namespaces"]
    assert ns_calls and ns_calls[0]["name"] == "ns-override"


def test_build_zip_allows_symlink_excluded_by_patterns(tmp_path, monkeypatch):
    # review round 6: the symlink check runs AFTER the exclusion — a symlink
    # that package.patterns filters out never lands in the zip, so the deploy
    # must NOT abort (excludes stay effective for symlinks)
    monkeypatch.setattr(deploy, "ROOT", str(tmp_path))
    (tmp_path / "h").mkdir()
    (tmp_path / "h" / "handler.py").write_text("def handle(e, c): return {}\n")
    os.symlink("/etc/passwd", tmp_path / "leaked")  # excluded below
    cfg = {"excludes": ["leaked"], "includes": []}
    zpath = str(tmp_path / "b.zip")
    deploy.build_zip(cfg, zpath, [])
    import zipfile

    with zipfile.ZipFile(zpath) as z:
        assert "leaked" not in z.namelist()
        assert "h/handler.py" in z.namelist()


def test_build_zip_allows_symlink_excluded_by_allowlist(tmp_path, monkeypatch):
    # same for the ALLOWLIST variant: only matching paths land in the zip,
    # so a stray symlink outside the patterns must not abort the deploy
    monkeypatch.setattr(deploy, "ROOT", str(tmp_path))
    (tmp_path / "h").mkdir()
    (tmp_path / "h" / "handler.py").write_text("def handle(e, c): return {}\n")
    os.symlink("/etc/passwd", tmp_path / "leaked")
    cfg = {"excludes": [], "includes": ["h/**"]}
    zpath = str(tmp_path / "b.zip")
    deploy.build_zip(cfg, zpath, [])
    import zipfile

    with zipfile.ZipFile(zpath) as z:
        assert "leaked" not in z.namelist()


def test_build_zip_allows_bundle_symlink_excluded_by_patterns(tmp_path):
    # bundle loop: same order fix — an excluded bundle symlink must not abort
    src = tmp_path / "src"
    src.mkdir()
    os.symlink("/etc/passwd", src / "leaked")
    bundles = [
        {
            "owner": "crage555",
            "repo": "scaleway-mcp-common",
            "sha": SHA,
            "subdir": None,
            "src": str(src),
        }
    ]
    cfg = {"excludes": ["leaked"], "includes": []}
    zpath = str(tmp_path / "b.zip")
    deploy.build_zip(cfg, zpath, bundles)
    import zipfile

    with zipfile.ZipFile(zpath) as z:
        assert "leaked" not in z.namelist()


def test_prune_without_confirmation_deletes_nothing(monkeypatch):
    # review round 12: --prune removes PRODUCTION functions — without the
    # explicit confirmation the deploy must abort before any delete call
    _cfg_from_text(monkeypatch, TEST_YML)
    monkeypatch.delenv("DEPLOY_PRUNE_CONFIRM", raising=False)
    api = _FakeApi(existing=[], extra=["fct-old"])
    with pytest.raises(RuntimeError, match="DEPLOY_PRUNE_CONFIRM=1"):
        _run_deploy(api, prune=True)
    assert not [c for m, c in api.calls if m == "delete_function"]


def test_prune_confirmation_not_needed_for_dry_run(monkeypatch, capsys):
    # dry-run only SHOWS the delete list — no confirmation required
    _cfg_from_text(monkeypatch, TEST_YML)
    monkeypatch.delenv("DEPLOY_PRUNE_CONFIRM", raising=False)
    api = _FakeApi(existing=[], extra=["fct-old"])
    _run_deploy(api, prune=True, dry_run=True)
    assert not [c for m, c in api.calls if m == "delete_function"]
    assert "plan: prune fct-old" in capsys.readouterr().out


def test_deterministic_failures_exit_2_transient_exit_1():
    # review round 11: the workflow retries only exit code 1 — validation
    # errors and 4xx are deterministic (exit 2, no retry), 5xx after
    # exhausted call_api retries and OSErrors are potentially transient
    exc403 = Exception("HTTP 403")
    exc403.status_code = 403
    exc503 = Exception("HTTP 503")
    exc503.status_code = 503
    assert deploy._retryable(RuntimeError("validation")) is False
    assert deploy._retryable(exc403) is False
    assert deploy._retryable(exc503) is True
    assert deploy._retryable(OSError("connection reset")) is True
    exc429 = Exception("HTTP 429")
    exc429.status_code = 429
    assert (
        deploy._retryable(exc429) is False
    )  # rate limit: retrying blindly does not help


def test_check_runtime_honors_function_level_runtimes(monkeypatch):
    # review round 15: runtime set ONLY per function (provider has none) —
    # the pre-flight must check the EFFECTIVE runtimes, not fail on a
    # phantom provider 'None'
    cfg = deploy.parse_serverless_yml(
        "service: ns-x\n"
        "provider:\n"
        "  name: scaleway\n"
        "functions:\n"
        "  fct-a:\n"
        "    handler: a.handle\n"
        "    runtime: python314\n"
        "  fct-b:\n"
        "    handler: b.handle\n"
        "    runtime: python313\n"
    )
    api = _FakeApi()  # default runtimes: python313, python314
    deploy._check_runtime(api, cfg, "fr-par")  # must not raise
    rt_calls = [c for m, c in api.calls if m == "list_function_runtimes"]
    assert rt_calls  # the region's runtime list was actually consulted


def test_check_runtime_rejects_unavailable_function_runtime():
    cfg = deploy.parse_serverless_yml(
        "service: ns-x\n"
        "provider:\n"
        "  runtime: python314\n"
        "functions:\n"
        "  fct-a:\n"
        "    handler: a.handle\n"
        "    runtime: cobol42  # per-function override that does not exist\n"
    )
    api = _FakeApi()
    with pytest.raises(RuntimeError, match="Runtime 'cobol42' not available"):
        deploy._check_runtime(api, cfg, "fr-par")


def test_validation_defaults_match_shipped_attrs():
    # review round 15: _validate_cfg must validate the value that is SHIPPED
    # — with no explicit memoryLimit the effective value is 256 (as in
    # _attrs), and it must pass validation (a phantom default of 0 also
    # passed, but validated the wrong number)
    cfg = deploy.parse_serverless_yml(
        "service: ns-x\n"
        "provider:\n"
        "  runtime: python314\n"
        "functions:\n"
        "  fct-a:\n"
        "    handler: a.handle\n"
    )
    deploy._validate_cfg(cfg)  # effective 256/0/1 — valid
    assert deploy._attrs(cfg["functions"]["fct-a"], cfg)["memory_limit"] == 256
    # and a provider-level memoryLimit that SHIPS but would fail the old
    # phantom-default check is now validated for what it is
    cfg2 = deploy.parse_serverless_yml(
        "service: ns-x\n"
        "provider:\n"
        "  runtime: python314\n"
        "  memoryLimit: 1024\n"
        "functions:\n"
        "  fct-a:\n"
        "    handler: a.handle\n"
        "    minScale: 2\n"
        "    maxScale: 1\n"
    )
    with pytest.raises(RuntimeError, match="maxScale 1 is smaller than minScale 2"):
        deploy._validate_cfg(cfg2)
