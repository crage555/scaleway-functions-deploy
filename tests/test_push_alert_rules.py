"""Tests for scripts/push_alert_rules.py (issue #96 Phase 1) — the Cockpit
alert rule push. Runs WITHOUT network: the HTTP layer is faked via the
deploy.call_api seam."""

import os
import sys

import pytest

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(_ROOT, "scripts"))
import deploy
import push_alert_rules as par

RULES_YAML = """groups:
  - name: http_errors
    rules:
      - alert: High5xxRate
        expr: sum(rate(http_requests_total{code=~"5.."}[5m])) > 0.05
        for: 5m
        labels:
          severity: critical
        annotations:
          summary: elevated 5xx rate
"""


class _FakeHttp:
    """Records calls; answers with configurable status/readback content."""

    def __init__(self, readback=None, fail_with=None, existing=None, fixed=None):
        self.calls = []
        self._readback = readback
        self._fail_with = fail_with
        self._existing = existing
        self._fixed = fixed  # if set: GET always returns this, ignoring POSTs

    def __call__(self, method, url, token, data=None, timeout=30):
        self.calls.append({"method": method, "url": url, "token": token, "data": data})
        if self._fail_with is not None:
            raise self._fail_with
        if method == "POST":
            self._readback = (data or b"").decode("utf-8", "replace")
            return ""
        if method == "DELETE":
            self._existing = sorted(set(self._existing) - {url.rsplit("/", 1)[-1]})
            return ""
        # GET: namespace groups = pushed groups + pre-existing extras
        import yaml

        if self._fixed is not None:
            return self._fixed
        doc = yaml.safe_load(self._readback or RULES_YAML) or {}
        names = {str((g or {}).get("name")) for g in doc.get("groups") or []}
        for extra in self._existing or []:
            doc.setdefault("groups", []).append({"name": extra})
            names.add(extra)
        return yaml.safe_dump(doc)


def _env(monkeypatch, **kw):
    base = {
        "ALERT_RULES_METRICS": "",
        "ALERT_RULES_LOGS": "",
        "ALERT_RULES_NAMESPACE": "consumer-x",
        "ALERT_RULES_PRUNE": "",
        "COCKPIT_TOKEN": "tok-dedicated",
        "COCKPIT_METRICS_URL": "https://ds.metrics.cockpit.fr-par.scw.cloud",
        "COCKPIT_LOGS_URL": "https://ds.logs.cockpit.fr-par.scw.cloud",
    }
    base.update(kw)
    for k, v in base.items():
        if v is None:
            monkeypatch.delenv(k, raising=False)
        else:
            monkeypatch.setenv(k, v)


def _write_rules(tmp_path, text=RULES_YAML):
    p = tmp_path / "rules.metrics.yaml"
    p.write_text(text)
    return str(p)


def test_no_paths_configured_is_a_noop(monkeypatch, capsys):
    _env(monkeypatch)
    assert par.main() == 0
    assert "nothing to push" in capsys.readouterr().out


def test_push_metrics_rules_and_verify_readback(monkeypatch, tmp_path):
    _env(monkeypatch, ALERT_RULES_METRICS=_write_rules(tmp_path))
    fake = _FakeHttp()
    monkeypatch.setattr(par, "_http", fake)
    assert par.main() == 0
    posts = [c for c in fake.calls if c["method"] == "POST"]
    gets = [c for c in fake.calls if c["method"] == "GET"]
    assert len(posts) == 1 and len(gets) == 1
    assert posts[0]["url"].endswith("/prometheus/config/v1/rules/consumer-x")
    assert b"High5xxRate" in posts[0]["data"]
    assert posts[0]["token"] == "tok-dedicated"


def test_push_uses_lok_url_for_logs_rules(monkeypatch, tmp_path):
    _env(monkeypatch, ALERT_RULES_LOGS=_write_rules(tmp_path))
    fake = _FakeHttp()
    monkeypatch.setattr(par, "_http", fake)
    assert par.main() == 0
    posts = [c for c in fake.calls if c["method"] == "POST"]
    assert posts[0]["url"].endswith("/loki/api/v1/rules/consumer-x")


