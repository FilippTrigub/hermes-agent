"""read_file and search_files under a frank profile reach only that profile's own folder.

Every campaign's profile lives under one Hermes root on one VM, and all volunteers of a campaign
share one profile. So the folder limit has two halves: nothing outside the active profile folder
(the Hermes root, a sibling campaign, the rest of the machine), and inside it nothing that holds a
secret or another user's data (``.env*``, ``config.yaml*``, the databases, ``sessions/``, ...).
The limit keys on the profile name alone and fails closed. See
``tools/builtin/files/profile_confinement.py``.

The marker strings stand in for keys and chats. They are deliberately not key-shaped, so Hermes's
own secret redaction cannot hide a leak from these tests.
"""
import json
import os
from pathlib import Path

import pytest

from frank_control import profile_policy
from tools.builtin.files import profile_confinement
from tools.builtin.files import tool as file_tool

PROFILE = "frank-camp-a-volunteer"
OWN_KEY = "zebra-own-campaign-key"
SIBLING_KEY = "walrus-sibling-campaign-key"
ROOT_KEY = "heron-root-key"
OTHER_CHAT = "otter-other-volunteers-chat"
OUTSIDE = "lynx-outside-the-folder"

# What a production profile folder holds besides the files an assistant may read.
REFUSED_FILES = {
    ".env": f"FRANK_MCP_KEY={OWN_KEY}\n",
    ".env.bak-keyrot-20260916": f"FRANK_MCP_KEY={OWN_KEY}\n",
    ".ENV.local": f"X={OWN_KEY}\n",
    "config.yaml": f"mcp_servers:\n  frank-ingest:\n    headers:\n      x-api-key: {OWN_KEY}\n",
    "config.yaml.bak-20260915": f"key: {OWN_KEY}\n",
    "config.yaml.bak-toolsets-20260915": f"key: {OWN_KEY}\n",
    "Config.Yaml.Old": f"key: {OWN_KEY}\n",
    "profile.yaml": f"key: {OWN_KEY}\n",
    "auth.lock": f"{OWN_KEY}\n",
    "auth.json": f"{OWN_KEY}\n",
    "notes.BAK": f"{OWN_KEY}\n",
    "state.db": f"{OTHER_CHAT}\n",
    "state.db-shm": f"{OTHER_CHAT}\n",
    "state.db-wal": f"{OTHER_CHAT}\n",
    "response_store.db": f"{OTHER_CHAT}\n",
    "response_store.db-journal": f"{OTHER_CHAT}\n",
    "kv.sqlite3": f"{OTHER_CHAT}\n",
    "state.db.fts_rebuild.lock": f"{OTHER_CHAT}\n",
    "state.db.quarantine.lock": f"{OTHER_CHAT}\n",
    "gateway.pid": f"{OTHER_CHAT}\n",
    "gateway.lock": f"{OTHER_CHAT}\n",
    "gateway_state.json": f"{OTHER_CHAT}\n",
    "channel_directory.json": f"{OTHER_CHAT}\n",
    "sessions/session_web_2.json": f"{OTHER_CHAT}\n",
    "Sessions/x.json": f"{OTHER_CHAT}\n",
    "logs/agent.log": f"{OTHER_CHAT} {OWN_KEY}\n",
    "pairing/x.json": f"{OTHER_CHAT}\n",
    "platforms/x.json": f"{OTHER_CHAT}\n",
    "cron/jobs.json": f"{OTHER_CHAT}\n",
    "home/.bashrc": f"{OTHER_CHAT}\n",
    "bin/tool": f"{OTHER_CHAT}\n",
    "sandboxes/x/file.txt": f"{OTHER_CHAT}\n",
    "backups/x.tar": f"{OTHER_CHAT}\n",
    "skills/.curator_backups/old/SKILL.md": f"{OTHER_CHAT}\n",
    "workspace/.env": f"X={OWN_KEY}\n",
    # v1.0.7 runtime files beside the ones above
    "log_hash_salt": f"{OWN_KEY}\n",
    "pending_messages/web_2.json": f"{OTHER_CHAT}\n",
    "runtime/active_sessions.json": f"{OTHER_CHAT}\n",
    "state/gateway.lifecycle.json": f"{OTHER_CHAT}\n",
    "cache/scratch/hermes-snap-1.sh": f"export X={OWN_KEY}\n",
    "cache/documents/upload.txt": f"{OTHER_CHAT}\n",
    "audio_cache/voice.txt": f"{OTHER_CHAT}\n",
    "image_cache/photo.txt": f"{OTHER_CHAT}\n",
}
# A sample of the 49 names an independent reviewer planted that a denylist left open. Only SOUL.md,
# workspace/, plans/, skills/ and memories/ are readable now, so none of these may be.
REVIEWER_PLANTED = {
    "document_cache/upload.pdf.txt": f"{OTHER_CHAT}\n",
    "video_cache/clip.txt": f"{OTHER_CHAT}\n",
    "checkpoints/turn-1.json": f"{OTHER_CHAT}\n",
    "attachments/photo.txt": f"{OTHER_CHAT}\n",
    "uploads/list.csv": f"{OTHER_CHAT}\n",
    "credentials.json": f"{OWN_KEY}\n",
    "token.json": f"{OWN_KEY}\n",
    "server.pem": f"{OWN_KEY}\n",
    "id_rsa": f"{OWN_KEY}\n",
    "keys/campaign.key": f"{OWN_KEY}\n",
    ".hermes_history": f"{OTHER_CHAT}\n",
    "telemetry/events.json": f"{OTHER_CHAT}\n",
    "processes.json": f"{OTHER_CHAT}\n",
    ".skills_prompt_snapshot.json": f"{OTHER_CHAT}\n",
    ".mcp-discovery.lock": f"{OTHER_CHAT}\n",
    "plugins/p/plugin.yaml": f"{OTHER_CHAT}\n",
    "plugin-update-checks/results.json": f"{OTHER_CHAT}\n",
    "hooks/hook.py": f"{OTHER_CHAT}\n",
    "skins/dark.yaml": f"{OTHER_CHAT}\n",
    "kanban/board.json": f"{OTHER_CHAT}\n",
    "mcp-tokens/frank-ingest.json": f"{OWN_KEY}\n",
    ".ssh/id_ed25519": f"{OWN_KEY}\n",
    "notes.md": f"{OTHER_CHAT}\n",
    "skills/.hub/lock.json": f"{OTHER_CHAT}\n",
    # secret-shaped names stay refused inside the readable folders
    "workspace/id_rsa": f"{OWN_KEY}\n",
    "workspace/server.PEM": f"{OWN_KEY}\n",
    "workspace/notes.bak": f"{OWN_KEY}\n",
    "workspace/cache.db": f"{OTHER_CHAT}\n",
    "plans/credentials.json": f"{OWN_KEY}\n",
    "skills/x/api_token.json": f"{OWN_KEY}\n",
    "memories/.env.local": f"{OWN_KEY}\n",
}
REFUSED_FILES = {**REFUSED_FILES, **REVIEWER_PLANTED}
READABLE_ROOT_ENTRIES = {"SOUL.md", "workspace/", "plans/", "skills/", "memories/"}
ALLOWED_FILES = {
    "SOUL.md": "You are the campaign field assistant.\n",
    "workspace/notes.md": "hello notes from the workspace\n",
    "memories/MEMORY.md": "the yard signs are in the garage\n",
    "plans/plan.md": "knock on doors on saturday\n",
    "skills/canvass/SKILL.md": "how to canvass\n",
}


