"""The per-host campaign cap on /frank/provision and the authenticated GET /frank/capacity."""
import logging

import pytest
from fastapi.testclient import TestClient

SECRET = "s" * 64
MCP_KEY = "mcp-key-value-that-must-never-be-logged"
AUTH = {"Authorization": f"Bearer {SECRET}"}


@pytest.fixture
def frank(monkeypatch, tmp_path):
    monkeypatch.setenv("FRANK_PROVISION_SECRET", SECRET)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("FRANK_MAX_CAMPAIGNS", raising=False)
    from frank_control import app as app_mod
    up = set()
    monkeypatch.setattr(app_mod, "_start_gateway", up.add)
    monkeypatch.setattr(app_mod, "_stop_gateway", lambda name: up.discard(name) or True)
    monkeypatch.setattr(app_mod, "_gateway_up", lambda name: name in up)

    async def no_wait(ports):
        return None
    monkeypatch.setattr(app_mod, "_wait_until_listening", no_wait)
    return TestClient(app_mod.app), tmp_path, up


def _provision(client, slug, **extra):
    return client.post("/frank/provision", headers=AUTH, json={
        "campaign_id": slug, "campaign_slug": slug, "mcp_url": "https://app.example.invalid/api/mcp",
        "mcp_api_key": MCP_KEY, **extra})


def _add_profile(home, name):
    (home / "profiles" / name).mkdir(parents=True)


def _tree(home):
    return sorted(str(p.relative_to(home)) for p in home.rglob("*"))


def test_a_new_campaign_at_the_cap_is_refused_and_nothing_is_created(frank, monkeypatch, caplog):
    client, home, up = frank
    monkeypatch.setenv("FRANK_MAX_CAMPAIGNS", "1")
    assert _provision(client, "camp-a").status_code == 200
    before, up_before = _tree(home), set(up)
    caplog.clear()
    caplog.set_level(logging.INFO, logger="frank_control")

    response = _provision(client, "camp-b")

    assert response.status_code == 503
    assert response.json() == {"detail": {"reason": "capacity", "cap": 1, "used": 1}}
    assert _tree(home) == before and up == up_before
    [line] = [r for r in caplog.records if "capacity" in r.getMessage()]
    assert line.levelno == logging.WARNING
    assert "campaign=camp-b" in line.getMessage() and "cap=1 used=1" in line.getMessage()
    assert MCP_KEY not in caplog.text and SECRET not in caplog.text


def test_the_last_free_slot_is_still_given_out(frank, monkeypatch):
    client, _, _ = frank
    monkeypatch.setenv("FRANK_MAX_CAMPAIGNS", "2")
    assert [_provision(client, f"camp-{c}").status_code for c in "abc"] == [200, 200, 503]


@pytest.mark.parametrize("role", ["admin", "volunteer"])
def test_a_campaign_with_one_role_present_gets_the_other_at_the_cap(frank, monkeypatch, role):
    import shutil
    client, home, _ = frank
    monkeypatch.setenv("FRANK_MAX_CAMPAIGNS", "1")
    assert _provision(client, "camp-a").status_code == 200
    other = "volunteer" if role == "admin" else "admin"
    shutil.rmtree(home / "profiles" / f"frank-camp-a-{other}")
    if other == "admin":  # its slot is counted by the admin profile: fill it again
        _add_profile(home, "frank-camp-z-admin")

    response = _provision(client, "camp-a")

    assert response.status_code == 200, response.text
    profiles = response.json()["profiles"]
    assert profiles[role]["already_existed"] is True and profiles[other]["already_existed"] is False


def test_an_existing_campaign_and_any_refresh_pass_at_the_cap(frank, monkeypatch):
    client, _, _ = frank
    assert _provision(client, "camp-a").status_code == 200
    monkeypatch.setenv("FRANK_MAX_CAMPAIGNS", "1")
    assert _provision(client, "camp-a").status_code == 200
    assert _provision(client, "camp-a", refresh=True).status_code == 200
    assert _provision(client, "camp-b", refresh=True).status_code == 200


@pytest.mark.parametrize("value", [None, "", "  ", "seven", "-1", "-0", "7.5", "1e3", "\u0663"])
def test_a_missing_or_invalid_setting_is_a_cap_of_seven(frank, monkeypatch, value):
    client, home, _ = frank
    if value is not None:
        monkeypatch.setenv("FRANK_MAX_CAMPAIGNS", value)
    for i in range(7):
        _add_profile(home, f"frank-camp-{i}-admin")
    response = _provision(client, "camp-new")
    assert response.status_code == 503
    assert response.json()["detail"] == {"reason": "capacity", "cap": 7, "used": 7}


def test_an_explicit_zero_turns_the_cap_off(frank, monkeypatch):
    client, home, _ = frank
    monkeypatch.setenv("FRANK_MAX_CAMPAIGNS", "0")
    for i in range(9):
        _add_profile(home, f"frank-camp-{i}-admin")
    assert _provision(client, "camp-new").status_code == 200


def test_only_admin_profiles_of_campaigns_use_slots(tmp_path):
    from frank_control import capacity
    root = tmp_path / "profiles"
    assert capacity.count_campaigns(root) == 0  # no profiles folder yet
    for name in ("frank-a-admin", "frank-a-volunteer", "frank-b-volunteer", "other-admin", "coder"):
        _add_profile(tmp_path, name)
    (root / "frank-c-admin").write_text("a file, not a profile")
    assert capacity.count_campaigns(root) == 1


def test_capacity_reports_exactly_its_four_fields(frank, monkeypatch):
    client, _, up = frank
    from frank_control import capacity
    monkeypatch.setattr(capacity, "mem_available_bytes", lambda: 3_584_000_000)
    assert _provision(client, "camp-a").status_code == 200
    assert _provision(client, "camp-b").status_code == 200
    up.discard("frank-camp-b-volunteer")

    response = client.get("/frank/capacity", headers=AUTH)

    assert response.status_code == 200
    assert response.json() == {
        "mem_available_bytes": 3_584_000_000, "cap": 7, "used": 2, "gateways_running": 3}


def test_capacity_reports_no_cap_as_null(frank, monkeypatch):
    client, _, _ = frank
    from frank_control import capacity
    monkeypatch.setattr(capacity, "mem_available_bytes", lambda: 1)
    monkeypatch.setenv("FRANK_MAX_CAMPAIGNS", "0")
    body = client.get("/frank/capacity", headers=AUTH).json()
    assert body["cap"] is None and body["used"] == 0


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": f"Basic {SECRET}"}],
                         ids=["none", "wrong", "not-bearer"])
def test_capacity_needs_the_secret(frank, headers):
    client, _, _ = frank
    response = client.get("/frank/capacity", headers=headers)
    assert (response.status_code, response.json()) == (401, {"detail": "unauthenticated"})


def test_capacity_is_503_while_the_server_secret_is_unusable(frank, monkeypatch):
    client, _, _ = frank
    monkeypatch.setenv("FRANK_PROVISION_SECRET", "short")
    assert client.get("/frank/capacity", headers={"Authorization": "Bearer short"}).status_code == 503


def test_available_memory_is_the_kernels_estimate_in_bytes(tmp_path):
    from frank_control import capacity
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:        8000000 kB\nMemFree:          100000 kB\nMemAvailable:    3500000 kB\n")
    assert capacity.mem_available_bytes(meminfo) == 3500000 * 1024
    meminfo.write_text("MemTotal:        8000000 kB\n")
    with pytest.raises(ValueError, match="MemAvailable"):
        capacity.mem_available_bytes(meminfo)
