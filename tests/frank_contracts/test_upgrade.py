"""UPG-*, RB-*: profiles written by production (FRANK_OLD_IMAGE) upgraded in place, and the way back.

FRANK_OLD_IMAGE is built from production's branch, frank-quincy-integration (40beedc153 or later), so
its sessions carry production's own user keys and keyed session ids."""
import hashlib
import json

import pytest
from harness import SYSTEM, Stack, docker, image_from_env, prompt_text
from test_api_and_provisioning import TOOLSETS

pytestmark = pytest.mark.upgrade
PROFILES = [(c, r) for c in ("camp-a", "camp-b") for r in ("admin", "volunteer")]
FACT = "volunteers park behind the library"
FIRST = "SAY:the bake sale is on the ninth"
# Three chats of one user, and one of another user who opens like the first of them.
CHATS = [("web:7", FIRST), ("web:7", "SAY:the phone bank opens at six"), ("web:7", "SAY:yard signs go out friday"),
         ("web:8", FIRST)]


def name(slug, role):
    return f"frank-{slug}-{role}"


def keyed_sid(key: str, first: str) -> str:
    """Production's and v1.0.7's id of a chat its user opened with *first*."""
    return "api-" + hashlib.sha256(f"{key}\n{SYSTEM}\n{first}".encode()).hexdigest()[:16]


def snapshot(s) -> dict:
    out = {}
    for slug, role in PROFILES:
        n = name(slug, role)
        cfg = s.config(n)
        out[n] = {
            "env": s.read(f"profiles/{n}/.env"), "soul": s.read(f"profiles/{n}/SOUL.md"),
            "model": {k: cfg["model"].get(k) for k in ("provider", "default", "base_url", "api_key")},
            "mcp": cfg["mcp_servers"], "toolsets": cfg["platform_toolsets"]["api_server"],
            "sessions": sorted(r[0] for r in s.sql(n, "select id from sessions")),
            "messages": s.sql(n, "select session_id, role, content from messages where role in ('user','assistant') order by id"),
            "memories": s.sh(f"cat /opt/data/profiles/{n}/memories/* 2>/dev/null || true"),
        }
    return out


def copy_volume(src: str, dst: str, image: str) -> None:
    docker("volume", "create", dst)
    docker("run", "--rm", "-v", f"{src}:/from:ro", "-v", f"{dst}:/to", "--entrypoint", "sh", image, "-c",
           "cp -a /from/. /to/")


@pytest.fixture(scope="module")
def upgraded():
    """Seed on the old image, stop it, back the volume up, start the new image on it."""
    old, new = image_from_env("FRANK_OLD_IMAGE"), image_from_env("FRANK_IMAGE")
    s = Stack(new, shared_gateway=True)  # production starts the old image with `gateway run`
    backup = s.volume + "-backup"
    s.extra_volumes.append(backup)
    try:
        s.up(old)
        for slug in ("camp-a", "camp-b"):
            s.provision(slug)
        for slug, role in PROFILES:
            s.chat_when_ready(slug, role, f"SAY:hello from {slug} {role}")
        for key, first in CHATS:
            s.chat("camp-a", "admin", first, key)
        s.chat("camp-a", "admin", "TOOL:memory " + json.dumps(
            {"action": "add", "target": "memory", "content": FACT}), "web:7")
        before = snapshot(s)
        schema = s.sql(name("camp-a", "admin"), "select version from schema_version")[0][0]
        docker("stop", s.name)
        docker("rm", s.name)
        copy_volume(s.volume, backup, old)
        s.shared_gateway = False
        s.start(new)
        yield {"s": s, "before": before, "backup": backup, "old": old, "schema": schema}
    finally:
        s.down()


@pytest.mark.contract("UPG-1", "BOOT-2")
def test_every_existing_assistant_answers_without_operator_action(upgraded):
    for slug, role in PROFILES:
        assert upgraded["s"].chat_when_ready(slug, role, "SAY:still here", timeout=180).text == "still here"


