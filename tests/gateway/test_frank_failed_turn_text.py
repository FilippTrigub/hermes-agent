"""Frank (CHAT-7): a turn that ended in an error sends no text as the assistant's answer.

frank-ingest shows every content delta as the assistant's words. When the model endpoint fails,
v1.0.7 puts its own failure copy ("... send /retry, or switch models with /model ...") into
``final_response``, which the chat routes used to send as the answer. It is logged instead; the
finish chunk still says ``finish_reason: "error"``. An answer cut short by length still arrives.
"""
import asyncio
import json
import logging
from unittest.mock import AsyncMock, MagicMock, patch

COPY = "Azure Foundry returned a server error on all 3 attempts. Wait a minute and send /retry."


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _frank_profile(tmp_path, monkeypatch):
    """The routes fail closed on incomplete turns in a frank profile (the API server's own home)."""
    home = tmp_path / "profiles" / "frank-camp-a-volunteer"
    home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))


def _adapter():
    from gateway.config import PlatformConfig
    from gateway.platforms.api_server import APIServerAdapter
    return APIServerAdapter(PlatformConfig(enabled=True, token="test-key"))


def _stream(result):
    from aiohttp import web
    from gateway.platforms.api_server import ThreadSafeAsyncQueue
    adapter, written = _adapter(), []

    async def agent():
        return result, {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}

    async def run():
        stream_q = ThreadSafeAsyncQueue()
        stream_q.put_nowait(None)
        task = asyncio.ensure_future(agent())
        resp = AsyncMock(spec=web.StreamResponse)
        resp.write = AsyncMock(side_effect=lambda data: written.append(data))
        resp.prepare = AsyncMock()
        req = MagicMock()
        req.headers = {}
        with patch("gateway.platforms.api_server.web.StreamResponse", return_value=resp):
            await adapter._write_sse_chat_completion(req, "cmpl-1", "m", 1, stream_q, task)
    asyncio.run(run())
    frames = [json.loads(line[6:]) for frame in written for line in frame.decode().splitlines()
              if line.startswith("data: {")]
    text = "".join(f["choices"][0]["delta"].get("content") or "" for f in frames)
    return text, frames[-1]["choices"][0]["finish_reason"]


def test_a_failed_turns_copy_is_not_sent_as_the_answer(caplog):
    with caplog.at_level(logging.WARNING):
        text, finish = _stream({"final_response": COPY, "completed": False, "failed": True, "error": "HTTP 500"})
    assert text == "" and finish == "error"
    assert "send /retry" in caplog.text


def test_an_answer_cut_short_by_length_still_arrives():
    result = {"final_response": "half an answer", "completed": False, "partial": True,
              "error": "Response truncated by the provider"}
    assert _stream_with_deltas(["half ", "an answer"], result) == "half an answer"


def test_a_normal_answer_without_deltas_still_arrives():
    assert _stream({"final_response": "the answer", "completed": True}) == ("the answer", "stop")


def test_model_text_of_a_turn_cut_short_by_an_error_arrives_as_it_streamed():
    """Model text streams as deltas; only an incomplete turn's final_response is held back."""
    result = {"final_response": "the model's half answer", "completed": False, "partial": True,
              "failed": False, "error": "connection dropped"}
    assert _stream_with_deltas(["the model's ", "half answer"], result) == "the model's half answer"


# -- Hermes's own copy on a partial (not failed) turn, from the real result builders ----------------

def _stream_with_deltas(deltas, result):
    from aiohttp import web
    from gateway.platforms.api_server import ThreadSafeAsyncQueue
    adapter, written = _adapter(), []

    async def agent():
        return result, {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}

    async def run():
        stream_q = ThreadSafeAsyncQueue()
        for d in deltas:
            stream_q.put_nowait(d)
        stream_q.put_nowait(None)
        task = asyncio.ensure_future(agent())
        resp = AsyncMock(spec=web.StreamResponse)
        resp.write = AsyncMock(side_effect=lambda data: written.append(data))
        resp.prepare = AsyncMock()
        req = MagicMock()
        req.headers = {}
        with patch("gateway.platforms.api_server.web.StreamResponse", return_value=resp):
            await adapter._write_sse_chat_completion(req, "cmpl-1", "m", 1, stream_q, task)
    asyncio.run(run())
    frames = [json.loads(line[6:]) for frame in written for line in frame.decode().splitlines()
              if line.startswith("data: {")]
    return "".join(f["choices"][0]["delta"].get("content") or "" for f in frames)


