"""The session key reaches the frank-ingest MCP server as request metadata.

Hermes attaches ``_meta["quincy/session-key"] = <HERMES_SESSION_KEY>`` to every
``tools/call`` it sends to the server named ``frank-ingest``, and to no other
server. The key is read in the tool handler, on the agent's thread, because the
MCP event loop that actually sends the request does not see the request's
context variables.
"""

import asyncio
import concurrent.futures
import contextvars
import json
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from gateway.session_context import clear_session_vars, set_session_vars
from tools import mcp_tool

META_KEY = "quincy/session-key"


class _Result:
    def __init__(self, text: str):
        self.content = [SimpleNamespace(type="text", text=text)]
        self.isError = False
        self.structuredContent = None


class _RecordingSession:
    """Stands in for ``mcp.ClientSession``; remembers the ``meta`` of each call."""

    def __init__(self, delay: float = 0.0):
        self.calls: list[dict] = []
        self.delay = delay

    async def call_tool(self, name, arguments=None, **kwargs):
        self.calls.append({"name": name, "arguments": arguments, "meta": kwargs.get("meta")})
        if self.delay:
            await asyncio.sleep(self.delay)
        return _Result(json.dumps({"seen_meta": kwargs.get("meta")}))


@pytest.fixture
def mcp_loop():
    """A background loop whose tasks run in an EMPTY context, like the real MCP loop.

    Anything the handler only reads once it is on this loop finds no session
    variables at all, so a test fails if the key is read in the wrong place.
    """
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()

    def run_on_loop(coro_or_factory, timeout=30):
        coro = coro_or_factory() if callable(coro_or_factory) else coro_or_factory
        done: concurrent.futures.Future = concurrent.futures.Future()

        def start():
            task = loop.create_task(coro, context=contextvars.Context())

            def finish(t):
                if t.cancelled():
                    done.cancel()
                elif t.exception() is not None:
                    done.set_exception(t.exception())
                else:
                    done.set_result(t.result())

            task.add_done_callback(finish)

        loop.call_soon_threadsafe(start)
        return done.result(timeout)

    with patch("tools.mcp_tool._run_on_mcp_loop", side_effect=run_on_loop):
        yield loop
    loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=5)
    loop.close()


def _install(name: str, session) -> None:
    mcp_tool._servers[name] = SimpleNamespace(session=session, _rpc_lock=asyncio.Lock())


@pytest.fixture
def servers():
    saved = dict(mcp_tool._servers)
    mcp_tool._servers.clear()
    yield
    mcp_tool._servers.clear()
    mcp_tool._servers.update(saved)


def _call_as(session_key, server_name="frank-ingest", tool="get_my_lists"):
    """Call the tool the way the gateway does: inside a bound session."""
    tokens = set_session_vars(platform="api_server", session_key=session_key)
    try:
        return mcp_tool._make_tool_handler(server_name, tool, 30.0)({"list_id": "x"})
    finally:
        clear_session_vars(tokens)


def test_frank_ingest_receives_the_session_key_as_metadata(mcp_loop, servers):
    session = _RecordingSession()
    _install("frank-ingest", session)

    _call_as("web:11")

    assert session.calls == [
        {"name": "get_my_lists", "arguments": {"list_id": "x"}, "meta": {META_KEY: "web:11"}}
    ]


def test_another_mcp_server_never_receives_the_session_key(mcp_loop, servers):
    other = _RecordingSession()
    _install("some-other-server", other)

    _call_as("web:11", server_name="some-other-server")

    assert len(other.calls) == 1
    assert other.calls[0]["meta"] is None


def test_no_metadata_is_sent_without_a_session_key(mcp_loop, servers, monkeypatch):
    session = _RecordingSession()
    _install("frank-ingest", session)
    # A process-wide value must not stand in for the request's own session.
    monkeypatch.setenv("HERMES_SESSION_KEY", "web:99")

    mcp_tool._make_tool_handler("frank-ingest", "get_my_lists", 30.0)({})
    _call_as("")

    assert [c["meta"] for c in session.calls] == [None, None]


def test_two_chats_at_once_each_send_their_own_key(mcp_loop, servers):
    session = _RecordingSession(delay=0.05)
    _install("frank-ingest", session)
    keys = [f"web:{n}" for n in range(1, 9)]
    start = threading.Barrier(len(keys))
    replies: dict[str, str] = {}

    def chat(key):
        start.wait()
        replies[key] = _call_as(key, tool=f"tool-for-{key}")

    threads = [threading.Thread(target=chat, args=(k,)) for k in keys]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    for call in session.calls:
        assert call["meta"] == {META_KEY: call["name"].removeprefix("tool-for-")}
    for key, reply in replies.items():
        assert json.loads(json.loads(reply)["result"])["seen_meta"] == {META_KEY: key}
    assert len(session.calls) == len(keys)


def test_the_installed_mcp_sdk_puts_the_metadata_in_the_request(servers):
    """Against the real SDK: the server reads the key from the request's ``_meta``."""
    from mcp import types
    from mcp.server.lowlevel import Server
    from mcp.shared.memory import create_connected_server_and_client_session

    server = Server("frank-ingest")

    @server.list_tools()
    async def _list():
        return [types.Tool(name="whoami", description="", inputSchema={"type": "object"})]

    @server.call_tool()
    async def _call(name, arguments):
        meta = server.request_context.meta
        seen = meta.model_dump(by_alias=True).get(META_KEY) if meta else None
        return [types.TextContent(type="text", text=str(seen))]

    async def run():
        async with create_connected_server_and_client_session(server) as client:
            with_key = await client.call_tool("whoami", {}, meta={META_KEY: "web:11"})
            without = await client.call_tool("whoami", {})
            return with_key.content[0].text, without.content[0].text

    assert asyncio.run(run()) == ("web:11", "None")
