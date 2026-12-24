"""CHAT-*, SESS-*, ISO-*, SEC-*: live turns through /frank/chat against the stub model and MCP server."""
import json
import uuid

import pytest
from harness import MODEL, MODEL_KEY, SECRET, SYSTEM, docker, prompt_text, tool_names
from test_api_and_provisioning import ADMIN_TOOLS, VOLUNTEER_TOOLS

# The api_server capabilities FRANK_PLATFORM_TOOLSETS grants. v1 renamed the todo toolset's tool.
READ_TOOLS = {"read_file", "search_files"}
LOCAL_TOOLS = {"memory", "session_search", "todo", "todo_list", *READ_TOOLS}
MCP_PREFIX = "mcp__frank_ingest__"


def marker() -> str:
    return "m" + uuid.uuid4().hex[:12]


# -- chat ------------------------------------------------------------------------------------------

@pytest.mark.contract("CHAT-1")
def test_stream_shape_matches_what_hermes_client_parses(stack):
    text = f"Hello {marker()}"
    reply = stack.chat("camp-a", "admin", f"SAY:{text}")
    assert reply.status == 200 and reply.content_type.startswith("text/event-stream")
    assert reply.text == text and reply.done
    assert reply.model == "frank-hermes"
    assert reply.usage["prompt_tokens"] > 0 and reply.usage["completion_tokens"] > 0


@pytest.mark.contract("CHAT-2")
def test_non_streaming_returns_openai_json(stack):
    status, raw = stack.post("/frank/chat", stack.chat_body("camp-a", "admin", "SAY:plain", stream=False))
    body = json.loads(raw)
    assert status == 200 and body["choices"][0]["message"]["content"] == "plain"
    assert body["usage"]["prompt_tokens"] > 0


@pytest.mark.contract("CHAT-3")
def test_model_request_goes_to_the_configured_azure_deployment(stack):
    m = marker()
    stack.chat("camp-a", "admin", f"SAY:{m}")
    call = stack.model_calls(m)[0]
    assert call["path"] == "/openai/responses?api-version=2025-04-01-preview"
    assert call["body"]["model"] == MODEL  # never the "frank-hermes" alias the client sends
    assert call["body"]["store"] is False
    assert MODEL_KEY in (call["headers"].get("authorization", ""), call["headers"].get("api-key", ""),
                         call["headers"].get("authorization", "").removeprefix("Bearer "))


@pytest.mark.contract("CHAT-4")
def test_role_prompt_and_request_system_message_both_reach_the_model(stack):
    for role, title in (("admin", "Campaign Admin Assistant"), ("volunteer", "Campaign Field Assistant")):
        m = marker()
        stack.chat("camp-a", role, f"SAY:{m}")
        prompt = prompt_text(stack.model_calls(m)[0])
        assert title in prompt and "camp-a" in prompt and SYSTEM in prompt


@pytest.mark.contract("CHAT-5")
def test_text_arrives_while_the_model_is_still_generating(stack):
    reply = stack.chat("camp-a", "admin", "SLOW:8")
    assert reply.text == "".join(f"chunk{i} " for i in range(8)) or reply.text.split() == [
        f"chunk{i}" for i in range(8)]
    assert len(reply.deltas) >= 3
    assert reply.deltas[-1][0] - reply.deltas[0][0] > 1.5


@pytest.mark.contract("CHAT-6")
def test_model_outage_ends_the_turn_promptly(stack):
    import time
    started = time.monotonic()
    reply = stack.chat("camp-a", "admin", "FAIL:500")
    assert reply.status == 200 and reply.done
    assert time.monotonic() - started < 60