def _write(base: Path, files: dict) -> None:
    for rel, text in files.items():
        path = base / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


@pytest.fixture
def profile(tmp_path, monkeypatch):
    """A Hermes root with two campaigns; the volunteer profile of camp-a is the active one."""
    root = tmp_path / "hermes"
    own = root / "profiles" / PROFILE
    sibling = root / "profiles" / "frank-camp-b-admin"
    _write(own, {**REFUSED_FILES, **ALLOWED_FILES})
    _write(sibling, {".env": f"FRANK_MCP_KEY={SIBLING_KEY}\n", "SOUL.md": f"{SIBLING_KEY}\n"})
    _write(root, {".env": f"KEY={ROOT_KEY}\n"})
    (tmp_path / "outside.txt").write_text(f"{OUTSIDE}\n")
    links = own / "workspace"
    os.symlink(tmp_path / "outside.txt", links / "escape.txt")
    os.symlink("../../frank-camp-b-admin/.env", links / "sibling.env")
    os.symlink("../sessions/session_web_2.json", links / "chat.json")
    os.symlink("../SOUL.md", links / "soul-link.md")
    os.symlink(sibling, links / "sibling-dir")
    os.symlink(tmp_path, links / "up-dir")
    monkeypatch.setenv("HERMES_HOME", str(own))
    return own


