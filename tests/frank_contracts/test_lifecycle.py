"""BOOT-*, SEC-4: restarts, crashes and redeploys need no operator."""
import pytest
from harness import Stack, docker, image_from_env, tool_names, wait_for

PROFILES = [("camp-a", "admin"), ("camp-a", "volunteer")]


def ports(s):
    return {p: s.profile_env(f"frank-{p[0]}-{p[1]}")["API_SERVER_PORT"] for p in PROFILES}


def assert_all_answer(s, text="SAY:back", timeout=120):
    for slug, role in PROFILES:
        assert s.chat_when_ready(slug, role, text, timeout=timeout).text == text[4:]


def gateway_pid(s, role="admin") -> int | None:
    """The supervised process, as s6 reports it. v1 moved the gateway slots to their own directory."""
    out = s.sh(f"for d in /run/hermes-service /run/service; do if [ -d $d/gateway-frank-camp-a-{role} ]; then "
               f"/command/s6-svstat -o pid $d/gateway-frank-camp-a-{role}; exit; fi; done; exit 1")
    return int(out) if int(out) > 0 else None


@pytest.fixture
def ready(fresh_stack):
    fresh_stack.provision("camp-a")
    assert_all_answer(fresh_stack)
    return fresh_stack


@pytest.mark.contract("BOOT-1")
def test_container_restart(ready):
    before = ports(ready)
    ready.restart()
    assert_all_answer(ready)
    assert ports(ready) == before


@pytest.mark.contract("BOOT-2", "DATA-1")
def test_container_recreated_on_the_same_volume(ready):
    before = ports(ready)
    count = ready.sql("frank-camp-a-admin", "select count(*) from messages")[0][0]
    ready.recreate()
    assert ready.sql("frank-camp-a-admin", "select count(*) from messages")[0][0] >= count > 0
    assert_all_answer(ready)
    assert ports(ready) == before


@pytest.mark.contract("BOOT-3")
def test_hard_kill_of_the_whole_container(ready):
    docker("kill", ready.name)
    docker("start", ready.name)
    ready.wait_healthy()
    assert_all_answer(ready)
    assert ready.sql("frank-camp-a-admin", "pragma integrity_check") == [["ok"]]


@pytest.mark.contract("BOOT-4")
def test_a_crashed_gateway_comes_back_alone(ready):
    other = gateway_pid(ready, "volunteer")
    ready.sh(f"kill -9 {gateway_pid(ready)}")
    assert_all_answer(ready)
    assert gateway_pid(ready, "volunteer") == other


@pytest.mark.contract("BOOT-5")
def test_a_crashed_frank_control_comes_back(ready):
    ready.sh("kill -9 $(/command/s6-svstat -o pid /run/service/frank-control)")
    ready.wait_healthy(60)
    assert_all_answer(ready)


@pytest.mark.contract("BOOT-6", "SEC-4")
def test_documented_gateway_restart_applies_a_refreshed_tool_list(ready):
    """docs/azure-deployment.md: after a refresh that changes tools, restart that gateway."""
    name = "frank-camp-a-volunteer"
    ready.py(f"import yaml; p='/opt/data/profiles/{name}/config.yaml'; c=yaml.safe_load(open(p))\n"
             "c['mcp_servers']['frank-ingest']['tools']['include']=['get_my_lists']; del c['platform_toolsets']\n"
             "open(p,'w').write(yaml.safe_dump(c))")
    ready.sh(f"chown hermes:hermes /opt/data/profiles/{name}/config.yaml")
    ready.provision("camp-a", refresh=True)
    pid = gateway_pid(ready, "volunteer")
    docker("exec", "-e", "HERMES_NONINTERACTIVE=1", ready.name, "python", "-m", "hermes_cli.main", "-p", name,
           "gateway", "restart")
    wait_for(lambda: gateway_pid(ready, "volunteer") not in (None, pid), 60, "a new volunteer gateway process")
    ready.chat_when_ready("camp-a", "volunteer", "SAY:refreshed")
    names = tool_names(ready.model_calls("SAY:refreshed")[-1])
    assert {"submit_result", "get_list_voters", "get_my_lists"} <= {n.rsplit("__", 1)[-1] for n in names}
    assert not names & {"terminal", "execute_code", "write_file", "patch"}
    assert {"read_file", "search_files"} <= names  # the allowlist's read-only file tools, confined


@pytest.fixture
def ready_without_recheck():
    """The re-check loop starts a stopped gateway whose lists pass (SEC-5); here only its start round runs."""
    s = Stack(image_from_env("FRANK_IMAGE"), env={"FRANK_RECHECK_INTERVAL_S": "3600"})
    try:
        s.up()
        s.provision("camp-a")
        assert_all_answer(s)
        yield s
    finally:
        s.down()


