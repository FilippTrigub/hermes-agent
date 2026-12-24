"""Frank: each user gets their own derived chat session, even with the same opening.

Frank sends one fixed system prompt per role, so a session id derived only from the
system prompt and the first user message put two users who opened the same way into
one stored session. With ``X-Hermes-Session-Key`` present the key joins the seed.
"""
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp.test_utils import TestClient, TestServer

from gateway.platforms.api_server import _derive_chat_session_id
from tests.gateway.test_api_server import _create_app, auth_adapter  # noqa: F401  (fixture)


def test_same_opening_different_users_get_different_sessions():
    a = _derive_chat_session_id("sys", "hi", "web:7")
    b = _derive_chat_session_id("sys", "hi", "web:8")
    assert a != b and a.startswith("api-") and b.startswith("api-")


def test_same_user_same_opening_keeps_one_session():
    assert _derive_chat_session_id("sys", "hi", "web:7") == _derive_chat_session_id("sys", "hi", "web:7")


def test_without_a_key_the_id_is_unchanged():
    assert _derive_chat_session_id("sys", "hi", None) == _derive_chat_session_id("sys", "hi")


async def _session_for(cli, auth_adapter, key):
    result = {"final_response": "ok", "messages": [], "api_calls": 1}
    with patch.object(auth_adapter, "_run_agent", new_callable=AsyncMock) as run:
        run.return_value = (result, {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0})
        resp = await cli.post(
            "/v1/chat/completions",
            headers={"X-Hermes-Session-Key": key, "Authorization": "Bearer sk-secret"},
            json={"model": "hermes-agent", "messages": [
                {"role": "system", "content": "fixed prompt"},
                {"role": "user", "content": "Show my lists"}]},
        )
        assert resp.status == 200
        return run.call_args.kwargs["session_id"]


@pytest.mark.asyncio
async def test_chat_completions_route_keeps_users_apart(auth_adapter):  # noqa: F811
    async with TestClient(TestServer(_create_app(auth_adapter))) as cli:
        first = await _session_for(cli, auth_adapter, "web:7")
        second = await _session_for(cli, auth_adapter, "web:8")
        again = await _session_for(cli, auth_adapter, "web:7")
    assert first != second
    assert first == again
