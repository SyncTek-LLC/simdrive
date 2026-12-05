"""A device's CoreDevice tunnel address changes when it reconnects.

The registry kept the old one, so every WDA call failed with "No route to
host" until someone edited ~/.simdrive/wda/<udid>.json by hand. Before giving
up, the client re-reads the address from devicectl, switches to it when it
changed, records it in the registry, and tries once more.

All network is httpx.MockTransport; devicectl is monkeypatched.
"""
from __future__ import annotations

import importlib

import pytest

OLD = "[fdc6:9b5:4635::1]"
NEW_IP = "fd0f:2e99:3cec::1"
NEW = "[fd0f:2e99:3cec::1]"
UDID = "00000000-0000-4000-8000-0000000000AA"


def _mods():
    # Looked up at run time, not at collection: other tests reload these
    # modules, and an httpx error class from an older module object is not
    # caught by the client's `except httpx.TransportError`.
    client_mod = importlib.import_module("simdrive.wda.client")
    return (client_mod, client_mod.httpx, importlib.import_module("simdrive.wda.bootstrap"),
            importlib.import_module("simdrive.wda.registry"),
            importlib.import_module("simdrive.errors").SimdriveError)


@pytest.fixture
def env(tmp_path, monkeypatch):
    client_mod, httpx, bootstrap, registry, _ = _mods()
    monkeypatch.setenv("WDA_REGISTRY_DIR", str(tmp_path / "wda"))
    monkeypatch.setattr(client_mod.time, "sleep", lambda s: None)
    registry.save(UDID, {"host": OLD, "ip": OLD, "port": 8100, "team_id": "88CBA74T8K"})
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == NEW_IP:
            return httpx.Response(200, json={"value": {"ready": True}})
        raise httpx.ConnectError("[Errno 65] No route to host")

    def make(udid=UDID, attempts=2):
        c = client_mod.WdaClient(OLD, 8100, max_transport_attempts=attempts)
        c._udid = udid
        c._replace_transport(httpx.MockTransport(handler))
        return c

    return make, calls


def test_a_moved_tunnel_is_found_and_used(env, monkeypatch):
    client_mod, httpx, bootstrap, registry, SimdriveError = _mods()
    make, calls = env
    asked = []
    monkeypatch.setattr(bootstrap, "_resolve_tunnel_ip", lambda u: asked.append(u) or NEW_IP)
    c = make()
    c.status()
    assert asked == [UDID]
    assert c._host == NEW and calls[-1] == NEW_IP
    saved = registry.load(UDID)
    assert saved["host"] == NEW and saved["ip"] == NEW
    assert saved["team_id"] == "88CBA74T8K", "the rest of the entry is kept"


def test_an_unchanged_tunnel_still_gives_up(env, monkeypatch):
    client_mod, httpx, bootstrap, registry, SimdriveError = _mods()
    make, calls = env
    monkeypatch.setattr(bootstrap, "_resolve_tunnel_ip", lambda u: "fdc6:9b5:4635::1")
    c = make()
    with pytest.raises(SimdriveError) as exc:
        c.status()
    assert exc.value.code == "wda_recovery_exhausted"
    assert registry.load(UDID)["host"] == OLD


def test_no_devicectl_answer_gives_up(env, monkeypatch):
    client_mod, httpx, bootstrap, registry, SimdriveError = _mods()
    make, calls = env
    monkeypatch.setattr(bootstrap, "_resolve_tunnel_ip", lambda u: None)
    with pytest.raises(SimdriveError) as exc:
        make().status()
    assert exc.value.code == "wda_recovery_exhausted"


def test_without_a_udid_devicectl_is_not_asked(env, monkeypatch):
    client_mod, httpx, bootstrap, registry, SimdriveError = _mods()
    make, calls = env
    asked = []
    monkeypatch.setattr(bootstrap, "_resolve_tunnel_ip", lambda u: asked.append(u) or NEW_IP)
    with pytest.raises(SimdriveError):
        make(udid=None).status()
    assert asked == []


def test_the_refresh_happens_once_per_call(env, monkeypatch):
    client_mod, httpx, bootstrap, registry, SimdriveError = _mods()
    make, calls = env
    seq = iter([NEW_IP, "fd99::1"])
    monkeypatch.setattr(bootstrap, "_resolve_tunnel_ip", lambda u: next(seq))
    c = make()

    def always_fail(request):
        calls.append(request.url.host)
        raise httpx.ConnectError("No route to host")

    c._replace_transport(httpx.MockTransport(always_fail))
    with pytest.raises(SimdriveError) as exc:
        c.status()
    assert exc.value.code == "wda_recovery_exhausted"
    assert calls.count(NEW_IP) == 1, calls