@pytest.mark.contract("BOOT-7")
def test_chat_to_a_dead_gateway_fails_without_text(ready_without_recheck):
    """hermes-chat.ts retries a broken stream only if no text reached the browser."""
    ready = ready_without_recheck
    docker("exec", "-e", "HERMES_NONINTERACTIVE=1", ready.name, "python", "-m", "hermes_cli.main", "-p",
           "frank-camp-a-admin", "gateway", "stop")
    wait_for(lambda: gateway_pid(ready) is None, 60, "gateway stop")

    def dead():
        try:
            reply = ready.chat("camp-a", "admin", "SAY:no")
        except Exception:  # noqa: BLE001 - a broken transport is the expected shape
            return True
        return not reply.text and not reply.done
    wait_for(dead, 30, "chat to fail once the gateway is down")
    assert ready.chat("camp-a", "volunteer", "SAY:alive").text == "alive"


@pytest.mark.contract("BOOT-8", "ISO-1")
def test_campaign_tools_stay_offered_long_after_boot(ready):
    """v1.0.7 dropped every MCP tool a few seconds after start; the first turn still had them."""
    import time
    ready.restart()
    ready.chat_when_ready("camp-a", "volunteer")
    for i in range(12):
        ready.chat("camp-a", "volunteer", f"SAY:turn{i}x")
        names = {n.rsplit("__", 1)[-1] for n in tool_names(ready.model_calls(f"turn{i}x")[-1])}
        assert {"get_my_lists", "get_list_voters", "submit_result"} <= names, f"turn {i}: {names}"
        time.sleep(5)


@pytest.mark.contract("SEC-5")
def test_an_assistant_whose_tool_lists_cannot_be_applied_does_not_start(ready):
    """A second MCP server, a tool source beyond the campaign tools: that assistant stays down."""
    name = "frank-camp-a-volunteer"

    def edit(change):
        ready.py(f"import yaml; p='/opt/data/profiles/{name}/config.yaml'; c=yaml.safe_load(open(p))\n"
                 f"{change}\nopen(p,'w').write(yaml.safe_dump(c))")
        ready.sh(f"chown hermes:hermes /opt/data/profiles/{name}/config.yaml")
    edit("c['mcp_servers']['other'] = {'url': 'http://app.frank.test:9000/api/mcp'}")
    ready.restart()
    assert ready.chat_when_ready("camp-a", "admin", "SAY:admin up", timeout=120).text == "admin up"
    assert "tool lists not applied" in docker("logs", ready.name)
    assert "mcp_servers must name only frank-ingest" in ready.sh(f"cat /opt/data/profiles/{name}/gateway.parked")
    import time
    time.sleep(20)
    assert gateway_pid(ready, "volunteer") is None
    assert ready.chat("camp-a", "volunteer", "SAY:should not answer").text == ""
    # A refresh cannot make these lists valid: it answers 500 and the assistant stays parked.
    from harness import http, SECRET, MCP_URL
    status, _ = http("POST", ready.url + "/frank/provision", {"campaign_id": "camp-a", "campaign_slug": "camp-a",
                     "mcp_url": MCP_URL, "mcp_api_key": "mcpkey-camp-a", "refresh": True}, SECRET)
    assert status == 500
    # Fixed by hand, it starts again at the next container start.
    edit("c['mcp_servers'].pop('other')")
    ready.restart()
    assert ready.chat_when_ready("camp-a", "volunteer", "SAY:volunteer up", timeout=180).text == "volunteer up"


@pytest.mark.contract("SEC-5")
def test_a_release_that_changes_a_roles_campaign_tools_re_applies_them(ready):
    """Not parked: the current release's list is written back before the lists are verified."""
    name = "frank-camp-a-volunteer"
    ready.py(f"import yaml; p='/opt/data/profiles/{name}/config.yaml'; c=yaml.safe_load(open(p))\n"
             "c['mcp_servers']['frank-ingest']['tools']['include'].append('distribute_lists')\n"
             "open(p,'w').write(yaml.safe_dump(c))")
    ready.sh(f"chown hermes:hermes /opt/data/profiles/{name}/config.yaml")
    ready.restart()
    assert ready.chat_when_ready("camp-a", "volunteer", "SAY:volunteer up", timeout=180).text == "volunteer up"
    assert "distribute_lists" not in str(ready.config(name)["mcp_servers"]["frank-ingest"]["tools"]["include"])
