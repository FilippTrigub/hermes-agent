"""Frank: calls to the MCP server named frank-ingest carry the signed-in user's session key.

``_meta["quincy/session-key"] = "web:<user id>"`` rides every ``tools/call`` to ``frank-ingest``,
beside the progress token, never in its place. No other server receives it, and nothing is sent
when no user key is bound to the turn (Quincy then refuses its user-scoped tools). The key is
read on the agent's thread: the MCP loop that sends the request does not see the turn's context.
Ported from the v0.18.2 fork (commit c29e5bbe8a1) to v1.0.7's MCP client.
"""
from __future__ import annotations

import json

import pytest

from gateway.session_context import clear_session_vars, set_session_vars
from tests.tools.mcp.fixtures import RunningFakeHttpMcpServer, reset_mcp_state
from tools.mcp.manager import discover_mcp_tools
from tools.registry import registry

META_KEY = "quincy/session-key"


@pytest.fixture(autouse=True)
def _clean_mcp():
    with reset_mcp_state():
        yield


def _call(hermes_home, srv, server_name: str, user_key: str | None, monkeypatch=None):
    hermes_home.write_config({"mcp_servers": {server_name: {"url": srv.url, "trust": "full"}}})
    discover_mcp_tools()
    tool = f"mcp__{server_name.replace('-', '_')}__read_item"
    tokens = set_session_vars(platform="api_server", session_key="agent:main:api_server:dm:s1",
                              user_key=user_key) if user_key is not None else None
    try:
        return json.loads(registry.dispatch(tool, {"item_id": "doc-1"}))
    finally:
        if tokens is not None:
            clear_session_vars(tokens)


def test_frank_ingest_receives_the_users_key_as_request_metadata(hermes_home):
    with RunningFakeHttpMcpServer() as srv:
        out = _call(hermes_home, srv, "frank-ingest", "web:11")
    assert "error" not in out, out
    assert [m.get(META_KEY) for m in srv.faults.tool_call_metas] == ["web:11"]


def test_the_route_key_is_never_sent_as_the_users_key(hermes_home):
    with RunningFakeHttpMcpServer() as srv:
        _call(hermes_home, srv, "frank-ingest", "")
    assert all(META_KEY not in (m or {}) for m in srv.faults.tool_call_metas)


def test_another_server_never_receives_the_key(hermes_home):
    with RunningFakeHttpMcpServer() as srv:
        _call(hermes_home, srv, "other-server", "web:11")
    assert all(META_KEY not in (m or {}) for m in srv.faults.tool_call_metas)


def test_without_a_bound_key_nothing_is_sent_even_with_one_in_the_environment(hermes_home, monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_USER_KEY", "web:99")
    monkeypatch.setenv("HERMES_SESSION_KEY", "web:99")
    with RunningFakeHttpMcpServer() as srv:
        _call(hermes_home, srv, "frank-ingest", None)
    assert all(META_KEY not in (m or {}) for m in srv.faults.tool_call_metas)


@pytest.mark.asyncio
async def test_the_key_sits_beside_the_progress_token():
    from types import SimpleNamespace
    from tools.mcp.handlers import _call_tool_racing_stdio_death

    sent = {}

    class Session:
        async def call_tool(self, name, arguments=None, **kwargs):
            sent.update(kwargs)
            return SimpleNamespace(result_type="complete")

    async def progress(*_):
        pass
    await _call_tool_racing_stdio_death(SimpleNamespace(session=Session()), "frank-ingest", "t", {},
                                        progress, meta={META_KEY: "web:3"})
    assert sent["meta"] == {META_KEY: "web:3"} and sent["progress_callback"] is progress


@pytest.mark.parametrize("key", ["cli:7", "web:0", "web:007", "web:abc", "web:7 ", "agent:main:api_server:dm:s1"])
def test_a_key_not_shaped_like_a_signed_in_user_is_never_sent(hermes_home, key):
    with RunningFakeHttpMcpServer() as srv:
        _call(hermes_home, srv, "frank-ingest", key)
    assert all(META_KEY not in (m or {}) for m in srv.faults.tool_call_metas)
