"""The re-check loop (frank_control/reconcile.py): every frank profile's tool lists are checked again
while frank-control runs, not only at container start, creation and refresh."""
import json
import subprocess
import threading
from pathlib import Path

import hermes_yaml as yaml
import pytest

from frank_control import profile_policy, reconcile
from frank_control.app import ADMIN_TOOLS, VOLUNTEER_TOOLS


class FakeGateways:
    """The gateways as s6 would see them; records every call that would spawn a process."""

    def __init__(self, up=()):
        self.up = set(up)
        self.calls = []
        self.stop_works = True

    def is_up(self, name):
        self.calls.append(("is_up", name))
        return name in self.up

    def is_listening(self, profile_dir):
        return profile_dir.name in self.up  # a TCP connect: no process, not recorded

    def stop(self, name):
        self.calls.append(("stop", name))
        if self.stop_works:
            self.up.discard(name)
        return self.stop_works

    def start(self, name):
        self.calls.append(("start", name))
        self.up.add(name)

    def gateway(self):
        return reconcile.Gateway(is_up=lambda n: self.is_up(n), is_listening=lambda d: self.is_listening(d),
                                 stop=lambda n: self.stop(n), start=lambda n: self.start(n))


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: tmp_path)
    return tmp_path


def _valid(home, name):
    tools = ADMIN_TOOLS if name.endswith("-admin") else VOLUNTEER_TOOLS
    profile = home / "profiles" / name
    profile.mkdir(parents=True)
    (profile / "config.yaml").write_text(yaml.safe_dump(
        {"model": {"default": "m"}, "mcp_servers": {"frank-ingest": {"url": "u", "tools": {"include": list(tools)}}}}))
    profile_policy.apply_profile_policy(profile)
    (profile / "gateway_state.json").write_text(json.dumps({"desired_state": "running"}))
    (profile / ".env").write_text("API_SERVER_PORT=21000\n")
    return profile


def _break(profile):
    cfg = yaml.safe_load((profile / "config.yaml").read_text())
    cfg["mcp_servers"]["other"] = {"url": "https://example.invalid/mcp"}
    (profile / "config.yaml").write_text(yaml.safe_dump(cfg))


def _fix(profile):
    cfg = yaml.safe_load((profile / "config.yaml").read_text())
    cfg["mcp_servers"].pop("other", None)
    (profile / "config.yaml").write_text(yaml.safe_dump(cfg))


def _state(profile):
    return json.loads((profile / "gateway_state.json").read_text())["desired_state"]


class Clock:
    def __init__(self):
        self.now = 500.0

    def __call__(self):
        return self.now


def _reconciler(home, gateways, clock=None):
    return reconcile.Reconciler(lambda: home / "profiles", gateways.gateway(), clock=clock or Clock())


@pytest.fixture
def no_spawn(monkeypatch):
    """Any real child process in the round fails the test."""
    def refuse(*a, **k):
        raise AssertionError(f"spawned a process: {a!r}")
    monkeypatch.setattr(subprocess.Popen, "__init__", refuse)


# -- failing lists ---------------------------------------------------------------------------------

def test_failing_lists_stop_the_gateway_and_block_it(home):
    profile = _valid(home, "frank-aaa-admin")
    gateways = FakeGateways(up={"frank-aaa-admin"})
    _break(profile)
    loop = _reconciler(home, gateways)
    loop.run_round()
    assert gateways.calls == [("is_up", "frank-aaa-admin"), ("stop", "frank-aaa-admin")]
    assert (profile / "gateway.parked").exists() and _state(profile) == "stopped"
    assert loop.health()["blocked"] == 1


def test_the_gateway_is_stopped_before_the_block_is_written(home, monkeypatch):
    profile = _valid(home, "frank-aaa-admin")
    gateways = FakeGateways(up={"frank-aaa-admin"})
    _break(profile)
    order = []
    real_block = profile_policy.block_profile
    monkeypatch.setattr(profile_policy, "block_profile", lambda d, r: order.append("block") or real_block(d, r))
    real_stop = gateways.stop
    gateways.stop = lambda name: order.append("stop") or real_stop(name)
    _reconciler(home, gateways).run_round()
    assert order == ["stop", "block"]


