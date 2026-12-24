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
    text, finish = _stream({"final_response": "half an answer", "completed": False, "partial": True,
                            "error": "Response truncated by the provider"})
    assert text == "half an answer" and finish == "length"


def test_a_normal_answer_without_deltas_still_arrives():
    assert _stream({"final_response": "the answer", "completed": True}) == ("the answer", "stop")


def test_model_text_of_a_turn_cut_short_by_an_error_still_arrives():
    """Only a failed turn's copy is withheld; partial model text is the model's own words."""
    text, finish = _stream({"final_response": "the model's half answer", "completed": False, "partial": True,
                            "failed": False, "error": "connection dropped"})
    assert text == "the model's half answer" and finish == "error"
