"""Control-plane FastAPI service for the frank-ingest campaign integration.

Why this is a standalone service and not a dashboard plugin
-------------------------------------------------------------
Hermes's plugin system (``hermes_cli/plugins.py``) lets a plugin register
tools, CLI commands, platform adapters, and dashboard *auth providers* — but
it has no facility for a plugin to add a brand-new FastAPI route. The one
existing precedent for "an external service authenticates with a shared
secret and calls a Hermes HTTP endpoint" — ``plugins/dashboard_auth/drain/``
— only supplies the auth *provider* for a route that is itself defined in
core ``hermes_cli/web_server.py`` (``/api/gateway/drain``). Confirmed by
grepping ``web_server.py`` for that route: it's a core route, registered as
token-authable via ``register_token_route``, not something the plugin itself
added.

So rather than editing the large, actively-upstreamed ``web_server.py`` core
file (this repo tracks ``upstream`` NousResearch/hermes-agent and we want
frank-specific changes to stay out of the way of future merges), this is its
own small FastAPI app, run as its own s6-supervised process
(``docker/s6-rc.d/frank-control/``), that imports Hermes's internal
``hermes_cli.profiles`` / ``hermes_cli.config`` functions directly — the same
functions the dashboard's own ``POST /api/profiles`` handler uses.

One shared bearer secret
------------------------
These routes are gated by ``FRANK_PROVISION_SECRET`` (entropy-gated,
``hmac.compare_digest`` on the request path — mirrors
``plugins/dashboard_auth/drain/__init__.py``'s bar, reimplemented locally
here since this process doesn't load the dashboard's plugin/auth framework):

  POST /frank/provision  — create + start a campaign's admin+volunteer profiles
  POST /frank/chat       — reverse-proxy a chat-completions call to the
                            resolved campaign+role profile's own API server
  GET  /frank/capacity   — available memory, campaign cap, used slots, running gateways

While that secret is being replaced, ``FRANK_PROVISION_SECRET_PREVIOUS`` is accepted as well.

Changes to these routes stay compatible for one version, because hosts and frank-ingest are updated one
after another: what goes away stays for one more, what is new is optional for the other side. See
``docs/frank-contracts.md``, "Compatible for one version".

frank-ingest only ever needs this one shared secret and this one base URL —
Hermes is the single source of truth for per-profile ports/keys; nothing is
duplicated in frank-ingest's own database.
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
import re
import secrets
import socket
import subprocess
import sys
import time
from contextlib import asynccontextmanager, contextmanager, nullcontext
from pathlib import Path
from typing import Any, Iterator, Optional

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from frank_control import capacity, profile_policy, reconcile
from frank_control.profile_policy import FRANK_PLATFORM_TOOLSETS, apply_profile_policy

logger = logging.getLogger("frank_control")


def _configure_logging() -> None:
    """Write this service's INFO lines to stderr (the container log).

    uvicorn configures only its own loggers, and with no handler Python prints WARNING and above
    only. Skipped when something already attached a handler, so lines are never doubled.
    """
    if logger.handlers or logging.getLogger().handlers:
        return
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)


_configure_logging()



@asynccontextmanager
async def _lifespan(_app: FastAPI):
    _log_previous_secret()
    # The first round finishes before uvicorn accepts a request, so a gateway left on failing lists by
    # a frank-control restart is stopped before any provision or chat is served.
    await _recheck_once()
    task = asyncio.create_task(_recheck_forever())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(title="frank-control", lifespan=_lifespan)

# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

_MIN_SECRET_CHARS = 43  # ~256 bits of url-safe-base64, matches the drain plugin's bar


def _secret() -> str:
    value = os.environ.get("FRANK_PROVISION_SECRET", "").strip()
    if not value:
        raise HTTPException(
            status_code=503,
            detail="FRANK_PROVISION_SECRET is not configured on this deployment",
        )
    if len(value) < _MIN_SECRET_CHARS:
        raise HTTPException(
            status_code=503,
            detail=f"FRANK_PROVISION_SECRET is too short (need >= {_MIN_SECRET_CHARS} chars)",
        )
    return value


def _previous_secret() -> Optional[str]:
    """The optional second bearer accepted while the first one is being replaced.

    None when it is unset or too short: it then grants nothing, and never affects the first.
    """
    value = os.environ.get("FRANK_PROVISION_SECRET_PREVIOUS", "").strip()
    return value if len(value) >= _MIN_SECRET_CHARS else None


def _log_previous_secret() -> None:
    if _previous_secret():
        logger.info("FRANK_PROVISION_SECRET_PREVIOUS is set: its value is also accepted")
    elif os.environ.get("FRANK_PROVISION_SECRET_PREVIOUS", "").strip():
        logger.warning("FRANK_PROVISION_SECRET_PREVIOUS is ignored: it needs >= %d chars", _MIN_SECRET_CHARS)


def _check_auth(request: Request) -> None:
    auth = request.headers.get("authorization", "")
    scheme, _, token = auth.partition(" ")
    token = token.strip() if scheme.lower() == "bearer" else ""
    if not token:
        raise HTTPException(status_code=401, detail="unauthenticated")
    accepted = [value for value in (_secret(), _previous_secret()) if value]
    # A list, not a generator: every value is compared, so timing does not tell which one matched.
    matches = [hmac.compare_digest(token.encode("utf-8"), value.encode("utf-8")) for value in accepted]
    if not any(matches):
        raise HTTPException(status_code=401, detail="unauthenticated")


# ---------------------------------------------------------------------------
# Profile naming, ports, and per-role tool allowlists
# ---------------------------------------------------------------------------

_SLUG_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?$")
_ROLES = ("admin", "volunteer")
_PORT_RANGE = range(21000, 29000)

# Kept in sync with frank-ingest's mcp/server.ts tool registration. Excludes
# the 3 operator-only pipeline tools (create_upload/run_pipeline/get_source_status)
# since a campaign-scoped MCP key rejects those outright (requireOperatorScope).
ADMIN_TOOLS = [
    "get_voters_schema", "query_voters",
    "add_diary_entry", "add_contact", "get_contacts", "add_finance_record",
    "get_field_status", "get_precinct",
    "analyze_voters", "analyze_results",
    "list_target_groups", "get_target_group", "create_target_group", "update_target_group",
    "generate_lists", "get_list_generation_job",
    "assign_list", "record_voter_result", "get_volunteers", "distribute_lists",
    # Registered on frank-ingest's MCP server 2026-09-16. They had been declared in
    # lib/admin-assistant-tools.ts since 2026-06-26 and never registered, so the admin
    # prompt used to say the assistant had no way to set a goal or a target.
    "add_goal", "complete_goal", "who_am_i",
]
VOLUNTEER_TOOLS = ["get_my_lists", "get_list_voters", "submit_result"]

# FRANK_PLATFORM_TOOLSETS, the Hermes-side toolset allowlist, lives in profile_policy.py.
# Toolset groups that must never resolve for a frank profile. Named here rather
# than left implicit so the test has something to assert against, and so that a
# future edit widening FRANK_PLATFORM_TOOLSETS fails loudly.
FRANK_FORBIDDEN_TOOLSETS = frozenset({
    "terminal", "code_execution", "file", "browser",
    "delegation", "cronjob", "skills", "web", "vision", "image_gen", "connections",
})


def _validate_slug(slug: str) -> str:
    slug = (slug or "").strip().lower()
    if not _SLUG_RE.match(slug):
        raise HTTPException(status_code=400, detail=f"invalid campaign_slug: {slug!r}")
    return slug


def _profile_name(campaign_slug: str, role: str) -> str:
    if role not in _ROLES:
        raise HTTPException(status_code=400, detail=f"invalid role: {role!r}")
    return f"frank-{campaign_slug}-{role}"


def _profiles_root() -> Path:
    from hermes_constants import get_hermes_home

    return get_hermes_home() / "profiles"


def _used_ports() -> set[int]:
    used: set[int] = set()
    root = _profiles_root()
    if not root.is_dir():
        return used
    for env_path in root.glob("*/.env"):
        try:
            text = env_path.read_text(errors="ignore")
        except OSError:
            continue
        match = re.search(r"^API_SERVER_PORT=(\d+)", text, re.MULTILINE)
        if match:
            used.add(int(match.group(1)))
    return used


def _allocate_port() -> int:
    # The caller holds _provision_lock from this read until its _write_env, so two provisions cannot
    # pick the same port.
    used = _used_ports()
    for port in _PORT_RANGE:
        if port not in used:
            return port
    raise HTTPException(status_code=500, detail="no free port in range")


def _read_env(profile_dir: Path) -> dict[str, str]:
    env_path = profile_dir / ".env"
    result: dict[str, str] = {}
    if not env_path.exists():
        return result
    for line in env_path.read_text().splitlines():
        if "=" in line and not line.strip().startswith("#"):
            key, _, value = line.partition("=")
            result[key.strip()] = value.strip()
    return result


def _write_env(profile_dir: Path, values: dict[str, str]) -> None:
    """Upsert KEY=value lines into a profile's .env, preserving other lines."""
    env_path = profile_dir / ".env"
    lines = env_path.read_text().splitlines() if env_path.exists() else []
    remaining = dict(values)
    out: list[str] = []
    for line in lines:
        key = line.split("=", 1)[0] if "=" in line else None
        if key in remaining:
            out.append(f"{key}={remaining.pop(key)}")
        else:
            out.append(line)
    for key, value in remaining.items():
        out.append(f"{key}={value}")
    env_path.write_text("\n".join(out) + "\n")
    try:
        os.chmod(env_path, 0o600)
    except OSError:
        pass


