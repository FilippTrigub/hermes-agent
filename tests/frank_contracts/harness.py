"""Drive a real Frank container the way production does. Stdlib + the docker CLI only."""
from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).parent
SECRET = "contract-test-secret-" + "x" * 43
MODEL_KEY = "contract-model-key-0123456789"
MODEL = "gpt-5.6-luna"
MODEL_HOST = "contract-test.cognitiveservices.azure.com"  # alias on a private docker network
MODEL_URL = f"http://{MODEL_HOST}:9000/openai?api-version=2025-04-01-preview"
MCP_URL = "http://app.frank.test:9000/api/mcp"
SYSTEM = "Append a spoken summary."  # stands in for frank-ingest's SPOKEN_SUMMARY_SYSTEM_PROMPT
PY = "/opt/hermes/.venv/bin/python"
# Runs as the service user: only it may read which sockets its own processes hold.
LISTENERS = """
import json, os, subprocess
from pathlib import Path
slots = [Path('/run/service/frank-control'), *Path('/run/hermes-service').glob('gateway-*')]
owners = {}
for slot in slots:
    pid = subprocess.run(['/command/s6-svstat', '-o', 'pid', str(slot)], capture_output=True, text=True).stdout.strip()
    try:
        owners |= {os.readlink(fd): slot.name for fd in Path('/proc', pid, 'fd').iterdir()}
    except OSError:
        pass
rows = [line.split() for table in ('tcp', 'tcp6') for line in Path('/proc/net', table).read_text().splitlines()[1:]]
found = [(*row[1].split(':'), owners.get(f'socket:[{row[9]}]', '?')) for row in rows if row[3] == '0A']
print(json.dumps([(address, int(port, 16), owner) for address, port, owner in found if address != '0B00007F']))
"""


def docker(*args: str, check: bool = True, timeout: int = 180, stdin: str | None = None) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, input=stdin)
    if check and done.returncode:
        raise RuntimeError(f"docker {args[0]} failed ({done.returncode}): {done.stderr[-2000:]}{done.stdout[-2000:]}")
    return done.stdout.strip()


def remove_containers(*names: str) -> None:
    """Exact names only. --volumes drops the anonymous volume the image declares, never a named one."""
    for name in names:
        docker("stop", name, check=False)
        docker("rm", "--volumes", name, check=False)


def http(method: str, url: str, body=None, token: str | None = None, timeout: float = 130):
    """(status, text). Transport errors propagate."""
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, method=method, headers=headers,
                                 data=None if body is None else json.dumps(body).encode())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


@dataclass
class Reply:
    """What lib/hermes-client.ts would have seen."""
    status: int
    content_type: str = ""
    text: str = ""
    model: str | None = None
    usage: dict | None = None
    done: bool = False
    raw: str = ""
    deltas: list[tuple[float, str]] = field(default_factory=list)
    session_id: str | None = None


