"""BOOT-9, PORT-4, PROV-9, API-8: a container started with an idle command runs frank-control and the
campaign gateways, and no shared host gateway. Every test runs on data the shared gateway once ran on."""
import json

import pytest
from harness import MCP_URL, SECRET, Stack, docker, http, image_from_env, wait_for

CAMPAIGNS = ("camp-a", "camp-b", "camp-c")
PROFILES = sorted(f"frank-{slug}-{role}" for slug in CAMPAIGNS for role in ("admin", "volunteer"))


@pytest.fixture(scope="module")
def idle():
    s = Stack(image_from_env("FRANK_IMAGE"), env={"FRANK_MAX_CAMPAIGNS": str(len(CAMPAIGNS))}, shared_gateway=True)
    try:
        s.up()
        wait_for(s.shared_gateway_up, 60, "the shared gateway, so the data records it as running")
        s.shared_gateway = False
        s.recreate()
        for slug in CAMPAIGNS:
            s.provision(slug)
        yield s
    finally:
        s.down()


def capacity(s) -> dict:
    status, text = http("GET", s.url + "/frank/capacity", token=SECRET)
    assert status == 200, text
    return json.loads(text)


def assert_only_campaign_gateways(s) -> None:
    for slug in CAMPAIGNS:
        for role in ("admin", "volunteer"):
            assert s.chat_when_ready(slug, role, "SAY:back", timeout=180).text == "back"
    assert s.gateway_processes() == PROFILES
    assert not s.shared_gateway_up()


@pytest.mark.contract("BOOT-9")
@pytest.mark.parametrize("again", ["running", "restart", "stop and start", "kill and start"])
def test_the_assistants_run_without_the_shared_gateway(idle, again):
    if again == "restart":
        docker("restart", idle.name)
    elif again != "running":
        docker(again.split()[0], idle.name)
        docker("start", idle.name)
    idle.wait_healthy()
    assert_only_campaign_gateways(idle)


@pytest.mark.contract("BOOT-9", "BOOT-4")
def test_a_killed_gateway_comes_back_without_the_shared_one(idle):
    slot = f"/run/hermes-service/gateway-{PROFILES[0]}"
    pid = idle.sh(f"/command/s6-svstat -o pid {slot}")
    idle.sh(f"kill -9 {pid}")
    wait_for(lambda: idle.sh(f"/command/s6-svstat -o pid {slot}") not in ("-1", pid), 60, "a new gateway process")
    assert_only_campaign_gateways(idle)


@pytest.mark.contract("PORT-4")
def test_only_frank_control_and_the_campaign_gateways_listen(idle):
    assert_only_campaign_gateways(idle)
    owners = {port: owner for _address, port, owner in idle.listeners()}
    assert set(owners.values()) == {"frank-control", *(f"gateway-{name}" for name in PROFILES)}
    assert owners[8910] == "frank-control"
    for name in PROFILES:
        assert owners[int(idle.profile_env(name)["API_SERVER_PORT"])] == f"gateway-{name}"


@pytest.mark.contract("PROV-9", "API-8")
def test_a_full_host_refuses_a_new_campaign_and_reports_its_capacity(idle):
    assert_only_campaign_gateways(idle)
    before = idle.sh("ls -A /opt/data/profiles /run/hermes-service")
    status, text = idle.post("/frank/provision", {"campaign_id": "camp-d", "campaign_slug": "camp-d",
                                                  "mcp_url": MCP_URL, "mcp_api_key": "mcpkey-camp-d"})
    assert (status, json.loads(text)) == (503, {"detail": {"reason": "capacity", "cap": 3, "used": 3}})
    assert idle.sh("ls -A /opt/data/profiles /run/hermes-service") == before
    body = capacity(idle)
    assert body.pop("mem_available_bytes") > 0
    assert body == {"cap": 3, "used": 3, "gateways_running": len(PROFILES)}
    assert http("GET", idle.url + "/frank/capacity")[0] == 401
    assert idle.provision("camp-a", refresh=True)["ok"] is True