def _write_soul(profile_dir: Path, role: str, campaign_slug: str) -> None:
    template_path = Path(__file__).parent / "templates" / role / "SOUL.md"
    text = template_path.read_text().replace("{{CAMPAIGN_SLUG}}", campaign_slug)
    # Whole or not at all: the running gateway reads it for every chat.
    profile_policy._write_atomically(profile_dir / "SOUL.md", text)


def _refresh_profile(profile_dir: Path, role: str, campaign_slug: str) -> None:
    """Rewrite the parts of an existing profile that are pure policy.

    Provisioning short-circuits on ``profile_exists``, so a profile is written once and never
    again. That is correct for everything that carries state, and wrong for everything that is
    just a rendering of what is in this repo: the role's prompt, the MCP tool allowlist and the
    platform toolsets. Before this existed, a prompt or tool change reached only campaigns
    created after it, and the eight live profiles had to be edited by hand on the VM.

    Deliberately untouched, because each holds state a rewrite would destroy:

    * ``.env`` — ``API_SERVER_PORT`` (rewriting it hands out a new port while the running
      gateway still listens on the old one, and /frank/chat reads the port back from here),
      ``API_SERVER_KEY`` (the bearer the proxy presents) and ``AZURE_FOUNDRY_API_KEY``.
    * the MCP ``x-api-key`` header — every provision call from frank-ingest mints a fresh
      campaign key, so rewriting it on a refresh would burn a key row per call.
    * ``model`` — pinned per profile at creation on purpose; see docs/azure-deployment.md.
    * ``memories/``, ``sessions/``, the databases, and the gateway's own runtime files.

    **A prompt change lands without a restart; a tool-allowlist change does not.** /frank/chat
    builds a fresh agent per request and load_soul_md reads SOUL.md off disk each time, so new
    prompt text is live immediately. The MCP tool list is not: the profile's MCP session is
    established when the gateway process starts, so a tool added to tools.include stays invisible
    to the model until that profile's gateway is restarted. Measured on the real service on
    2026-09-16 — after a refresh the assistant had the new prompt and answered "the campaign-goal
    tool isn't available in this session", and the same request succeeded after
    `hermes_cli.main -p <profile> gateway restart`.

    The restart is left to the operator rather than done here: this endpoint is called on a path
    that must stay a no-op for a healthy campaign, and bouncing a gateway mid-conversation is not
    something a refresh should decide on its own.
    """
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from hermes_cli.config import load_config, save_config

    _write_soul(profile_dir, role, campaign_slug)

    tools_include = ADMIN_TOOLS if role == "admin" else VOLUNTEER_TOOLS
    token = set_hermes_home_override(str(profile_dir))
    try:
        cfg = load_config()
        server = cfg.setdefault("mcp_servers", {}).get("frank-ingest")
        if isinstance(server, dict):
            server.setdefault("tools", {})["include"] = list(tools_include)
        cfg.setdefault("platform_toolsets", {})["api_server"] = list(FRANK_PLATFORM_TOOLSETS)
        save_config(cfg)
    finally:
        reset_hermes_home_override(token)
    apply_profile_policy(profile_dir)


