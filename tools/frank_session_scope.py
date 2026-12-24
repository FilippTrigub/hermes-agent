"""Frank: keep session_search inside one user's own conversations.

Frank (a downstream deployment, not upstream Hermes) runs one Hermes profile per campaign role
(``frank-<campaign>-admin`` and ``frank-<campaign>-volunteer``), all on one host. Every user of a
role shares that profile, so its ``state.db`` holds every one of those users' conversations.

Upstream ``session_search`` reads another profile's store (``profile=`` or an
``@session:<profile>/<id>`` id) and returns any session in the active store. In a Frank profile,
``session_search`` calls into this module, which narrows that to:

- the active profile only: another profile is refused, and nothing reads other profiles;
- sessions whose lineage root belongs to the signed-in user: the API caller's own key bound to
  this turn (``web:<user id>``, sent by Frank's control service as ``X-Hermes-Session-Key``, read
  with ``bound_user_key()``; never the session's route key) equals the root's owner record
  (written when the API session was first bound, ``FRANK_SESSION_OWNER_PREFIX``), or the
  ``session_key`` an earlier release stamped on it;
- refusal when no valid user key is bound. Sessions without an owner belong to nobody and are
  never returned;
- no ``sessions_searched`` count, which would reveal other users' activity.

The store handed to session_search is wrapped (``OwnerScopedPersistence``): every read of a session
that is not the user's own fails or reads as missing, and listings and search hits keep only the
user's sessions. Only the store methods session_search uses are exposed; anything else is absent.
Outside a Frank profile nothing changes. Ported from the v0.18.2 fork (commit 3b6c817e669), where the
owner was the ``session_key`` column, which v1.0.7's API binding overwrites with the route.
"""
from __future__ import annotations

import dataclasses
import json
import os
import re
from pathlib import Path
from typing import Any, Optional

from gateway import session_context
from hermes_constants import get_hermes_home
from persistence.sqlite.conversation._store.local import FRANK_SESSION_OWNER_PREFIX
from tools.builtin.files.profile_confinement import FRANK_PROFILE_RE

USER_KEY_RE = re.compile(r"^web:[1-9][0-9]{0,18}$")

# Recent-session candidates to page through when browsing for the user's own sessions.
_BROWSE_CANDIDATES = 2000
# Search rows to page through for the user's own hits: 10 batches of 200, as production did.
_SEARCH_PAGE, _SEARCH_PAGES = 200, 10

NO_USER = "Past conversations are unavailable: the signed-in user is not known."
OTHER_PROFILE = "This assistant can only search its own past conversations."


class NotOwned(LookupError):
    """A read of a session that is not the signed-in user's."""


def frank_profile_name() -> Optional[str]:
    """Name of the active Frank profile, or None outside one.

    Either the active Hermes home or the process's HERMES_HOME naming a Frank profile is enough:
    a doubt resolves towards the restricted behaviour."""
    names = []
    try:
        names.append(Path(get_hermes_home()).name)
    except Exception:  # health: allow BLE001 -- the env fallback below still decides
        pass
    env_home = os.environ.get("HERMES_HOME", "").strip()
    if env_home:
        names.append(Path(env_home).name)
    return next((name for name in names if FRANK_PROFILE_RE.match(name or "")), None)


def bound_user_key() -> str:
    """The signed-in user's key bound to this request, or "" when none valid is bound."""
    key = session_context.bound_user_key()
    return key if isinstance(key, str) and USER_KEY_RE.match(key) else ""


def scope_request(own_profile: str, profile: Optional[str], session_id: Optional[str]):
    """``(error, session_id)`` for a Frank request: an error when it names another profile or no
    user is bound; otherwise the session id without an ``<own profile>/`` prefix."""
    if not bound_user_key():
        return NO_USER, session_id
    if isinstance(session_id, str) and "/" in session_id:
        embedded, _, rest = session_id.partition("/")
        # Session ids never contain "/": anything left after the own profile's prefix would make
        # session_search derive (and open) another profile from it, so it is refused outright.
        if embedded.strip() != own_profile or "/" in rest:
            return OTHER_PROFILE, session_id
        session_id = rest
    if profile is not None and str(profile).strip() and str(profile).strip() != own_profile:
        return OTHER_PROFILE, session_id
    return None, session_id


def strip_counts(result: str) -> str:
    """Drop the count of sessions searched, which would reveal other users' activity."""
    try:
        data = json.loads(result)
    except (TypeError, ValueError):
        return result
    if isinstance(data, dict) and "sessions_searched" in data:
        data.pop("sessions_searched", None)
        return json.dumps(data, ensure_ascii=False)
    return result


