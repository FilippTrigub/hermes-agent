"""Stand-in for the two services a Frank gateway talks to: the Azure model and frank-ingest's MCP.

Stdlib only, so it runs under any image's Python. It never contacts anything. Every request is
recorded and readable at ``GET /__log``; the model's behaviour is chosen by a marker in the last
user message, so a test can force a tool call the real model would only sometimes make:

    SAY:<text>            reply with exactly <text>
    TOOL:<name> <json>    call that tool (matched by suffix against the offered tools; an unoffered
                          name is called anyway, which is how the shell boundary is attacked), then
                          reply ``RESULT:<tool output>``
    SLOW:<n>              stream n chunks, 0.4 s apart
    FAIL:<status>         answer the HTTP status
"""
import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG: list[dict] = []
LOCK = threading.Lock()

ALL_MCP_TOOLS = [
    "get_voters_schema", "query_voters", "add_diary_entry", "add_contact", "get_contacts",
    "add_finance_record", "get_field_status", "get_precinct", "analyze_voters", "analyze_results",
    "list_target_groups", "get_target_group", "create_target_group", "update_target_group",
    "generate_lists", "get_list_generation_job", "assign_list", "record_voter_result",
    "get_volunteers", "distribute_lists", "add_goal", "complete_goal", "who_am_i",
    "get_my_lists", "get_list_voters", "submit_result",
    # Operator-only tools the real server also registers; no Frank profile may offer them.
    "create_upload", "run_pipeline", "get_source_status",
]


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return ""


def _turn(body: dict) -> tuple[str, str | None]:
    """(last user text, tool output after it or None) for either OpenAI wire format."""
    user, output = "", None
    for item in body.get("input") or body.get("messages") or []:
        if not isinstance(item, dict):
            continue
        if item.get("role") == "user":
            user, output = _text(item.get("content")), None
        elif item.get("type") == "function_call_output":
            output = _text(item.get("output"))
        elif item.get("role") == "tool":
            output = _text(item.get("content"))
    return user, output


def _offered(body: dict) -> list[str]:
    return [t.get("name") or (t.get("function") or {}).get("name", "") for t in body.get("tools") or []]