@pytest.mark.parametrize("breakage", ["yaml", "unreadable", "raises"])
def test_any_error_in_the_check_counts_as_failing(home, monkeypatch, breakage):
    profile = _valid(home, "frank-aaa-admin")
    gateways = FakeGateways(up={"frank-aaa-admin"})
    if breakage == "yaml":
        (profile / "config.yaml").write_text("a: [unclosed")
    elif breakage == "unreadable":
        (profile / "config.yaml").unlink()
        (profile / "config.yaml").mkdir()
    else:
        def hang(profile_dir):
            raise TimeoutError("read timed out")
        monkeypatch.setattr(profile_policy, "verify_tool_lists", hang)
    _reconciler(home, gateways).run_round()
    assert ("stop", "frank-aaa-admin") in gateways.calls and "frank-aaa-admin" not in gateways.up


def test_one_assistants_error_never_skips_the_others(home, monkeypatch):
    _valid(home, "frank-aaa-admin")
    second = _valid(home, "frank-bbb-admin")
    gateways = FakeGateways(up={"frank-aaa-admin", "frank-bbb-admin"})
    _break(second)
    real_is_blocked = profile_policy.is_blocked

    def explode(profile_dir):
        if profile_dir.name == "frank-aaa-admin":
            raise PermissionError("cannot stat")
        return real_is_blocked(profile_dir)
    monkeypatch.setattr(profile_policy, "is_blocked", explode)
    _reconciler(home, gateways).run_round()
    assert ("stop", "frank-bbb-admin") in gateways.calls


def test_a_read_only_folder_still_stops_the_gateway(home, monkeypatch):
    profile = _valid(home, "frank-aaa-admin")
    gateways = FakeGateways(up={"frank-aaa-admin"})
    _break(profile)

    def read_only(profile_dir, reason):
        raise OSError("desired_state stopped not written ([Errno 30] Read-only file system)")
    monkeypatch.setattr(profile_policy, "block_profile", read_only)
    loop = _reconciler(home, gateways)
    loop.run_round()
    assert "frank-aaa-admin" not in gateways.up
    assert loop.health()["blocked"] == 1


def test_a_down_gateway_is_not_stopped_again(home):
    profile = _valid(home, "frank-aaa-admin")
    gateways = FakeGateways()
    _break(profile)
    _reconciler(home, gateways).run_round()
    assert ("stop", "frank-aaa-admin") not in gateways.calls
    assert (profile / "gateway.parked").exists()


def test_failing_lists_never_recover(home):
    profile = _valid(home, "frank-aaa-admin")
    gateways = FakeGateways(up={"frank-aaa-admin"})
    _break(profile)
    loop = _reconciler(home, gateways)
    for _ in range(3):
        loop.run_round()
    assert not any(call[0] == "start" for call in gateways.calls)
    assert (profile / "gateway.parked").exists() and loop.health()["blocked"] == 1


def test_a_gateway_restarted_on_failing_lists_is_stopped_again(home, no_spawn):
    """s6 restarted it after a crash, or someone started it: the next round sees it listening."""
    profile = _valid(home, "frank-aaa-admin")
    gateways = FakeGateways(up={"frank-aaa-admin"})
    _break(profile)
    loop = _reconciler(home, gateways)
    loop.run_round()
    gateways.up.add("frank-aaa-admin")
    gateways.calls.clear()
    loop.run_round()
    assert gateways.calls == [("stop", "frank-aaa-admin")]


# -- recovery --------------------------------------------------------------------------------------

def test_passing_lists_recover_one_assistant_per_round(home):
    profiles = [_valid(home, n) for n in ("frank-aaa-admin", "frank-bbb-admin")]
    gateways = FakeGateways(up={"frank-aaa-admin", "frank-bbb-admin"})
    for p in profiles:
        _break(p)
    loop = _reconciler(home, gateways)
    loop.run_round()
    for p in profiles:
        _fix(p)
    gateways.calls.clear()
    loop.run_round()
    assert [c for c in gateways.calls if c[0] == "start"] == [("start", "frank-aaa-admin")]
    assert loop.health()["blocked"] == 1
    loop.run_round()
    assert [c for c in gateways.calls if c[0] == "start"] == [("start", "frank-aaa-admin"), ("start", "frank-bbb-admin")]
    assert loop.health()["blocked"] == 0
    for p in profiles:
        assert not (p / "gateway.parked").exists() and _state(p) == "running"