def _invalid_tool_call_result():
    from types import SimpleNamespace
    from agent.turn_tool_validation import _partial_exit
    agent = SimpleNamespace(_persist_session=lambda *a: None)
    return _partial_exit(agent, [], [], 3, "Model generated invalid tool call: frobnicate")


def _truncated_tool_args_result():
    from types import SimpleNamespace
    from agent.turn_failure_copy import site_copy
    from agent.turn_tool_validation import _partial_exit
    return _partial_exit(SimpleNamespace(_persist_session=lambda *a: None), [], [], 3, site_copy("truncated"))


def _compression_deferred_result():
    from types import SimpleNamespace
    from agent.conversation_loop import _compression_deferred_result as build
    agent = SimpleNamespace(session_id="s", _compression_skipped_due_to_lock=None, _flush_status_buffer=lambda: None)
    return build(agent, [], 2)


import pytest  # noqa: E402


@pytest.mark.parametrize("build", [_invalid_tool_call_result, _truncated_tool_args_result, _compression_deferred_result])
def test_hermes_copy_on_a_partial_turn_is_not_sent_as_the_answer(build):
    result = build()
    assert result["partial"] and not result.get("failed") and result["final_response"]
    assert _stream_with_deltas([], result) == ""


@pytest.mark.parametrize("build", [_invalid_tool_call_result, _truncated_tool_args_result, _compression_deferred_result])
def test_hermes_copy_on_a_partial_turn_is_not_sent_without_streaming(build):
    from gateway.platforms.api_server_openai_routes import _answer_text
    assert _answer_text(build(), "cmpl-1") == ""


def test_streamed_model_text_of_a_cut_short_turn_arrives_without_the_notice_after_it():
    result = {"final_response": "the model's text\n\nResponse was cut short: raise max_tokens.", "partial": True,
              "completed": False, "error": "Response remained truncated after 4 continuation attempts"}
    assert _stream_with_deltas(["the model's ", "text"], result) == "the model's text"


def test_a_completed_answer_without_deltas_still_arrives_in_both_paths():
    from gateway.platforms.api_server_openai_routes import _answer_text
    result = {"final_response": "the answer", "completed": True}
    assert _stream_with_deltas([], result) == "the answer"
    assert _answer_text(result, "cmpl-1") == "the answer"


def test_an_incomplete_turn_without_a_marker_is_withheld_in_both_routes():
    """Fail closed: e.g. "Codex app-server turn failed: ..." carries no failure marker."""
    from gateway.platforms.api_server_openai_routes import _answer_text
    for result in ({"final_response": "the model's half answer", "completed": False, "partial": True,
                    "error": "connection dropped"},
                   {"final_response": "Codex app-server turn failed: boom. Fall back with `/model --runtime auto`.",
                    "completed": False, "error": "boom"}):
        assert _stream_with_deltas([], dict(result)) == ""
        assert _answer_text(dict(result), "cmpl-1") == ""


def test_model_text_cut_short_by_length_arrives_without_streaming():
    from gateway.platforms.api_server_openai_routes import _answer_text
    result = {"final_response": "half an answer", "completed": False, "partial": True,
              "error": "Response truncated by the provider"}
    assert _answer_text(result, "cmpl-1") == "half an answer"


def test_outside_a_frank_profile_upstream_keeps_partial_text(tmp_path, monkeypatch):
    from gateway.platforms.api_server_openai_routes import _answer_text
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "plain"))
    result = {"final_response": "the model's half answer", "completed": False, "partial": True,
              "error": "connection dropped"}
    assert _answer_text(result, "cmpl-1") == "the model's half answer"


# -- budget-exhausted copy and one rule for both routes ---------------------------------------------

def _summary_agent(monkeypatch, attempt):
    from types import SimpleNamespace
    from agent import chat_completion_helpers as helpers
    monkeypatch.setattr(helpers, "_chat_summary_attempt", lambda agent, msgs, rid: attempt)
    monkeypatch.setattr(helpers, "_iteration_summary_api_messages", lambda agent, msgs: msgs)
    return SimpleNamespace(api_mode="chat_completions", max_iterations=90, suppress_status_output=True,
                           _safe_print=lambda *a, **k: None)


