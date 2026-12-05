"""A re-bootstrap keeps the device's recorded team.

Auto-detection reads the keychain, which can hold another team's identity:
re-bootstrapping a device registered under 88CBA74T8K signed WDA for
RU29P3YK2K and the build failed. With a registry entry and no --team-id, the
entry's team is used; --team-id still wins, and a new device still
auto-detects. Every step that touches the host is stubbed; the run stops at
signing, where the chosen team is captured.
"""
from __future__ import annotations

import pytest

from simdrive.wda import bootstrap, registry

UDID = "00000000-0000-4000-8000-0000000000BB"


class _Stop(Exception):
    pass


@pytest.fixture
def chosen(tmp_path, monkeypatch):
    monkeypatch.setenv("WDA_REGISTRY_DIR", str(tmp_path / "wda"))
    monkeypatch.setattr(bootstrap, "verify_host_tools", lambda: None)
    monkeypatch.setattr(bootstrap, "auto_detect_team_id", lambda: "RU29P3YK2K")
    monkeypatch.setattr(bootstrap, "verify_device_ready", lambda u: None)
    monkeypatch.setattr(bootstrap, "resolve_hardware_udid", lambda u: "HW-" + u)
    monkeypatch.setattr(bootstrap, "clone_wda", lambda u, rebuild=False: tmp_path / "wda-src")
    seen = []

    def stop_at_signing(identity, team_id):
        seen.append(team_id)
        raise _Stop()

    monkeypatch.setattr(bootstrap, "resolve_signing_identity", stop_at_signing)

    def run(**kwargs):
        with pytest.raises(_Stop):
            bootstrap.bootstrap_device(UDID, **kwargs)
        return seen[-1]

    return run


def test_registry_team_is_reused(chosen):
    registry.save(UDID, {"host": "[fd00::1]", "port": 8100, "team_id": "88CBA74T8K"})
    assert chosen() == "88CBA74T8K"


def test_explicit_team_id_wins(chosen):
    registry.save(UDID, {"host": "[fd00::1]", "port": 8100, "team_id": "88CBA74T8K"})
    assert chosen(team_id="ZZZZZZZZZZ") == "ZZZZZZZZZZ"


def test_a_new_device_still_auto_detects(chosen):
    assert chosen() == "RU29P3YK2K"


def test_an_entry_without_a_team_auto_detects(chosen):
    registry.save(UDID, {"host": "[fd00::1]", "port": 8100})
    assert chosen() == "RU29P3YK2K"
