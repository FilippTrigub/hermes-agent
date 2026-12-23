"""Frank: the API caller's ``X-Hermes-Session-Key`` (``web:<user id>``) reaches the turn as its own value.

Under session authority a chat turn runs on the session's internal route key
(``agent:main:api_server:dm:<id>``), so the header's value would otherwise never reach the tools
that need to know which signed-in user the turn is for (the frank-ingest MCP metadata, session
search). It rides the admission's settings and is bound beside the route key, never in its place.
"""
from types import SimpleNamespace

import pytest

from gateway.session_api_turn import admit_api_turn, api_session_vars
from gateway.session_context import (
    bound_session_key, bound_user_key, clear_session_vars, reset_session_vars, set_session_vars)
from tests.gateway.session_claims import claim


def test_the_user_key_is_bound_only_in_its_own_context(monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_USER_KEY", "web:99")
    reset_session_vars()
    assert bound_user_key() == ""
    tokens = set_session_vars(platform="api_server", session_key="agent:main:api_server:dm:s", user_key="web:5")
    assert bound_user_key() == "web:5"
    assert bound_session_key() == "agent:main:api_server:dm:s"
    clear_session_vars(tokens)
    assert bound_user_key() == ""


def test_binding_without_a_user_key_leaves_none():
    reset_session_vars()
    tokens = set_session_vars(platform="api_server", session_key="web:5")
    try:
        assert bound_user_key() == ""
    finally:
        clear_session_vars(tokens)


async def _executing(owner, ref, row, check):
    from gateway.session_ingress import execute_admission
    from gateway.session_results import execution_result

    async def handle(event):
        check()
        execution_result.get()["result"] = {"final_response": "ok"}
        return "ok"
    owner.runner._handle_message = handle
    return await execute_admission(owner, ref, claim(owner, ref, row))


@pytest.mark.asyncio
async def test_an_admitted_chat_turn_carries_the_callers_key(api, owner):
    _, ref, row = admit_api_turn(api, session_id="s7", gateway_session_key="web:7",
                                 user_message="hello", conversation_history=[])
    seen = {}
    assert await _executing(owner, ref, row, lambda: seen.update(api_session_vars())) == "ok"
    assert seen["user_key"] == "web:7"


@pytest.mark.asyncio
async def test_a_turn_without_the_header_has_no_user_key(api, owner):
    _, ref, row = admit_api_turn(api, session_id="anon", user_message="hello", conversation_history=[])
    seen = {}
    assert await _executing(owner, ref, row, lambda: seen.update(api_session_vars())) == "ok"
    assert not seen.get("user_key")


@pytest.mark.asyncio
async def test_the_turns_session_env_binds_the_user_key_beside_the_route(api, owner):
    from gateway.run import GatewayRunner

    _, ref, row = admit_api_turn(api, session_id="s8", gateway_session_key="web:8",
                                 user_message="hello", conversation_history=[])
    live = owner.sessions[ref.session_id]
    context = SimpleNamespace(source=live.source, session_key=live.route, session_id=ref.session_id,
                              actor_user_id=None, actor_user_name=None, turn_event=None)
    runner = SimpleNamespace(adapters={})
    seen = {}

    def check():
        tokens = GatewayRunner._set_session_env(runner, context)
        try:
            seen.update(user=bound_user_key(), route=bound_session_key())
        finally:
            clear_session_vars(tokens)
    assert await _executing(owner, ref, row, check) == "ok"
    assert seen == {"user": "web:8", "route": live.route}


# -- the owner of each API session ------------------------------------------------------------------

def _owner_of(owner, session_id):
    from persistence.sqlite.conversation._store.local import FRANK_SESSION_OWNER_PREFIX
    return owner.persistence.state_meta.get(FRANK_SESSION_OWNER_PREFIX + session_id)


def test_a_new_session_records_the_callers_key_as_its_owner(api, owner):
    admit_api_turn(api, session_id="own", gateway_session_key="web:7", user_message="hi", conversation_history=[])
    assert _owner_of(owner, "own") == "web:7"


def test_the_owner_is_never_overwritten_by_a_later_caller(api, owner):
    admit_api_turn(api, session_id="own", gateway_session_key="web:7", user_message="hi", conversation_history=[])
    admit_api_turn(api, session_id="own", gateway_session_key="web:9", request_id="two",
                   user_message="again", conversation_history=[])
    assert _owner_of(owner, "own") == "web:7"


def test_a_session_opened_without_the_header_has_no_owner(api, owner):
    admit_api_turn(api, session_id="anon", user_message="hi", conversation_history=[])
    admit_api_turn(api, session_id="anon", gateway_session_key="web:7", request_id="two",
                   user_message="again", conversation_history=[])
    assert _owner_of(owner, "anon") is None


def test_a_session_from_before_the_owner_record_gets_none(api, owner):
    from persistence.conversation.sessions import NewSession
    owner.persistence.sessions.create(NewSession(session_id="legacy", source="api_server"))
    admit_api_turn(api, session_id="legacy", gateway_session_key="web:7", user_message="hi", conversation_history=[])
    assert _owner_of(owner, "legacy") is None


# -- one session per user, even for the same opening message ---------------------------------------

def test_two_users_with_the_same_opening_get_different_sessions():
    from gateway.platforms.api_server import _derive_chat_session_id
    a = _derive_chat_session_id("system", "hello", None, user_key="web:1")
    b = _derive_chat_session_id("system", "hello", None, user_key="web:2")
    assert a != b and a.startswith("api-") and b.startswith("api-")
    assert a == _derive_chat_session_id("system", "hello", None, user_key="web:1")


def test_without_a_key_the_upstream_id_is_unchanged():
    import hashlib
    from gateway.platforms.api_server import _derive_chat_session_id
    expected = "api-" + hashlib.sha256(b"system\nhello").hexdigest()[:16]
    assert _derive_chat_session_id("system", "hello", None) == expected


@pytest.mark.asyncio
async def test_a_chat_its_user_had_before_the_upgrade_continues_in_place(api, owner):
    """Production stamped the caller's key on each API session; that user keeps continuing it."""
    from gateway.platforms.api_server import _derive_chat_session_id
    from persistence.conversation.sessions import NewSession
    legacy = _derive_chat_session_id("system", "hello", None)
    keyed = _derive_chat_session_id("system", "hello", None, user_key="web:7")
    owner.persistence.sessions.create(NewSession(session_id=legacy, source="api_server", session_key="web:7"))
    request = SimpleNamespace(headers={})
    chosen, err = await api._implicit_chat_session(request, keyed, legacy_id=legacy, user_key="web:7")
    assert err is None and chosen == legacy
    other, _ = await api._implicit_chat_session(
        request, _derive_chat_session_id("system", "hello", None, user_key="web:8"), legacy_id=legacy, user_key="web:8")
    assert other != legacy
    # After the first continued turn the binding replaced the stamp; the owner record keeps it in place.
    admit_api_turn(api, session_id=legacy, gateway_session_key="web:7", user_message="hi", conversation_history=[])
    again, _ = await api._implicit_chat_session(request, keyed, legacy_id=legacy, user_key="web:7")
    assert again == legacy


@pytest.mark.asyncio
async def test_an_unstamped_chat_from_before_the_upgrade_is_not_continued_by_anyone(api, owner):
    from gateway.platforms.api_server import _derive_chat_session_id
    from persistence.conversation.sessions import NewSession
    legacy = _derive_chat_session_id("system", "hello", None)
    keyed = _derive_chat_session_id("system", "hello", None, user_key="web:7")
    owner.persistence.sessions.create(NewSession(session_id=legacy, source="api_server"))
    chosen, err = await api._implicit_chat_session(SimpleNamespace(headers={}), keyed, legacy_id=legacy, user_key="web:7")
    assert err is None and chosen == keyed
