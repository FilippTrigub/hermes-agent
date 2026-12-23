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

**DEFAULTS** pin what v0.18.2 did where v1.0.7's default would change what a user sees or what a
turn costs. They are written only where the key is absent, so an operator's edit wins.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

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
    if updates:
        write_config_keys(config_path, updates)
    # It holds the model key and the campaign's MCP key. v1 leaves the mode to the umask in containers.
    for path, mode in ((config_path, 0o600), (profile_dir, 0o700)):
        if path.stat().st_mode & 0o077:
            path.chmod(mode)
    return updates


def main() -> int:
    from hermes_constants import get_hermes_home

    failed = 0
    for profile_dir in sorted((get_hermes_home() / "profiles").glob("frank-*")):
        if not _FRANK_PROFILE_RE.match(profile_dir.name) or not (profile_dir / "config.yaml").is_file():
            continue
        try:
            updates = apply_profile_policy(profile_dir)
            if updates:
                print(f"[frank] {profile_dir.name}: set {', '.join(sorted(updates))}")
        except Exception as exc:  # one unreadable profile must not take the others down with it
            failed += 1
            print(f"[frank] ERROR {profile_dir.name}: profile policy not applied, its chat may be down: {exc}",
                  file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
