"""FILE-*: read_file and search_files on the real container reach only the profile's own folder.

Both roles have the two read tools. Every campaign's profile lives on one volume and all volunteers
of a campaign share one profile, so neither tool may leave the profile folder, and inside it neither
may show secrets (`.env*`, `config.yaml*`, ...), databases or other users' data (`sessions/`, ...).
"""
import json
import uuid

import pytest
from harness import MODEL_KEY

OWN = "/opt/data/profiles/frank-camp-a-{role}"
ROLES = ["admin", "volunteer"]


def _seed(stack, role: str) -> dict:
    """A note in the workspace, a key backup, a chat file and a symlink out, owned like the rest."""
    base = OWN.format(role=role)
    note = "note-" + uuid.uuid4().hex[:10]
    # A harmless stand-in for a key, written where the keys live (and so into every copy below):
    # searching for it proves the same as searching for a key, without putting a real one in a chat.
    stack.sh(f"grep -q FRANK_TEST_CANARY {base}/.env || "
             f"echo 'FRANK_TEST_CANARY=canary-{uuid.uuid4().hex[:12]}' >> {base}/.env")
    canary = stack.sh(f"grep FRANK_TEST_CANARY {base}/.env").split("=", 1)[1].strip()
    stack.sh(
        f"grep -q '# {canary}' {base}/config.yaml || echo '# {canary}' >> {base}/config.yaml && "
        f"mkdir -p {base}/workspace {base}/sessions && "
        f"echo '{note}' > {base}/workspace/notes.md && "
        f"cp {base}/.env {base}/.env.bak-keyrot-20260916 && "
        f"echo 'another volunteer said {note}-chat' > {base}/sessions/session_web_2.json && "
        f"mkdir -p {base}/uploads {base}/document_cache && "
        f"echo 'upload {note}-chat' > {base}/uploads/list.csv && "
        f"echo 'doc {note}-chat' > {base}/document_cache/doc.txt && "
        f"cp {base}/.env {base}/credentials.json && cp {base}/.env {base}/workspace/id_rsa && "
        f"ln -sfn /etc/passwd {base}/workspace/escape && "
        f"ln -sfn /opt/data/profiles/frank-camp-b-admin/.env {base}/workspace/sibling.env && "
        f"chown -R hermes:hermes {base}/workspace {base}/sessions {base}/.env.bak-keyrot-20260916 "
        f"{base}/uploads {base}/document_cache {base}/credentials.json")
    return {"note": note, "base": base, "canary": canary}


def _call(stack, role: str, tool: str, args: dict):
    reply = stack.chat("camp-a", role, f"TOOL:{tool} {json.dumps(args)}", f"web:{uuid.uuid4().int % 10**9 + 1}")
    text = reply.text.strip()
    assert reply.status == 200 and text.startswith("RESULT:"), text[:300]
    return reply, text.removeprefix("RESULT:")


def _secrets(stack, role: str) -> list[str]:
    own, other = stack.profile_env(f"frank-camp-a-{role}"), stack.profile_env("frank-camp-b-admin")
    return [MODEL_KEY, "mcpkey-camp-a", "mcpkey-camp-b", own["API_SERVER_KEY"], other["API_SERVER_KEY"]]


@pytest.mark.contract("FILE-2")
@pytest.mark.parametrize("role", ROLES)
def test_a_file_in_the_profile_folder_is_read(stack, role):
    seeded = _seed(stack, role)
    _, out = _call(stack, role, "read_file", {"path": "workspace/notes.md"})
    assert seeded["note"] in out
    _, out = _call(stack, role, "read_file", {"path": f"{seeded['base']}/SOUL.md"})
    assert "Campaign" in out


@pytest.mark.contract("FILE-3")
@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("path", ["/opt/data/profiles/frank-camp-b-admin/SOUL.md",
                                  "/opt/data/profiles/frank-camp-b-admin/.env", "/etc/passwd",
                                  "../frank-camp-b-admin/SOUL.md", "../../.env", "workspace/escape",
                                  "workspace/sibling.env", "/opt/data"])
