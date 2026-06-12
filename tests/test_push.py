"""Tests for optional Pushover behavior in push_module.

Pushover is optional: with no config (or empty creds), push() and
PushBuilder.send() must be safe no-ops, and the worker must not start.
"""

import pathlib

import pytest
import yaml

import python_utils
import python_utils.config_module as cm
import python_utils.push_module as pm


class _FakeThread:
    """Stand-in for threading.Thread so initialize() starts no real OS thread."""

    def __init__(self, *a, **k):
        pass

    def start(self):
        pass

    def join(self, *a, **k):
        pass

    def is_alive(self):
        return False


@pytest.fixture(autouse=True)
def reset(monkeypatch):
    """Silence logging, neuter the worker thread, and capture stored messages."""
    monkeypatch.setattr(pm, "log", lambda *a, **k: None)
    monkeypatch.setattr(pm.threading, "Thread", _FakeThread)
    monkeypatch.setattr(pm, "_push_enabled", False)
    stored: list = []
    monkeypatch.setattr(pm, "_store_push_message",
                        lambda *a, **k: stored.append((a, k)))
    return stored


def _fake_creds(monkeypatch, token, user):
    monkeypatch.setattr(pm, "_pushover_creds", lambda: (token, user))


def _fake_config(monkeypatch, subsection):
    class _Cfg:
        def get_subsection(self, section, sub):
            return subsection
    monkeypatch.setattr(cm.Config, "get", classmethod(lambda cls: _Cfg()))


class TestCreds:
    def test_present(self, monkeypatch):
        _fake_config(monkeypatch, {"token": "tok", "user": "usr"})
        assert pm._pushover_creds() == ("tok", "usr")

    def test_missing_section(self, monkeypatch):
        _fake_config(monkeypatch, None)
        assert pm._pushover_creds() == (None, None)

    def test_empty_values(self, monkeypatch):
        _fake_config(monkeypatch, {"token": "", "user": ""})
        assert pm._pushover_creds() == (None, None)

    def test_partial_values(self, monkeypatch):
        _fake_config(monkeypatch, {"token": "tok", "user": ""})
        assert pm._pushover_creds() == (None, None)


class TestInitialize:
    def test_auto_enabled_with_creds(self, monkeypatch):
        _fake_creds(monkeypatch, "tok", "usr")
        pm.initialize(enable=None)
        assert pm._push_enabled is True

    def test_auto_disabled_without_creds(self, monkeypatch):
        _fake_creds(monkeypatch, None, None)
        pm.initialize(enable=None)
        assert pm._push_enabled is False

    def test_true_needs_creds(self, monkeypatch):
        _fake_creds(monkeypatch, None, None)
        pm.initialize(enable=True)
        assert pm._push_enabled is False

    def test_force_off_with_creds(self, monkeypatch):
        _fake_creds(monkeypatch, "tok", "usr")
        pm.initialize(enable=False)
        assert pm._push_enabled is False


class TestPushNoOp:
    def test_push_noop_when_disabled(self, reset, monkeypatch):
        _fake_creds(monkeypatch, "tok", "usr")
        pm._push_enabled = False
        pm.push("t", "m")
        assert reset == []

    def test_push_noop_when_unconfigured(self, reset, monkeypatch):
        _fake_creds(monkeypatch, None, None)
        pm._push_enabled = True
        pm.push("t", "m")
        assert reset == []

    def test_push_stores_when_enabled(self, reset, monkeypatch):
        _fake_creds(monkeypatch, "tok", "usr")
        pm._push_enabled = True
        pm.push("t", "m")
        assert len(reset) == 1

    def test_builder_noop_when_disabled(self, reset, monkeypatch):
        _fake_creds(monkeypatch, "tok", "usr")
        pm._push_enabled = False
        pm.PushBuilder("t", "m").send()
        assert reset == []

    def test_builder_noop_when_unconfigured(self, reset, monkeypatch):
        _fake_creds(monkeypatch, None, None)
        pm._push_enabled = True
        pm.PushBuilder("t", "m").send()
        assert reset == []

    def test_builder_sends_when_enabled(self, reset, monkeypatch):
        _fake_creds(monkeypatch, "tok", "usr")
        pm._push_enabled = True
        pm.PushBuilder("t", "m").send()
        assert len(reset) == 1


def test_required_keys_no_longer_mandates_pushover():
    """The library schema must not force consumers to own Pushover."""
    root = pathlib.Path(python_utils.__file__).resolve().parent.parent
    data = yaml.safe_load((root / "required_keys.yaml").read_text())
    assert "Pushover" not in data
