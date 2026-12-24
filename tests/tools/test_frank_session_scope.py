"""Frank: session_search sees only the signed-in user's own sessions in its own profile.

Every user of a Frank campaign role shares one profile, and every campaign's profile
lives on one host. Upstream session_search reads other profiles (``profile=`` and an
``<profile>/<id>`` id) and any session in the active database. These tests pin the Frank
behaviour. Ported from the v0.18.2 fork (3b6c817e669) to v1.0.7's persistence API.
"""
import json
from types import SimpleNamespace

import pytest

from gateway.session_context import reset_session_vars, set_session_vars
from hermes_state import SessionDB
from tools.session_search_tool import session_search

OWN = "frank-camp-a-volunteer"
# v1.0.7 binds the session's internal route as its session key; the caller's key rides beside it.
ROUTE = "agent:main:api_server:dm:api-0000000000000000"
OTHER = "frank-camp-b-admin"


def _seed(db, sid, key, text, parent=None):
    db.create_session(sid, source="api_server", session_key=key, parent_session_id=parent)
    db.append_message(sid, role="user", content=f"question about otter {text}")
    db.append_message(sid, role="assistant", content=f"answer about otter {text}")


def _own(home, session_id, key):
    from persistence.sqlite.conversation._store.local import FRANK_SESSION_OWNER_PREFIX
    from persistence_assembly import open_persistence, profile_scope
    store = open_persistence(profile_scope(home=home))
    try:
        store.state_meta.set(FRANK_SESSION_OWNER_PREFIX + session_id, key)
    finally:
        store.close()


@pytest.fixture
def frank(tmp_path, monkeypatch):
    root = tmp_path / "hermes"
    own_dir = root / "profiles" / OWN
    other_dir = root / "profiles" / OTHER
    own_dir.mkdir(parents=True)
    other_dir.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(own_dir))

    db = SessionDB(own_dir / "state.db")
    _seed(db, "s_mine", "web:7", "MINE")
    _seed(db, "s_mine_child", None, "MINECHILD", parent="s_mine")
    _seed(db, "s_theirs", "web:8", "THEIRS")
    _seed(db, "s_legacy", None, "LEGACY")
    _seed(db, "s_current", "web:7", "CURRENT")
    # Sessions a v1.0.7 binding owns: session_key is the route, the owner record names the user.
    _seed(db, "s_bound_mine", ROUTE, "BOUNDMINE")
    _seed(db, "s_bound_theirs", ROUTE, "BOUNDTHEIRS")
    _own(own_dir, "s_bound_mine", "web:7")
    _own(own_dir, "s_bound_theirs", "web:8")

    other = SessionDB(other_dir / "state.db")
    _seed(other, "s_b", "web:7", "CAMPAIGNB")
    other.close()

    set_session_vars(platform="api_server", session_key=ROUTE, user_key="web:7")
    yield SimpleNamespace(db=db, root=root)
    reset_session_vars()
    db.close()


def _search(frank, **kw):
    kw.setdefault("current_session_id", "s_current")
    return session_search(db=frank.db, **kw)


FOREIGN = ("THEIRS", "LEGACY", "CAMPAIGNB", "BOUNDTHEIRS")


def _assert_no_foreign(out: str):
    for word in FOREIGN:
        assert word not in out, f"{word} leaked: {out[:400]}"


def test_discovery_returns_only_the_users_sessions(frank):
    out = _search(frank, query="otter", limit=10)
    data = json.loads(out)
    assert data["success"] is True
    assert {r["session_id"] for r in data["results"]} <= {"s_mine", "s_mine_child", "s_bound_mine"}
    assert data["results"], out
    assert "sessions_searched" not in data
    _assert_no_foreign(out)


def test_browse_lists_only_the_users_sessions(frank):
    out = _search(frank)
    data = json.loads(out)
    assert data["success"] is True
    assert {r["session_id"] for r in data["results"]} == {"s_mine", "s_bound_mine"}
    _assert_no_foreign(out)


def test_read_own_session_works(frank):
    out = _search(frank, session_id="s_mine")
    assert json.loads(out)["success"] is True and "MINE" in out


@pytest.mark.parametrize("sid", ["s_theirs", "s_legacy"])
def test_read_of_another_users_or_unowned_session_is_not_found(frank, sid):
    out = _search(frank, session_id=sid)
    assert json.loads(out)["success"] is False
    _assert_no_foreign(out)


def test_scroll_into_another_users_session_is_refused(frank):
    msg_id = frank.db.get_messages("s_theirs")[0]["id"]
    out = _search(frank, session_id="s_theirs", around_message_id=msg_id)
    assert json.loads(out)["success"] is False
    _assert_no_foreign(out)


def test_scroll_with_own_session_but_foreign_anchor_returns_nothing_foreign(frank):
    msg_id = frank.db.get_messages("s_theirs")[0]["id"]
    out = _search(frank, session_id="s_mine", around_message_id=msg_id)
    _assert_no_foreign(out)


@pytest.mark.parametrize("kw", [
    {"profile": OTHER, "query": "otter"},
    {"profile": OTHER},
    {"profile": OTHER, "session_id": "s_b"},
    {"session_id": f"{OTHER}/s_b"},
    {"profile": "default"},
])
def test_another_profile_is_refused(frank, kw):
    out = _search(frank, **kw)
    assert json.loads(out)["success"] is False
    _assert_no_foreign(out)


def test_a_session_that_exists_only_in_another_profile_is_not_found_there(frank):
    # Upstream scans every profile when an id is not found locally.
    out = _search(frank, session_id="s_b")
    assert json.loads(out)["success"] is False
    _assert_no_foreign(out)