@pytest.mark.contract("UPG-2", "DATA-2")
def test_settings_keys_prompts_and_transcripts_are_carried_over(upgraded):
    s, before = upgraded["s"], upgraded["before"]
    after = snapshot(s)
    for n, old in before.items():
        for key in ("env", "soul", "model", "memories"):
            assert after[n][key] == old[key], (n, key)
        # The campaign MCP entry keeps its URL and key; its allowlist is this release's role list.
        before_mcp, after_mcp = old["mcp"]["frank-ingest"], after[n]["mcp"]["frank-ingest"]
        assert {k: after_mcp[k] for k in ("url", "headers")} == {k: before_mcp[k] for k in ("url", "headers")}
        assert set(after[n]["mcp"]) == {"frank-ingest"}
        assert after_mcp["tools"]["resources"] is False and after_mcp["tools"]["prompts"] is False
        # The one deliberate change: v1.0.7's allowlist, read-only file tools included, is enforced.
        assert after[n]["toolsets"] == TOOLSETS, n
        assert set(old["sessions"]) <= set(after[n]["sessions"])
        assert [m for m in old["messages"] if m not in after[n]["messages"]] == []
        assert s.sql(n, "pragma integrity_check") == [["ok"]]


@pytest.mark.contract("UPG-3", "SESS-1", "SESS-6")
def test_an_old_conversation_continues_in_the_same_session(upgraded):
    """Every chat production stamped with its user's key continues in place, each user's own."""
    s = upgraded["s"]
    for n, (key, first) in enumerate(CHATS):
        word = f"continued after upgrade {n}"
        s.chat("camp-a", "admin", [{"role": "user", "content": first}, {"role": "assistant", "content": first[4:]},
                                   {"role": "user", "content": f"SAY:{word}"}], key)
        said = " ".join(str(r[0]) for r in s.sql(
            name("camp-a", "admin"), f"select content from messages where session_id = '{keyed_sid(key, first)}'"))
        assert first[4:] in said and word in said, (key, first, said[:300])
    assert len({keyed_sid(k, f) for k, f in CHATS}) == len(CHATS)


@pytest.mark.contract("UPG-3", "SESS-2")
def test_a_new_conversation_knows_what_was_remembered_before_the_upgrade(upgraded):
    """New, not continued: both versions keep a conversation on the prompt it started with."""
    s = upgraded["s"]
    s.chat("camp-a", "admin", "SAY:first chat on the new version", "web:7")
    assert FACT in prompt_text(s.model_calls("first chat on the new version")[-1])


@pytest.mark.contract("UPG-4", "SESS-3")
def test_search_finds_conversations_from_before_the_upgrade(upgraded):
    reply = upgraded["s"].chat("camp-a", "admin", 'TOOL:session_search {"query": "bake sale"}', "web:7")
    assert "ninth" in reply.text


@pytest.mark.contract("UPG-5")
def test_a_second_start_changes_no_configuration(upgraded):
    s = upgraded["s"]
    files = [f"profiles/{name(*p)}/config.yaml" for p in PROFILES]
    before = [s.read(f) for f in files]
    s.restart()
    assert [s.read(f) for f in files] == before
    s.chat_when_ready("camp-b", "volunteer", "SAY:ok", timeout=180)


@pytest.mark.contract("UPG-6")
def test_new_campaigns_can_be_added_after_the_upgrade(upgraded):
    s = upgraded["s"]
    used = {s.profile_env(name(*p))["API_SERVER_PORT"] for p in PROFILES}
    result = s.provision("camp-c")
    assert not {str(p["port"]) for p in result["profiles"].values()} & used
    s.chat_when_ready("camp-c", "admin", "SAY:new", timeout=120)


@pytest.mark.contract("RB-1")
def test_old_image_with_its_backup_is_fully_restored(upgraded):
    """Runs last in this module: it leaves the stack on the old image."""
    s = upgraded["s"]
    docker("stop", s.name)
    docker("rm", s.name)
    s.extra_volumes.append(s.volume)  # the upgraded data stays untouched beside the restored copy
    s.volume = s.volume + "-restored"
    copy_volume(upgraded["backup"], s.volume, upgraded["old"])
    s.shared_gateway = True
    s.start(upgraded["old"])
    for slug, role in PROFILES:
        assert s.chat_when_ready(slug, role, "SAY:rolled back", timeout=120).text == "rolled back"
    after = snapshot(s)
    for n, old in upgraded["before"].items():
        assert after[n]["env"] == old["env"] and after[n]["memories"] == old["memories"]
        assert [m for m in old["messages"] if m not in after[n]["messages"]] == []
    assert s.sql(name("camp-a", "admin"), "select version from schema_version")[0][0] == upgraded["schema"]
