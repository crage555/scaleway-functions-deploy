"""Tests for scripts/preflight_sdk.py — SDK auth probe (validates SCW_ACCESS_KEY
via one cheap SDK call) + runtime check. Runs without the real SDK via fakes."""

import importlib.util
import os
import sys
import types

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(_ROOT, "scripts"))
import deploy  # shared module (redaction, retry, timeout patch)


def _load():
    spec = importlib.util.spec_from_file_location(
        "preflight_sdk", os.path.join(_ROOT, "scripts", "preflight_sdk.py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _fake_sdk(
    monkeypatch,
    status=None,
    runtimes=("python313", "python314"),
    functions=("fct-a",),
    write_status=None,
    page_size=100,
):
    """Fake SDK modules. list_functions paginates the fake functions with
    `page_size` so the preflight's pagination can be exercised."""
    monkeypatch.setattr(deploy, "RETRY_BACKOFF_S", 0)  # retry tests run instantly
    pages_out = []
    scw = types.ModuleType("scaleway")
    scw.Client = lambda **kw: None
    fn = types.ModuleType("scaleway.function")
    v1 = types.ModuleType("scaleway.function.v1beta1")

    class _API:
        def __init__(self, client):
            pass

        def _maybe_raise(self, code):
            if code is not None:
                exc = Exception(f"HTTP {code}")
                exc.status_code = code
                raise exc

        def list_function_runtimes(self, **kw):
            self._maybe_raise(status)
            return types.SimpleNamespace(
                runtimes=[types.SimpleNamespace(name=n) for n in runtimes]
            )

        def list_namespaces(self, **kw):
            self._maybe_raise(status)
            return types.SimpleNamespace(
                namespaces=[types.SimpleNamespace(id="ns-1", name="ns-test")]
            )

        def list_functions(self, **kw):
            self._maybe_raise(status)
            page = kw.get("page", 1)
            pages_out.append(page)
            start = (page - 1) * page_size
            chunk = [
                types.SimpleNamespace(id=f"id-{n}", name=n)
                for n in functions[start : start + page_size]
            ]
            return types.SimpleNamespace(functions=chunk)

        def update_function(self, **kw):
            self._maybe_raise(write_status)
            return types.SimpleNamespace(id=kw["function_id"])

    v1.FunctionV1Beta1API = _API
    fn.v1beta1 = v1
    scw.function = fn
    monkeypatch.setitem(sys.modules, "scaleway", scw)
    monkeypatch.setitem(sys.modules, "scaleway.function", fn)
    monkeypatch.setitem(sys.modules, "scaleway.function.v1beta1", v1)
    return pages_out  # requested list_functions pages (for pagination tests)


def test_missing_env_fails_fast_without_sdk(monkeypatch):
    for v in ("SCW_ACCESS_KEY", "SCW_SECRET_KEY", "SCW_DEFAULT_PROJECT_ID"):
        monkeypatch.delenv(v, raising=False)
    assert _load().main() == 1


def test_401_gives_actionable_iam_error(monkeypatch, capsys):
    monkeypatch.setenv("SCW_ACCESS_KEY", "bad")
    monkeypatch.setenv("SCW_SECRET_KEY", "bad")
    monkeypatch.setenv("SCW_DEFAULT_PROJECT_ID", "p")
    monkeypatch.setenv("NS_REGION", "fr-par")
    _fake_sdk(monkeypatch, status=401)
    assert _load().main() == 1
    assert "IAM application" in capsys.readouterr().out


def test_unknown_runtime_fails(monkeypatch, capsys):
    monkeypatch.setenv("SCW_ACCESS_KEY", "k")
    monkeypatch.setenv("SCW_SECRET_KEY", "s")
    monkeypatch.setenv("SCW_DEFAULT_PROJECT_ID", "p")
    monkeypatch.setenv("NS_REGION", "fr-par")
    monkeypatch.setenv("NS_RUNTIME", "python999")
    _fake_sdk(monkeypatch, runtimes=("python313", "python314"))
    assert _load().main() == 1
    assert "python999" in capsys.readouterr().out


def _env(monkeypatch, runtime="python314"):
    monkeypatch.setenv("SCW_ACCESS_KEY", "k")
    monkeypatch.setenv("SCW_SECRET_KEY", "s")
    monkeypatch.setenv("SCW_DEFAULT_PROJECT_ID", "p")
    monkeypatch.setenv("NS_REGION", "fr-par")
    monkeypatch.setenv("NS_RUNTIME", runtime)
    monkeypatch.setenv("NS_NAME", "ns-test")


def test_happy_path(monkeypatch, capsys):
    _env(monkeypatch)
    _fake_sdk(monkeypatch)
    assert _load().main() == 0
    out = capsys.readouterr().out
    assert "Preflight OK" in out and "write probe OK" in out


def test_write_probe_403_fails_fast_with_actionable_message(monkeypatch, capsys):
    # issue #45: read-only permission set passes reads but must fail HERE,
    # not later at update_function mid-deploy
    _env(monkeypatch)
    _fake_sdk(monkeypatch, write_status=403)
    assert _load().main() == 1
    out = capsys.readouterr().out
    assert "::error::" in out and "write permission missing" in out
    assert "ns-test" in out


def test_write_probe_empty_namespace_warns_but_passes(monkeypatch, capsys):
    _env(monkeypatch)
    _fake_sdk(monkeypatch, functions=())
    assert _load().main() == 0
    out = capsys.readouterr().out
    assert "not probed" in out and "Preflight OK" in out


def test_write_probe_other_error_fails(monkeypatch, capsys):
    _env(monkeypatch)
    _fake_sdk(monkeypatch, write_status=500)
    assert _load().main() == 1
    assert "write probe failed" in capsys.readouterr().out


def test_preflight_redact_strips_uuids_by_default(monkeypatch):
    # issue #74: SDK preflight error output must not leak resource UUIDs
    mod = _load()
    monkeypatch.delenv("DEPLOY_LOG_DETAILS", raising=False)
    msg = "unknown resource 11111111-2222-3333-4444-555555555555"
    assert mod._redact(msg) == "unknown resource <uuid>"
    monkeypatch.setenv("DEPLOY_LOG_DETAILS", "1")
    assert mod._redact(msg) == msg


def test_import_does_not_set_process_wide_socket_timeout():
    # review issue 3: the module must no longer change the socket default for
    # the WHOLE process at import time (side effect for unrelated sockets,
    # and a socket default bounds connects, not hanging reads)
    import socket

    before = socket.getdefaulttimeout()
    _load()
    assert socket.getdefaulttimeout() == before


def test_main_applies_deploy_requests_timeout_patch(monkeypatch, capsys):
    # same mechanism and time limits as deploy.py: the (connect, read)
    # requests patch must be applied at call time inside main()
    _env(monkeypatch)
    _fake_sdk(monkeypatch)
    sys.path.insert(0, os.path.join(_ROOT, "scripts"))
    import deploy

    calls = []
    monkeypatch.setattr(deploy, "_patch_requests_timeout", lambda: calls.append(1))
    assert _load().main() == 0
    assert calls, "main() must apply deploy._patch_requests_timeout()"
    assert "Preflight OK" in capsys.readouterr().out


def test_write_probe_targets_deterministic_function(monkeypatch, capsys):
    # review issue 4: the write probe must not hit "whatever the list returns
    # first" — the target is the lexicographic minimum and is NAMED in the log,
    # so every run probes the same function reproducibly
    _env(monkeypatch)
    _fake_sdk(monkeypatch, functions=("fct-z", "fct-a", "fct-m"))
    assert _load().main() == 0
    out = capsys.readouterr().out
    assert "write probe OK on 'fct-a'" in out
    assert "'fct-z'" not in out and "'fct-m'" not in out


def test_missing_namespace_fails_hard(monkeypatch, capsys):
    # review round 4: a namespace that is not visible fails the deploy one
    # step later anyway — the preflight must ERROR, not warn and pass
    monkeypatch.setenv("SCW_ACCESS_KEY", "k")
    monkeypatch.setenv("SCW_SECRET_KEY", "s")
    monkeypatch.setenv("SCW_DEFAULT_PROJECT_ID", "p")
    monkeypatch.setenv("NS_REGION", "fr-par")
    monkeypatch.setenv("NS_NAME", "ns-does-not-exist")
    _fake_sdk(monkeypatch, functions=("fct-a",))
    assert _load().main() == 1
    out = capsys.readouterr().out
    assert "::error::" in out and "ns-does-not-exist" in out


def test_write_probe_pages_all_functions(monkeypatch, capsys):
    # review round 4: with more functions than one page the probe must pick
    # the minimum over the WHOLE namespace, not over the first page
    _env(monkeypatch)
    fns = ("fct-z", "fct-y", "fct-a")
    pages = _fake_sdk(monkeypatch, functions=fns, page_size=2)
    assert _load().main() == 0
    out = capsys.readouterr().out
    # 3 functions with page_size=2 -> pages 1, 2, 3 (3 = empty terminator)
    assert pages == [1, 2, 3]
    # fct-a sits on page 2 — a first-page-only probe would have hit fct-y
    assert "write probe OK on 'fct-a'" in out


def test_transient_5xx_is_retried(monkeypatch, capsys):
    # review round 5 (point 3): one transient 5xx on a read call must not
    # fail the preflight — call_api retries it like the deploy would
    _env(monkeypatch)
    _fake_sdk(monkeypatch)
    api_cls = sys.modules["scaleway.function.v1beta1"].FunctionV1Beta1API
    calls = {"n": 0}

    def list_namespaces(self, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            exc = Exception("HTTP 503")
            exc.status_code = 503
            raise exc
        return types.SimpleNamespace(
            namespaces=[types.SimpleNamespace(id="ns-1", name="ns-test")]
        )

    api_cls.list_namespaces = list_namespaces
    assert _load().main() == 0
    out = capsys.readouterr().out
    assert "retry 1/3" in out  # call_api retried the transient 503
    assert "Preflight OK" in out


def test_ns_name_unset_falls_back_to_service_from_yml(monkeypatch, capsys, tmp_path):
    # review round 5 (point 4): unset NS_NAME must not fail the preflight —
    # fall back to the same source the deploy uses (service:)
    _env(monkeypatch)
    monkeypatch.delenv("NS_NAME")
    _fake_sdk(monkeypatch)
    yml = tmp_path / "serverless.yml"
    yml.write_text("service: ns-test\nprovider:\n  runtime: python314\n")
    monkeypatch.setattr(deploy, "YML", str(yml))
    assert _load().main() == 0
    out = capsys.readouterr().out
    assert "using service: 'ns-test'" in out
    assert "write probe OK on 'fct-a'" in out  # probe ran against the right ns


def test_ns_name_unset_without_yml_fails_clearly(monkeypatch, capsys, tmp_path):
    _env(monkeypatch)
    monkeypatch.delenv("NS_NAME")
    _fake_sdk(monkeypatch)
    monkeypatch.setattr(deploy, "YML", str(tmp_path / "does-not-exist.yml"))
    assert _load().main() == 1
    out = capsys.readouterr().out
    assert "::error::" in out and "no namespace to check" in out


def test_empty_ns_runtime_skips_check_not_error(monkeypatch, capsys):
    # review round 15: no provider runtime (function-level only) — the
    # preflight must not fail on a phantom '' runtime; the deploy validates
    # the per-function runtimes itself
    _env(monkeypatch)
    monkeypatch.setenv("NS_NAME", "ns-test")
    monkeypatch.setenv("NS_RUNTIME", "")
    _fake_sdk(monkeypatch)
    assert _load().main() == 0
    out = capsys.readouterr().out
    assert "function-level runtimes are validated by the deploy" in out
