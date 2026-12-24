"""/frank/provision and refresh verify a profile's tool lists before its gateway runs.

Container start already parks a profile whose lists cannot be applied (profile_policy.main);
provisioning and refresh start or keep a gateway, so they run the same verification first.
"""
import json

import hermes_yaml as yaml
import pytest
from fastapi.testclient import TestClient

SECRET = "s" * 64


@pytest.fixture
def frank(monkeypatch, tmp_path):
    monkeypatch.setenv("FRANK_PROVISION_SECRET", SECRET)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from frank_control import app as app_mod
    started, stopped = [], []
    monkeypatch.setattr(app_mod, "_start_gateway", started.append)
    monkeypatch.setattr(app_mod, "_stop_gateway", lambda name: stopped.append(name) or True)

    async def no_wait(ports):
        return None
    monkeypatch.setattr(app_mod, "_wait_until_listening", no_wait)
    return TestClient(app_mod.app), started, stopped, tmp_path


def _provision(client, **extra):
    return client.post("/frank/provision", headers={"Authorization": f"Bearer {SECRET}"}, json={
        "campaign_id": "c1", "campaign_slug": "camp-a", "mcp_url": "https://app.example.invalid/api/mcp",
        "mcp_api_key": "k", **extra})


def _parked(home, name):
    return (home / "profiles" / name / "gateway.parked").exists()


def test_a_valid_new_campaign_starts_both_gateways(frank):
    client, started, _, home = frank
    response = _provision(client)
    assert response.status_code == 200, response.text
    assert started == ["frank-camp-a-admin", "frank-camp-a-volunteer"]
    assert not _parked(home, "frank-camp-a-admin")


def test_a_new_profile_whose_lists_fail_verification_is_not_started(frank, monkeypatch):
    client, started, _, home = frank
    from frank_control import profile_policy

    def refuse(profile_dir):
        raise profile_policy.ToolListError("mcp_servers must name only frank-ingest, found: frank-ingest, other")
    monkeypatch.setattr(profile_policy, "verify_tool_lists", refuse)
    response = _provision(client)
    assert response.status_code == 500 and "tool lists" in response.json()["detail"]
    assert started == []
    assert _parked(home, "frank-camp-a-admin")


def test_a_refresh_that_leaves_invalid_lists_parks_and_stops_the_gateway(frank):
    client, started, stopped, home = frank
    assert _provision(client).status_code == 200
    config = home / "profiles" / "frank-camp-a-volunteer" / "config.yaml"
    cfg = yaml.safe_load(config.read_text())
    cfg["mcp_servers"]["other"] = {"url": "https://other.example.invalid/mcp"}
    config.write_text(yaml.safe_dump(cfg))
    response = _provision(client, refresh=True)
    assert response.status_code == 500
    assert _parked(home, "frank-camp-a-volunteer") and stopped == ["frank-camp-a-volunteer"]
    assert json.loads((home / "profiles" / "frank-camp-a-volunteer" / "gateway_state.json").read_text())[
        "desired_state"] == "stopped"


def test_a_gateway_that_will_not_stop_is_reported_and_stays_parked(frank, monkeypatch):
    client, _, _, home = frank
    from frank_control import app as app_mod
    assert _provision(client).status_code == 200
    config = home / "profiles" / "frank-camp-a-volunteer" / "config.yaml"
    cfg = yaml.safe_load(config.read_text())
    cfg["mcp_servers"]["other"] = {"url": "https://other.example.invalid/mcp"}
    config.write_text(yaml.safe_dump(cfg))
    monkeypatch.setattr(app_mod, "_stop_gateway", lambda name: False)
    response = _provision(client, refresh=True)
    assert response.status_code == 500
    assert "could not be stopped" in response.json()["detail"]
    assert _parked(home, "frank-camp-a-volunteer")


def test_stop_gateway_reports_a_failed_stop(monkeypatch):
    import subprocess
    from frank_control import app as app_mod
    monkeypatch.setattr(app_mod.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1))
    assert app_mod._stop_gateway("frank-x-admin") is False

    def hang(*a, **k):
        raise subprocess.TimeoutExpired("hermes", 60)
    monkeypatch.setattr(app_mod.subprocess, "run", hang)
    assert app_mod._stop_gateway("frank-x-admin") is False


def test_the_stop_interrupts_live_turns(monkeypatch):
    """Without --yes, `gateway stop` refuses while a chat is in flight and no tty is attached."""
    import subprocess
    from frank_control import app as app_mod
    seen = []
    monkeypatch.setattr(app_mod.subprocess, "run", lambda cmd, **k: seen.append(cmd) or subprocess.CompletedProcess(cmd, 0))
    assert app_mod._stop_gateway("frank-x-admin") is True
    assert seen[0][-3:] == ["gateway", "stop", "--yes"]


def test_the_stop_runs_even_when_parking_fails_and_both_are_reported(frank, monkeypatch):
    client, _, stopped, home = frank
    from frank_control import app as app_mod, profile_policy
    assert _provision(client).status_code == 200
    config = home / "profiles" / "frank-camp-a-volunteer" / "config.yaml"
    cfg = yaml.safe_load(config.read_text())
    cfg["mcp_servers"]["other"] = {"url": "https://other.example.invalid/mcp"}
    config.write_text(yaml.safe_dump(cfg))

    def cannot_park(profile_dir, reason):
        raise OSError("read-only file system")
    monkeypatch.setattr(profile_policy, "block_profile", cannot_park)
    monkeypatch.setattr(app_mod, "_stop_gateway", lambda name: stopped.append(name) and False)
    response = _provision(client, refresh=True)
    assert response.status_code == 500
    assert stopped == ["frank-camp-a-volunteer"]
    detail = response.json()["detail"]
    assert "could not be parked" in detail and "could not be stopped" in detail


def test_chat_to_a_parked_profile_is_409(frank):
    client, _, _, home = frank
    assert _provision(client).status_code == 200
    (home / "profiles" / "frank-camp-a-volunteer" / "gateway.parked").write_text("frank: tool lists could not be applied: x\n")
    response = client.post("/frank/chat", headers={"Authorization": f"Bearer {SECRET}"}, json={
        "campaign_slug": "camp-a", "role": "volunteer", "session_key": "web:1",
        "body": {"messages": [{"role": "user", "content": "hi"}]}})
    assert response.status_code == 409
    assert response.json() == {"detail": "profile frank-camp-a-volunteer is parked"}


def test_a_passing_refresh_unparks_and_starts_the_gateway(frank):
    client, started, _, home = frank
    assert _provision(client).status_code == 200
    profile = home / "profiles" / "frank-camp-a-volunteer"
    (profile / "gateway.parked").write_text("frank: tool lists could not be applied: x\n")
    started.clear()
    assert _provision(client, refresh=True).status_code == 200
    assert not (profile / "gateway.parked").exists()
    assert json.loads((profile / "gateway_state.json").read_text())["desired_state"] == "running"
    assert started == ["frank-camp-a-volunteer"]
