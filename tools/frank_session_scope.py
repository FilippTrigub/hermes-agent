"""Frank: keep session_search inside one user's own conversations.

Frank runs one Hermes profile per campaign role (``frank-<campaign>-admin`` and
``frank-<campaign>-volunteer``), all on one host. Every user of a role shares that
profile, so its ``state.db`` holds every one of those users' conversations.

Upstream ``session_search`` reads any profile's database (``profile=`` or an
``@session:<profile>/<id>`` id, plus a scan of every profile when an id is not found
locally) and returns any session in the active database. In a Frank profile this
module replaces that with:

- the active profile only: another profile is refused, and nothing scans other profiles;
- sessions whose lineage root belongs to the signed-in user, i.e. whose ``session_key``
  equals the session key bound to this request (``web:<user id>``, sent by Frank's
  control service as ``X-Hermes-Session-Key``);
- refusal when no valid user key is bound. Sessions with no key (all written before
  the key was stored) belong to nobody and are never returned.

Outside a Frank profile nothing changes.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

FRANK_PROFILE_RE = re.compile(r"^frank-.+-(admin|volunteer)$")
USER_KEY_RE = re.compile(r"^web:[1-9][0-9]{0,18}$")

# How many FTS / listing rows to page through looking for the user's own sessions.
_PAGE = 200
_MAX_PAGES = 10

_NO_USER = "Past conversations are unavailable: the signed-in user is not known."
_OTHER_PROFILE = "This assistant can only search its own past conversations."


def frank_profile_name() -> Optional[str]:
    """Name of the active Frank profile, or None outside one.

    Either the active Hermes home or the process's HERMES_HOME naming a Frank profile
    is enough: a doubt resolves towards the restricted behaviour.
    """
    names = []
    try:
        from hermes_constants import get_hermes_home

        names.append(Path(get_hermes_home()).name)
    except Exception:
        pass
    env_home = os.environ.get("HERMES_HOME", "").strip()
    if env_home:
        names.append(Path(env_home).name)
    for name in names:
        if FRANK_PROFILE_RE.match(name or ""):
            return name
    return None


def _bound_user_key() -> str:
    try:
        from gateway.session_context import get_bound_session_key

        key = get_bound_session_key() or ""
    except Exception:
        return ""
    return key if USER_KEY_RE.match(key) else ""


class OwnerScopedDB:
    """The subset of SessionDB that session_search uses, limited to one user's sessions.

    A session belongs to the user when the ``session_key`` of its lineage root equals
    the user's key. Anything else reads as missing. ``_conn`` is deliberately absent,
    so raw-SQL paths in session_search find nothing.
    """

    def __init__(self, db: Any, user_key: str):
        self._db = db
        self._key = user_key
        self._owned: Dict[str, bool] = {}

    def _root(self, session_id: str) -> str:
        cur, seen = session_id, set()
        while cur and cur not in seen:
            seen.add(cur)
            meta = self._db.get_session(cur) or {}
            parent = meta.get("parent_session_id")
            if not parent:
                return cur
            cur = parent
        return cur

    def owns(self, session_id: Any) -> bool:
        if not isinstance(session_id, str) or not session_id:
            return False
        if session_id not in self._owned:
            try:
                root = self._root(session_id)
                meta = self._db.get_session(root) or {}
                self._owned[session_id] = meta.get("session_key") == self._key
            except Exception:
                self._owned[session_id] = False
        return self._owned[session_id]

    # -- reads of one session: refused unless owned --------------------------------
    def get_session(self, session_id: str):
        return self._db.get_session(session_id) if self.owns(session_id) else None

    def get_messages(self, session_id: str, *args, **kwargs):
        return self._db.get_messages(session_id, *args, **kwargs) if self.owns(session_id) else []

    def get_messages_around(self, session_id: str, *args, **kwargs):
        if not self.owns(session_id):
            return {"window": [], "messages_before": 0, "messages_after": 0}
        return self._db.get_messages_around(session_id, *args, **kwargs)

    def get_anchored_view(self, session_id: str, *args, **kwargs):
        if not self.owns(session_id):
            return {"window": [], "bookend_start": [], "bookend_end": [],
                    "messages_before": 0, "messages_after": 0}
        return self._db.get_anchored_view(session_id, *args, **kwargs)

    def resolve_session_by_title(self, title: str):
        sid = self._db.resolve_session_by_title(title)
        return sid if self.owns(sid) else None

    # -- listings: page through and keep only owned rows ---------------------------
    def _paged(self, fetch, limit: int, id_key: str) -> List[Dict[str, Any]]:
        kept: List[Dict[str, Any]] = []
        for page in range(_MAX_PAGES):
            rows = fetch(offset=page * _PAGE, limit=_PAGE) or []
            kept.extend(r for r in rows if self.owns(r.get(id_key)))
            if len(kept) >= limit or len(rows) < _PAGE:
                break
        return kept[:limit]

    def search_messages(self, query: str, limit: int = 20, offset: int = 0, **kwargs):
        rows = self._paged(
            lambda offset, limit: self._db.search_messages(query, limit=limit, offset=offset, **kwargs),
            offset + limit,
            "session_id",
        )
        return rows[offset:]

    def list_sessions_rich(self, limit: int = 20, offset: int = 0, **kwargs):
        rows = self._paged(
            lambda offset, limit: self._db.list_sessions_rich(limit=limit, offset=offset, **kwargs),
            offset + limit,
            "id",
        )
        return rows[offset:]

    def close(self) -> None:
        close = getattr(self._db, "close", None)
        if callable(close):
            close()


def scoped_session_search(
    own_profile: str,
    *,
    query: str,
    role_filter: Optional[str],
    limit: int,
    db: Any,
    current_session_id: Optional[str],
    session_id: Optional[str],
    around_message_id: Optional[int],
    window: int,
    sort: Optional[str],
    profile: Optional[str],
) -> str:
    """session_search for a Frank profile. See the module docstring."""
    from tools import session_search_tool as sst
    from tools.registry import tool_error

    user_key = _bound_user_key()
    if not user_key:
        return tool_error(_NO_USER, success=False)

    if isinstance(session_id, str) and "/" in session_id:
        embedded, _, rest = session_id.partition("/")
        if embedded.strip() and embedded.strip() != own_profile:
            return tool_error(_OTHER_PROFILE, success=False)
        session_id = rest
    if profile is not None and str(profile).strip() and str(profile).strip() != own_profile:
        return tool_error(_OTHER_PROFILE, success=False)

    if db is None:
        try:
            from hermes_state import SessionDB

            db = SessionDB()
        except Exception:
            from hermes_state import format_session_db_unavailable

            return tool_error(format_session_db_unavailable(), success=False)

    scoped = OwnerScopedDB(db, user_key)
    current = current_session_id if scoped.owns(current_session_id) else None

    if isinstance(session_id, str) and session_id.strip():
        sid = session_id.strip()
        if not scoped.owns(sid):
            return tool_error(f"session_id not found: {sid}", success=False)
        if around_message_id is not None:
            return sst._scroll(db=scoped, session_id=sid, around_message_id=around_message_id,
                               window=window, current_session_id=current)
        # Read directly: upstream's read falls back to scanning every profile.
        return sst._read_session(scoped, sid)

    result = sst.session_search(
        query=query, role_filter=role_filter, limit=limit, db=scoped,
        current_session_id=current, sort=sort, _frank_scoped=True,
    )
    return _strip_counts(result)


def _strip_counts(result: str) -> str:
    """Drop the count of sessions searched, which would reveal other users' activity."""
    try:
        data = json.loads(result)
    except (TypeError, ValueError):
        return result
    if isinstance(data, dict) and "sessions_searched" in data:
        data.pop("sessions_searched", None)
        return json.dumps(data, ensure_ascii=False)
    return result
