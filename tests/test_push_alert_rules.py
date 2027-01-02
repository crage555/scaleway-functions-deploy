"""Tests for scripts/push_alert_rules.py (issues #96 + #117) — the Cockpit
alert rule push. Runs WITHOUT network: the HTTP layer is faked via the
deploy.call_api seam.

Issue #117: the Cockpit rules API expects a ROOT-LEVEL rule group on the wire
(name/interval/rules), NOT the standard Prometheus groups: wrapper. Consumer
files stay in Prometheus form (one group per file); the push converts.
"""

import os
import sys

import pytest
import yaml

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
    """Records calls; answers with configurable status/readback content.

    GET shape (unknown against the real API — issue #117): 'root' echoes the
    POSTed root-level payload as stored; 'wrapper' returns a groups:-wrapped
    document including pre-existing extras. Both exercise the dual-shape
    readback parser."""

    def __init__(
        self, readback=None, fail_with=None, existing=None, fixed=None, get_shape="root"
    ):
        self.calls = []
        self._readback = readback
        self._fail_with = fail_with
        self._existing = existing
        self._fixed = fixed  # if set: GET always returns this, ignoring POSTs
        self._shape = get_shape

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
        if self._fixed is not None:
            return self._fixed
        if self._shape == "root":
            return self._readback  # server echoes the stored root-level group
        # wrapper shape: pushed group + pre-existing extras
        doc = yaml.safe_load(self._readback or RULES_YAML) or {}
        if isinstance(doc.get("groups"), list):
            groups = doc["groups"]
        else:
            groups = [doc]  # root-level posted payload
        for extra in self._existing or []:
            groups.append({"name": extra})
        return yaml.safe_dump({"groups": groups})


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


def test_push_converts_to_root_level_and_verifies_readback(monkeypatch, tmp_path):
    # issue #117: the WIRE payload is the ROOT-LEVEL group (no groups:
    # wrapper); the file on disk stays in standard Prometheus form
    path = _write_rules(tmp_path)
    on_disk = yaml.safe_load(open(path, encoding="utf-8").read())
    assert isinstance(on_disk["groups"], list), "file keeps the wrapper form"

    _env(monkeypatch, ALERT_RULES_METRICS=path)
    fake = _FakeHttp()
    monkeypatch.setattr(par, "_http", fake)
    assert par.main() == 0
    posts = [c for c in fake.calls if c["method"] == "POST"]
    gets = [c for c in fake.calls if c["method"] == "GET"]
    assert len(posts) == 1 and len(gets) == 1
    assert posts[0]["url"].endswith("/prometheus/config/v1/rules/consumer-x")
    assert posts[0]["token"] == "tok-dedicated"
    wire = yaml.safe_load(posts[0]["data"])
    assert "groups" not in wire, "wire payload must be root-level, not wrapped"
    assert wire["name"] == "http_errors"
    assert any(r["alert"] == "High5xxRate" for r in wire["rules"])


def test_readback_accepts_wrapper_shape(monkeypatch, tmp_path):
    # the live GET shape is unproven (issue #117): a groups:-wrapped readback
    # must verify fine too — the dual-shape parser prevents false drift
    _env(monkeypatch, ALERT_RULES_METRICS=_write_rules(tmp_path))
    fake = _FakeHttp(get_shape="wrapper")
    monkeypatch.setattr(par, "_http", fake)
    assert par.main() == 0


def test_push_uses_loki_url_for_logs_rules(monkeypatch, tmp_path):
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
    with pytest.raises(RuntimeError, match="groups"):
        par._validate_rules("not_a_rule_file: true\n", "x.yaml")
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


def test_validation_rejects_multiple_groups_per_file():
    # issue #117 design: ONE group per file — a second group is a clear
    # validation error, not a silent multi-group split (YAGNI)
    multi = """groups:
  - name: g1
    rules:
      - alert: A
        expr: up == 0
  - name: g2
    rules:
      - alert: B
        expr: down == 1
"""
    with pytest.raises(RuntimeError, match="one group per file"):
        par._validate_rules(multi, "x.yaml")


def test_400_reports_sanitized_body_before_bootstrap_hint(monkeypatch, tmp_path):
    # issue #117: a 400 used to be misdiagnosed as a missing alert manager —
    # the sanitized API body leads, the bootstrap checklist is only a hint
    import io
    import urllib.error

    _env(monkeypatch, ALERT_RULES_METRICS=_write_rules(tmp_path))
    http400 = urllib.error.HTTPError(
        "u", 400, "bad request", {}, io.BytesIO(b'{"error": "invalid rule group"}')
    )
    monkeypatch.setattr(par, "_http", _FakeHttp(fail_with=http400))
    monkeypatch.setattr(deploy, "RETRY_BACKOFF_S", 0)
    with pytest.raises(
        RuntimeError, match=r"payload rejected by the API.*invalid rule group"
    ) as excinfo:
        par.main()
    # exception chain preserved (from e, not from None)
    assert excinfo.value.__cause__ is http400
    # the hint must not replace the body diagnosis but follow it
    assert "Alert Manager is ENABLED" in str(excinfo.value)