def _plan(body: dict):
    user, output = _turn(body)
    for marker in ("TOOL:", "SAY:", "SLOW:", "FAIL:"):
        at = user.find(marker)
        if at < 0:
            continue
        arg = user[at + len(marker):]
        if marker == "SAY:":
            return "text", [arg]
        if marker == "FAIL:":
            return "fail", int(arg.split()[0])
        if marker == "SLOW:":
            return "slow", [f"chunk{i} " for i in range(int(arg.split()[0]))]
        if output is not None:
            return "text", [f"RESULT:{output}"]
        name, _, raw = arg.partition(" ")
        match = next((o for o in _offered(body) if o == name or o.endswith(("_" + name))), name)
        return "tool", (match, raw.strip() or "{}")
    return "text", ["ok"]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _json(self, status: int, payload, headers=()):
        data = b"" if payload is None else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/__log":
            with LOCK:
                return self._json(200, list(LOG))
        if self.path.startswith("/api/mcp"):
            # A stateless SDK server opens the optional server-to-client stream and never writes to it.
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.flush()
            self.close_connection = True
            return self.connection.settimeout(600) or self._hold_open()
        self._json(404, {"error": "not here"})

    def _hold_open(self):
        try:
            self.rfile.read(1)  # returns when the client hangs up
        except OSError:
            pass

    def do_DELETE(self):
        if self.path == "/__log":
            with LOCK:
                LOG.clear()
        self._json(200, {})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        with LOCK:
            LOG.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": body, "t": time.time()})
        if self.path.startswith("/api/mcp"):
            return self._mcp(body)
        path = self.path.split("?")[0]
        if path.endswith("/responses"):
            return self._model(body, responses=True)
        if path.endswith("/chat/completions"):
            return self._model(body, responses=False)
        self._json(404, {"error": {"message": f"unknown path {self.path}"}})

    # -- MCP (streamable HTTP, answered as SSE like frank-ingest's stateless SDK server) --------
    def _mcp(self, msg):
        if "id" not in msg:
            return self._json(202, None)
        method, params = msg.get("method"), msg.get("params") or {}
        if method == "initialize":
            result = {"protocolVersion": params.get("protocolVersion", "2025-03-26"),
                      "capabilities": {"tools": {}}, "serverInfo": {"name": "stub", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [{"name": n, "description": f"stub {n}",
                                 "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}}}
                                for n in ALL_MCP_TOOLS]}
        elif method == "tools/call":
            key = self.headers.get("x-api-key")
            result = {"content": [{"type": "text", "text": f"{params.get('name')} ran for {key}"}]}
        elif method == "ping":
            result = {}
        else:
            return self._mcp_reply({"jsonrpc": "2.0", "id": msg["id"],
                                    "error": {"code": -32601, "message": "Method not found"}})
        self._mcp_reply({"jsonrpc": "2.0", "id": msg["id"], "result": result})

    def _mcp_reply(self, payload):
        data = f"event: message\ndata: {json.dumps(payload)}\n\n".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    # -- model ---------------------------------------------------------------------------------
    def _sse(self, obj, event=None):
        head = f"event: {event}\n" if event else ""
        data = obj if isinstance(obj, str) else json.dumps(obj)
        self.wfile.write(f"{head}data: {data}\n\n".encode())
        self.wfile.flush()

    def _model(self, body, *, responses: bool):
        kind, arg = _plan(body)
        if kind == "fail":
            return self._json(arg, {"error": {"message": "stub model failure", "type": "server_error"}})
        pause = 0.4 if kind == "slow" else 0
        if not body.get("stream"):
            return self._json(200, self._whole(body, kind, arg, responses))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        (self._stream_responses if responses else self._stream_chat)(body, kind, arg, pause)

    def _items(self, kind, arg):
        if kind == "tool":
            return [{"type": "function_call", "id": "fc_" + uuid.uuid4().hex[:8], "status": "completed",
                     "call_id": "call_" + uuid.uuid4().hex[:8], "name": arg[0], "arguments": arg[1]}]
        return [{"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
                 "content": [{"type": "output_text", "text": "".join(arg), "annotations": []}]}]

    def _response(self, body, kind, arg):
        return {"id": "resp_" + uuid.uuid4().hex[:8], "object": "response", "created_at": int(time.time()),
                "status": "completed", "model": body.get("model"), "output": self._items(kind, arg),
                "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
                "usage": {"input_tokens": 111, "output_tokens": 22, "total_tokens": 133,
                          "input_tokens_details": {"cached_tokens": 0},
                          "output_tokens_details": {"reasoning_tokens": 0}}}

    def _whole(self, body, kind, arg, responses):
        if responses:
            return self._response(body, kind, arg)
        msg = {"role": "assistant", "content": None if kind == "tool" else "".join(arg)}
        if kind == "tool":
            msg["tool_calls"] = [{"id": "call_1", "type": "function",
                                  "function": {"name": arg[0], "arguments": arg[1]}}]
        return {"id": "c1", "object": "chat.completion", "created": 1, "model": body.get("model"),
                "choices": [{"index": 0, "message": msg,
                             "finish_reason": "tool_calls" if kind == "tool" else "stop"}],
                "usage": {"prompt_tokens": 111, "completion_tokens": 22, "total_tokens": 133}}

    def _stream_responses(self, body, kind, arg, pause):
        final = self._response(body, kind, arg)
        seq = iter(range(10_000))
        item = final["output"][0]

        def emit(event, **fields):
            self._sse({"type": event, "sequence_number": next(seq), **fields}, event)
        emit("response.created", response={**final, "status": "in_progress", "output": []})
        emit("response.output_item.added", output_index=0, item={**item, "status": "in_progress", **(
            {"arguments": ""} if kind == "tool" else {"content": []})})
        if kind == "tool":
            emit("response.function_call_arguments.delta", item_id=item["id"], output_index=0, delta=arg[1])
            emit("response.function_call_arguments.done", item_id=item["id"], output_index=0, arguments=arg[1])
        else:
            emit("response.content_part.added", item_id=item["id"], output_index=0, content_index=0,
                 part={"type": "output_text", "text": "", "annotations": []})
            for chunk in arg:
                emit("response.output_text.delta", item_id=item["id"], output_index=0, content_index=0,
                     delta=chunk, logprobs=[])
                time.sleep(pause)
            emit("response.output_text.done", item_id=item["id"], output_index=0, content_index=0,
                 text="".join(arg), logprobs=[])
        emit("response.output_item.done", output_index=0, item=item)
        emit("response.completed", response=final)

    def _stream_chat(self, body, kind, arg, pause):
        base = {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": body.get("model")}

        def emit(delta, finish=None):
            self._sse({**base, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]})
        if kind == "tool":
            emit({"role": "assistant", "tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                                                       "function": {"name": arg[0], "arguments": arg[1]}}]})
        else:
            for chunk in arg:
                emit({"content": chunk})
                time.sleep(pause)
        emit({}, "tool_calls" if kind == "tool" else "stop")
        self._sse({**base, "choices": [], "usage": {"prompt_tokens": 111, "completion_tokens": 22,
                                                    "total_tokens": 133}})
        self._sse("[DONE]")


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 9000), Handler).serve_forever()
