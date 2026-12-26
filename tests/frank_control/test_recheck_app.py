"""frank-control runs the re-check loop (frank_control/reconcile.py) and reports it on GET /health."""
import socket
import threading
import time

import hermes_yaml as yaml
import pytest
from fastapi.testclient import TestClient

SECRET = "s" * 64


@pytest.fixture
def frank(monkeypatch, tmp_path):
    monkeypatch.setenv("FRANK_PROVISION_SECRET", SECRET)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("FRANK_RECHECK_INTERVAL_S", "3600")  # only the start round runs in a test
    from frank_control import app as app_mod, reconcile
    up, calls = set(), []
    from frank_control import profile_policy

    def start(name):  # like `gateway start`: the slot comes up and records running
        calls.append(("start", name))
        up.add(name)
        profile_policy._set_desired_state(tmp_path / "profiles" / name, "running")
    monkeypatch.setattr(app_mod, "_start_gateway", start)
    monkeypatch.setattr(app_mod, "_stop_gateway", lambda name: calls.append(("stop", name)) or up.discard(name) or True)
    monkeypatch.setattr(app_mod, "_gateway_up", lambda name: name in up)
    monkeypatch.setattr(app_mod, "_gateway_listening", lambda profile_dir: profile_dir.name in up)

    async def no_wait(ports):
        return None
    monkeypatch.setattr(app_mod, "_wait_until_listening", no_wait)
    # A fresh loop state per test, wired to this module's (stubbed) functions.
    monkeypatch.setattr(app_mod, "_reconciler", reconcile.Reconciler(
        lambda: app_mod._profiles_root(),
        reconcile.Gateway(is_up=lambda n: app_mod._gateway_up(n), is_listening=lambda d: app_mod._gateway_listening(d),
                          stop=lambda n: app_mod._stop_gateway(n), start=lambda n: app_mod._start_gateway(n)),
        clock=lambda: app_mod.time.monotonic()))
    return app_mod, tmp_path, up, calls


def _provision(client, **extra):
    return client.post("/frank/provision", headers={"Authorization": f"Bearer {SECRET}"}, json={
        "campaign_id": "c1", "campaign_slug": "camp-a", "mcp_url": "https://app.example.invalid/api/mcp",
        "mcp_api_key": "k", **extra})


def _break(home, name):
    config = home / "profiles" / name / "config.yaml"
    cfg = yaml.safe_load(config.read_text())
    cfg["mcp_servers"]["other"] = {"url": "https://other.example.invalid/mcp"}
    config.write_text(yaml.safe_dump(cfg))


def test_health_has_exactly_the_three_keys_and_no_names(frank):
    app_mod, home, up, _ = frank
    client = TestClient(app_mod.app)
    assert _provision(client).status_code == 200
    _break(home, "frank-camp-a-volunteer")
    app_mod._reconciler.run_round()
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"ok", "blocked", "checked_age_s"}
    assert body["ok"] is True and body["blocked"] == 1 and isinstance(body["checked_age_s"], (int, float))
    assert "frank-" not in response.text and "camp-a" not in response.text


def test_health_reads_no_files(frank, monkeypatch):
    app_mod, _, _, _ = frank
    import builtins
    from pathlib import Path

    def refuse(*a, **k):
        raise AssertionError("health read a file")
    monkeypatch.setattr(builtins, "open", refuse)
    monkeypatch.setattr(Path, "read_text", refuse)
    assert app_mod._reconciler.health()["ok"] is True


def test_the_start_round_runs_before_requests_are_served(frank):
    """A frank-control restart (s6 brings it back after a kill) stops a gateway left on failing lists."""
    app_mod, home, up, calls = frank
    client = TestClient(app_mod.app)
    assert _provision(client).status_code == 200
    _break(home, "frank-camp-a-admin")
    calls.clear()
    with TestClient(app_mod.app) as served:
        assert calls == [("stop", "frank-camp-a-admin")]
        assert (home / "profiles" / "frank-camp-a-admin" / "gateway.parked").exists()
        assert served.get("/health").json()["blocked"] == 1
        chat = served.post("/frank/chat", headers={"Authorization": f"Bearer {SECRET}"}, json={
            "campaign_slug": "camp-a", "role": "admin", "session_key": "web:1",
            "body": {"messages": [{"role": "user", "content": "hi"}]}})
        assert chat.status_code == 409


def test_a_provision_waits_for_the_loop_on_the_same_assistant(frank):
    app_mod, home, up, calls = frank
    from frank_control import reconcile
    client = TestClient(app_mod.app)
    assert _provision(client).status_code == 200
    lock = reconcile.profile_lock("frank-camp-a-volunteer")
    done = []
    lock.acquire()
    try:
        worker = threading.Thread(target=lambda: done.append(_provision(client, refresh=True).status_code))
        worker.start()
        time.sleep(0.3)
        assert done == [] and worker.is_alive()
    finally:
        lock.release()
    worker.join(10)
    assert done == [200]


def test_listening_is_a_connect_to_the_profiles_own_port(tmp_path):
    from frank_control import app as app_mod
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    port = server.getsockname()[1]
    (tmp_path / ".env").write_text(f"API_SERVER_PORT={port}\n")
    try:
        assert app_mod._gateway_listening(tmp_path) is True
    finally:
        server.close()
    assert app_mod._gateway_listening(tmp_path) is False