def _write_mcp_and_model(
    profile_dir: Path, *, mcp_url: str, mcp_api_key: str, tools_include: list[str]
) -> None:
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from hermes_cli.config import load_config, save_config
    from hermes_cli.mcp_security import validate_mcp_server_entry

    token = set_hermes_home_override(str(profile_dir))
    try:
        cfg = load_config()

        entry = {
            "url": mcp_url,
            "headers": {"x-api-key": mcp_api_key},
            "tools": {"include": tools_include},
        }
        issues = validate_mcp_server_entry("frank-ingest", entry)
        if issues:
            raise HTTPException(
                status_code=500, detail=f"MCP entry rejected: {'; '.join(issues)}"
            )
        cfg.setdefault("mcp_servers", {})["frank-ingest"] = entry

        # Explicit, so the api_server platform never falls through to the
        # `hermes-api-server` default toolset. See FRANK_PLATFORM_TOOLSETS.
        cfg.setdefault("platform_toolsets", {})["api_server"] = list(
            FRANK_PLATFORM_TOOLSETS
        )

        provider = os.environ.get("FRANK_MODEL_PROVIDER", "").strip()
        model = os.environ.get("FRANK_MODEL_NAME", "").strip()
        if provider and model:
            from hermes_cli.model_assignment import (
                apply_main_model_assignment,
                normalize_main_model_assignment,
            )
            from hermes_cli.model_switch import ModelSwitchResult

            base_url = os.environ.get("FRANK_MODEL_BASE_URL", "")
            api_key = os.environ.get("FRANK_MODEL_API_KEY", "")
            norm_provider, norm_model = normalize_main_model_assignment(provider, model)
            # Built by hand rather than through validated_main_model_selection: that probes the
            # provider's catalog over the network, and provisioning must not depend on the model
            # endpoint answering. The container's FRANK_MODEL_* values are the operator's word.
            cfg["model"] = apply_main_model_assignment(
                cfg.get("model", {}),
                ModelSwitchResult(
                    success=True, target_provider=norm_provider, new_model=norm_model,
                    base_url=base_url.strip(),
                ),
                api_key=api_key,
            )

            # azure-foundry's own runtime credential resolver
            # (hermes_cli/runtime_provider.py's _resolve_azure_foundry_runtime)
            # reads the key from AZURE_FOUNDRY_API_KEY in the profile's own
            # .env / process env, not from config.yaml's model.api_key above
            # — writing only to config.yaml leaves every provisioned profile
            # one gateway restart away from "Azure Foundry requires an API
            # key" on its first real chat request.
            if norm_provider == "azure-foundry" and api_key:
                _write_env(profile_dir, {"AZURE_FOUNDRY_API_KEY": api_key})

        save_config(cfg)
    finally:
        reset_hermes_home_override(token)