def test_lists_that_fail_again_right_before_the_start_are_not_started(home, monkeypatch):
    profile = _valid(home, "frank-aaa-admin")
    gateways = FakeGateways()
    _break(profile)
    loop = _reconciler(home, gateways)
    loop.run_round()
    _fix(profile)
    real_verify = profile_policy.verify_tool_lists
    seen = []

    def pass_then_fail(profile_dir):
        seen.append(profile_dir.name)
        if len(seen) > 1:
            raise profile_policy.ToolListError("changed again")
        return real_verify(profile_dir)
    monkeypatch.setattr(profile_policy, "verify_tool_lists", pass_then_fail)
    loop.run_round()
    assert len(seen) == 2 and not any(c[0] == "start" for c in gateways.calls)
    assert (profile / "gateway.parked").exists()


def test_a_park_file_that_cannot_be_removed_starts_it_and_is_retried(home, monkeypatch, caplog):
    import logging
    profile = _valid(home, "frank-aaa-admin")
    gateways = FakeGateways()
    _break(profile)
    loop = _reconciler(home, gateways)
    loop.run_round()
    _fix(profile)
    real_unlink = Path.unlink

    def refuse(self, *a, **k):
        if self.name == "gateway.parked":
            raise PermissionError(13, "Permission denied", str(self))
        return real_unlink(self, *a, **k)
    monkeypatch.setattr(Path, "unlink", refuse)
    caplog.set_level(logging.INFO, logger="frank_control")
    loop.run_round()
    assert ("start", "frank-aaa-admin") in gateways.calls and _state(profile) == "running"
    assert "frank-aaa-admin: tool lists valid, set to running, it will start; park file not removed, will retry" \
        in caplog.text
    assert loop.health()["blocked"] == 1
    monkeypatch.setattr(Path, "unlink", real_unlink)
    loop.run_round()
    assert not (profile / "gateway.parked").exists() and loop.health()["blocked"] == 0


def test_a_gateway_stopped_on_a_read_only_folder_starts_again_once_the_lists_pass(home, monkeypatch):
    """Nothing reached the disk, so only the loop's memory knows it stopped this gateway."""
    profile = _valid(home, "frank-aaa-admin")
    gateways = FakeGateways(up={"frank-aaa-admin"})
    _break(profile)

    def read_only(profile_dir, reason):
        raise OSError("read-only")
    monkeypatch.setattr(profile_policy, "block_profile", read_only)
    loop = _reconciler(home, gateways)
    loop.run_round()
    assert "frank-aaa-admin" not in gateways.up and not profile_policy.is_blocked(profile)
    _fix(profile)
    loop.run_round()
    assert "frank-aaa-admin" in gateways.up and loop.health()["blocked"] == 0


def test_a_start_that_fails_is_tried_again_next_round(home):
    profile = _valid(home, "frank-aaa-admin")
    gateways = FakeGateways(up={"frank-aaa-admin"})
    _break(profile)
    loop = _reconciler(home, gateways)
    loop.run_round()
    _fix(profile)
    real_start = gateways.start

    def fail(name):
        gateways.calls.append(("start", name))
        raise RuntimeError("gateway start timed out")
    gateways.start = fail
    loop.run_round()
    assert loop.health()["blocked"] == 1 and "frank-aaa-admin" not in gateways.up
    gateways.start = real_start
    loop.run_round()
    assert "frank-aaa-admin" in gateways.up and loop.health()["blocked"] == 0


# -- work only on change ---------------------------------------------------------------------------

def test_a_quiet_round_spawns_no_process(home, no_spawn):
    _valid(home, "frank-aaa-admin")
    broken = _valid(home, "frank-bbb-volunteer")
    gateways = FakeGateways(up={"frank-aaa-admin", "frank-bbb-volunteer"})
    _break(broken)
    loop = _reconciler(home, gateways)
    loop.run_round()  # bbb changes here: it is stopped
    gateways.calls.clear()
    loop.run_round()
    loop.run_round()
    assert gateways.calls == []