def test_token_falls_back_to_scw_secret_key(monkeypatch, tmp_path):
    # shared-key consumers: COCKPIT_TOKEN unset -> SCW_SECRET_KEY is used
    _env(monkeypatch, ALERT_RULES_METRICS=_write_rules(tmp_path), COCKPIT_TOKEN=None)
    monkeypatch.setenv("SCW_SECRET_KEY", "sk-shared")
    fake = _FakeHttp()
    monkeypatch.setattr(par, "_http", fake)
    assert par.main() == 0
    assert fake.calls[0]["token"] == "sk-shared"


def test_missing_token_is_a_clear_error(monkeypatch, tmp_path):
    _env(monkeypatch, ALERT_RULES_METRICS=_write_rules(tmp_path), COCKPIT_TOKEN=None)
    monkeypatch.delenv("SCW_SECRET_KEY", raising=False)
    with pytest.raises(RuntimeError, match="COCKPIT_TOKEN"):
        par.main()


def test_missing_datasource_url_is_a_clear_error(monkeypatch, tmp_path):
    _env(
        monkeypatch,
        ALERT_RULES_METRICS=_write_rules(tmp_path),
        COCKPIT_METRICS_URL=None,
    )
    with pytest.raises(RuntimeError, match="COCKPIT_METRICS_URL"):
        par.main()


def test_validation_rejects_malformed_rules(tmp_path):
    bad = "not_a_rule_file: true\n"
    with pytest.raises(RuntimeError, match="groups"):
        par._validate_rules(bad, "x.yaml")
    no_alert = """groups:
  - name: g
    rules:
      - expr: up == 0
"""
    with pytest.raises(RuntimeError, match="'alert' and 'expr'"):
        par._validate_rules(no_alert, "x.yaml")
    bad_severity = """groups:
  - name: g
    rules:
      - alert: A
        expr: up == 0
        labels:
          severity: info
"""
    with pytest.raises(RuntimeError, match=r"warning.*critical"):
        par._validate_rules(bad_severity, "x.yaml")


def test_4xx_is_translated_to_bootstrap_error(monkeypatch, tmp_path):
    import urllib.error

    _env(monkeypatch, ALERT_RULES_METRICS=_write_rules(tmp_path))
    http404 = urllib.error.HTTPError("u", 404, "not found", {}, None)
    monkeypatch.setattr(par, "_http", _FakeHttp(fail_with=http404))
    monkeypatch.setattr(deploy, "RETRY_BACKOFF_S", 0)
    with pytest.raises(RuntimeError, match="Alert Manager is ENABLED"):
        par.main()


def test_prune_off_warns_about_drift(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, ALERT_RULES_METRICS=_write_rules(tmp_path))
    fake = _FakeHttp(existing=["stale-group"])
    monkeypatch.setattr(par, "_http", fake)
    assert par.main() == 0  # drift is a WARNING, not a failure
    out = capsys.readouterr().out
    assert "stale-group" in out and "::warning::" in out
    assert not [c for c in fake.calls if c["method"] == "DELETE"]


def test_prune_on_deletes_undeclared_groups(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, ALERT_RULES_METRICS=_write_rules(tmp_path), ALERT_RULES_PRUNE="1")
    fake = _FakeHttp(existing=["stale-group"])
    monkeypatch.setattr(par, "_http", fake)
    assert par.main() == 0
    deletes = [c for c in fake.calls if c["method"] == "DELETE"]
    assert deletes and deletes[0]["url"].endswith("/rules/consumer-x/stale-group")


def test_vanished_group_in_readback_is_an_error(monkeypatch, tmp_path):
    # pushed but the readback does not contain the group -> drift ERROR
    _env(monkeypatch, ALERT_RULES_METRICS=_write_rules(tmp_path))
    empty_readback = _FakeHttp(fixed="groups: []\n")
    monkeypatch.setattr(par, "_http", empty_readback)
    with pytest.raises(RuntimeError, match=r"drift.*not readable back"):
        par.main()


def test_shipped_example_rule_files_validate():
    # the ready-to-copy examples must always pass the real validator —
    # otherwise consumers copy a broken starting point
    for path, expected in (
        ("alerts/rules.metrics.example.yaml", {"http_errors", "resource_pressure"}),
        ("alerts/rules.logs.example.yaml", {"log_errors"}),
    ):
        full = os.path.join(_ROOT, path)
        names = par._validate_rules(open(full, encoding="utf-8").read(), path)
        assert set(names) == expected, f"{path}: group names drifted"
