"""Hermes settings every Frank profile needs, for new profiles and for those already on disk.

Profiles are written once and live for years, so a setting that only provisioning writes never
reaches the campaigns that already exist. ``docker/cont-init.d/016-frank-profile-policy`` runs this
module at every container start, before ``02-reconcile-profiles`` decides which gateways to boot;
``/frank/provision`` applies the same function to new and refreshed profiles.

**gateway.standalone** decides how gateways run. Since v1.0 Hermes runs one gateway per host that
serves every profile. Frank still runs one process per profile, each on its own port with its own
key, and ``/frank/chat`` proxies to that port. This key is upstream's opt-out, and upstream calls it
a temporary shim. A profile without it is not a soft failure: the host gateway adopts it, nothing
listens on its port, and all its chats die. To move to the shared gateway, set STANDALONE_GATEWAYS
to False (which clears the key) and point ``/frank/chat`` at the shared listener's ``/p/<profile>/``.

**FRANK_PLATFORM_TOOLSETS** is a security boundary and is restored if anything changed it.

**Tool lists fail closed.** After applying the policy, ``main`` verifies each profile's tool lists
(``verify_tool_lists``). A profile whose config is missing or unreadable, or whose lists name a
toolset Hermes does not know or a campaign tool the role lacks, is parked and its gateway stays
down (``block_profile``); the other profiles start. At the next start whose check passes, any park
marker is cleared and the gateway starts again.

**DEFAULTS** pin what v0.18.2 did where v1.0.7's default would change what a user sees or what a
turn costs. They are written only where the key is absent, so an operator's edit wins.
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from tools.builtin.files.profile_confinement import FRANK_PROFILE_RE

STANDALONE_GATEWAYS = True

DEFAULTS: dict[str, Any] = {
    # v1 hides MCP tools behind tool_search/tool_describe/tool_call, so the campaign tools SOUL.md
    # names are not in the model's tool list and each use costs extra round trips.
    "tools.tool_search.enabled": "off",
    # v1 keeps a turn open for minutes while the model endpoint is down; the chat UI just hangs.
    "agent.auto_recovery_cycles": 0,
    # v1 removed the cap on model calls per turn.
    "agent.max_turns": 90,
    # v1 adds a model call per new conversation to name it. Nothing in Frank shows the title.
    "auxiliary.title_generation.enabled": False,
    # The skill curator forks an agent with skill_manage that writes into skills/, which every user
    # of the role can read and which is loaded into prompts. verify_tool_lists refuses it on.
    "curator.enabled": False,
}

# The Hermes-side toolset allowlist, which is a different thing from the MCP
# allowlists above and guards a much larger hole.
#
# Hermes resolves a profile's tools per *platform*. frank_control drives the
# `api_server` platform (the OpenAI-compatible gateway that /frank/chat proxies
# to), and when a profile's config.yaml has no `platform_toolsets` key at all,
# hermes_cli/tools_config.py falls through to that platform's default toolset --
# `hermes-api-server`, which grants `terminal`, `execute_code`, `write_file`,
# `patch`, `delegate_task`, `cronjob` and full browser automation.
#
# Every campaign's profile directory lives on one shared VM, and each profile's
# .env holds that campaign's MCP API key plus the Azure model key. So the
# fall-through gave every campaign's assistant -- including the VOLUNTEER role,
# the least-trusted user in the product -- a shell capable of reading every other
# campaign's credentials. Hermes's own approval engine does not close this on
# this path: register_gateway_notify is wired only in _handle_runs
# (gateway/platforms/api_server.py), not in the _run_agent path that serves
# /v1/chat/completions, so a gated call has nobody to prompt and soft-denies
# into the model's context instead.
#
# memory, todo and session_search are local-state only: no shell, no filesystem, no network
# egress, no code execution. MCP servers are resolved separately from toolsets (see
# include_default_mcp_servers in tools_config.py), so naming an explicit list
# here does not disturb ADMIN_TOOLS/VOLUNTEER_TOOLS in app.py -- verified live
# before this went in.
#
# Enforced at every container start, not only written once: v1's own config
# migration (44 -> 45) appends `connections`, remote connector execution and
# account authorization, to every saved list, including this one.
#
# ``file_read`` (read_file and search_files, nothing else from ``file``) was added for v1.0.7. Under a
# frank profile both tools reach only SOUL.md, workspace/, plans/, skills/ and memories/ in that
# profile's own folder; the limit is in tools/builtin/files/profile_confinement.py and keys on the
# profile name, so no setting can turn it off.
FRANK_PLATFORM_TOOLSETS = ["memory", "todo", "session_search", "file_read"]

# Upstream's own way to decline `connections`: the migration skips a profile that disables it.
DISABLED_TOOLSETS = ["connections"]

# The one MCP server a frank profile may use: frank-ingest, with only its role's campaign tools.
MCP_SERVER = "frank-ingest"

# One pattern for "a frank profile": the profiles this policy manages are exactly the ones whose file
# tools are confined to their own folder.
_FRANK_PROFILE_RE = FRANK_PROFILE_RE
_ABSENT = object()


def _lookup(config: Any, dotted: str) -> Any:
    for part in dotted.split("."):
        if not isinstance(config, dict) or part not in config:
            return _ABSENT
        config = config[part]
    return config


def role_tools(profile_dir: Path) -> list[str]:
    """This release's campaign tools for the profile's role (frank_control/app.py)."""
    from frank_control.app import ADMIN_TOOLS, VOLUNTEER_TOOLS
    return list(ADMIN_TOOLS if profile_dir.name.endswith("-admin") else VOLUNTEER_TOOLS)


def _campaign_tool_updates(profile_dir: Path, config: Any) -> dict[str, Any]:
    """The frank-ingest MCP allowlist re-applied from this release's role list, so a release that adds
    or drops a campaign tool brings every existing profile along instead of failing verification;
    resources and prompts off where unset (MCP turns them on by default). Nothing without an entry."""
    server = _lookup(config, f"mcp_servers.{MCP_SERVER}")
    if not isinstance(server, dict):
        return {}
    updates: dict[str, Any] = {}
    if _lookup(config, f"mcp_servers.{MCP_SERVER}.tools.include") != role_tools(profile_dir):
        updates[f"mcp_servers.{MCP_SERVER}.tools.include"] = role_tools(profile_dir)
    for family in ("resources", "prompts"):
        if _lookup(config, f"mcp_servers.{MCP_SERVER}.tools.{family}") is _ABSENT:
            updates[f"mcp_servers.{MCP_SERVER}.tools.{family}"] = False
    return updates


def apply_profile_policy(profile_dir: Path) -> dict[str, Any]:
    """Write the settings above into one profile's config.yaml; returns what changed (None = cleared)."""
    from hermes_cli.config import read_user_config_raw
    from hermes_cli.config_backend import write_config_keys

    config_path = profile_dir / "config.yaml"
    config = read_user_config_raw(config_path) or {}
    updates = {key: value for key, value in DEFAULTS.items() if _lookup(config, key) is _ABSENT}
    standalone = _lookup(config, "gateway.standalone")
    if STANDALONE_GATEWAYS and standalone is not True:
        updates["gateway.standalone"] = True
    elif not STANDALONE_GATEWAYS and standalone is not _ABSENT:
        updates["gateway.standalone"] = None
    if _lookup(config, "platform_toolsets.api_server") != FRANK_PLATFORM_TOOLSETS:
        updates["platform_toolsets.api_server"] = list(FRANK_PLATFORM_TOOLSETS)
    disabled = _lookup(config, "agent.disabled_toolsets")
    disabled = list(disabled) if isinstance(disabled, list) else []
    if not set(DISABLED_TOOLSETS) <= set(disabled):
        updates["agent.disabled_toolsets"] = [*disabled, *(t for t in DISABLED_TOOLSETS if t not in disabled)]
    updates.update(_campaign_tool_updates(profile_dir, config))
    if updates:
        write_config_keys(config_path, updates)
    # It holds the model key and the campaign's MCP key. v1 leaves the mode to the umask in containers.
    for path, mode in ((config_path, 0o600), (profile_dir, 0o700)):
        if path.stat().st_mode & 0o077:
            path.chmod(mode)
    return updates