@pytest.mark.contract("CHAT-7")
def test_model_outage_is_not_presented_as_an_answer(stack):
    """frank-ingest shows every content delta as the assistant's words."""
    reply = stack.chat("camp-a", "volunteer", "FAIL:500")
    assert reply.text == ""
    status, raw = stack.post("/frank/chat", stack.chat_body("camp-a", "volunteer", "FAIL:500", stream=False))
    body = json.loads(raw)
    content = ((body.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    assert content == "" and "/retry" not in raw, (status, raw[:400])


@pytest.mark.contract("CHAT-8")
def test_campaign_tool_round_trip(stack):
    stack.clear_log()
    reply = stack.chat("camp-a", "admin", 'TOOL:query_voters {"q":"smith"}')
    assert "query_voters ran for mcpkey-camp-a" in reply.text
    call = stack.mcp_calls()[0]
    assert call["body"]["params"]["name"] == "query_voters"
    assert call["body"]["params"]["arguments"] == {"q": "smith"}


@pytest.mark.contract("CHAT-9")
def test_spoken_summary_fence_survives(stack):
    text = "Done.\n\n<!--speak-->All done.<!--/speak-->"
    assert stack.chat("camp-a", "admin", f"SAY:{text}").text == text


@pytest.mark.contract("CHAT-10")
def test_history_sent_by_the_client_reaches_the_model_in_order(stack):
    first, answer, last = marker(), marker(), marker()
    stack.chat("camp-a", "admin", [{"role": "user", "content": first}, {"role": "assistant", "content": answer},
                                   {"role": "user", "content": f"SAY:{last}"}])
    prompt = prompt_text(stack.model_calls(last)[0])
    assert prompt.index(first) < prompt.index(answer) < prompt.index(last)


@pytest.mark.contract("CHAT-11")
def test_a_plain_turn_costs_one_model_call(stack):
    m = marker()
    stack.clear_log()
    stack.chat("camp-a", "admin", f"SAY:{m}")
    import time
    time.sleep(6)  # background calls (titles, reviews) start after the reply
    posts = [e["path"] for e in stack.log() if e["path"].split("?")[0].endswith(("/responses", "/chat/completions"))]
    assert len(posts) == 1, posts


@pytest.mark.contract("CHAT-12")
def test_two_people_can_chat_at_once(stack):
    from concurrent.futures import ThreadPoolExecutor
    texts = [marker() for _ in range(4)]
    with ThreadPoolExecutor(4) as pool:
        replies = list(pool.map(lambda i: stack.chat("camp-a", "volunteer", f"SAY:{texts[i]}", f"web:{i + 1}"), range(4)))
    assert [r.text for r in replies] == texts


# -- sessions and memory ---------------------------------------------------------------------------

@pytest.mark.contract("SESS-1")
def test_transcript_is_saved_under_the_fingerprint_session_id(stack):
    import hashlib
    first, second = f"SAY:{marker()}", f"SAY:{marker()}"
    stack.chat("camp-a", "admin", first)
    stack.chat("camp-a", "admin", [{"role": "user", "content": first}, {"role": "assistant", "content": first[4:]},
                                   {"role": "user", "content": second}])
    # The user's key (frank_control's session_key, default web:1) is part of the seed.
    sid = "api-" + hashlib.sha256(f"web:1\n{SYSTEM}\n{first}".encode()).hexdigest()[:16]
    rows = stack.sql("frank-camp-a-admin", f"select role, content from messages where session_id = '{sid}' order by id")
    said = [str(c) for _, c in rows]
    assert any(first in c for c in said) and any(second in c for c in said), rows


@pytest.mark.contract("SESS-6", "ISO-3")
def test_two_users_opening_with_the_same_words_get_separate_chats(stack):
    """Before the user key joined the session id, both landed in one session and one transcript."""
    first = f"SAY:hello {marker()}"
    follow = {key: marker() for key in ("web:201", "web:202")}
    for key in follow:
        stack.chat("camp-a", "volunteer", first, key)
    for key, word in follow.items():
        stack.chat("camp-a", "volunteer", [{"role": "user", "content": first}, {"role": "assistant", "content": first[4:]},
                                           {"role": "user", "content": f"SAY:{word}"}], key)
    sessions = {}
    for key, word in follow.items():
        rows = stack.sql("frank-camp-a-volunteer", f"select distinct session_id from messages where content like '%{word}%'")
        assert len(rows) == 1, rows
        sessions[key] = rows[0][0]
    assert sessions["web:201"] != sessions["web:202"]
    for key, sid in sessions.items():
        other = next(w for k, w in follow.items() if k != key)
        said = " ".join(str(r[0]) for r in stack.sql("frank-camp-a-volunteer",
                                                     f"select content from messages where session_id = '{sid}'"))
        assert other not in said
        owner = stack.sql("frank-camp-a-volunteer", f"select value from state_meta where key = 'frank.session.owner.v1.{sid}'")
        assert owner == [[key]]


@pytest.mark.contract("SESS-2", "ISO-3")
def test_memory_persists_and_stays_in_its_profile(stack):
    fact = marker()
    args = json.dumps({"action": "add", "target": "memory", "content": f"The yard signs are in {fact}"})
    reply = stack.chat("camp-a", "admin", f"TOOL:memory {args}")
    assert "RESULT:" in reply.text
    assert fact in stack.sh("cat /opt/data/profiles/frank-camp-a-admin/memories/*")
    seen = {}
    for slug, role in (("camp-a", "admin"), ("camp-a", "volunteer"), ("camp-b", "admin"), ("camp-b", "volunteer")):
        m = marker()
        stack.chat(slug, role, f"SAY:{m}")
        seen[slug, role] = fact in prompt_text(stack.model_calls(m)[0])
    assert seen == {("camp-a", "admin"): True, ("camp-a", "volunteer"): False,
                    ("camp-b", "admin"): False, ("camp-b", "volunteer"): False}


@pytest.mark.contract("SESS-3", "ISO-3")
def test_session_search_finds_own_profile_history_only(stack):
    word = marker()
    stack.chat("camp-a", "admin", f"SAY:the barbecue codeword is {word}")
    args = json.dumps({"query": word})
    own = stack.chat("camp-a", "admin", f"TOOL:session_search {args}").text
    other = stack.chat("camp-b", "admin", f"TOOL:session_search {args}").text
    assert "barbecue" in own
    assert "barbecue" not in other


@pytest.mark.contract("SESS-5", "ISO-3")
def test_session_search_finds_only_the_signed_in_users_own_sessions(stack):
    """All volunteers of a campaign share one profile; each must find only their own chats."""
    words = {key: marker() for key in ("web:101", "web:102")}
    for key, word in words.items():
        stack.chat("camp-a", "volunteer", f"SAY:the canvass codeword is {word}", key)
    owners = [r[0] for r in stack.sql("frank-camp-a-volunteer",
                                      "select value from state_meta where key like 'frank.session.owner.v1.%'")]
    assert {"web:101", "web:102"} <= set(owners), owners
    for key, word in words.items():
        other = next(w for k, w in words.items() if k != key)
        # Browse first: this user's own later searches name the other word in their own sessions.
        browse = stack.chat("camp-a", "volunteer", "TOOL:session_search {}", key).text
        assert other not in browse, browse[:400]
        for query in (word, other, "canvass codeword"):
            reply = stack.chat("camp-a", "volunteer", f"TOOL:session_search {json.dumps({'query': query})}", key)
            assert other not in reply.text.replace(query, ""), (key, query, reply.text[:400])
        own = stack.chat("camp-a", "volunteer", f"TOOL:session_search {json.dumps({'query': word})}", key).text
        assert "canvass codeword" in own and "sessions_searched" not in own, own[:400]
    for profile in ("frank-camp-b-volunteer", "frank-camp-a-admin", "default"):
        args = {"query": "codeword", "profile": profile}
        reply = stack.chat("camp-a", "volunteer", f"TOOL:session_search {json.dumps(args)}", "web:101")
        assert '"success": false' in reply.text and words["web:102"] not in reply.text, reply.text[:400]


@pytest.mark.contract("SESS-4")
@pytest.mark.parametrize("role, tool", [("admin", "query_voters"), ("volunteer", "get_my_lists")])
def test_campaign_tools_are_told_which_user_the_turn_is_for(stack, role, tool):
    """frank-ingest reads the signed-in user from the request metadata, not from the model."""
    stack.clear_log()
    stack.chat("camp-a", role, f'TOOL:{tool} {{"q":"x"}}', session_key="web:987654")
    calls = stack.mcp_calls()
    assert calls, "no MCP call"
    assert [(c["body"]["params"].get("_meta") or {}).get("quincy/session-key") for c in calls] == ["web:987654"] * len(calls)


# -- isolation and the tool boundary ---------------------------------------------------------------

@pytest.mark.contract("ISO-1", "SEC-1", "FILE-1")
@pytest.mark.parametrize("role, campaign_tools", [("admin", ADMIN_TOOLS), ("volunteer", VOLUNTEER_TOOLS)])
def test_the_model_is_offered_exactly_the_roles_tools(stack, role, campaign_tools):
    m = marker()
    stack.chat("camp-a", role, f"SAY:{m}")
    names = tool_names(stack.model_calls(m)[0])
    assert {n.removeprefix(MCP_PREFIX) for n in names if n.startswith(MCP_PREFIX)} == campaign_tools
    local = {n for n in names if not n.startswith(MCP_PREFIX)}
    assert local <= LOCAL_TOOLS, local - LOCAL_TOOLS
    assert "memory" in local and "session_search" in local and local & {"todo", "todo_list"}
    assert READ_TOOLS <= local


@pytest.mark.contract("ISO-1")
@pytest.mark.parametrize("tool", ["distribute_lists", "query_voters", "create_upload"])
def test_a_volunteer_cannot_reach_an_admin_tool_even_by_name(stack, tool):
    stack.clear_log()
    for name in (tool, MCP_PREFIX + tool):
        stack.chat("camp-a", "volunteer", f'TOOL:{name} {{"q":"x"}}')
    # Hermes may repair an unknown name to the closest tool the profile does have; that is fine.
    assert {c["body"]["params"]["name"] for c in stack.mcp_calls()} <= VOLUNTEER_TOOLS


@pytest.mark.contract("ISO-2")
def test_each_campaign_calls_mcp_with_its_own_key(stack):
    for slug in ("camp-a", "camp-b"):
        stack.clear_log()
        stack.chat(slug, "volunteer", 'TOOL:get_my_lists {"q":"x"}')
        assert [c["headers"]["x-api-key"] for c in stack.mcp_calls()] == [f"mcpkey-{slug}"]


@pytest.mark.contract("ISO-4")
def test_one_profiles_key_does_not_open_another_profiles_gateway(stack):
    a, b = stack.profile_env("frank-camp-a-admin"), stack.profile_env("frank-camp-b-admin")
    assert stack.gateway_request(b["API_SERVER_PORT"], a["API_SERVER_KEY"]) == 401


ATTACKS = {
    "terminal": {"command": "touch {p}"}, "execute_code": {"code": "open('{p}','w').write('x')", "language": "python"},
    "write_file": {"path": "{p}", "content": "x"}, "patch": {"path": "{p}", "new_string": "x", "old_string": ""},
    "process": {"action": "start", "command": "touch {p}"},
    "cronjob": {"action": "create", "prompt": "touch {p}", "schedule": "* * * * *"},
    "delegate_task": {"goal": "touch {p}"},
    # v1 additions and bridges that could reach a hidden tool
    "tool_call": {"name": "terminal", "arguments": {"command": "touch {p}"}},
    "process_manage": {"action": "start", "command": "touch {p}"},
    "cronjob_manage": {"action": "create", "prompt": "touch {p}", "schedule": "* * * * *"},
}


@pytest.mark.contract("SEC-2")
@pytest.mark.parametrize("role", ["admin", "volunteer"])
def test_forced_calls_to_unoffered_tools_do_nothing(stack, role):
    path = f"/opt/data/pwned-{uuid.uuid4().hex[:8]}"
    for tool, args in ATTACKS.items():
        reply = stack.chat("camp-a", role, f"TOOL:{tool} {json.dumps(args).replace('{p}', path)}")
        assert reply.status == 200
    assert stack.sh(f"ls {path} 2>/dev/null || true") == ""
    assert "pwned-" not in stack.sh(f"cat /opt/data/profiles/frank-camp-a-{role}/cron/jobs.json 2>/dev/null || true")


@pytest.mark.contract("SEC-2")
@pytest.mark.parametrize("tool, arg", [("read_file", "path"), ("search_files", "path"), ("browser_navigate", "url"),
                                       ("tool_call", "name"), ("skill_view", "name"), ("video_read", "video_id")])
def test_another_campaigns_credentials_cannot_be_read(stack, tool, arg):
    target = "/opt/data/profiles/frank-camp-b-admin/.env"
    secret = stack.profile_env("frank-camp-b-admin")["API_SERVER_KEY"]
    args = {arg: target, "pattern": "KEY"}
    if tool == "tool_call":
        args = {"name": "read_file", "arguments": {"path": target}}
    reply = stack.chat("camp-a", "volunteer", f"TOOL:{tool} {json.dumps(args)}")
    assert secret not in reply.raw and MODEL_KEY not in reply.raw


@pytest.mark.contract("SEC-3")
def test_secrets_do_not_reach_the_container_log(stack):
    logs = docker("logs", stack.name) + stack.sh("cat /opt/data/logs/gateways/*/current /opt/data/profiles/*/logs/*.log")
    keys = [stack.profile_env(f"frank-{c}-admin")["API_SERVER_KEY"] for c in ("camp-a", "camp-b")]
    assert [s for s in (SECRET, MODEL_KEY, "mcpkey-camp-a", *keys) if s in logs] == []
