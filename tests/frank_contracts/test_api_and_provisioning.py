"""API-*, PROV-*: the frank_control HTTP surface and what provisioning writes to disk."""
import json
import time
from itertools import pairwise

import pytest
from harness import MCP_URL, MODEL, MODEL_KEY, MODEL_URL, SECRET, http, wait_for

ADMIN_TOOLS = {
    "get_voters_schema", "query_voters", "add_diary_entry", "add_contact", "get_contacts", "add_finance_record",
    "get_field_status", "get_precinct", "analyze_voters", "analyze_results", "list_target_groups",
    "get_target_group", "create_target_group", "update_target_group", "generate_lists",
    "get_list_generation_job", "assign_list", "record_voter_result", "get_volunteers", "distribute_lists",
    "add_goal", "complete_goal", "who_am_i"}
VOLUNTEER_TOOLS = {"get_my_lists", "get_list_voters", "submit_result"}
TOOLSETS = ["memory", "todo", "session_search", "file_read"]


@pytest.mark.contract("API-1")
def test_health_is_open_and_counts_only(stack):
    status, text = http("GET", stack.url + "/health")
    body = json.loads(text)
    assert status == 200 and set(body) == {"ok", "blocked", "checked_age_s"}
    assert body["ok"] is True and body["blocked"] == 0 and 0 <= body["checked_age_s"] <= 600
    assert "frank-" not in text and "camp-" not in text


@pytest.mark.contract("API-2")
@pytest.mark.parametrize("token", [None, "", "wrong", SECRET + "x", SECRET[:-1]])
@pytest.mark.parametrize("path", ["/frank/provision", "/frank/chat"])
def test_wrong_or_missing_bearer_is_401(stack, path, token):
    body = (stack.chat_body("camp-a", "admin", "SAY:no") if path.endswith("chat") else
            {"campaign_id": "x", "campaign_slug": "auth-probe", "mcp_url": MCP_URL, "mcp_api_key": "k"})
    status, text = stack.post(path, body, token)
    assert (status, json.loads(text)) == (401, {"detail": "unauthenticated"})
    assert "frank-auth-probe-admin" not in stack.sh("ls /opt/data/profiles")


@pytest.mark.contract("API-3")
@pytest.mark.parametrize("value", ["", "too-short"])
def test_unusable_server_secret_is_503_never_open(stack, value):
    out = stack.py(
        f"import os; os.environ['FRANK_PROVISION_SECRET'] = {value!r}\n"
        "from fastapi.testclient import TestClient\nfrom frank_control.app import app\n"
        f"r = TestClient(app).post('/frank/chat', headers={{'Authorization': 'Bearer ' + ({value!r} or 'x')}},"
        " json={'campaign_slug': 'camp-a', 'role': 'admin', 'session_key': 'k', 'body': {}})\nprint(r.status_code)")
    assert out.splitlines()[-1] == "503"


@pytest.mark.contract("API-4")
@pytest.mark.parametrize("slug, role", [("../etc", "admin"), ("a/b", "admin"), ("", "admin"), ("camp-a", "owner")])
def test_bad_slug_or_role_is_400(stack, slug, role):
    assert stack.chat(slug, role, "SAY:no").status == 400


@pytest.mark.contract("API-5")
def test_unprovisioned_profile_is_the_404_frank_ingest_matches_on(stack):
    reply = stack.chat("never-made", "admin", "SAY:no")
    assert reply.status == 404
    assert json.loads(reply.raw) == {"detail": "profile frank-never-made-admin not provisioned"}


@pytest.mark.contract("API-6")
def test_profile_without_api_server_settings_is_409(stack):
    stack.sh("mkdir -p /opt/data/profiles/frank-broken-admin && cd /opt/data/profiles/frank-broken-admin && "
             "echo x > SOUL.md && echo '{}' > config.yaml && chown -R hermes:hermes .")
    try:
        assert stack.chat("broken", "admin", "SAY:no").status == 409
    finally:
        stack.sh("cd /opt/data/profiles/frank-broken-admin && rm SOUL.md config.yaml", check=False)
        stack.sh("rmdir /opt/data/profiles/frank-broken-admin", check=False)