class ToolListError(Exception):
    """A frank profile's tool lists are missing, unreadable or name something they must not."""


# Keys of the machine-wide managed config (/etc/hermes/config.yaml) that would change a frank
# profile's tools behind its own config.yaml: the runtime merges that layer over it, managed wins.
_MANAGED_TOOL_KEYS = ("mcp_servers", "plugins", "platform_toolsets", "toolsets", "agent.disabled_toolsets",
                      "curator")


def _verify_no_added_code(config: Any) -> None:
    """Keys that add tools or run code whatever the toolset allowlist says: a context engine plugin
    (its own toolset), an external memory provider (its tools) and shell hooks."""
    from agent.memory_provider import is_core_memory_provider
    from plugins.context_engine import BUILTIN_ENGINE, configured_engine

    if configured_engine(config) != BUILTIN_ENGINE:
        raise ToolListError("context.engine selects a plugin engine, which adds tools")
    provider = _lookup(config, "memory.provider")
    if provider is not _ABSENT and not is_core_memory_provider(provider):
        raise ToolListError("memory.provider selects an external provider, which adds tools")
    if _lookup(config, "hooks") not in (_ABSENT, None, {}, []):
        raise ToolListError("hooks are set, which run shell commands")


# Folders whose code Hermes loads with no tool call: gateway/hooks.py imports every
# hooks/<name>/handler.py at gateway start, and plugins/ holds directory plugins.
_CODE_DIRS = ("hooks", "plugins")