class _Owner:
    """Whether a session's lineage root carries the user's key; cached per request."""

    def __init__(self, sessions: Any, state_meta: Any, user_key: str):
        self._sessions = sessions
        self._state_meta = state_meta
        self._key = user_key
        self._owned: dict[str, bool] = {}

    def _root(self, session_id: str):
        cur, seen = session_id, set()
        record = None
        while cur and cur not in seen:
            seen.add(cur)
            record = self._sessions.get(cur)
            parent = getattr(record, "parent_session_id", None) if record is not None else None
            if not parent:
                return record
            cur = parent
        return record

    def owns(self, session_id: Any) -> bool:
        if not isinstance(session_id, str) or not session_id:
            return False
        if session_id not in self._owned:
            try:
                root = self._root(session_id)
                self._owned[session_id] = root is not None and (
                    self._state_meta.get(FRANK_SESSION_OWNER_PREFIX + str(root.session_id)) == self._key
                    or getattr(root, "session_key", None) == self._key)
            except Exception:  # health: allow BLE001 -- any doubt reads as not owned
                self._owned[session_id] = False
        return self._owned[session_id]

    def require(self, session_id: Any) -> None:
        if not self.owns(session_id):
            raise NotOwned(f"session_id not found: {session_id}")


class _Sessions:
    def __init__(self, inner: Any, owner: _Owner):
        self._inner, self._owner = inner, owner

    def get(self, session_id, *args, **kwargs):
        return self._inner.get(session_id, *args, **kwargs) if self._owner.owns(session_id) else None

    def resolve_by_title(self, title, *args, **kwargs):
        sid = self._inner.resolve_by_title(title, *args, **kwargs)
        return sid if self._owner.owns(sid) else None

    def list_recent_sessions(self, query, *args, **kwargs):
        wide = dataclasses.replace(query, limit=_BROWSE_CANDIDATES, candidate_limit=None, lineage_limit=None)
        rows = self._inner.list_recent_sessions(wide, *args, **kwargs) or []
        return [r for r in rows if self._owner.owns(getattr(r, "session_id", None))][:query.limit]


class _Messages:
    def __init__(self, inner: Any, owner: _Owner):
        self._inner, self._owner = inner, owner

    def read_transcript(self, session_id, *args, **kwargs):
        self._owner.require(session_id)
        return self._inner.read_transcript(session_id, *args, **kwargs)

    def read_around(self, session_id, *args, **kwargs):
        self._owner.require(session_id)
        return self._inner.read_around(session_id, *args, **kwargs)

    def read_anchored_view(self, session_id, *args, **kwargs):
        self._owner.require(session_id)
        return self._inner.read_anchored_view(session_id, *args, **kwargs)

    def message_storage_state(self, message_id, *args, **kwargs):
        state = self._inner.message_storage_state(message_id, *args, **kwargs)
        return state if state is not None and self._owner.owns(getattr(state, "session_id", None)) else None


class _Search:
    def __init__(self, inner: Any, owner: _Owner):
        self._inner, self._owner = inner, owner

    def search_messages(self, *args, limit: int = 20, offset: int = 0, **kwargs):
        """The user's own hits, paging the store past other users' (stronger) matches: one store
        batch can be all theirs in a busy profile. Up to ``_SEARCH_PAGE * _SEARCH_PAGES`` rows."""
        kept: list = []
        for page in range(_SEARCH_PAGES):
            rows = list(self._inner.search_messages(
                *args, limit=_SEARCH_PAGE, offset=page * _SEARCH_PAGE, **kwargs) or [])
            kept.extend(h for h in rows if self._owner.owns(getattr(h, "session_id", None)))
            if len(kept) >= offset + limit or len(rows) < _SEARCH_PAGE:
                break
        return kept[offset:offset + limit]

    def any_term_query(self, query, *args, **kwargs):
        return self._inner.any_term_query(query, *args, **kwargs)

    def search_index_rebuild_status(self, *args, **kwargs):
        return self._inner.search_index_rebuild_status(*args, **kwargs)


class _Lineage:
    def __init__(self, inner: Any, owner: _Owner):
        self._inner, self._owner = inner, owner

    def lineage(self, session_id, *args, **kwargs):
        return self._inner.lineage(session_id, *args, **kwargs) if self._owner.owns(session_id) else ()


class OwnerScopedPersistence:
    """The part of a persistence handle session_search reads, limited to one user's sessions."""

    def __init__(self, persistence: Any, user_key: str):
        owner = _Owner(persistence.sessions, persistence.state_meta, user_key)
        self.owns = owner.owns
        self.sessions = _Sessions(persistence.sessions, owner)
        self.messages = _Messages(persistence.messages, owner)
        self.search = _Search(persistence.search, owner)
        self.lineage = _Lineage(persistence.lineage, owner)