def test_403_keeps_the_token_diagnosis(monkeypatch, tmp_path):
    import urllib.error

    _env(monkeypatch, ALERT_RULES_METRICS=_write_rules(tmp_path))
    http403 = urllib.error.HTTPError("u", 403, "forbidden", {}, None)
    monkeypatch.setattr(par, "_http", _FakeHttp(fail_with=http403))
    monkeypatch.setattr(deploy, "RETRY_BACKOFF_S", 0)
    with pytest.raises(RuntimeError, match="ObservabilityFullAccess"):
        par.main()


def test_prune_off_warns_about_drift(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, ALERT_RULES_METRICS=_write_rules(tmp_path))
    fake = _FakeHttp(existing=["stale-group"], get_shape="wrapper")
    monkeypatch.setattr(par, "_http", fake)
    assert par.main() == 0  # drift is a WARNING, not a failure
    out = capsys.readouterr().out
    assert "stale-group" in out and "::warning::" in out
    assert not [c for c in fake.calls if c["method"] == "DELETE"]


def test_prune_on_deletes_undeclared_groups(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, ALERT_RULES_METRICS=_write_rules(tmp_path), ALERT_RULES_PRUNE="1")
    fake = _FakeHttp(existing=["stale-group"], get_shape="wrapper")
    monkeypatch.setattr(par, "_http", fake)
    assert par.main() == 0
    deletes = [c for c in fake.calls if c["method"] == "DELETE"]
    assert deletes and deletes[0]["url"].endswith("/rules/consumer-x/stale-group")


def test_prune_against_root_level_readback_shape(monkeypatch, tmp_path, capsys):
    # dual-shape: with the root-level GET shape the declared group is found
    # and nothing false-positive warns
    _env(monkeypatch, ALERT_RULES_METRICS=_write_rules(tmp_path), ALERT_RULES_PRUNE="1")
    fake = _FakeHttp(get_shape="root")
    monkeypatch.setattr(par, "_http", fake)
    assert par.main() == 0
    assert not [c for c in fake.calls if c["method"] == "DELETE"]


def test_vanished_group_in_readback_is_an_error(monkeypatch, tmp_path):
    # pushed but the readback does not contain the group -> drift ERROR
    _env(monkeypatch, ALERT_RULES_METRICS=_write_rules(tmp_path))
    empty_readback = _FakeHttp(fixed="groups: []\n")
    monkeypatch.setattr(par, "_http", empty_readback)
    with pytest.raises(RuntimeError, match=r"drift.*not readable back"):
        par.main()


def test_readback_groups_parses_both_shapes():
    assert par._readback_groups(
        yaml.dump({"groups": [{"name": "a"}]}), "consumer-x"
    ) == {"a"}
    assert par._readback_groups(
        yaml.dump({"name": "b", "rules": []}), "consumer-x"
    ) == {"b"}
    assert par._readback_groups("", "consumer-x") == set()
    assert par._readback_groups(yaml.dump({"unrelated": 1}), "consumer-x") == set()


def test_readback_groups_parses_live_namespace_keyed_shape():
    # issue #117 follow-up: the live-proven form — rules keyed by namespace
    # (curl evidence: 'scaleway-observability-mcp:' -> list of groups) —
    # plus the bare JSON list as a last fallback
    ns_keyed = yaml.dump({"consumer-x": [{"name": "http_errors", "rules": []}]})
    assert par._readback_groups(ns_keyed, "consumer-x") == {"http_errors"}
    assert par._readback_groups(
        yaml.dump([{"name": "c", "rules": []}]), "consumer-x"
    ) == {"c"}
    # a DIFFERENT namespace's key must not be read as our groups
    assert par._readback_groups(ns_keyed, "other-namespace") == set()


def test_shipped_example_rule_files_validate():
    # the ready-to-copy examples must always pass the real validator —
    # otherwise consumers copy a broken starting point
    for path, expected in (
        ("alerts/rules.metrics.example.yaml", {"app_alerts"}),
        ("alerts/rules.logs.example.yaml", {"log_errors"}),
    ):
        full = os.path.join(_ROOT, path)
        names = par._validate_rules(open(full, encoding="utf-8").read(), path)
        assert set(names) == expected, f"{path}: group names drifted"


def test_end_to_end_against_live_namespace_keyed_readback(monkeypatch, tmp_path):
    # exact scenario of the failed live deploy: the push succeeded (202),
    # but the readback came back NAMESPACE-KEYED — the old dual-shape parser
    # read it as "no groups" and failed with a false drift error. With the
    # namespace-keyed form recognized, push -> readback -> main() == 0
    _env(monkeypatch, ALERT_RULES_METRICS=_write_rules(tmp_path))
    fake = _FakeHttp(
        fixed=yaml.dump(
            {
                "consumer-x": [
                    {
                        "name": "http_errors",
                        "rules": [{"alert": "High5xxRate", "expr": "up == 0"}],
                    }
                ]
            }
        )
    )
    monkeypatch.setattr(par, "_http", fake)
    assert par.main() == 0
    assert [c for c in fake.calls if c["method"] == "POST"]
    assert [c for c in fake.calls if c["method"] == "GET"]
