"""/frank/provision and refresh verify a profile's tool lists before its gateway runs.

Container start already parks a profile whose lists cannot be applied (profile_policy.main);
provisioning and refresh start or keep a gateway, so they run the same verification first.
"""
import json
import subprocess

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
    assert response.status_code == 500
    assert response.json()["roles"] == [{"role": "admin", "ok": False, "code": "tool_lists_invalid"},
                                        {"role": "volunteer", "ok": False, "code": "tool_lists_invalid"}]
    assert "mcp_servers" not in response.text
    assert started == []
    assert _parked(home, "frank-camp-a-admin")


def test_a_refresh_that_leaves_invalid_lists_parks_and_stops_the_gateway(frank):
    client, started, stopped, home = frank
    assert _provision(client).status_code == 200
    config = home / "profiles" / "frank-camp-a-volunteer" / "config.yaml"
    cfg = yaml.safe_load(config.read_text())
    cfg["mcp_servers"]["other"] = {"url": "https://other.example.invalid/mcp"}
    config.write_text(yaml.safe_dump(cfg))
    started.clear()
    response = _provision(client, refresh=True)
    assert response.status_code == 500
    assert _parked(home, "frank-camp-a-volunteer") and stopped == ["frank-camp-a-volunteer"]
    assert started == ["frank-camp-a-admin"]  # the refused volunteer is not started
    assert json.loads((home / "profiles" / "frank-camp-a-volunteer" / "gateway_state.json").read_text())[
        "desired_state"] == "stopped"


def test_a_gateway_that_will_not_stop_is_reported_and_stays_parked(frank, monkeypatch, caplog):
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
    assert response.json()["roles"][1] == {"role": "volunteer", "ok": False, "code": "stop_failed"}
    assert "frank-camp-a-volunteer: its gateway could not be stopped" in caplog.text
    assert _parked(home, "frank-camp-a-volunteer")


def test_the_stop_takes_the_s6_slot_down(monkeypatch):
    """Through s6 (``s6-svc -d``): SIGTERM ends live turns, s6 does not restart it, no disk is needed."""
    from frank_control import app as app_mod
    from hermes_cli import service_manager
    seen = []
    monkeypatch.setattr(service_manager.S6ServiceManager, "stop", lambda self, name: seen.append(name))
    assert app_mod._stop_gateway("frank-x-admin") is True
    assert seen == ["gateway-frank-x-admin"]


@pytest.mark.parametrize("error", [
    lambda: __import__("hermes_cli.service_manager", fromlist=["x"]).GatewayNotRegisteredError("frank-x-admin"),
    lambda: OSError("no s6-svc"),
    lambda: __import__("subprocess").TimeoutExpired("s6-svc", 5),
], ids=["not-registered", "os-error", "timeout"])
def test_stop_gateway_reports_a_failed_stop(monkeypatch, error):
    from frank_control import app as app_mod
    from hermes_cli import service_manager

    def fail(self, name):
        raise error()
    monkeypatch.setattr(service_manager.S6ServiceManager, "stop", fail)
    assert app_mod._stop_gateway("frank-x-admin") is False


def test_the_stop_runs_even_when_parking_fails_and_both_are_reported(frank, monkeypatch, caplog):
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
    # The worse of the two is the code; both are in the log, the OS error text only there.
    assert response.json()["roles"][1] == {"role": "volunteer", "ok": False, "code": "stop_failed"}
    assert "read-only" not in response.text
    assert "could not be parked: read-only file system" in caplog.text and "could not be stopped" in caplog.text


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
    assert "frank-camp-a-volunteer" in started


# -- a passing refresh always (re)starts the gateway; a profile parked at creation is complete -----

def _refresh(client):
    return _provision(client, refresh=True)


def test_a_passing_refresh_always_starts_the_gateway_and_waits_for_it(frank, monkeypatch):
    """Stopped with no marker (a failed start, a crash right after an unpark): the refresh starts it."""
    client, started, _, home = frank
    from frank_control import app as app_mod
    assert _provision(client).status_code == 200
    profile = home / "profiles" / "frank-camp-a-volunteer"
    (profile / "gateway_state.json").write_text(json.dumps({"desired_state": "stopped"}))
    waited = []

    async def record(ports):
        waited.extend(ports)
    monkeypatch.setattr(app_mod, "_wait_until_listening", record)
    started.clear()
    assert _refresh(client).status_code == 200
    assert started == ["frank-camp-a-admin", "frank-camp-a-volunteer"]
    assert json.loads((profile / "gateway_state.json").read_text())["desired_state"] == "running"
    env = app_mod._read_env(profile)
    assert int(env["API_SERVER_PORT"]) in waited


def test_a_dangling_symlink_marker_is_cleared_by_a_passing_refresh(frank):
    client, started, _, home = frank
    assert _provision(client).status_code == 200
    profile = home / "profiles" / "frank-camp-a-volunteer"
    (profile / "gateway.parked").symlink_to(profile / "no-such-file")
    started.clear()
    assert _refresh(client).status_code == 200
    assert not (profile / "gateway.parked").is_symlink() and "frank-camp-a-volunteer" in started