def test_a_quiet_round_rewrites_no_block_file(home, monkeypatch):
    profile = _valid(home, "frank-aaa-admin")
    gateways = FakeGateways()
    _break(profile)
    loop = _reconciler(home, gateways)
    loop.run_round()
    writes = []
    monkeypatch.setattr(profile_policy, "block_profile", lambda d, r: writes.append(d.name))
    loop.run_round()
    assert writes == []


# -- per-assistant lock ----------------------------------------------------------------------------

def test_the_round_waits_for_an_assistant_that_is_being_refreshed(home):
    first, second = _valid(home, "frank-aaa-admin"), _valid(home, "frank-bbb-admin")
    gateways = FakeGateways(up={"frank-aaa-admin", "frank-bbb-admin"})
    _break(first)
    _break(second)
    loop = _reconciler(home, gateways)
    lock = reconcile.profile_lock("frank-bbb-admin")
    lock.acquire()
    try:
        worker = threading.Thread(target=loop.run_round)
        worker.start()
        from tests.waiting import wait_until
        wait_until(lambda: ("stop", "frank-aaa-admin") in gateways.calls, timeout=5)  # not held up
        worker.join(0.2)
        assert ("stop", "frank-bbb-admin") not in gateways.calls and worker.is_alive()
    finally:
        lock.release()
    worker.join(5)
    assert ("stop", "frank-bbb-admin") in gateways.calls


def test_each_assistant_has_its_own_lock():
    assert reconcile.profile_lock("frank-aaa-admin") is reconcile.profile_lock("frank-aaa-admin")
    assert reconcile.profile_lock("frank-aaa-admin") is not reconcile.profile_lock("frank-bbb-admin")


# -- health ----------------------------------------------------------------------------------------

def test_health_counts_blocked_assistants_and_the_age_of_the_last_round(home):
    profile = _valid(home, "frank-aaa-admin")
    _valid(home, "frank-bbb-admin")
    _break(profile)
    clock = Clock()
    loop = _reconciler(home, FakeGateways(), clock)
    clock.now += 4
    assert loop.health() == {"ok": True, "blocked": 0, "checked_age_s": 4.0}  # no round yet: since start
    loop.run_round()
    clock.now += 12.5
    assert loop.health() == {"ok": True, "blocked": 1, "checked_age_s": 12.5}


def test_the_interval_is_one_setting_with_an_environment_override(monkeypatch):
    monkeypatch.delenv("FRANK_RECHECK_INTERVAL_S", raising=False)
    assert reconcile.recheck_interval_s() == reconcile.DEFAULT_RECHECK_INTERVAL_S == 60.0
    monkeypatch.setenv("FRANK_RECHECK_INTERVAL_S", "3")
    assert reconcile.recheck_interval_s() == 3.0
    for bad in ("0", "-1", "soon"):
        monkeypatch.setenv("FRANK_RECHECK_INTERVAL_S", bad)
        assert reconcile.recheck_interval_s() == 60.0


# -- a profile folder unblock_profile refuses stays parked; the round carries on -------------------

def test_a_symlinked_profile_folder_stays_parked_and_the_next_profile_is_still_recovered(home, caplog):
    import logging
    real = _valid(home / "elsewhere", "frank-aaa-admin")
    profile_policy.block_profile(real, "x")
    other = _valid(home, "frank-bbb-admin")
    profile_policy.block_profile(other, "x")
    (home / "profiles" / "frank-aaa-admin").symlink_to(real, target_is_directory=True)
    gateways = FakeGateways()
    loop = _reconciler(home, gateways)
    caplog.set_level(logging.INFO, logger="frank_control")
    loop.run_round()  # tries frank-aaa-admin first
    assert ("start", "frank-aaa-admin") not in gateways.calls
    assert (real / "gateway.parked").exists() and _state(real) == "stopped"
    assert "frank-aaa-admin: tool lists valid but it could not be unparked, it stays parked" in caplog.text
    assert loop.health()["blocked"] == 2
    loop.run_round()  # the next round moves on to the other one
    assert ("start", "frank-bbb-admin") in gateways.calls and not (other / "gateway.parked").exists()
    assert ("start", "frank-aaa-admin") not in gateways.calls and loop.health()["blocked"] == 1
