"""UPG-*, RB-*: synthetic v0.18.2 profiles upgraded in place, and the way back."""
import hashlib
import json

import pytest
from harness import SYSTEM, Stack, docker, image_from_env, prompt_text
from test_api_and_provisioning import TOOLSETS

pytestmark = pytest.mark.upgrade
PROFILES = [(c, r) for c in ("camp-a", "camp-b") for r in ("admin", "volunteer")]
FACT = "volunteers park behind the library"
FIRST = "SAY:the bake sale is on the ninth"
UNSTAMPED = "SAY:the phone bank opens at six"


def name(slug, role):
    return f"frank-{slug}-{role}"


def legacy_sid(first: str) -> str:
    return "api-" + hashlib.sha256(f"{SYSTEM}\n{first}".encode()).hexdigest()[:16]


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
    s = Stack(new)
    backup = s.volume + "-backup"
    s.extra_volumes.append(backup)
    try:
        s.up(old)
        for slug in ("camp-a", "camp-b"):
            s.provision(slug)
        for slug, role in PROFILES:
            s.chat_when_ready(slug, role, f"SAY:hello from {slug} {role}")
        s.chat("camp-a", "admin", FIRST, "web:7")
        s.chat("camp-a", "admin", UNSTAMPED, "web:7")
        # Production stamps each API session with its user's key (3b6c817e669); the old image here
        # predates that, so stamp the FIRST conversation the way production has.
        s.py("import sqlite3\n"
             f"c = sqlite3.connect('/opt/data/profiles/{name('camp-a', 'admin')}/state.db')\n"
             f"c.execute(\"update sessions set session_key = 'web:7' where id = '{legacy_sid(FIRST)}'\")\n"
             "c.commit()")
        s.chat("camp-a", "admin", "TOOL:memory " + json.dumps(
            {"action": "add", "target": "memory", "content": FACT}), "web:7")
        before = snapshot(s)
        schema = s.sql(name("camp-a", "admin"), "select version from schema_version")[0][0]
        docker("stop", s.name)
        docker("rm", s.name)
        copy_volume(s.volume, backup, old)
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
        for key in ("env", "soul", "model", "mcp", "memories"):
            assert after[n][key] == old[key], (n, key)
        # The one deliberate change: v1.0.7's allowlist, read-only file tools included, is enforced.
        assert after[n]["toolsets"] == TOOLSETS, n
        assert set(old["sessions"]) <= set(after[n]["sessions"])
        assert [m for m in old["messages"] if m not in after[n]["messages"]] == []
        assert s.sql(n, "pragma integrity_check") == [["ok"]]


@pytest.mark.contract("UPG-3", "SESS-1")
def test_an_old_conversation_continues_in_the_same_session(upgraded):
    """A conversation stamped with its user's key continues in place; an unstamped one, which
    could be anyone's, continues in a new session of that user, the model still seeing its history."""
    s = upgraded["s"]
    for first, word in ((FIRST, "continued after upgrade"), (UNSTAMPED, "unstamped continued")):
        s.chat("camp-a", "admin", [{"role": "user", "content": first}, {"role": "assistant", "content": first[4:]},
                                   {"role": "user", "content": f"SAY:{word}"}], "web:7")
        assert first[4:] in prompt_text(s.model_calls(word)[-1])
    said = " ".join(str(r[0]) for r in s.sql(
        name("camp-a", "admin"), f"select content from messages where session_id = '{legacy_sid(FIRST)}'"))
    assert "bake sale" in said and "continued after upgrade" in said
    keyed = "api-" + hashlib.sha256(f"web:7\0{SYSTEM}\n{UNSTAMPED}".encode()).hexdigest()[:16]
    said = " ".join(str(r[0]) for r in s.sql(
        name("camp-a", "admin"), f"select content from messages where session_id = '{keyed}'"))
    assert "unstamped continued" in said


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
    s.start(upgraded["old"])
    for slug, role in PROFILES:
        assert s.chat_when_ready(slug, role, "SAY:rolled back", timeout=120).text == "rolled back"
    after = snapshot(s)
    for n, old in upgraded["before"].items():
        assert after[n]["env"] == old["env"] and after[n]["memories"] == old["memories"]
        assert [m for m in old["messages"] if m not in after[n]["messages"]] == []
    assert s.sql(name("camp-a", "admin"), "select version from schema_version")[0][0] == upgraded["schema"]