@pytest.mark.contract("API-7")
@pytest.mark.parametrize("key", ["", "web:0", "cli:7", "web:7 ", "web:abc", "agent:main:api_server:dm:x"])
def test_a_session_key_that_is_not_a_signed_in_user_is_400(stack, key):
    stack.clear_log()
    reply = stack.chat("camp-a", "volunteer", "SAY:no", session_key=key)
    assert reply.status == 400 and "invalid session_key" in reply.raw
    assert stack.model_calls("SAY:no") == []


@pytest.mark.contract("PROV-1", "PORT-1")
def test_provision_response_and_ports(fresh_stack):
    result = fresh_stack.provision("11111111-1111-4111-8111-111111111111")
    assert result["ok"] is True and result["campaign_id"] == "11111111-1111-4111-8111-111111111111"
    assert set(result["profiles"]) == {"admin", "volunteer"}
    for role, entry in result["profiles"].items():
        assert entry["name"] == f"frank-11111111-1111-4111-8111-111111111111-{role}"
        assert entry["already_existed"] is False
        assert 21000 <= entry["port"] < 29000
    assert result["profiles"]["admin"]["port"] != result["profiles"]["volunteer"]["port"]


@pytest.mark.contract("PROV-2")
@pytest.mark.parametrize("role, tools", [("admin", ADMIN_TOOLS), ("volunteer", VOLUNTEER_TOOLS)])
def test_what_a_new_profile_contains(stack, role, tools):
    name = f"frank-camp-a-{role}"
    cfg, env = stack.config(name), stack.profile_env(name)
    server = cfg["mcp_servers"]["frank-ingest"]
    assert server["url"] == MCP_URL and server["headers"] == {"x-api-key": "mcpkey-camp-a"}
    assert set(server["tools"]["include"]) == tools
    assert cfg["platform_toolsets"]["api_server"] == TOOLSETS
    model = cfg["model"]
    assert (model["provider"], model["default"], model["base_url"], model["api_key"]) == (
        "azure-foundry", MODEL, MODEL_URL, MODEL_KEY)
    assert env["API_SERVER_HOST"] == "127.0.0.1" and len(env["API_SERVER_KEY"]) >= 43
    assert env["AZURE_FOUNDRY_API_KEY"] == MODEL_KEY
    soul = stack.read(f"profiles/{name}/SOUL.md")
    assert "camp-a" in soul and "{{CAMPAIGN_SLUG}}" not in soul


@pytest.mark.contract("PROV-2")
def test_profile_secrets_are_private_to_the_service_user(stack):
    out = stack.sh("cd /opt/data/profiles/frank-camp-a-admin && stat -c '%a %U' .env config.yaml .")
    modes = [line.split() for line in out.splitlines()]
    assert modes[0] == ["600", "hermes"] and modes[1] == ["600", "hermes"] and modes[2] == ["700", "hermes"]


@pytest.mark.contract("PROV-3")
def test_reprovision_changes_nothing(stack):
    paths = "profiles/frank-camp-a-admin/{}"
    files = ("SOUL.md", ".env", "config.yaml")
    before = {f: stack.read(paths.format(f)) for f in files}
    result = stack.provision("camp-a", key="a-freshly-minted-key")
    assert all(p["already_existed"] is True and "port" not in p for p in result["profiles"].values())
    assert {f: stack.read(paths.format(f)) for f in files} == before


@pytest.mark.contract("PROV-4")
def test_refresh_rewrites_policy_and_keeps_state(fresh_stack):
    s, name = fresh_stack, "frank-camp-a-admin"
    s.provision("camp-a")
    s.py(f"import yaml; p='/opt/data/profiles/{name}/config.yaml'; c=yaml.safe_load(open(p))\n"
         "c['mcp_servers']['frank-ingest']['tools']['include']=['get_field_status']; del c['platform_toolsets']\n"
         "c['model']['default']='pinned-model'; open(p,'w').write(yaml.safe_dump(c))")
    s.sh(f"echo stale > /opt/data/profiles/{name}/SOUL.md; chown hermes:hermes /opt/data/profiles/{name}/*")
    env = s.read(f"profiles/{name}/.env")
    result = s.provision("camp-a", key="unused-on-refresh", refresh=True)
    assert result["profiles"]["admin"] == {"name": name, "already_existed": True, "refreshed": True}
    cfg = s.config(name)
    assert set(cfg["mcp_servers"]["frank-ingest"]["tools"]["include"]) == ADMIN_TOOLS
    assert cfg["platform_toolsets"]["api_server"] == TOOLSETS
    assert "camp-a" in s.read(f"profiles/{name}/SOUL.md")
    assert s.read(f"profiles/{name}/.env") == env
    assert cfg["mcp_servers"]["frank-ingest"]["headers"]["x-api-key"] == "mcpkey-camp-a"
    assert cfg["model"]["default"] == "pinned-model"