@pytest.mark.parametrize("attempt", [lambda n: "", lambda n: (_ for _ in ()).throw(RuntimeError("down"))],
                         ids=["empty-summary", "summary-call-fails"])
def test_the_budget_copy_is_flagged_where_it_is_written(monkeypatch, attempt):
    from agent.chat_completion_helpers import handle_max_iterations
    agent = _summary_agent(monkeypatch, attempt)
    text = handle_max_iterations(agent, [], 90)
    assert text and agent._runtime_copy_text == text


def test_a_real_budget_summary_is_not_flagged(monkeypatch):
    from agent.chat_completion_helpers import handle_max_iterations
    agent = _summary_agent(monkeypatch, lambda n: "Here is where I got to.")
    assert handle_max_iterations(agent, [], 90) == "Here is where I got to."
    assert agent._runtime_copy_text is None


BUDGET_COPY = {"final_response": "I reached the iteration limit and couldn't generate a summary.",
               "completed": False, "turn_exit_reason": "max_iterations_reached(90/90)", "hermes_copy": True}
BUDGET_SUMMARY = {"final_response": "Here is where I got to.", "completed": False,
                  "turn_exit_reason": "max_iterations_reached(90/90)"}
INTERRUPTED = {"final_response": "Operation interrupted: waiting for model response (3.1s elapsed).",
               "completed": True, "interrupted": True}


@pytest.mark.parametrize("result", [BUDGET_COPY, INTERRUPTED], ids=["budget-copy", "interrupt-notice"])
def test_hermes_text_is_withheld_alike_in_both_routes(result):
    from gateway.platforms.api_server_openai_routes import _answer_text
    assert _stream_with_deltas([], dict(result)) == ""
    assert _answer_text(dict(result), "cmpl-1") == ""


def test_a_real_budget_summary_arrives_in_both_routes():
    from gateway.platforms.api_server_openai_routes import _answer_text
    assert _stream_with_deltas([], dict(BUDGET_SUMMARY)) == "Here is where I got to."
    assert _answer_text(dict(BUDGET_SUMMARY), "cmpl-1") == "Here is where I got to."


def _budget_agent(summary, copy):
    from types import SimpleNamespace

    def handle(messages, api_call_count):
        agent._runtime_copy_text = summary if copy else None
        return summary
    agent = SimpleNamespace(max_iterations=2, iteration_budget=SimpleNamespace(remaining=0), quiet_mode=True,
                            _emit_diagnostic_status=lambda *a: None, _safe_print=lambda *a, **k: None,
                            _handle_max_iterations=handle)
    return agent


@pytest.mark.parametrize("copy", [True, False])
def test_the_budget_flag_is_set_where_the_fallback_is_resolved(copy):
    """Set before the finalizer transforms the text, so a transform cannot unflag Hermes's copy."""
    import logging
    from agent.turn_finalizer import _resolve_budget_fallback
    agent = _budget_agent("I reached the iteration limit and couldn't generate a summary." if copy else "Summary.", copy)
    final, *_ = _resolve_budget_fallback(
        agent, final_response=None, api_call_count=2, interrupted=False, failed=False, messages=[],
        _turn_exit_reason="budget_exhausted", _pending_verification_response=None,
        _pending_verification_response_previewed=False, logger=logging.getLogger("t"))
    assert final and agent._turn_hermes_copy is copy


def test_a_turn_that_never_hit_the_budget_is_not_flagged():
    import logging
    from agent.turn_finalizer import _resolve_budget_fallback
    agent = _budget_agent("x", True)
    agent._turn_hermes_copy = True  # left over from an earlier turn
    agent.iteration_budget.remaining, agent.max_iterations = 5, 90
    _resolve_budget_fallback(
        agent, final_response="answer", api_call_count=1, interrupted=False, failed=False, messages=[],
        _turn_exit_reason="completed", _pending_verification_response=None,
        _pending_verification_response_previewed=False, logger=logging.getLogger("t"))
    assert agent._turn_hermes_copy is False