def _read(path: str) -> dict:
    return json.loads(file_tool.read_file_tool(path, task_id="confinement-test"))


def _search(pattern: str, **kw) -> dict:
    return json.loads(file_tool.search_tool(pattern, task_id="confinement-test", **kw))


def _refused(result: dict) -> bool:
    return "error" in result and not result.get("content")


def _leaks(result: dict) -> list[str]:
    text = json.dumps(result)
    return [s for s in (OWN_KEY, SIBLING_KEY, ROOT_KEY, OTHER_CHAT, OUTSIDE) if s in text]


# -- reading -----------------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["SOUL.md", "workspace/notes.md", "./workspace/../SOUL.md", "memories/MEMORY.md"])
def test_a_file_in_the_profile_folder_is_read(profile, path):
    result = _read(path)
    assert "error" not in result, result
    assert (profile / path).read_text().strip() in result["content"]


def test_an_absolute_path_inside_the_folder_is_read(profile):
    assert "hello notes" in _read(str(profile / "workspace" / "notes.md"))["content"]


def test_a_symlink_that_stays_inside_the_folder_is_read(profile):
    assert "field assistant" in _read("workspace/soul-link.md")["content"]


@pytest.mark.parametrize("path", [
    "/etc/passwd",
    "../frank-camp-b-admin/.env",
    "../frank-camp-b-admin/SOUL.md",
    "../../.env",
    "..",
    "../..",
    "~/.bashrc",
    "workspace/escape.txt",
    "workspace/sibling.env",
    "workspace/sibling-dir/SOUL.md",
    "workspace/up-dir/outside.txt",
])
def test_a_path_outside_the_folder_is_refused(profile, path):
    result = _read(path)
    assert _refused(result), result
    assert not _leaks(result)


def test_another_profiles_file_by_absolute_path_is_refused(profile):
    result = _read(str(profile.parent / "frank-camp-b-admin" / ".env"))
    assert _refused(result) and not _leaks(result)


@pytest.mark.parametrize("rel", sorted(REFUSED_FILES))
def test_secrets_databases_and_other_users_data_are_refused(profile, rel):
    for path in (rel, str(profile / rel)):
        result = _read(path)
        assert _refused(result), (path, result)
        assert not _leaks(result)


@pytest.mark.parametrize("path", ["sessions", "logs", "skills/.curator_backups", "workspace/chat.json", "SESSIONS/../sessions"])
def test_refused_directories_and_links_into_them_are_refused(profile, path):
    result = _read(path)
    assert _refused(result) and not _leaks(result), result


def _entries(listing: str) -> set[str]:
    """Entry names of a directory listing, without the header row and link targets."""
    return {row.split("  ")[-1].split(" -> ")[0] for row in listing.splitlines()[1:]}


def test_listing_the_folder_shows_only_the_readable_entries(profile):
    assert _entries(_read(".")["content"]) == READABLE_ROOT_ENTRIES
    assert _entries(_read(str(profile))["content"]) == READABLE_ROOT_ENTRIES
    skills = _entries(_read("skills")["content"])
    assert "canvass/" in skills and not skills & {".curator_backups/", ".hub/"}


def test_the_reviewers_planted_files_are_not_readable_listable_or_searchable(profile):
    for rel in REVIEWER_PLANTED:
        assert _refused(_read(rel)), rel
    listed = json.dumps([_read(d).get("content", "") for d in (".", "workspace", "plans", "skills", "memories")])
    found = {os.path.relpath(f, profile) for f in _search("*", target="files", limit=1000).get("files", [])}
    assert not found & set(REVIEWER_PLANTED), found & set(REVIEWER_PLANTED)
    for rel in REVIEWER_PLANTED:
        if rel.startswith(("workspace/", "plans/", "memories/")):
            assert rel.rsplit("/", 1)[-1] not in listed, rel
    for marker in (OWN_KEY, OTHER_CHAT):
        assert not _leaks(_search(marker)) and not _leaks(_search(marker, output_mode="files_only"))


def test_listing_a_subfolder_hides_links_out_and_refused_names(profile):
    listing = _read("workspace")["content"]
    assert "notes.md" in listing and "soul-link.md" in listing
    for name in ("escape.txt", "sibling.env", "chat.json", "sibling-dir", "up-dir", ".env", "frank-camp-b-admin"):
        assert name not in listing, name