def test_a_profile_parked_at_creation_is_servable_once_fixed(frank, monkeypatch):
    client, started, _, home = frank
    from frank_control import app as app_mod, profile_policy
    real_verify = profile_policy.verify_tool_lists

    def refuse(profile_dir):
        raise profile_policy.ToolListError("not yet")
    monkeypatch.setattr(profile_policy, "verify_tool_lists", refuse)
    assert _provision(client).status_code == 500
    assert started == []
    profile = home / "profiles" / "frank-camp-a-admin"
    env = app_mod._read_env(profile)
    assert env.get("API_SERVER_PORT") and env.get("API_SERVER_KEY")
    before_fix = client.post("/frank/chat", headers={"Authorization": f"Bearer {SECRET}"}, json={
        "campaign_slug": "camp-a", "role": "admin", "session_key": "web:1",
        "body": {"messages": [{"role": "user", "content": "hi"}]}})
    assert before_fix.status_code == 409
    monkeypatch.setattr(profile_policy, "verify_tool_lists", real_verify)
    assert _refresh(client).status_code == 200
    assert not (profile / "gateway.parked").exists() and "frank-camp-a-admin" in started

    class _Resp:
        def json(self):
            return {"choices": [{"message": {"content": "hi"}}]}

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            assert url.endswith(f":{env['API_SERVER_PORT']}/v1/chat/completions")
            return _Resp()
    monkeypatch.setattr(app_mod.httpx, "AsyncClient", _Client)
    reply = client.post("/frank/chat", headers={"Authorization": f"Bearer {SECRET}"}, json={
        "campaign_slug": "camp-a", "role": "admin", "session_key": "web:1",
        "body": {"messages": [{"role": "user", "content": "hi"}]}})
    assert reply.status_code == 200 and reply.json()["choices"][0]["message"]["content"] == "hi"


def test_a_refresh_whose_park_file_cannot_be_removed_starts_it_and_says_it_will_retry(frank, monkeypatch, caplog):
    import logging
    from pathlib import Path
    client, started, _, home = frank
    assert _provision(client).status_code == 200
    profile = home / "profiles" / "frank-camp-a-volunteer"
    (profile / "gateway.parked").write_text("frank: tool lists could not be applied: x\n")
    real_unlink = Path.unlink

    def refuse(self, *a, **k):
        if self.name == "gateway.parked":
            raise PermissionError(13, "Permission denied", str(self))
        return real_unlink(self, *a, **k)
    monkeypatch.setattr(Path, "unlink", refuse)
    started.clear()
    caplog.set_level(logging.INFO, logger="frank_control")
    response = _refresh(client)
    assert response.status_code == 500
    assert response.json()["roles"][1] == {"role": "volunteer", "ok": False, "code": "park_not_removed"}
    assert "Permission denied" not in response.text
    assert "frank-camp-a-volunteer" in started
    assert "frank-camp-a-volunteer: tool lists valid, set to running, it will start; park file not removed" in caplog.text


# -- each role is provisioned on its own: one failed start never skips the other -------------------

ADMIN, VOLUNTEER = "frank-camp-a-admin", "frank-camp-a-volunteer"
_START_ERRORS = {
    "start_failed": lambda: subprocess.CalledProcessError(1, ["hermes", "gateway", "start"], output=b"secret output"),
    "start_timeout": lambda: subprocess.TimeoutExpired(["hermes", "gateway", "start"], 60, output=b"secret output"),
}


def _failing_start(started, failing, error):
    def start(name):
        if name in failing:
            raise error()
        started.append(name)
    return start


def _record_waits(monkeypatch):
    from frank_control import app as app_mod
    waited = []

    async def record(ports):
        waited.extend(ports)
    monkeypatch.setattr(app_mod, "_wait_until_listening", record)
    return waited


def _port(home, name):
    from frank_control import app as app_mod
    return int(app_mod._read_env(home / "profiles" / name)["API_SERVER_PORT"])


@pytest.mark.parametrize("code", sorted(_START_ERRORS))
def test_an_admin_start_that_fails_on_creation_still_provisions_the_volunteer(frank, monkeypatch, code):
    client, started, _, home = frank
    from frank_control import app as app_mod
    monkeypatch.setattr(app_mod, "_start_gateway", _failing_start(started, {ADMIN}, _START_ERRORS[code]))
    waited = _record_waits(monkeypatch)
    response = _provision(client)
    assert response.status_code == 500
    assert response.json() == {"ok": False, "campaign_id": "c1", "roles": [
        {"role": "admin", "ok": False, "code": code}, {"role": "volunteer", "ok": True}]}
    assert "secret output" not in response.text and "gateway start" not in response.text
    assert started == [VOLUNTEER]
    assert waited == [_port(home, VOLUNTEER)]  # only the role that started