def test_naming_the_own_profile_is_allowed(frank):
    out = _search(frank, profile=OWN, session_id="s_mine")
    assert json.loads(out)["success"] is True and "MINE" in out


@pytest.mark.parametrize("key", ["", "web:0", "web:-1", "cli:7", "web:7 ", "web:abc"])
def test_without_a_valid_user_key_nothing_is_returned(frank, key):
    set_session_vars(platform="api_server", session_key=ROUTE, user_key=key)
    for kw in ({"query": "otter"}, {}, {"session_id": "s_mine"}):
        out = _search(frank, **kw)
        assert json.loads(out)["success"] is False, (key, kw, out)
        assert "MINE" not in out


def test_registry_handler_goes_through_the_scope(frank):
    from tools.registry import registry

    out = registry.dispatch("session_search", {"query": "otter", "limit": 10},
                            db=frank.db, current_session_id="s_current")
    assert "MINE" in out
    _assert_no_foreign(out)


def test_outside_a_frank_profile_upstream_behaviour_is_unchanged(tmp_path, monkeypatch):
    home = tmp_path / "plain"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    db = SessionDB(home / "state.db")
    _seed(db, "s_any", None, "ANY")
    try:
        reset_session_vars()
        out = session_search(db=db, session_id="s_any")
        assert json.loads(out)["success"] is True and "ANY" in out
    finally:
        db.close()


def test_api_server_sessions_record_the_user_key(tmp_path):
    """v1.0.7 writes the gateway session key (X-Hermes-Session-Key on the API server) itself."""
    from run_agent import AIAgent

    db = SessionDB(tmp_path / "state.db")
    fake = SimpleNamespace(
        _persist_disabled=False, _session_db_created=False, _session_db=db,
        platform="api_server", session_id="s_new", model="m",
        _session_row_model_config=lambda: None, _cached_system_prompt="", _parent_session_id=None,
        _gateway_session_key="web:42",
    )
    try:
        AIAgent._ensure_db_session(fake)
        assert db.get_session("s_new")["session_key"] == "web:42"

        fake2 = SimpleNamespace(**{**vars(fake), "_session_db_created": False,
                                   "session_id": "s_cli", "platform": "cli", "_gateway_session_key": None})
        AIAgent._ensure_db_session(fake2)
        assert db.get_session("s_cli")["session_key"] is None
    finally:
        db.close()


def test_a_bound_session_belongs_to_the_user_its_owner_record_names(frank):
    out = _search(frank, session_id="s_bound_mine")
    assert json.loads(out)["success"] is True and "BOUNDMINE" in out
    out = _search(frank, session_id="s_bound_theirs")
    assert json.loads(out)["success"] is False
    _assert_no_foreign(out)


def test_the_route_key_alone_is_not_a_signed_in_user(frank):
    set_session_vars(platform="api_server", session_key="web:7")
    out = _search(frank, query="otter")
    assert json.loads(out)["success"] is False and "MINE" not in out


@pytest.mark.parametrize("sid", [
    f"{OWN}/{OTHER}/s_b",
    f"{OWN}/{OTHER}/",
    f"{OWN}/nonexistent-profile/s_b",
    f"/{OTHER}/s_b",
    f"{OWN}//s_b",
])
def test_a_nested_profile_in_the_session_id_is_refused(frank, sid):
    out = _search(frank, session_id=sid)
    data = json.loads(out)
    assert data["success"] is False and data["error"] == "This assistant can only search its own past conversations."
    _assert_no_foreign(out)


def test_existing_and_unknown_profiles_get_the_same_refusal(frank):
    outs = {json.loads(_search(frank, **kw))["error"] for kw in (
        {"profile": OTHER}, {"profile": "no-such-profile"}, {"session_id": f"{OTHER}/s_b"},
        {"session_id": "no-such-profile/s_b"}, {"session_id": f"{OWN}/{OTHER}/s_b"},
        {"session_id": f"{OWN}/no-such-profile/s_b"})}
    assert outs == {"This assistant can only search its own past conversations."}


def test_the_registry_handler_refuses_a_nested_profile(frank):
    from tools.registry import registry
    out = registry.dispatch("session_search", {"session_id": f"{OWN}/{OTHER}/s_b"},
                            db=frank.db, current_session_id="s_current")
    assert json.loads(out)["success"] is False
    _assert_no_foreign(out)


def test_the_users_own_session_is_found_behind_400_stronger_foreign_matches(tmp_path, monkeypatch):
    """One search batch is 300 hits; other users' sessions must not crowd the user's own out."""
    home = tmp_path / "profiles" / OWN
    home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    db = SessionDB(home / "state.db")
    try:
        for n in range(400):
            db.create_session(f"s_other_{n}", source="api_server", session_key=f"web:{1000 + n}")
            db.append_message(f"s_other_{n}", role="user", content="walrus " * 20 + f"FOREIGN{n}")
        db.create_session("s_mine", source="api_server", session_key="web:7")
        db.append_message("s_mine", role="user", content="a single walrus MINE")
        db.append_message("s_mine", role="assistant", content="noted MINE")
        set_session_vars(platform="api_server", session_key=ROUTE, user_key="web:7")
        out = session_search(db=db, query="walrus", limit=5)
        data = json.loads(out)
        assert data["success"] is True and [r["session_id"] for r in data["results"]] == ["s_mine"], out[:500]
        assert "FOREIGN" not in out
    finally:
        reset_session_vars()
        db.close()