def _start_gateway(profile_name: str) -> None:
    # Blocks for seconds, up to a minute when a start hangs: call it from a worker thread, never on
    # the event loop, which serves every campaign's chat.
    #
    # create_profile announces the new profile to the host gateway before its config.yaml says
    # `gateway.standalone`, so the host may have adopted it; `gateway start` refuses a profile the
    # host still lists. This rescan makes the host re-read the config and let go of it.
    from hermes_cli.gateway_multiplex_served import notify_multiplexer_profiles_changed

    notify_multiplexer_profiles_changed(profile_name)
    cmd = [sys.executable, "-m", "hermes_cli.main", "-p", profile_name, "gateway", "start"]
    subprocess.run(
        cmd,
        check=True,
        env={**os.environ, "HERMES_NONINTERACTIVE": "1"},
        timeout=60,
    )


def _stop_gateway(profile_name: str) -> bool:
    """Take the profile's s6 slot down (``s6-svc -d``: SIGTERM, live turns end, s6 does not restart
    it); False when that failed. Needs no disk: the state writes around it are best effort."""
    from hermes_cli.service_manager import S6_SERVICE_PREFIX, S6Error, S6ServiceManager

    try:
        S6ServiceManager().stop(f"{S6_SERVICE_PREFIX}{profile_name}")
    except (S6Error, OSError, ValueError, subprocess.SubprocessError):
        return False
    return True


def _gateway_up(profile_name: str) -> bool:
    """``s6-svstat``: is the profile's gateway process up? Unknown counts as up, so a failing profile
    is still stopped."""
    from hermes_cli.service_manager import S6_SERVICE_PREFIX, S6ServiceManager

    try:
        return S6ServiceManager().is_running(f"{S6_SERVICE_PREFIX}{profile_name}")
    except Exception:  # health: allow BLE001 -- unknown counts as up, so the stop still runs
        return True


_LISTEN_PROBE_TIMEOUT_S = 0.5


def _gateway_listening(profile_dir: Path) -> bool:
    """Whether the profile's own port accepts a connection: no child process. Unknown counts as up."""
    try:
        port = int(_read_env(profile_dir).get("API_SERVER_PORT", ""))
    except (OSError, ValueError):
        return True
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=_LISTEN_PROBE_TIMEOUT_S):
            return True
    except OSError:
        return False