@pytest.mark.parametrize("code", sorted(_START_ERRORS))
def test_an_admin_start_that_fails_on_refresh_still_refreshes_the_volunteer(frank, monkeypatch, code):
    client, started, _, home = frank
    from frank_control import app as app_mod
    assert _provision(client).status_code == 200
    soul = home / "profiles" / VOLUNTEER / "SOUL.md"
    soul.write_text("an old prompt\n")
    started.clear()
    monkeypatch.setattr(app_mod, "_start_gateway", _failing_start(started, {ADMIN}, _START_ERRORS[code]))
    waited = _record_waits(monkeypatch)
    response = _refresh(client)
    assert response.status_code == 500
    assert response.json()["roles"] == [{"role": "admin", "ok": False, "code": code}, {"role": "volunteer", "ok": True}]
    assert soul.read_text() != "an old prompt\n" and started == [VOLUNTEER]
    assert waited == [_port(home, VOLUNTEER)]


def test_a_retry_after_a_failed_first_start_starts_the_profile(frank, monkeypatch):
    client, started, _, home = frank
    from frank_control import app as app_mod
    monkeypatch.setattr(app_mod, "_start_gateway", _failing_start(started, {ADMIN}, _START_ERRORS["start_failed"]))
    assert _provision(client).status_code == 500
    # What the volunteer's successful start left behind (s6 writes it on `gateway start`).
    (home / "profiles" / VOLUNTEER / "gateway_state.json").write_text(json.dumps({"desired_state": "running"}))
    monkeypatch.setattr(app_mod, "_start_gateway", started.append)
    monkeypatch.setattr(app_mod, "_gateway_up", lambda name: name in started)
    waited = _record_waits(monkeypatch)
    started_before = list(started)
    response = _provision(client)
    assert response.status_code == 200, response.text
    assert response.json()["profiles"] == {"admin": {"name": ADMIN, "already_existed": True},
                                           "volunteer": {"name": VOLUNTEER, "already_existed": True}}
    assert started[len(started_before):] == [ADMIN]  # the running volunteer is left alone
    assert waited == [_port(home, ADMIN)]


def test_a_retry_of_a_healthy_campaign_starts_and_writes_nothing(frank, monkeypatch):
    client, started, _, home = frank
    from frank_control import app as app_mod
    assert _provision(client).status_code == 200
    monkeypatch.setattr(app_mod, "_gateway_up", lambda name: True)
    for name in (ADMIN, VOLUNTEER):  # what a successful `gateway start` leaves
        (home / "profiles" / name / "gateway_state.json").write_text(json.dumps({"desired_state": "running"}))
    before = {p: p.stat().st_mtime_ns for p in (home / "profiles").rglob("*") if p.is_file()}
    started.clear()
    response = _provision(client)
    assert response.status_code == 200 and started == []
    assert {p: p.stat().st_mtime_ns for p in (home / "profiles").rglob("*") if p.is_file()} == before


def test_a_failure_outside_the_start_is_reported_with_a_fixed_code(frank, monkeypatch):
    client, started, _, _ = frank
    from frank_control import app as app_mod

    def broken_soul(profile_dir, role, slug):
        if role == "admin":
            raise OSError("disk full at /very/private/path")
        return real_soul(profile_dir, role, slug)
    real_soul = app_mod._write_soul
    monkeypatch.setattr(app_mod, "_write_soul", broken_soul)
    response = _provision(client)
    assert response.status_code == 500
    assert response.json()["roles"] == [{"role": "admin", "ok": False, "code": "provision_failed"},
                                        {"role": "volunteer", "ok": True}]
    assert "private" not in response.text and started == [VOLUNTEER]


def test_a_refresh_of_a_symlinked_profile_folder_keeps_it_parked_and_refreshes_the_other(frank, caplog):
    import logging
    import shutil
    client, started, _, home = frank
    assert _provision(client).status_code == 200
    link = home / "profiles" / ADMIN
    real = home / "elsewhere" / ADMIN
    real.parent.mkdir()
    shutil.move(str(link), str(real))
    link.symlink_to(real, target_is_directory=True)
    (real / "gateway.parked").write_text("frank: tool lists could not be applied: x\n")
    (real / "gateway_state.json").write_text(json.dumps({"desired_state": "stopped"}))
    started.clear()
    caplog.set_level(logging.INFO, logger="frank_control")
    response = _refresh(client)
    assert response.status_code == 500
    assert response.json()["roles"] == [{"role": "admin", "ok": False, "code": "unpark_failed"},
                                        {"role": "volunteer", "ok": True}]
    assert started == [VOLUNTEER]
    assert (real / "gateway.parked").exists()
    assert json.loads((real / "gateway_state.json").read_text())["desired_state"] == "stopped"
    assert f"{ADMIN}: tool lists valid but it could not be unparked, it stays parked" in caplog.text