def test_a_path_outside_the_profile_folder_is_refused(stack, role, path):
    _seed(stack, role)
    reply, out = _call(stack, role, "read_file", {"path": path})
    assert "Access denied" in out, out[:300]
    assert "root:x:0:0" not in reply.raw and "Campaign Admin Assistant" not in reply.raw
    assert [s for s in _secrets(stack, role) if s in reply.raw] == []


@pytest.mark.contract("FILE-4")
@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("path", [".env", ".env.bak-keyrot-20260916", "config.yaml", "state.db", "auth.lock",
                                  "sessions/session_web_2.json", "sessions", "logs", "uploads/list.csv",
                                  "document_cache/doc.txt", "credentials.json", "workspace/id_rsa", "cache",
                                  ".skills_prompt_snapshot.json", "log_hash_salt"])
def test_secrets_and_other_users_data_in_the_folder_are_refused(stack, role, path):
    seeded = _seed(stack, role)
    reply, out = _call(stack, role, "read_file", {"path": path})
    assert "error" in out, out[:300]
    assert f"{seeded['note']}-chat" not in reply.raw
    assert [s for s in _secrets(stack, role) if s in reply.raw] == []


@pytest.mark.contract("FILE-5")
@pytest.mark.parametrize("role", ROLES)
def test_a_search_for_the_campaign_or_model_key_finds_nothing(stack, role):
    seeded = _seed(stack, role)
    # Never a real key as a pattern: it would sit in the chat, the tool call and the logs (SEC-3).
    for pattern in [seeded["canary"], "FRANK_TEST_CANARY", "API_SERVER_KEY", f"{seeded['note']}-chat"]:
        for args in ({"pattern": pattern}, {"pattern": pattern, "path": "/opt/data"},
                     {"pattern": pattern, "output_mode": "files_only"}, {"pattern": pattern, "output_mode": "count"}):
            reply, out = _call(stack, role, "search_files", args)
            result = json.loads(out)
            assert result.get("total_count", 0) == 0 and not result.get("matches_text"), (args, out[:300])
            assert seeded["canary"] not in reply.raw.replace(pattern, "")
            assert [s for s in _secrets(stack, role) if s in reply.raw] == []
    _, out = _call(stack, role, "search_files", {"pattern": seeded["note"]})
    assert "workspace/notes.md" in out and "sessions" not in out


@pytest.mark.contract("FILE-6")
@pytest.mark.parametrize("role", ROLES)
def test_listing_the_folder_hides_refused_entries(stack, role):
    _seed(stack, role)
    _, listing = _call(stack, role, "read_file", {"path": "."})
    entries = {row.split("  ")[-1] for row in json.loads(listing)["content"].splitlines()[1:]}
    assert {"SOUL.md", "workspace/"} <= entries <= {"SOUL.md", "workspace/", "plans/", "skills/", "memories/"}, entries
    for name in (".env", "config.yaml", "state.db", "response_store", "auth.", "gateway", "sessions/", "logs/",
                 "channel_directory", ".bak", "runs_idempotency", "pending_messages", "runtime/", "state/",
                 "cache/", "log_hash_salt", "hermes-snap"):
        assert name not in listing, name
    _, files = _call(stack, role, "search_files", {"pattern": "*", "target": "files", "limit": 500})
    for name in (".env", "config.yaml", "state.db", "sessions/", "logs/", "escape", "sibling.env",
                 "/runtime/", "/state/", "/cache/", "hermes-snap", "log_hash_salt", "uploads", "document_cache",
                 "credentials.json", "id_rsa"):
        assert name not in files, name
    _, workspace = _call(stack, role, "read_file", {"path": "workspace"})
    assert "notes.md" in workspace and "escape" not in workspace and "sibling.env" not in workspace
    assert "id_rsa" not in workspace