class _RoleFailed(Exception):
    """One role could not be provisioned. ``code`` is the fixed label the response carries for it;
    the details go to the service log only."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _verify_or_block(profile_dir: Path, *, running: bool, timer: Optional[_HeldTimer] = None,
                     role: str = "") -> None:
    """The container-start check, before a gateway runs on these lists (SEC-5): a profile whose tool
    lists fail it has its running gateway stopped and is parked, and the role fails with
    ``tool_lists_invalid`` (``park_failed`` when it could not be parked, ``stop_failed`` when its
    gateway may still serve). The same per-profile check as the re-check loop
    (``reconcile.check_profile``); the caller holds ``reconcile.profile_lock``.

    ``timer``/``role``: when given, the gateway stop is counted as held time for that role."""
    check = reconcile.check_profile(
        profile_dir,
        stop_if=lambda: running,
        stop=lambda name: _stop_gateway(name),
        held=(lambda: timer.held(role)) if timer else nullcontext,
    )
    if check.passed:
        return
    logger.error("profile %s: tool lists not applied, its gateway will not run: %s", check.name, check.reason)
    code = "tool_lists_invalid"
    if check.block_error:
        logger.error("profile %s: could not be parked: %s", check.name, check.block_error)
        code = "park_failed"
    if check.stopped is False:
        logger.error("profile %s: its gateway could not be stopped and may still serve", check.name)
        code = "stop_failed"
    raise _RoleFailed(code)


# ---------------------------------------------------------------------------
# Held-time accounting for blocking gateway calls
# ---------------------------------------------------------------------------

# A provision that spent longer than this in gateway calls logs at WARNING.
_HELD_WARN_S = 20.0


class _HeldTimer:
    """Seconds spent in blocking calls (gateway start/stop, multiplexer rescan), per role.

    Wrap each blocking call in ``with timer.held(role):``. The time is added in a ``finally``, so a
    call that raises or times out is still counted.
    """

    def __init__(self) -> None:
        self.seconds: dict[str, float] = {}

    @contextmanager
    def held(self, role: str) -> Iterator[None]:
        started = time.monotonic()
        try:
            yield
        finally:
            self.seconds[role] = self.seconds.get(role, 0.0) + (time.monotonic() - started)

    @property
    def total(self) -> float:
        return sum(self.seconds.values())


def _outcome(exc: Optional[BaseException], failures: Optional[dict[str, str]] = None) -> str:
    """A short outcome label: the failed roles' codes, or the exception's type only, never its
    message or command output."""
    if failures:
        return "failed:" + ",".join(f"{role}={code}" for role, code in failures.items())
    if exc is None:
        return "ok"
    if isinstance(exc, HTTPException):
        return f"failed:HTTPException({exc.status_code})"
    return f"failed:{type(exc).__name__}"


def _log_provision(*, kind: str, campaign_slug: str, profiles: dict[str, str], timer: _HeldTimer,
                   exc: Optional[BaseException], failures: Optional[dict[str, str]] = None,
                   queued_s: float = 0.0) -> None:
    """One line per provision: kind, profile names, held seconds per role, outcome, and the seconds it
    waited for other provisions first (``queued``, not part of ``held``).

    ``profiles`` maps role to profile name; ``failures`` maps a failed role to its code. Logs no
    keys, environment or command output.
    """
    total = timer.total
    per_role = " ".join(
        f"{role}={name}:{timer.seconds.get(role, 0.0):.3f}s" for role, name in profiles.items()
    )
    level = logging.WARNING if total > _HELD_WARN_S else logging.INFO
    logger.log(
        level,
        "frank provision: campaign=%s kind=%s held=%.3fs %s outcome=%s queued=%.3fs",
        campaign_slug, kind, total, per_role, _outcome(exc, failures), queued_s,
    )


# A v1 gateway takes 10 to 20 s to listen on the VM's two cores.
_GATEWAY_LISTEN_TIMEOUT_S = 60.0


async def _wait_until_listening(ports: list[int]) -> None:
    """Return once every new gateway accepts connections, or after the timeout.

    frank-ingest sends the first chat as soon as provisioning returns and gives up after six
    attempts, 3 s apart, which a v1 gateway's start can outlast. This awaits, so other campaigns'
    chats keep streaming. A timeout is not an error: the profiles exist and s6 keeps starting them.
    """
    deadline = time.monotonic() + _GATEWAY_LISTEN_TIMEOUT_S
    for port in ports:
        while True:
            try:
                _, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.close()
                break
            except OSError:
                if time.monotonic() >= deadline:
                    logger.warning("gateway on port %d is not listening yet", port)
                    return
                await asyncio.sleep(0.25)


# ---------------------------------------------------------------------------
# POST /frank/provision
# ---------------------------------------------------------------------------

class ProvisionRequest(BaseModel):
    campaign_id: str
    campaign_slug: str
    mcp_url: str
    mcp_api_key: str
    # Rewrite an existing profile's prompt and tool allowlist instead of skipping it.
    # Off by default, so both of frank-ingest's callers keep the no-op semantics they
    # rely on: lib/hermes-chat.ts calls provision on every "not provisioned" error and
    # mints a fresh campaign MCP key each time, and coupling a prompt refresh to that
    # would burn a key row per refresh.
    refresh: bool = False


# Each passing role's response entry, the ports of the gateways started, each failed role's code.
_Provisioned = tuple[dict[str, Any], list[int], dict[str, str]]

# Held by one provision from its cap check to its last gateway start, so provisions never overlap: two
# cannot take the same port or the same last slot, and one campaign is never created twice.
_provision_lock = asyncio.Lock()
_provision_tasks: set[asyncio.Task] = set()  # keeps a provision whose caller went away referenced


async def _provision_in_turn(body: ProvisionRequest, slug: str, timer: _HeldTimer) -> _Provisioned:
    """Wait for earlier provisions, then run this one in a worker thread: its file writes and child
    processes never hold the event loop."""
    asked = time.monotonic()
    async with _provision_lock:
        return await asyncio.to_thread(_provision_blocking, body, slug, timer, time.monotonic() - asked)


@app.post("/frank/provision")
async def provision(body: ProvisionRequest, request: Request) -> Any:
    """Each role is provisioned on its own: a failure in one never skips the other. All passing, the
    answer is ``{"ok": true, "campaign_id", "profiles", "held_seconds"}``. Any role failing, it is a
    500 with ``{"ok": false, "campaign_id", "roles": [{"role", "ok", "code"?}]}``: fixed codes only,
    never exception text or command output (those go to the service log).

    A new campaign on a host at its cap is a 503 with ``{"detail": {"reason": "capacity", "cap",
    "used"}}``, before anything is created."""
    _check_auth(request)
    slug = _validate_slug(body.campaign_slug)
    timer = _HeldTimer()
    # A task of its own, shielded: a thread cannot be interrupted, so when this request is cancelled the
    # provision still runs to its end and only then lets the next one begin.
    task = asyncio.create_task(_provision_in_turn(body, slug, timer))
    _provision_tasks.add(task)
    task.add_done_callback(_provision_tasks.discard)
    created, started_ports, failures = await asyncio.shield(task)

    # Only the gateways this call started. Outside the lock: the next provision need not wait for it.
    await _wait_until_listening(started_ports)
    if failures:
        return JSONResponse(status_code=500, content={
            "ok": False,
            "campaign_id": body.campaign_id,
            "roles": [
                {"role": role, "ok": False, "code": failures[role]} if role in failures
                else {"role": role, "ok": True}
                for role in _ROLES
            ],
        })
    return {
        "ok": True,
        "campaign_id": body.campaign_id,
        "profiles": created,
        "held_seconds": round(timer.total, 3),
    }


def _provision_blocking(body: ProvisionRequest, slug: str, timer: _HeldTimer, queued_s: float) -> _Provisioned:
    """The cap check, both roles and the log line; the caller holds ``_provision_lock``."""
    from hermes_cli import profiles as profiles_mod

    if not body.refresh and not any(profiles_mod.profile_exists(_profile_name(slug, role)) for role in _ROLES):
        # Under the same lock as the profile creation below, or two requests could take the same slot.
        capacity.refuse_when_full(slug, _profiles_root())
    failure: Optional[BaseException] = None
    failures: dict[str, str] = {}
    try:
        created, started_ports, failures = _provision_roles(body, slug, timer, profiles_mod)
        return created, started_ports, failures
    except BaseException as exc:
        failure = exc
        raise
    finally:
        _log_provision(
            kind="refresh" if body.refresh else "create",
            campaign_slug=slug,
            profiles={role: _profile_name(slug, role) for role in _ROLES},
            timer=timer,
            exc=failure,
            failures=failures,
            queued_s=queued_s,
        )


def _provision_roles(
    body: ProvisionRequest, slug: str, timer: _HeldTimer, profiles_mod: Any
) -> _Provisioned:
    """Create, or refresh, each role's profile and start its gateway; blocking calls are timed.

    Returns (each passing role's response entry, the ports of the gateways started, each failed
    role's code). One role's failure never skips the other."""
    created: dict[str, Any] = {}
    started_ports: list[int] = []
    failures: dict[str, str] = {}
    for role in _ROLES:
        name = _profile_name(slug, role)
        try:
            # The re-check loop holds the same lock while it checks this profile, so it never sees
            # one half written, and never stops or starts it in the middle of this.
            with reconcile.profile_lock(name):
                created[role], started_port = _provision_role(body, slug, role, name, timer, profiles_mod)
        except _RoleFailed as exc:
            failures[role] = exc.code
            continue
        except Exception as exc:  # health: allow BLE001 -- one role's error never skips the other
            logger.error("profile %s: provisioning failed (%s)", name, type(exc).__name__, exc_info=True)
            failures[role] = "provision_failed"
            continue
        if started_port is not None:
            started_ports.append(started_port)
    return created, started_ports, failures


def _provision_role(
    body: ProvisionRequest, slug: str, role: str, name: str, timer: _HeldTimer, profiles_mod: Any
) -> tuple[dict[str, Any], Optional[int]]:
    """One role: (its entry in the response, the port of the gateway this call started, if any).
    Raises ``_RoleFailed`` with the role's code."""
    exists = profiles_mod.profile_exists(name)
    # The port is written last, so a profile without one is a creation that was cut off: it is completed
    # below. Not by a refresh, whose MCP key is a placeholder.
    cut_off = exists and not body.refresh and not _read_env(profiles_mod.get_profile_dir(name)).get("API_SERVER_PORT")
    if exists and not cut_off:
        profile_dir = profiles_mod.get_profile_dir(name)
        if body.refresh:
            _refresh_profile(profile_dir, role, slug)
            running = True
        else:
            # A healthy profile is a no-op: no write and no start. One whose gateway is down or that
            # is still blocked (a first start that failed, a park) is checked and started, as on a
            # refresh, so a plain retry recovers it.
            running = _gateway_up(name)
            if running and not profile_policy.is_blocked(profile_dir):
                return {"name": name, "already_existed": True}, None
        # Note a refresh is not fully live until that gateway is restarted if the tool allowlist
        # changed — see _refresh_profile. Prompt-only changes need nothing.
        entry = {"name": name, "already_existed": True, **({"refreshed": True} if body.refresh else {})}
        return entry, _check_and_start(profile_dir, name, role, timer, running=running, unpark=True)

    if cut_off:
        path = profiles_mod.get_profile_dir(name)
        _stop_unfinished(name, role, timer)
    else:
        path = profiles_mod.create_profile(
            name=name,
            clone_from=None,
            clone_config=False,
            no_skills=True,
            seed_model=False,  # the model comes from FRANK_MODEL_*, never from the root profile
            description=f"Frank campaign {slug} ({role})",
        )
    _write_soul(path, role, slug)
    tools = ADMIN_TOOLS if role == "admin" else VOLUNTEER_TOOLS
    _write_mcp_and_model(
        path, mcp_url=body.mcp_url, mcp_api_key=body.mcp_api_key, tools_include=tools
    )
    apply_profile_policy(path)
    # Port and key first: a profile parked by the check below is complete, so the refresh or
    # start that later finds its lists valid brings up a servable gateway.
    port = _allocate_port()
    _write_env(path, {
        "API_SERVER_HOST": "127.0.0.1",
        "API_SERVER_PORT": str(port),
        "API_SERVER_KEY": secrets.token_urlsafe(32),
    })
    # What was cut off may have been parked since, by the start check or the re-check loop.
    _check_and_start(path, name, role, timer, running=False, unpark=cut_off)
    return {"name": name, "already_existed": False, "port": port}, port


def _stop_unfinished(name: str, role: str, timer: _HeldTimer) -> None:
    """Stop a gateway that came up before its profile had a port: it reads the port only when it
    starts, and ``gateway start`` does nothing to one that is up."""
    if not _gateway_up(name):
        return
    with timer.held(role):
        stopped = _stop_gateway(name)
    if not stopped:
        logger.error("profile %s: its unfinished gateway could not be stopped", name)
        raise _RoleFailed("stop_failed")


def _check_and_start(profile_dir: Path, name: str, role: str, timer: _HeldTimer, *, running: bool,
                     unpark: bool) -> Optional[int]:
    """Verify the lists (parking and stopping on failure), clear any park when ``unpark``, then
    start the gateway. Returns its port. ``gateway start`` on a slot that is already up does
    nothing, so this also recovers a profile left stopped by a failed start or a crash.

    A new profile is not unparked: until its first start succeeds it has no ``desired_state``, so
    the re-check loop still counts it as blocked and starts it if nobody retries."""
    _verify_or_block(profile_dir, running=running, timer=timer, role=role)
    unblocked = _unblock(profile_dir, name) if unpark else None
    _start_role_gateway(name, role, timer)
    if unblocked is not None and unblocked.error:  # running, so it started; the loop removes the file
        raise _RoleFailed("park_not_removed")
    port = _read_env(profile_dir).get("API_SERVER_PORT")
    return int(port) if port and port.isdigit() else None


def _unblock(profile_dir: Path, name: str) -> profile_policy.UnblockResult:
    """Passing lists count as a start: running set and any park cleared. A profile that could not be
    set to running stays parked and the role fails with ``unpark_failed``."""
    try:
        unblocked = profile_policy.unblock_profile(profile_dir)
    except Exception as exc:  # health: allow BLE001 -- refused or failed: it stays parked, fail closed
        logger.error("profile %s: tool lists valid but it could not be unparked, it stays parked: %s", name, exc)
        raise _RoleFailed("unpark_failed") from None
    if unblocked.changed or unblocked.error:
        log = logger.error if unblocked.error else logger.info
        log("profile %s: %s", name, unblocked.describe())
    if not unblocked.running:
        raise _RoleFailed("unpark_failed")
    return unblocked


def _start_role_gateway(name: str, role: str, timer: _HeldTimer) -> None:
    """``gateway start``, counted as held time for the role. A failure is logged by type only: the
    command's own output already went to the container log."""
    try:
        with timer.held(role):
            _start_gateway(name)
    except subprocess.TimeoutExpired:
        logger.error("profile %s: gateway start timed out", name)
        raise _RoleFailed("start_timeout") from None
    except Exception as exc:  # health: allow BLE001 -- reported as start_failed; the other role carries on
        logger.error("profile %s: gateway start failed (%s)", name, type(exc).__name__)
        raise _RoleFailed("start_failed") from None


# ---------------------------------------------------------------------------
# GET /frank/capacity
# ---------------------------------------------------------------------------

@app.get("/frank/capacity")
def host_capacity(request: Request) -> dict[str, Any]:
    """``cap`` is null when the cap is off. ``gateways_running`` counts campaign gateways.

    Not ``async``: it asks s6 about each gateway through a child process, so FastAPI runs it in a
    worker thread and chats keep streaming."""
    _check_auth(request)
    root = _profiles_root()
    return {
        "mem_available_bytes": capacity.mem_available_bytes(),
        "cap": capacity.read_cap(),
        "used": capacity.count_campaigns(root),
        "gateways_running": sum(_gateway_up(d.name) for d in profile_policy.frank_profile_dirs(root)),
    }


# ---------------------------------------------------------------------------
# POST /frank/chat — reverse proxy to the resolved profile's own API server
# ---------------------------------------------------------------------------

class ChatRequest(BaseModel):
    campaign_slug: str
    role: str
    # Trusted, server-derived identity — e.g. f"web:{userId}". Passed through
    # as Hermes's own X-Hermes-Session-Key so conversation memory is isolated
    # per (campaign, role, user) without any frank-ingest-side storage. Never
    # populate this from anything the browser could influence beyond the
    # already-authenticated session's own user id.
    session_key: str
    body: dict[str, Any]


class _ParkedMeanwhile(Exception):
    """The profile was parked after its chat's answer had begun, so there is no status left to send."""


@app.post("/frank/chat")
async def chat(payload: ChatRequest, request: Request):
    _check_auth(request)
    slug = _validate_slug(payload.campaign_slug)
    name = _profile_name(slug, payload.role)
    # The key names whose chat this is, whose sessions search may read and which user frank-ingest
    # attributes a campaign tool call to: only a signed-in user's ``web:<user id>`` passes.
    from gateway.session_context import FRANK_USER_KEY_RE
    if not FRANK_USER_KEY_RE.fullmatch(payload.session_key):
        raise HTTPException(status_code=400, detail="invalid session_key")

    from hermes_cli import profiles as profiles_mod

    if not profiles_mod.profile_exists(name):
        raise HTTPException(status_code=404, detail=f"profile {name} not provisioned")
    profile_dir = profiles_mod.get_profile_dir(name)
    env = _read_env(profile_dir)
    # A parked profile (its tool lists could not be applied) is not served, even while a gateway
    # that has not stopped yet would still answer. Checked last: provisioning and the re-check loop
    # park from other threads.
    if profiles_mod.profile_is_parked(profile_dir):
        raise HTTPException(status_code=409, detail=f"profile {name} is parked")
    port = env.get("API_SERVER_PORT")
    api_key = env.get("API_SERVER_KEY")
    if not port or not api_key:
        if _provision_lock.locked():  # probably being created: the caller provisions, in turn, and retries
            raise HTTPException(status_code=404, detail=f"profile {name} not provisioned")
        raise HTTPException(
            status_code=409, detail=f"profile {name} has no API server configured"
        )

    upstream_url = f"http://127.0.0.1:{port}/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "X-Hermes-Session-Key": payload.session_key,
    }
    stream = bool(payload.body.get("stream"))

    if not stream:
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(upstream_url, json=payload.body, headers=headers)
        return resp.json()

    async def _relay():
        async with httpx.AsyncClient(timeout=120.0) as client:
            # Again, because this runs after the status went out. The answer then ends without text, as
            # one from a gateway that is down does.
            if profiles_mod.profile_is_parked(profile_dir):
                raise _ParkedMeanwhile(f"profile {name} is parked")
            async with client.stream("POST", upstream_url, json=payload.body, headers=headers) as resp:
                async for chunk in resp.aiter_bytes():
                    yield chunk

    return StreamingResponse(_relay(), media_type="text/event-stream")


# ---------------------------------------------------------------------------
# The re-check loop (frank_control/reconcile.py) and GET /health
# ---------------------------------------------------------------------------

# Late-bound, so a test that replaces one of these module functions replaces it here too.
_reconciler = reconcile.Reconciler(
    lambda: _profiles_root(),
    reconcile.Gateway(
        is_up=lambda name: _gateway_up(name),
        is_listening=lambda profile_dir: _gateway_listening(profile_dir),
        stop=lambda name: _stop_gateway(name),
        start=lambda name: _start_gateway(name),
    ),
    clock=lambda: time.monotonic(),
)


async def _recheck_once() -> None:
    """One round in a worker thread: its gateway stops and starts are child processes."""
    try:
        await asyncio.to_thread(_reconciler.run_round)
    except Exception:
        logger.exception("tool-list re-check round failed")


async def _recheck_forever() -> None:
    while True:
        await asyncio.sleep(reconcile.recheck_interval_s())
        await _recheck_once()


@app.get("/health")
async def health() -> dict[str, Any]:
    """Public: counts only, never profile names. ``blocked``: profiles the last round left blocked;
    ``checked_age_s``: seconds since that round completed (since start when none has)."""
    return _reconciler.health()
