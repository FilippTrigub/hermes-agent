"""SEC-5 while frank-control runs: the re-check loop stops an assistant whose tool lists fail, and
starts it again once they pass. One shared container, a loop interval of a few seconds."""
import json

import pytest
from harness import Stack, docker, http, image_from_env, wait_for

INTERVAL_S = 3  # test setup only; production runs every 60 s
ROUND_S = 4 * INTERVAL_S + 10  # one round, plus a check that is slower on a loaded machine
NAME = "frank-camp-a-volunteer"
PROFILE = f"/opt/data/profiles/{NAME}"


def gateway_pid(s) -> int | None:
    out = s.sh(f"/command/s6-svstat -o pid /run/hermes-service/gateway-{NAME}")
    return int(out) if int(out) > 0 else None


def edit(s, change: str) -> None:
    s.py(f"import yaml; p='{PROFILE}/config.yaml'; c=yaml.safe_load(open(p))\n{change}\n"
         "open(p,'w').write(yaml.safe_dump(c))")
    s.sh(f"chown hermes:hermes {PROFILE}/config.yaml")


def break_lists(s) -> None:
    edit(s, "c['mcp_servers']['other'] = {'url': 'http://app.frank.test:9000/api/mcp'}")


def fix_lists(s) -> None:
    edit(s, "c['mcp_servers'].pop('other', None)")


def health(s) -> dict:
    status, text = http("GET", s.url + "/health", timeout=5)
    assert status == 200
    return json.loads(text)


def stopped_within_a_round(s) -> None:
    wait_for(lambda: gateway_pid(s) is None, ROUND_S, f"{NAME}'s gateway to be stopped")


def recovers(s) -> None:
    fix_lists(s)
    assert s.chat_when_ready("camp-a", "volunteer", "SAY:back", timeout=ROUND_S + 120).text == "back"
    wait_for(lambda: health(s)["blocked"] == 0, ROUND_S, "blocked to fall back to 0")


@pytest.fixture(scope="module")
def looping():
    s = Stack(image_from_env("FRANK_IMAGE"), env={"FRANK_RECHECK_INTERVAL_S": str(INTERVAL_S)})
    try:
        s.up()
        s.provision("camp-a")
        for role in ("admin", "volunteer"):
            s.chat_when_ready("camp-a", role)
        yield s
    finally:
        s.down()


@pytest.mark.contract("SEC-5", "API-1")
def test_the_recheck_loop_stops_an_assistant_whose_lists_break_while_it_runs(looping):
    assert health(looping)["blocked"] == 0
    break_lists(looping)
    stopped_within_a_round(looping)
    assert looping.chat("camp-a", "volunteer", "SAY:no").status == 409
    body = health(looping)
    assert set(body) == {"ok", "blocked", "checked_age_s"} and body["blocked"] == 1
    assert body["checked_age_s"] <= ROUND_S
    assert looping.chat("camp-a", "admin", "SAY:admin up").text == "admin up"  # the other assistant serves
    recovers(looping)


@pytest.mark.contract("SEC-5")
def test_a_gateway_restarted_on_hand_edited_lists_is_stopped(looping):
    """The s6 run script does no check: a crash restart comes back on whatever lists are on disk."""
    pid = gateway_pid(looping)
    break_lists(looping)
    looping.sh(f"kill -9 {pid}")
    stopped_within_a_round(looping)
    assert looping.sh(f"cat {PROFILE}/gateway.parked").startswith("frank: tool lists could not be applied:")
    recovers(looping)


@pytest.mark.contract("SEC-5", "BOOT-5")
def test_the_start_round_stops_a_broken_assistant_after_frank_control_is_killed(looping):
    """frank-control down while the lists break: nothing checks them until s6 brings it back, and then
    the first round runs before it answers a request."""
    looping.sh("/command/s6-svc -d /run/service/frank-control")
    wait_for(lambda: looping.sh("/command/s6-svstat -o up /run/service/frank-control") == "false", 30,
             "frank-control to go down")
    break_lists(looping)
    assert gateway_pid(looping) is not None  # still serving on the broken lists: nothing checked them
    looping.sh("/command/s6-svc -u /run/service/frank-control")
    looping.wait_healthy(60)
    assert gateway_pid(looping) is None
    assert health(looping)["blocked"] == 1
    recovers(looping)


@pytest.mark.contract("SEC-5")
def test_broken_lists_in_a_read_only_folder_are_still_stopped(looping):
    break_lists(looping)
    looping.sh(f"chmod a-w {PROFILE}")
    try:
        stopped_within_a_round(looping)
        assert looping.sh(f"test -e {PROFILE}/gateway.parked && echo yes || echo no") == "no"
        assert health(looping)["blocked"] == 1
    finally:
        looping.sh(f"chmod u+w {PROFILE}")
    recovers(looping)
    assert "tool lists not valid" in docker("logs", looping.name)


@pytest.mark.contract("SEC-5")
def test_a_gateway_stopped_by_hand_whose_lists_pass_is_started_again(looping):
    """Nobody stops an assistant on purpose: a stopped one with valid lists comes back within a round."""
    pid = gateway_pid(looping)
    docker("exec", "-e", "HERMES_NONINTERACTIVE=1", looping.name, "python", "-m", "hermes_cli.main", "-p", NAME,
           "gateway", "stop", "--yes")
    wait_for(lambda: gateway_pid(looping) not in (None, pid), ROUND_S + 60, "a new gateway process")
    assert looping.chat_when_ready("camp-a", "volunteer", "SAY:back", timeout=ROUND_S + 120).text == "back"