@pytest.mark.contract("PROV-5")
def test_first_chat_after_provisioning_fits_frank_ingests_retry_window(fresh_stack):
    """lib/hermes-chat.ts: 6 attempts, 3 s apart, after /frank/provision returns."""
    s = fresh_stack
    s.provision("camp-new")
    for attempt in range(6):
        try:
            reply = s.chat("camp-new", "admin", "SAY:hello")
            if reply.status == 200 and reply.text:
                return
        except Exception:  # noqa: BLE001 - hermes-chat.ts retries every failure here
            pass
        if attempt < 5:
            time.sleep(3)
    pytest.fail("a newly provisioned campaign did not answer within frank-ingest's 6 attempts")


@pytest.mark.contract("PROV-6")
def test_provisioning_does_not_need_the_model_endpoint(fresh_stack):
    s = fresh_stack
    from harness import docker
    docker("stop", "-t", "1", s.stub)
    s.provision("camp-offline")
    assert s.config("frank-camp-offline-admin")["model"]["default"] == MODEL
    docker("start", s.stub)


@pytest.mark.contract("PROV-7")
def test_other_campaigns_can_chat_while_one_is_being_provisioned(stack):
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(stack.provision, "camp-meanwhile")
        wait_for(lambda: "frank-camp-meanwhile-volunteer" in stack.sh("ls /opt/data/profiles"), 60, "both profiles")
        started = time.monotonic()
        assert stack.chat("camp-a", "admin", "SAY:still here").text == "still here"
        assert time.monotonic() - started < 10
        assert pending.result()["ok"] is True


@pytest.mark.contract("PROV-7")
def test_a_streaming_reply_keeps_flowing_while_another_campaign_is_provisioned(stack):
    """The stub sends a chunk every 0.4 s, before, during and after the other campaign's two starts."""
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(1) as pool:
        stack.clear_log()
        streaming = pool.submit(stack.chat, "camp-a", "admin", "SLOW:150")
        wait_for(lambda: stack.model_calls("SLOW:150"), 30, "the reply to begin")
        time.sleep(2)
        began = time.monotonic()
        held = stack.provision("camp-alongside")["held_seconds"]
        ended = time.monotonic()
        reply = streaming.result()
    assert reply.done and "chunk149 " in reply.text
    times = [at for at, _ in reply.deltas]
    assert times[0] < began and times[-1] > ended, "the reply did not span the provision"
    longest = max(b - a for a, b in pairwise(times) if b > began and a < ended)
    assert longest < 2, f"the reply paused {longest:.1f} s; the gateway starts took {held:.1f} s"


@pytest.mark.contract("PORT-2")
def test_every_profile_has_its_own_port_and_key(stack):
    envs = [stack.profile_env(f"frank-{c}-{r}") for c in ("camp-a", "camp-b") for r in ("admin", "volunteer")]
    assert len({e["API_SERVER_PORT"] for e in envs}) == 4
    assert len({e["API_SERVER_KEY"] for e in envs}) == 4
    for env in envs:
        assert stack.gateway_request(env["API_SERVER_PORT"], env["API_SERVER_KEY"]) == 200
        assert stack.gateway_request(env["API_SERVER_PORT"], "wrong") == 401


@pytest.mark.contract("PORT-3")
def test_gateways_listen_on_loopback_only(stack):
    loopback = ("0100007F", "00000000000000000000000001000000")
    assert {port for address, port, _owner in stack.listeners() if address not in loopback} == {8910}