def _verify_no_loaded_code(home: Path, where: str) -> None:
    for name in _CODE_DIRS:
        folder = home / name
        try:
            entries = sorted(entry.name for entry in folder.iterdir()) if folder.is_dir() else []
        except OSError as exc:
            raise ToolListError(f"{where}'s {name}/ cannot be read: {exc}") from exc
        if entries:
            raise ToolListError(f"{where}'s {name}/ holds {', '.join(entries[:5])}: code Hermes loads at start")


def _verify_managed_layer() -> None:
    from hermes_cli import managed_scope

    managed_dir = managed_scope.get_managed_dir()
    if managed_dir is not None:
        _verify_no_loaded_code(Path(managed_dir), "the managed config")

    managed = managed_scope.load_managed_config(strict=True) or {}
    pinned = [key for key in _MANAGED_TOOL_KEYS if _lookup(managed, key) is not _ABSENT]
    if pinned:
        raise ToolListError(f"the managed config sets {', '.join(pinned)}, which frank profiles must own")
    try:  # context.engine, memory.provider, hooks: refused there too unless left at their defaults
        _verify_no_added_code(managed)
    except ToolListError as exc:
        raise ToolListError(f"the managed config: {exc}") from exc


def verify_tool_lists(profile_dir: Path) -> None:
    """Raise ``ToolListError`` unless the profile's tool lists are exactly what a frank assistant may
    run with: the toolset allowlist, every name in it a toolset this Hermes knows, ``connections``
    declined, frank-ingest the only MCP server, its allowlist naming only campaign tools of the
    profile's role, its resources, prompts and events off, and no plugin enabled."""
    from hermes_cli.config import read_user_config_raw
    from tools.toolsets import validate_toolset

    config = read_user_config_raw(profile_dir / "config.yaml")
    if not isinstance(config, dict) or not config:
        raise ToolListError("config.yaml is empty or not a mapping")
    toolsets = _lookup(config, "platform_toolsets.api_server")
    if toolsets != FRANK_PLATFORM_TOOLSETS:
        raise ToolListError(f"platform_toolsets.api_server is {toolsets!r}, not {FRANK_PLATFORM_TOOLSETS!r}")
    unknown = [name for name in toolsets if not validate_toolset(name)]
    if unknown:
        raise ToolListError(f"platform_toolsets.api_server names unknown toolsets: {', '.join(unknown)}")
    disabled = _lookup(config, "agent.disabled_toolsets")
    if not isinstance(disabled, list) or not set(DISABLED_TOOLSETS) <= set(disabled):
        raise ToolListError(f"agent.disabled_toolsets does not decline {', '.join(DISABLED_TOOLSETS)}")
    servers = _lookup(config, "mcp_servers")
    if not isinstance(servers, dict) or set(servers) != {MCP_SERVER}:
        found = sorted(servers) if isinstance(servers, dict) else []
        raise ToolListError(f"mcp_servers must name only {MCP_SERVER}, found: {', '.join(found) or 'none'}")
    include = _lookup(config, f"mcp_servers.{MCP_SERVER}.tools.include")
    if not isinstance(include, list) or not include:
        raise ToolListError(f"mcp_servers.{MCP_SERVER}.tools.include is missing or empty")
    foreign = [name for name in include if name not in role_tools(profile_dir)]
    if foreign:
        raise ToolListError(f"mcp_servers.{MCP_SERVER}.tools.include names tools this role lacks: {', '.join(map(str, foreign))}")
    for family in ("resources", "prompts"):
        if _lookup(config, f"mcp_servers.{MCP_SERVER}.tools.{family}") is not False:
            raise ToolListError(f"mcp_servers.{MCP_SERVER}.tools.{family} is not false")
    if _lookup(config, f"mcp_servers.{MCP_SERVER}.events") not in (_ABSENT, False, None):
        raise ToolListError(f"mcp_servers.{MCP_SERVER}.events is on")
    plugins = _lookup(config, "plugins.enabled")
    if plugins not in (_ABSENT, None, []):
        raise ToolListError(f"plugins.enabled names plugins, which can add tools: {plugins!r}")
    if _lookup(config, "curator.enabled") is not False:
        raise ToolListError("curator.enabled is not false (the curator writes into skills/)")
    _verify_no_added_code(config)
    _verify_no_loaded_code(profile_dir, "the profile")
    _verify_managed_layer()


