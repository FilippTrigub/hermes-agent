"""A provision runs off the event loop, one at a time: other requests are answered while a gateway
start runs, and what the single loop used to rule out (two provisions at once, a caller that goes away
half way, a park just before a chat is passed on) stays ruled out."""
import asyncio
import logging
import threading

import httpx
import pytest

SECRET = "s" * 64
AUTH = {"Authorization": f"Bearer {SECRET}"}
WAIT_S = 10  # an upper bound for things that take milliseconds


class Starts:
    """Stands in for ``gateway start``. ``hold(name)`` makes that start block until ``release()``."""

    def __init__(self):
        self.calls, self.running, self.most_at_once = [], 0, 0
        self.up, self.failing = set(), set()
        self._held, self._entered, self._go = None, threading.Event(), threading.Event()
        self._guard = threading.Lock()

    def hold(self, name):
        self._held = name

    def release(self):
        self._go.set()

    def __call__(self, name):
        with self._guard:
            self.calls.append(name)
            self.running += 1
            self.most_at_once = max(self.most_at_once, self.running)
        try:
            if name == self._held:
                self._entered.set()
                assert self._go.wait(WAIT_S), "the held start was never released"
            if name in self.failing:
                raise OSError("start failed")
            self.up.add(name)
        finally:
            with self._guard:
                self.running -= 1

    async def entered(self):
        # Also bounds a start that wrongly runs on the loop: the wait above then fails the provision.
        assert await asyncio.to_thread(self._entered.wait, WAIT_S), "the start was never reached"
        assert not self._go.is_set()


@pytest.fixture
def frank(monkeypatch, tmp_path):
    monkeypatch.setenv("FRANK_PROVISION_SECRET", SECRET)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("FRANK_MAX_CAMPAIGNS", raising=False)
    from frank_control import app as app_mod, profile_policy
    starts = Starts()

    def start(name):  # like `gateway start`: the slot comes up and records running
        starts(name)
        profile_policy._set_desired_state(tmp_path / "profiles" / name, "running")
    monkeypatch.setattr(app_mod, "_start_gateway", start)
    monkeypatch.setattr(app_mod, "_stop_gateway", lambda name: starts.up.discard(name) or True)
    monkeypatch.setattr(app_mod, "_gateway_up", lambda name: name in starts.up)
    monkeypatch.setattr(app_mod, "_provision_lock", asyncio.Lock())  # each test has its own loop

    async def no_wait(ports):
        return None
    monkeypatch.setattr(app_mod, "_wait_until_listening", no_wait)
    yield app_mod, tmp_path, starts
    starts.release()


def _client(app_mod):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app_mod.app), base_url="http://frank", headers=AUTH)


def _provision(client, slug, **extra):
    return client.post("/frank/provision", json={
        "campaign_id": slug, "campaign_slug": slug, "mcp_url": "https://app.example.invalid/api/mcp",
        "mcp_api_key": f"key-{slug}", **extra})


def _chat(client, slug, *, stream):
    return client.post("/frank/chat", json={
        "campaign_slug": slug, "role": "admin", "session_key": "web:1",
        "body": {"messages": [{"role": "user", "content": "hi"}], "stream": stream}})


def _env(app_mod, home, name):
    return app_mod._read_env(home / "profiles" / name)