@dataclass
class Stack:
    """One private network + stub + data volume + (re-creatable) Hermes container."""
    image: str
    tag: str = field(default_factory=lambda: "frank-ct-" + uuid.uuid4().hex[:8])
    env: dict = field(default_factory=dict)
    run_args: tuple = ()
    shared_gateway: bool = False  # True starts the container with `gateway run`, as releases before did

    def __post_init__(self):
        self.volume = self.name = self.tag
        self.stub = self.tag + "-stub"
        self.extra_volumes: list[str] = []  # further volumes this stack created and down() removes

    def up(self, image: str | None = None) -> "Stack":
        docker("network", "create", self.tag)
        docker("volume", "create", self.volume)
        docker("run", "-d", "--name", self.stub, "--network", self.tag, "--network-alias", MODEL_HOST,
               "--network-alias", "app.frank.test", "-p", "127.0.0.1::9000",
               "-v", f"{HERE}/stub_server.py:/stub.py:ro", "--entrypoint", "python3", image or self.image, "/stub.py")
        self.stub_url = "http://" + docker("port", self.stub, "9000").splitlines()[0]
        self.start(image)
        return self

    def environment(self) -> dict:
        return {"HERMES_FRANK_CONTROL": "true", "FRANK_CONTROL_HOST": "0.0.0.0", "FRANK_CONTROL_PORT": "8910",
                "HERMES_HOME": "/opt/data", "FRANK_MODEL_PROVIDER": "azure-foundry", "FRANK_MODEL_NAME": MODEL,
                "FRANK_MODEL_BASE_URL": MODEL_URL, "FRANK_MODEL_API_KEY": MODEL_KEY,
                "FRANK_PROVISION_SECRET": SECRET, **self.env}

    def start(self, image: str | None = None, wait: bool = True) -> None:
        """Same `docker run` as deploy-frank.yml, on a private network and random host port."""
        flags = [a for k, v in self.environment().items() for a in ("-e", f"{k}={v}")]
        docker("run", "-d", "--name", self.name, "--network", self.tag, "--restart", "unless-stopped",
               "-p", "127.0.0.1::8910", "-v", f"{self.volume}:/opt/data", *self.run_args, *flags,
               image or self.image, *(("gateway", "run") if self.shared_gateway else ("sleep", "infinity")))
        if wait:
            self.wait_healthy()

    def recreate(self, image: str | None = None) -> None:
        docker("stop", self.name)
        docker("rm", self.name)
        self.start(image)

    def restart(self) -> None:
        docker("restart", self.name)
        self.wait_healthy()

    def wait_healthy(self, timeout: float = 180) -> None:
        def ok():
            self.url = "http://" + docker("port", self.name, "8910").splitlines()[0]
            return http("GET", self.url + "/health", timeout=3)[0] == 200
        wait_for(ok, timeout, f"{self.name} /health")

    def down(self) -> None:
        remove_containers(self.name, self.stub)
        for volume in (self.volume, *self.extra_volumes):
            docker("volume", "rm", volume, check=False)
        docker("network", "rm", self.tag, check=False)

    # -- inside the container ------------------------------------------------------------------
    def sh(self, script: str, check: bool = True) -> str:
        return docker("exec", self.name, "sh", "-c", script, check=check)

    def py(self, script: str) -> str:
        return docker("exec", "-i", "-w", "/opt/hermes", self.name, PY, "-", stdin=script)

    def read(self, path: str) -> str:
        return self.sh(f"cat '/opt/data/{path}'")

    def shared_gateway_up(self) -> bool:
        return self.sh("/command/s6-svstat -o up /run/hermes-service/gateway-default") == "true"

    def gateway_processes(self) -> list[str]:
        """The profile of every gateway process, `default` for the shared one."""
        return json.loads(self.py(
            "import json\nfrom pathlib import Path\nfound = []\n"
            "for p in Path('/proc').glob('[0-9]*'):\n"
            "    try: argv = (p / 'cmdline').read_bytes().decode().split('\\0')\n"
            "    except OSError: continue\n"
            "    if 'python' in argv[0] and 'gateway' in argv and argv[argv.index('gateway') + 1:][:1] == ['run']:\n"
            "        found.append(next((a for a in argv if a.startswith('frank-')), 'default'))\n"
            "print(json.dumps(sorted(found)))"))

    def listeners(self) -> list[tuple[str, int, str]]:
        """(hex address, port, owner) of every listening TCP socket but Docker's own DNS on 127.0.0.11.
        The owner is the s6 slot whose process holds the socket, or `?` for any other process."""
        return [tuple(row) for row in json.loads(docker(
            "exec", "-i", "--user", "hermes", self.name, PY, "-", stdin=LISTENERS))]

    def profile_env(self, name: str) -> dict:
        lines = [ln for ln in self.read(f"profiles/{name}/.env").splitlines() if "=" in ln and ln[0] != "#"]
        return dict(ln.split("=", 1) for ln in lines)

    def config(self, name: str) -> dict:
        return json.loads(self.py("import json, yaml; print(json.dumps(yaml.safe_load(open("
                                  f"'/opt/data/profiles/{name}/config.yaml'))))"))

    def sql(self, name: str, query: str, db: str = "state.db") -> list:
        return json.loads(self.py(
            "import json, sqlite3\n"
            f"c = sqlite3.connect('file:/opt/data/profiles/{name}/{db}?mode=ro', uri=True)\n"
            f"print(json.dumps(c.execute({query!r}).fetchall()))"))

    def gateway_request(self, port: str, key: str) -> int:
        return int(self.py(
            "import urllib.request as u, urllib.error as e\n"
            f"r = u.Request('http://127.0.0.1:{port}/v1/models', headers={{'Authorization': 'Bearer {key}'}})\n"
            "try: print(u.urlopen(r, timeout=10).status)\n"
            "except e.HTTPError as x: print(x.code)"))

    # -- the API frank-ingest uses -------------------------------------------------------------
    def post(self, path: str, body, token: str | None = SECRET):
        return http("POST", self.url + path, body, token)

    def provision(self, slug: str, key: str | None = None, **extra) -> dict:
        status, text = self.post("/frank/provision", {
            "campaign_id": slug, "campaign_slug": slug, "mcp_url": MCP_URL,
            "mcp_api_key": key or f"mcpkey-{slug}", **extra})
        assert status == 200, f"provision answered {status}: {text}"
        return json.loads(text)

    def chat_body(self, slug, role, messages, session_key="web:1", stream=True) -> dict:
        if isinstance(messages, str):
            messages = [{"role": "user", "content": messages}]
        body = {"model": "frank-hermes", "messages": [{"role": "system", "content": SYSTEM}, *messages]}
        if stream:
            body |= {"stream": True, "stream_options": {"include_usage": True}}
        return {"campaign_slug": slug, "role": role, "session_key": session_key, "body": body}

    def chat(self, slug: str, role: str, messages, session_key: str = "web:1") -> Reply:
        """Parse the stream exactly as streamHermesChat does."""
        req = urllib.request.Request(
            self.url + "/frank/chat", method="POST",
            data=json.dumps(self.chat_body(slug, role, messages, session_key)).encode(),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {SECRET}"})
        try:
            resp = urllib.request.urlopen(req, timeout=130)
        except urllib.error.HTTPError as exc:
            return Reply(status=exc.code, raw=exc.read().decode())
        reply = Reply(status=resp.status, content_type=resp.headers.get("Content-Type", ""))
        with resp:
            for raw in resp:
                line = raw.decode().strip()
                reply.raw += raw.decode()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    reply.done = True
                    break
                frame = json.loads(payload)
                reply.model = frame.get("model") or reply.model
                reply.usage = frame.get("usage") or reply.usage
                delta = ((frame.get("choices") or [{}])[0].get("delta") or {}).get("content")
                if delta:
                    reply.text += delta
                    reply.deltas.append((time.monotonic(), delta))
        return reply

    def chat_when_ready(self, slug: str, role: str, messages="SAY:ready", timeout: float = 90, **kw) -> Reply:
        def attempt():
            reply = self.chat(slug, role, messages, **kw)
            return reply if reply.status == 200 and reply.done else None
        return wait_for(attempt, timeout, f"{slug}/{role} gateway")

    # -- the stub's view -----------------------------------------------------------------------
    def log(self) -> list[dict]:
        return json.loads(http("GET", self.stub_url + "/__log")[1])

    def clear_log(self) -> None:
        http("DELETE", self.stub_url + "/__log")

    def model_calls(self, containing: str | None = None) -> list[dict]:
        """Main-turn model requests (background calls such as titles carry no tools)."""
        calls = [e for e in self.log() if e["path"].split("?")[0].endswith(("/responses", "/chat/completions"))]
        return [c for c in calls if c["body"].get("tools") and (containing is None or containing in json.dumps(c["body"]))]

    def mcp_calls(self) -> list[dict]:
        return [e for e in self.log() if e["path"].startswith("/api/mcp") and e["body"].get("method") == "tools/call"]


def wait_for(probe, timeout: float, what: str, interval: float = 0.5):
    deadline, last = time.monotonic() + timeout, None
    while time.monotonic() < deadline:
        try:
            value = probe()
            if value:
                return value
        except (OSError, RuntimeError, ValueError) as exc:  # includes http.client/urllib transport errors
            last = exc
        except Exception as exc:  # http.client.IncompleteRead and friends are not OSError
            if type(exc).__module__ != "http.client":
                raise
            last = exc
        time.sleep(interval)
    raise AssertionError(f"timed out after {timeout}s waiting for {what}; last error: {last!r}")


def tool_names(call: dict) -> set[str]:
    return {t.get("name") or (t.get("function") or {}).get("name", "") for t in call["body"].get("tools") or []}


def prompt_text(call: dict) -> str:
    return json.dumps({k: call["body"].get(k) for k in ("instructions", "input", "messages")}, ensure_ascii=False)


def image_from_env(var: str) -> str | None:
    return os.environ.get(var) or None