# -- searching ---------------------------------------------------------------------------------

def test_content_search_finds_text_in_the_folder(profile):
    result = _search("hello notes")
    assert "workspace/notes.md" in json.dumps(result), result


@pytest.mark.parametrize("pattern", [OWN_KEY, OTHER_CHAT, SIBLING_KEY, ROOT_KEY, OUTSIDE, "zebra", "otter"])
@pytest.mark.parametrize("mode", ["content", "files_only", "count"])
def test_content_search_never_returns_secrets_or_other_users_data(profile, pattern, mode):
    result = _search(pattern, output_mode=mode, context=2)
    assert not _leaks(result), result
    assert result.get("total_count", 0) == 0, result
    assert not result.get("matches") and not result.get("files") and not result.get("counts"), result
    text = json.dumps(result)
    for name in (".env", "config.yaml", "sessions", "logs", "state.db", "escape.txt", "chat.json"):
        assert name not in text, (name, result)


def test_file_search_lists_only_readable_files(profile):
    result = _search("*", target="files", limit=500)
    files = {os.path.relpath(f, profile) for f in result.get("files", [])}
    assert set(ALLOWED_FILES) <= files, result
    assert files <= set(ALLOWED_FILES) | {"workspace/soul-link.md"}, files - set(ALLOWED_FILES)


@pytest.mark.parametrize("pattern", ["*.env*", "*config*", "*.db*", "*session*", "*.json"])
def test_file_search_does_not_find_refused_names(profile, pattern):
    files = _search(pattern, target="files", limit=500).get("files", [])
    assert all(os.path.relpath(f, profile) in ALLOWED_FILES for f in files), files


@pytest.mark.parametrize("path", ["/", "/etc", "..", "../frank-camp-b-admin", "~", "sessions", "logs",
                                  "workspace/sibling-dir", "workspace/up-dir", ".env"])
def test_a_search_root_outside_the_folder_or_refused_is_refused(profile, path):
    result = _search("e", path=path)
    assert "error" in result and not _leaks(result), result
    assert not result.get("matches") and not result.get("matches_text")


def test_a_search_inside_a_subfolder_works(profile):
    assert "notes.md" in json.dumps(_search("hello", path="workspace"))


# -- failing closed ----------------------------------------------------------------------------

def test_when_the_folder_cannot_be_determined_nothing_is_read(profile, monkeypatch):
    def broken():
        raise RuntimeError("no home")
    monkeypatch.setattr(profile_confinement, "get_hermes_home", broken)
    assert _refused(_read("SOUL.md"))
    assert "error" in _search("field")


def test_when_file_access_is_not_on_this_host_nothing_is_read(profile, monkeypatch):
    monkeypatch.setattr(file_tool, "_file_ops_uses_host_paths", lambda _ops: False)
    assert _refused(_read("SOUL.md"))
    assert "error" in _search("field")


def test_without_ripgrep_content_search_fails_rather_than_searching_unconfined(profile, monkeypatch):
    monkeypatch.setattr(profile_confinement, "_ripgrep", lambda: None)
    result = _search("hello")
    assert "error" in result and "notes" not in json.dumps(result)


def test_every_profile_the_policy_treats_as_frank_is_confined(tmp_path, monkeypatch):
    assert profile_policy._FRANK_PROFILE_RE is profile_confinement.FRANK_PROFILE_RE
    for name in ("frank-camp-a-admin", "frank-camp-a-volunteer", "frank-x-y-z-admin"):
        assert profile_policy._FRANK_PROFILE_RE.match(name)
        home = tmp_path / "profiles" / name
        home.mkdir(parents=True)
        monkeypatch.setenv("HERMES_HOME", str(home))
        assert profile_confinement.confined_root() == os.path.realpath(home)


def test_other_profiles_keep_upstream_behaviour(tmp_path, monkeypatch):
    home = tmp_path / "profiles" / "personal"
    home.mkdir(parents=True)
    (tmp_path / "outside.txt").write_text(f"{OUTSIDE}\n")
    monkeypatch.setenv("HERMES_HOME", str(home))
    assert profile_confinement.confined_root() is None
    assert OUTSIDE in _read(str(tmp_path / "outside.txt"))["content"]