# Upstream's own stop: a ``gateway.parked`` marker keeps the host multiplexer off the profile and
# ``desired_state: stopped`` keeps its standalone slot down at boot (hermes_cli/container_boot.py).
# The next start whose check passes clears any marker and sets running again.
_BLOCK_PREFIX = "frank: tool lists could not be applied:"


def _set_desired_state(profile_dir: Path, desired: str) -> None:
    from utils import atomic_json_write

    state_file = profile_dir / "gateway_state.json"
    try:
        data = json.loads(state_file.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError):
        data = {}  # unreadable: replaced, since the slot must not boot from it
    data = data if isinstance(data, dict) else {}
    atomic_json_write(state_file, {**data, "desired_state": desired}, indent=None, separators=(",", ":"))


def _write_atomically(path: Path, text: str) -> None:
    """Whole or not at all: written to a temp file in the same folder, fsynced, then moved in place."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def block_profile(profile_dir: Path, reason: str) -> None:
    """Keep the profile's gateway from starting: stopped for its own slot first (so it cannot boot
    whatever happens next), then parked for the host. Both are attempted; any failure is raised."""
    from hermes_cli.profiles import parked_marker_path

    failures = []
    try:
        _set_desired_state(profile_dir, "stopped")
    except Exception as exc:
        failures.append(f"desired_state stopped not written ({exc})")
    try:
        _write_atomically(parked_marker_path(profile_dir), f"{_BLOCK_PREFIX} {reason}\n")
    except Exception as exc:
        failures.append(f"park marker not written ({exc})")
    if failures:
        raise OSError("; ".join(failures))


class ProfileFolderError(Exception):
    """The folder is not one ``unblock_profile`` may remove anything from: a symlink, or not directly
    under ``profiles/``."""


def _require_profile_folder(profile_dir: Path) -> None:
    """A real folder directly under ``<HERMES_HOME>/profiles/``, or ``ProfileFolderError``. The park
    marker is removed inside it, so a symlinked folder would move that removal elsewhere."""
    from hermes_constants import get_hermes_home

    if profile_dir.is_symlink():
        raise ProfileFolderError(f"profile folder {profile_dir.name} is a symlink")
    root = os.path.realpath(get_hermes_home() / "profiles")
    if os.path.dirname(os.path.realpath(profile_dir)) != root:
        raise ProfileFolderError(f"profile folder {profile_dir.name} is not directly under profiles/")


@dataclass(frozen=True)
class UnblockResult:
    """What ``unblock_profile`` did, so a caller logs what really happens to the gateway.

    ``running``: desired_state is running after the call (the slot will boot it).
    ``state_written``: this call wrote it. ``marker_removed``: None when there was no marker, False
    when one is left. ``error``: why a step failed, empty when none did. Holds no config contents.
    """
    running: bool
    state_written: bool
    marker_removed: Optional[bool]
    error: str = ""

    @property
    def changed(self) -> bool:
        return self.state_written or bool(self.marker_removed)

    def describe(self) -> str:
        """One log line: what the start check and the re-check loop say about this assistant."""
        if not self.running:
            return f"tool lists valid, but running could not be set, it stays parked, will retry: {self.error}"
        if self.marker_removed is False:
            return f"tool lists valid, set to running, it will start; park file not removed, will retry: {self.error}"
        return "tool lists valid, set to running and any park cleared"


def unblock_profile(profile_dir: Path) -> UnblockResult:
    """After a passing check: let the gateway start (desired_state running, set first) and then clear
    any park marker, whoever wrote it and whatever it is. Nobody parks an assistant by hand; a broken
    one recovers on its own. A step that fails is reported in the result, not raised; when running
    cannot be set the marker is left, so the profile stays parked as a whole.

    Raises ``ProfileFolderError``, before touching anything, for a folder that is a symlink or not
    directly under ``profiles/``: such a profile stays parked, and every caller logs it."""
    import shutil
    from hermes_cli.profiles import parked_marker_path

    _require_profile_folder(profile_dir)
    state_written = False
    if _read_desired_state(profile_dir) != "running":
        try:
            _set_desired_state(profile_dir, "running")
        except OSError as exc:
            return UnblockResult(running=False, state_written=False, marker_removed=None, error=str(exc))
        state_written = True
    marker = parked_marker_path(profile_dir)
    if not (marker.exists() or marker.is_symlink()):
        return UnblockResult(running=True, state_written=state_written, marker_removed=None)
    try:
        if marker.is_dir() and not marker.is_symlink():
            shutil.rmtree(marker)
        else:
            marker.unlink()
    except OSError as exc:
        return UnblockResult(running=True, state_written=state_written, marker_removed=False, error=str(exc))
    return UnblockResult(running=True, state_written=state_written, marker_removed=True)


def is_blocked(profile_dir: Path) -> bool:
    """A park marker is present, or desired_state is anything but running (the slot will not boot)."""
    from hermes_cli.profiles import parked_marker_path

    marker = parked_marker_path(profile_dir)
    return marker.exists() or marker.is_symlink() or _read_desired_state(profile_dir) != "running"


def is_fully_blocked(profile_dir: Path) -> bool:
    """Both block steps are on disk: desired_state stopped and a park marker."""
    from hermes_cli.profiles import parked_marker_path

    marker = parked_marker_path(profile_dir)
    return (marker.exists() or marker.is_symlink()) and _read_desired_state(profile_dir) == "stopped"


def _read_desired_state(profile_dir: Path) -> Any:
    try:
        data = json.loads((profile_dir / "gateway_state.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data.get("desired_state") if isinstance(data, dict) else None


def frank_profile_dirs(profiles_root: Path) -> list[Path]:
    """Every frank profile folder under ``profiles_root``, sorted by name."""
    return [d for d in sorted(profiles_root.glob("frank-*")) if _FRANK_PROFILE_RE.match(d.name) and d.is_dir()]


def main() -> int:
    """Apply and verify the policy of every frank profile. A profile that fails either is blocked
    from starting (see ``block_profile``); the others carry on. Exit status 1 when any failed."""
    from hermes_constants import get_hermes_home

    failed = 0
    for profile_dir in frank_profile_dirs(get_hermes_home() / "profiles"):
        try:
            if not (profile_dir / "config.yaml").is_file():
                raise ToolListError("config.yaml is missing")
            updates = apply_profile_policy(profile_dir)
            verify_tool_lists(profile_dir)
            if updates:
                print(f"[frank] {profile_dir.name}: set {', '.join(sorted(updates))}")
            try:
                unblocked = unblock_profile(profile_dir)
                if unblocked.error:
                    failed += 1
                    print(f"[frank] ERROR {profile_dir.name}: {unblocked.describe()}", flush=True)
                elif unblocked.changed:
                    print(f"[frank] {profile_dir.name}: {unblocked.describe()}")
            except Exception as unpark_exc:  # valid lists, but it stays parked: fail closed
                failed += 1
                print(f"[frank] ERROR {profile_dir.name}: tool lists valid but it could not be unparked, "
                      f"it stays parked: {unpark_exc}", flush=True)
        except Exception as exc:  # one broken profile must not take the others down with it
            failed += 1
            try:
                block_profile(profile_dir, str(exc))
                outcome = "its gateway will not start"
            except Exception as block_exc:
                outcome = f"and blocking it failed too ({block_exc}); check it by hand"
            # stdout: s6 shows a cont-init script's stdout in the container log; its stderr was not seen there.
            print(f"[frank] ERROR {profile_dir.name}: tool lists not applied, {outcome}: {exc}", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
