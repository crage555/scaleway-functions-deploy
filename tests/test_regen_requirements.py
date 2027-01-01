"""Tests for scripts/regen_requirements.py (review round 16) — the lock
regenerator. Runs WITHOUT network: the PyPI fetch is faked."""

import os
import sys

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(_ROOT, "scripts"))
import regen_requirements as regen  # shared module under test


def _fake_fetch(calls):
    def fetch(name, version):
        calls.append((name, version))
        return {"PyYAML": ["a" * 64, "b" * 64], "ruff": ["c" * 64]}.get(name, [])

    return fetch


def test_parse_pins_ignores_comments_and_hashes():
    text = (
        "# header comment\n"
        "pytest==9.2.0 --hash=sha256:" + "0" * 64 + "\n"
        "\n"
        "ruff==0.17.8 --hash=sha256:" + "1" * 64 + "\n"
    )
    assert regen.parse_pins(text) == [("pytest", "9.2.0"), ("ruff", "0.17.8")]


def test_lock_lines_single_line_format():
    # one line per package, no continuations — the format Dependabot parses
    calls = []
    lines = regen.lock_lines(
        [("PyYAML", "6.0.5"), ("ruff", "0.17.8")], fetch=_fake_fetch(calls)
    )
    assert lines == [
        f"PyYAML==6.0.5 --hash=sha256:{'a' * 64} --hash=sha256:{'b' * 64}",
        f"ruff==0.17.8 --hash=sha256:{'c' * 64}",
    ]
    assert not any("\\" in ln for ln in lines)
    assert calls == [("PyYAML", "6.0.5"), ("ruff", "0.17.8")]


def test_lock_lines_fails_on_missing_digests():
    import pytest

    calls = []
    with pytest.raises(RuntimeError, match="no sha256 digests"):
        regen.lock_lines([("ghost", "1.0")], fetch=_fake_fetch(calls))


def test_check_detects_hash_divergence(capsys, monkeypatch, tmp_path):
    # a Dependabot-style bump that kept stale hashes must be REPORTED, not pass
    pin_file = tmp_path / "lock.txt"
    pin_file.write_text(f"PyYAML==6.0.5 --hash=sha256:{'a' * 64}\n")
    monkeypatch.setattr(sys, "argv", ["regen", "--check", str(pin_file)])
    monkeypatch.setattr(regen, "pypi_hashes", _fake_fetch([]))
    assert regen.main(sys.argv[1:]) == 1
    out = capsys.readouterr().out
    assert "diverge" in out and "regenerate the lock" in out
