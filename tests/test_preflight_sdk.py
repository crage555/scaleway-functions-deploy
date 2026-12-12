"""Tests for scripts/preflight_sdk.py — SDK auth probe (validates SCW_ACCESS_KEY
via one cheap SDK call) + runtime check. Runs without the real SDK via fakes."""

import importlib.util
import os
import sys
import types

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _load():
    spec = importlib.util.spec_from_file_location(
        "preflight_sdk", os.path.join(_ROOT, "scripts", "preflight_sdk.py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _fake_sdk(monkeypatch, status=None, runtimes=("python313", "python314")):
    scw = types.ModuleType("scaleway")
    scw.Client = lambda **kw: None
    fn = types.ModuleType("scaleway.function")
    v1 = types.ModuleType("scaleway.function.v1beta1")

    class _API:
        def __init__(self, client):
            pass

        def list_function_runtimes(self, **kw):
            if status is not None:
                exc = Exception(f"HTTP {status}")
                exc.status_code = status
                raise exc
            return types.SimpleNamespace(
                runtimes=[types.SimpleNamespace(name=n) for n in runtimes]
            )

        def list_namespaces(self, **kw):
            if status is not None:
                exc = Exception(f"HTTP {status}")
                exc.status_code = status
                raise exc
            return types.SimpleNamespace(namespaces=[])

    v1.FunctionV1Beta1API = _API
    fn.v1beta1 = v1
    scw.function = fn
    monkeypatch.setitem(sys.modules, "scaleway", scw)
    monkeypatch.setitem(sys.modules, "scaleway.function", fn)
    monkeypatch.setitem(sys.modules, "scaleway.function.v1beta1", v1)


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


def test_happy_path(monkeypatch, capsys):
    monkeypatch.setenv("SCW_ACCESS_KEY", "k")
    monkeypatch.setenv("SCW_SECRET_KEY", "s")
    monkeypatch.setenv("SCW_DEFAULT_PROJECT_ID", "p")
    monkeypatch.setenv("NS_REGION", "fr-par")
    monkeypatch.setenv("NS_RUNTIME", "python314")
    _fake_sdk(monkeypatch)
    assert _load().main() == 0
    assert "Preflight OK" in capsys.readouterr().out