class _Upstream:
    """A gateway that answers every request with three chunks, on the port of the profile's .env."""

    def __init__(self, port):
        self.port, self.requests = port, 0

    async def _serve(self, reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        self.requests += 1
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n")
        for part in (b'{"text":', b' "still', b' here"}'):
            writer.write(part)
            await writer.drain()
            await asyncio.sleep(0.01)
        writer.close()

    async def __aenter__(self):
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", self.port)
        return self

    async def __aexit__(self, *exc):
        self._server.close()


def _free_port():
    import socket
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _give_free_port(app_mod, home, name):
    """The allocated port may be in use on the machine the test runs on."""
    port = _free_port()
    app_mod._write_env(home / "profiles" / name, {"API_SERVER_PORT": str(port)})
    return port


# -- the loop stays free --------------------------------------------------------------------------

def test_other_requests_are_answered_while_a_start_is_held(frank):
    app_mod, home, starts = frank

    async def scenario():
        async with _client(app_mod) as client:
            assert (await _provision(client, "camp-a")).status_code == 200
            port = _give_free_port(app_mod, home, "frank-camp-a-admin")
            starts.hold("frank-camp-b-admin")
            pending = asyncio.create_task(_provision(client, "camp-b"))
            await starts.entered()
            async with _Upstream(port):
                health = await client.get("/health")
                capacity = await client.get("/frank/capacity")
                streamed = await _chat(client, "camp-a", stream=True)
                whole = await _chat(client, "camp-a", stream=False)
            missing = await _chat(client, "camp-c", stream=True)
            assert not pending.done() and starts.running == 1  # all of the above happened during the start
            starts.release()
            return health, capacity, streamed, whole, missing, await pending

    health, capacity, streamed, whole, missing, provisioned = asyncio.run(scenario())
    assert health.json()["ok"] is True
    assert capacity.json()["used"] == 2 and capacity.json()["gateways_running"] == 2
    assert streamed.status_code == 200 and streamed.text == '{"text": "still here"}'
    assert whole.json() == {"text": "still here"}
    assert missing.status_code == 404
    assert provisioned.status_code == 200 and provisioned.json()["ok"] is True


def test_waiting_for_the_recheck_loop_does_not_hold_other_requests(frank):
    from frank_control import reconcile
    app_mod, _, starts = frank

    async def scenario():
        async with _client(app_mod) as client:
            with reconcile.profile_lock("frank-camp-a-admin"):  # the loop is busy with this profile
                pending = asyncio.create_task(_provision(client, "camp-a"))
                await asyncio.sleep(0.1)
                health = await client.get("/health")
                assert not pending.done() and starts.calls == []
            return health, await pending

    health, provisioned = asyncio.run(scenario())
    assert health.status_code == 200 and provisioned.status_code == 200


def test_a_wrong_secret_or_slug_is_refused_without_waiting_for_a_running_start(frank):
    app_mod, _, starts = frank

    async def scenario():
        async with _client(app_mod) as client:
            starts.hold("frank-camp-a-admin")
            pending = asyncio.create_task(_provision(client, "camp-a"))
            await starts.entered()
            wrong = await client.post("/frank/provision", headers={"Authorization": "Bearer no"}, json={
                "campaign_id": "x", "campaign_slug": "x", "mcp_url": "u", "mcp_api_key": "k"})
            bad = await _provision(client, "../etc")
            assert not pending.done()
            starts.release()
            await pending
            return wrong.status_code, bad.status_code

    assert asyncio.run(scenario()) == (401, 400)


# -- provisions never overlap ---------------------------------------------------------------------

def test_provisions_run_one_at_a_time_and_never_share_a_port(frank):
    app_mod, home, starts = frank

    async def scenario():
        async with _client(app_mod) as client:
            starts.hold("frank-camp-a-admin")
            pending = [asyncio.create_task(_provision(client, f"camp-{c}")) for c in "abcd"]
            await starts.entered()
            await asyncio.sleep(0.1)
            assert starts.calls == ["frank-camp-a-admin"]
            assert not (home / "profiles" / "frank-camp-b-admin").exists()
            starts.release()
            return await asyncio.gather(*pending)

    responses = asyncio.run(scenario())
    assert [r.status_code for r in responses] == [200] * 4
    assert starts.most_at_once == 1
    envs = [_env(app_mod, home, p.name) for p in (home / "profiles").glob("frank-*")]
    assert len(envs) == 8
    assert len({e["API_SERVER_PORT"] for e in envs}) == 8 and len({e["API_SERVER_KEY"] for e in envs}) == 8


def test_two_new_campaigns_cannot_both_take_the_last_slot(frank, monkeypatch):
    app_mod, home, _ = frank
    monkeypatch.setenv("FRANK_MAX_CAMPAIGNS", "2")

    async def scenario():
        async with _client(app_mod) as client:
            assert (await _provision(client, "camp-a")).status_code == 200
            return await asyncio.gather(_provision(client, "camp-b"), _provision(client, "camp-c"))

    responses = asyncio.run(scenario())
    assert sorted(r.status_code for r in responses) == [200, 503]
    [refused] = [r for r in responses if r.status_code == 503]
    assert refused.json() == {"detail": {"reason": "capacity", "cap": 2, "used": 2}}
    assert len(list((home / "profiles").glob("frank-*-admin"))) == 2


def test_the_same_new_campaign_twice_at_the_last_slot_is_created_once(frank, monkeypatch):
    app_mod, _, starts = frank
    monkeypatch.setenv("FRANK_MAX_CAMPAIGNS", "1")

    async def scenario():
        async with _client(app_mod) as client:
            return await asyncio.gather(_provision(client, "camp-a"), _provision(client, "camp-a"))

    first, second = asyncio.run(scenario())
    assert (first.status_code, second.status_code) == (200, 200)
    assert [p["already_existed"] for p in first.json()["profiles"].values()] == [False, False]
    assert [p["already_existed"] for p in second.json()["profiles"].values()] == [True, True]
    assert starts.calls == ["frank-camp-a-admin", "frank-camp-a-volunteer"]


# -- a caller that goes away ----------------------------------------------------------------------

def _request(app_mod, slug):
    """The handler itself: cancelling this task is what a cancelled request does to it."""
    from starlette.requests import Request
    request = Request({"type": "http", "headers": [(b"authorization", f"Bearer {SECRET}".encode())]})
    body = app_mod.ProvisionRequest(campaign_id=slug, campaign_slug=slug, mcp_api_key=f"key-{slug}",
                                    mcp_url="https://app.example.invalid/api/mcp")
    return asyncio.create_task(app_mod.provision(body, request))


async def _cancel(task):
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_a_cancelled_provision_finishes_before_the_next_one_begins(frank):
    app_mod, home, starts = frank

    async def scenario():
        starts.hold("frank-camp-a-admin")
        gone = _request(app_mod, "camp-a")
        await starts.entered()
        await _cancel(gone)
        async with _client(app_mod) as client:
            # The other campaign first: the same one would also be kept waiting by its profile's lock.
            other = asyncio.create_task(_provision(client, "camp-b"))
            retry = asyncio.create_task(_provision(client, "camp-a"))
            await asyncio.sleep(0.1)
            assert starts.calls == ["frank-camp-a-admin"]  # the cancelled one still has the lock
            assert not (home / "profiles" / "frank-camp-b-admin").exists()
            starts.release()
            return await retry, await other

    retry, other = asyncio.run(scenario())
    assert retry.status_code == 200 and other.status_code == 200
    assert [p["already_existed"] for p in retry.json()["profiles"].values()] == [True, True]
    assert starts.most_at_once == 1 and len(starts.calls) == 4  # nothing was started twice
    assert {_env(app_mod, home, f"frank-camp-a-{r}")["API_SERVER_HOST"] for r in ("admin", "volunteer")} == {"127.0.0.1"}


def test_a_retry_repairs_a_cancelled_provision_whose_start_failed(frank):
    app_mod, _, starts = frank
    starts.failing.add("frank-camp-a-admin")

    async def scenario():
        starts.hold("frank-camp-a-admin")
        gone = _request(app_mod, "camp-a")
        await starts.entered()
        await _cancel(gone)
        starts.release()
        async with _client(app_mod) as client:
            still = await _provision(client, "camp-a")
            starts.failing.clear()
            return still, await _provision(client, "camp-a")

    still, repaired = asyncio.run(scenario())
    assert still.status_code == 500
    assert still.json()["roles"] == [{"role": "admin", "ok": False, "code": "start_failed"}, {"role": "volunteer", "ok": True}]
    assert repaired.status_code == 200 and "frank-camp-a-admin" in starts.up


def test_a_provision_cancelled_while_it_waits_its_turn_leaves_the_lock_usable(frank):
    app_mod, _, starts = frank

    async def scenario():
        async with _client(app_mod) as client:
            starts.hold("frank-camp-a-admin")
            running = asyncio.create_task(_provision(client, "camp-a"))
            await starts.entered()
            waiting = _request(app_mod, "camp-b")
            await asyncio.sleep(0.05)
            await _cancel(waiting)
            starts.release()
            return await running, await asyncio.wait_for(_provision(client, "camp-b"), WAIT_S)

    running, retry = asyncio.run(scenario())
    assert running.status_code == 200 and retry.status_code == 200
    assert starts.most_at_once == 1 and len(starts.calls) == 4


def test_a_loop_that_closes_during_a_start_waits_for_it_and_begins_no_other(frank):
    """What a service stop does after its last request: every task is cancelled, then the threads end."""
    app_mod, home, starts = frank

    async def scenario():
        starts.hold("frank-camp-a-volunteer")
        _request(app_mod, "camp-a")
        await starts.entered()
        _request(app_mod, "camp-b")
        await asyncio.sleep(0.05)
        threading.Timer(0.2, starts.release).start()

    asyncio.run(scenario())
    assert starts.up == {"frank-camp-a-admin", "frank-camp-a-volunteer"}
    assert not (home / "profiles" / "frank-camp-b-admin").exists()


# -- a profile that is only half there -------------------------------------------------------------

def test_a_chat_to_a_profile_being_created_gets_the_answer_frank_ingest_repairs(frank, monkeypatch):
    """404 "not provisioned": frank-ingest then provisions, which waits its turn, and asks again."""
    app_mod, _, _ = frank
    reached, go = threading.Event(), threading.Event()
    write = app_mod._write_mcp_and_model

    def held_write(path, **kwargs):  # the folder exists, its port and key do not
        reached.set()
        assert go.wait(WAIT_S)
        write(path, **kwargs)
    monkeypatch.setattr(app_mod, "_write_mcp_and_model", held_write)

    async def scenario():
        async with _client(app_mod) as client:
            pending = asyncio.create_task(_provision(client, "camp-a"))
            assert await asyncio.to_thread(reached.wait, WAIT_S)
            answer = await _chat(client, "camp-a", stream=True)
            go.set()
            return answer, await pending

    answer, provisioned = asyncio.run(scenario())
    assert (answer.status_code, answer.json()) == (404, {"detail": "profile frank-camp-a-admin not provisioned"})
    assert provisioned.status_code == 200


@pytest.mark.parametrize("step", ["_write_soul", "_write_mcp_and_model", "_allocate_port"])
@pytest.mark.parametrize("parked", [True, False])
def test_a_retry_completes_a_creation_that_was_cut_off(frank, monkeypatch, step, parked):
    """A service killed between creating the folder and writing the port. The next container start or
    re-check round parks what is left; the retry's key is the one written, so it counts as created."""
    import hermes_yaml as yaml
    from frank_control import profile_policy
    app_mod, home, starts = frank
    name, stopped = "frank-camp-a-admin", []
    monkeypatch.setattr(app_mod, "_stop_gateway", lambda n: stopped.append(n) or starts.up.discard(n) or True)

    class Killed(BaseException):
        pass

    def killed(*args, **kwargs):
        raise Killed

    async def scenario():
        with monkeypatch.context() as cut:
            cut.setattr(app_mod, step, killed)
            with pytest.raises(Killed):
                app_mod._provision_blocking(app_mod.ProvisionRequest(
                    campaign_id="camp-a", campaign_slug="camp-a", mcp_url="https://app.example.invalid/api/mcp",
                    mcp_api_key="first-key"), "camp-a", app_mod._HeldTimer(), 0.0)
        if parked:
            profile_policy.block_profile(home / "profiles" / name, "unfinished")
        async with _client(app_mod) as client:
            # A refresh's key is a placeholder: it completes nothing, but may start what is there.
            await _provision(client, "camp-a", refresh=True)
            assert "API_SERVER_PORT" not in _env(app_mod, home, name)
            was_up = name in starts.up
            starts.calls.clear()
            stopped.clear()
            return was_up, await _provision(client, "camp-a")

    was_up, retry = asyncio.run(scenario())
    # A gateway that came up without a port is stopped first: a start does nothing to a running one.
    assert was_up == (step == "_allocate_port") and stopped == ([name] if was_up else [])
    assert starts.calls == [name]
    assert retry.status_code == 200, retry.text
    entry = retry.json()["profiles"]["admin"]
    assert entry == {"name": name, "already_existed": False, "port": int(_env(app_mod, home, name)["API_SERVER_PORT"])}
    config = yaml.safe_load((home / "profiles" / name / "config.yaml").read_text())
    assert config["mcp_servers"]["frank-ingest"]["headers"]["x-api-key"] == "key-camp-a"
    assert name in starts.up and not profile_policy.is_blocked(home / "profiles" / name)


def test_a_refresh_never_shows_a_chat_an_empty_prompt(frank):
    """The gateway reads SOUL.md for every chat, also while a refresh rewrites it."""
    app_mod, home, _ = frank
    soul = home / "profiles" / "frank-camp-a-admin" / "SOUL.md"

    async def scenario():
        async with _client(app_mod) as client:
            assert (await _provision(client, "camp-a")).status_code == 200
            before = soul.stat().st_ino
            assert (await _provision(client, "camp-a", refresh=True)).status_code == 200
            return before, soul.stat().st_ino

    before, after = asyncio.run(scenario())
    assert before != after  # moved in place whole, not truncated and rewritten


# -- a park just before a chat is passed on -------------------------------------------------------

@pytest.mark.parametrize("stream", [True, False])
def test_a_profile_parked_while_the_chat_was_prepared_is_not_reached(frank, monkeypatch, stream):
    from frank_control import profile_policy
    app_mod, home, _ = frank
    profile_dir = home / "profiles" / "frank-camp-a-admin"

    async def scenario():
        async with _client(app_mod) as client:
            assert (await _provision(client, "camp-a")).status_code == 200
            port = _give_free_port(app_mod, home, "frank-camp-a-admin")
            read_env = app_mod._read_env

            def parked_meanwhile(directory):
                values = read_env(directory)
                profile_policy.block_profile(profile_dir, "parked by another thread")
                return values
            monkeypatch.setattr(app_mod, "_read_env", parked_meanwhile)
            async with _Upstream(port) as upstream:
                answer = await _chat(client, "camp-a", stream=stream)
                return answer, upstream.requests

    answer, reached = asyncio.run(scenario())
    assert reached == 0
    assert (answer.status_code, answer.json()) == (409, {"detail": "profile frank-camp-a-admin is parked"})


def test_a_profile_parked_after_the_answer_began_is_not_reached_either(frank, monkeypatch):
    """A stream's status goes out before its first byte is fetched, so this ends without text, as a
    chat to a gateway that is down does."""
    from hermes_cli import profiles as profiles_mod
    app_mod, home, _ = frank

    async def scenario():
        async with _client(app_mod) as client:
            assert (await _provision(client, "camp-a")).status_code == 200
            port = _give_free_port(app_mod, home, "frank-camp-a-admin")
            answers = iter([False, True])
            monkeypatch.setattr(profiles_mod, "profile_is_parked", lambda _dir: next(answers))
            async with _Upstream(port) as upstream:
                with pytest.raises(app_mod._ParkedMeanwhile):
                    await _chat(client, "camp-a", stream=True)
                return upstream.requests

    assert asyncio.run(scenario()) == 0


# -- what is reported -----------------------------------------------------------------------------

def test_waiting_for_another_provision_is_logged_and_not_counted_as_held(frank, caplog):
    app_mod, _, starts = frank
    caplog.set_level(logging.INFO, logger="frank_control")

    async def scenario():
        async with _client(app_mod) as client:
            starts.hold("frank-camp-a-admin")
            first = asyncio.create_task(_provision(client, "camp-a"))
            await starts.entered()
            second = asyncio.create_task(_provision(client, "camp-b"))
            await asyncio.sleep(0.3)
            starts.release()
            return await first, await second

    first, second = asyncio.run(scenario())
    assert first.json()["held_seconds"] >= 0.25 > second.json()["held_seconds"]
    lines = [r.getMessage() for r in caplog.records if "held=" in r.getMessage()]
    queued = [float(line.split(" queued=")[1].split("s")[0]) for line in lines]
    assert queued[0] < 0.25 <= queued[1]
