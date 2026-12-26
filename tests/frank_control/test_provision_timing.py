"""/frank/provision reports how long it held the request thread in blocking gateway calls.

Gateway start and stop run synchronously inside the async handler, so while they run every other
campaign's streaming chat waits. Each provision logs the held seconds per role, and returns the
total as ``held_seconds``, so a slow or hung start shows up in the logs and at the caller.
"""
import logging
import subprocess
import types

import hermes_yaml as yaml
import pytest
from fastapi.testclient import TestClient

SECRET = "s" * 64
MCP_KEY = "mcp-key-value-that-must-never-be-logged"
STEP_S = 7.5  # a cold `gateway start` with the multiplexer rescan, as measured on the VM


@pytest.fixture
def frank(monkeypatch, tmp_path):
    monkeypatch.setenv("FRANK_PROVISION_SECRET", SECRET)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from frank_control import app as app_mod

    # A clock only the app module sees: each stubbed gateway call advances it by STEP_S, so the
    # held time is exact and the test does not sleep.
    clock = types.SimpleNamespace(now=1000.0)
    monkeypatch.setattr(app_mod, "time", types.SimpleNamespace(monotonic=lambda: clock.now))
    started, stopped = [], []

    def slow_start(name):
        clock.now += STEP_S
        started.append(name)

    def slow_stop(name):
        clock.now += STEP_S
        stopped.append(name)
        return True

    monkeypatch.setattr(app_mod, "_start_gateway", slow_start)
    monkeypatch.setattr(app_mod, "_stop_gateway", slow_stop)

    async def no_wait(ports):
        return None
    monkeypatch.setattr(app_mod, "_wait_until_listening", no_wait)
    return app_mod, TestClient(app_mod.app, raise_server_exceptions=False), tmp_path, clock


def _provision(client, **extra):
    return client.post("/frank/provision", headers={"Authorization": f"Bearer {SECRET}"}, json={
        "campaign_id": "c1", "campaign_slug": "camp-a", "mcp_url": "https://app.example.invalid/api/mcp",
        "mcp_api_key": MCP_KEY, **extra})


def _provision_lines(caplog):
    return [r for r in caplog.records if r.name == "frank_control" and "provision" in r.getMessage()
            and "held=" in r.getMessage()]


def _seconds(message, role):
    # "... admin=frank-camp-a-admin:0.051s ..."
    part = message.split(f" {role}=", 1)[1].split()[0]
    return float(part.rsplit(":", 1)[1].rstrip("s"))


def test_a_new_campaign_reports_the_held_seconds_per_role(frank, caplog):
    _, client, _, _ = frank
    caplog.set_level(logging.INFO, logger="frank_control")
    response = _provision(client)
    assert response.status_code == 200, response.text
    assert response.json()["held_seconds"] == 2 * STEP_S

    [line] = _provision_lines(caplog)
    message = line.getMessage()
    assert line.levelno == logging.INFO  # 15 s held: under the 20 s warning threshold
    assert "kind=create" in message and "outcome=ok" in message
    assert "frank-camp-a-admin" in message and "frank-camp-a-volunteer" in message
    assert _seconds(message, "admin") == STEP_S and _seconds(message, "volunteer") == STEP_S
    assert MCP_KEY not in caplog.text and "API_SERVER_KEY" not in caplog.text


def test_a_start_that_fails_is_still_counted_and_logged(frank, monkeypatch, caplog):
    app_mod, client, _, clock = frank
    caplog.set_level(logging.INFO, logger="frank_control")

    def hung_start(name):
        if name.endswith("-volunteer"):
            clock.now += 60.0  # the start's timeout
            raise subprocess.TimeoutExpired(["hermes", "gateway", "start"], 60, output=b"gateway output")
        clock.now += STEP_S
    monkeypatch.setattr(app_mod, "_start_gateway", hung_start)

    response = _provision(client)
    assert response.status_code == 500

    [line] = _provision_lines(caplog)
    message = line.getMessage()
    assert "outcome=failed:volunteer=start_timeout" in message
    assert _seconds(message, "admin") == STEP_S and _seconds(message, "volunteer") == 60.0
    assert line.levelno == logging.WARNING  # 67.5 s held
    assert "gateway output" not in caplog.text


def test_a_refresh_that_stops_a_gateway_counts_the_stop(frank, caplog):
    _, client, home, _ = frank
    assert _provision(client).status_code == 200
    config = home / "profiles" / "frank-camp-a-volunteer" / "config.yaml"
    cfg = yaml.safe_load(config.read_text())
    cfg["mcp_servers"]["other"] = {"url": "https://other.example.invalid/mcp"}
    config.write_text(yaml.safe_dump(cfg))
    caplog.clear()
    caplog.set_level(logging.INFO, logger="frank_control")

    response = _provision(client, refresh=True)
    assert response.status_code == 500

    [line] = _provision_lines(caplog)
    message = line.getMessage()
    assert "kind=refresh" in message and "outcome=failed:volunteer=tool_lists_invalid" in message
    # admin: one start; volunteer: the stop of its running gateway, no start.
    assert _seconds(message, "admin") == STEP_S and _seconds(message, "volunteer") == STEP_S


def test_a_provision_held_past_the_threshold_logs_a_warning(frank, monkeypatch, caplog):
    app_mod, client, _, clock = frank
    caplog.set_level(logging.INFO, logger="frank_control")

    def slower_start(name):
        clock.now += 10.5  # 21 s for both roles
    monkeypatch.setattr(app_mod, "_start_gateway", slower_start)
    response = _provision(client)
    assert response.status_code == 200 and response.json()["held_seconds"] == 21.0
    [line] = _provision_lines(caplog)
    assert line.levelno == logging.WARNING


def test_the_provision_line_reaches_the_service_log(tmp_path):
    """uvicorn configures only its own loggers; frank_control's INFO lines must still be written."""
    import os
    import sys
    from pathlib import Path

    repo = Path(__file__).resolve().parents[2]
    code = (
        "import logging, frank_control.app as a\n"
        "a._log_provision(kind='create', campaign_slug='camp-a', profiles={'admin': 'frank-camp-a-admin'},"
        " timer=a._HeldTimer(), exc=None)\n"
    )
    env = {**os.environ, "HERMES_HOME": str(tmp_path), "PYTHONPATH": str(repo)}
    done = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=env, capture_output=True, check=False,
                          text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert "frank provision: campaign=camp-a kind=create held=0.000s" in done.stderr
