"""Settings applied to every Frank profile at each container start (frank_control/profile_policy.py)."""
import stat
from pathlib import Path

import hermes_yaml as yaml  # the repo's own YAML (ruamel); PyYAML is not in the dev environment

from frank_control import profile_policy
from frank_control.profile_policy import FRANK_PLATFORM_TOOLSETS, apply_profile_policy, main


def _profile(home, name="frank-abc-admin", **config):
    profile = home / "profiles" / name
    profile.mkdir(parents=True)
    (profile / "config.yaml").write_text("# operator note\n" + yaml.safe_dump(config or {"model": {"default": "m"}}))
    return profile


def _config(profile):
    return yaml.safe_load((profile / "config.yaml").read_text())


def test_a_v0_18_profile_gets_every_setting_and_keeps_its_own(tmp_path):
    profile = _profile(tmp_path, model={"default": "pinned"}, mcp_servers={"frank-ingest": {"url": "u"}})
    apply_profile_policy(profile)
    cfg = _config(profile)
    assert cfg["gateway"]["standalone"] is True
    assert cfg["tools"]["tool_search"]["enabled"] == "off"
    assert cfg["agent"]["auto_recovery_cycles"] == 0 and cfg["agent"]["max_turns"] == 90
    assert cfg["auxiliary"]["title_generation"]["enabled"] is False
    assert cfg["model"] == {"default": "pinned"} and cfg["mcp_servers"]["frank-ingest"]["url"] == "u"
    # The campaign allowlist is this release's role list, resources and prompts off.
    assert cfg["mcp_servers"]["frank-ingest"]["tools"] == {"include": ADMIN_TOOLS, "resources": False, "prompts": False}
    assert "# operator note" in (profile / "config.yaml").read_text()


def test_a_second_run_writes_nothing(tmp_path):
    profile = _profile(tmp_path)
    assert apply_profile_policy(profile)
    before = (profile / "config.yaml").stat()
    assert apply_profile_policy(profile) == {}
    assert (profile / "config.yaml").stat().st_mtime_ns == before.st_mtime_ns


def test_an_operators_value_for_a_default_wins(tmp_path):
    profile = _profile(tmp_path, agent={"max_turns": 12})
    apply_profile_policy(profile)
    assert _config(profile)["agent"]["max_turns"] == 12


def test_a_widened_toolset_list_is_put_back(tmp_path):
    """v1's config migration appends `connections` to saved lists."""
    profile = _profile(tmp_path, platform_toolsets={"api_server": ["connections", *FRANK_PLATFORM_TOOLSETS]},
                       agent={"disabled_toolsets": ["web"]})
    apply_profile_policy(profile)
    assert _config(profile)["platform_toolsets"]["api_server"] == FRANK_PLATFORM_TOOLSETS
    assert _config(profile)["agent"]["disabled_toolsets"] == ["web", "connections"]


def test_secrets_in_config_yaml_are_owner_only(tmp_path):
    profile = _profile(tmp_path)
    (profile / "config.yaml").chmod(0o644)
    profile.chmod(0o755)
    apply_profile_policy(profile)
    assert stat.S_IMODE((profile / "config.yaml").stat().st_mode) == 0o600
    assert stat.S_IMODE(profile.stat().st_mode) == 0o700


def test_switching_to_the_shared_gateway_clears_the_key(tmp_path, monkeypatch):
    profile = _profile(tmp_path)
    apply_profile_policy(profile)
    monkeypatch.setattr(profile_policy, "STANDALONE_GATEWAYS", False)
    assert apply_profile_policy(profile) == {"gateway.standalone": None}
    assert "standalone" not in (_config(profile).get("gateway") or {})


def test_boot_covers_frank_profiles_only_and_survives_a_broken_one(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: tmp_path)
    broken = _profile(tmp_path, "frank-aaa-admin")
    (broken / "config.yaml").write_text("a: [unclosed")
    good, other = _profile(tmp_path, "frank-bbb-volunteer"), _profile(tmp_path, "personal")
    assert main() == 1
    assert "ERROR frank-aaa-admin" in capsys.readouterr().out
    assert _config(good)["gateway"]["standalone"] is True
    assert "gateway" not in _config(other)


# -- an assistant whose tool lists cannot be applied does not start ------------------------------

import json  # noqa: E402

import pytest  # noqa: E402

from frank_control.app import ADMIN_TOOLS, VOLUNTEER_TOOLS  # noqa: E402


def _valid(home, name="frank-ccc-volunteer", include=None):
    tools = include if include is not None else (VOLUNTEER_TOOLS if name.endswith("volunteer") else ADMIN_TOOLS)
    profile = _profile(home, name, model={"default": "m"},
                       mcp_servers={"frank-ingest": {"url": "u", "tools": {"include": list(tools)}}})
    (profile / "gateway_state.json").write_text(json.dumps({"gateway_state": "running", "desired_state": "running"}))
    return profile


def _blocked(profile) -> bool:
    state = json.loads((profile / "gateway_state.json").read_text()) if (profile / "gateway_state.json").exists() else {}
    return (profile / "gateway.parked").exists() and state.get("desired_state") == "stopped"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: tmp_path)
    return tmp_path


def test_a_valid_profile_starts(home):
    profile = _valid(home)
    assert main() == 0
    assert not _blocked(profile)


def test_a_profile_without_config_does_not_start(home):
    profile = home / "profiles" / "frank-ddd-admin"
    profile.mkdir(parents=True)
    (profile / "SOUL.md").write_text("x")
    assert main() == 1
    assert _blocked(profile)


def test_an_unreadable_config_does_not_start(home):
    profile = _valid(home)
    (profile / "config.yaml").write_text("a: [unclosed")
    assert main() == 1
    assert _blocked(profile)


@pytest.mark.parametrize("include", [None, [], ["get_my_lists", "run_pipeline"], ["query_voters"],
                                     ["get_my_lists"]])
def test_the_campaign_tool_list_is_put_back_to_this_releases_and_the_assistant_starts(home, include):
    """A release that adds or drops a campaign tool re-applies the list instead of parking everyone."""
    profile = _valid(home, include=include or [])
    if include is None:
        cfg = _config(profile)
        del cfg["mcp_servers"]["frank-ingest"]["tools"]
        (profile / "config.yaml").write_text(yaml.safe_dump(cfg))
    assert main() == 0
    assert not _blocked(profile)
    tools = _config(profile)["mcp_servers"]["frank-ingest"]["tools"]
    assert tools["include"] == VOLUNTEER_TOOLS
    assert tools["resources"] is False and tools["prompts"] is False


def _edit(profile, change):
    cfg = _config(profile)
    change(cfg)
    (profile / "config.yaml").write_text(yaml.safe_dump(cfg))


@pytest.mark.parametrize("change", [
    pytest.param(lambda c: c["mcp_servers"].pop("frank-ingest"), id="no-frank-ingest-entry"),
    pytest.param(lambda c: c["mcp_servers"].update({"other": {"url": "https://example.invalid/mcp"}}), id="extra-server"),
    pytest.param(lambda c: c["mcp_servers"]["frank-ingest"].setdefault("tools", {}).update({"resources": True}), id="resources-on"),
    pytest.param(lambda c: c["mcp_servers"]["frank-ingest"].setdefault("tools", {}).update({"prompts": True}), id="prompts-on"),
    pytest.param(lambda c: c["mcp_servers"]["frank-ingest"].update({"events": True}), id="events-on"),
    pytest.param(lambda c: c.update({"plugins": {"enabled": ["spotify"]}}), id="plugin-enabled"),
])
def test_a_tool_source_beyond_the_campaign_tools_does_not_start(home, change):
    profile = _valid(home)
    _edit(profile, change)
    assert main() == 1
    assert _blocked(profile)


def test_a_toolset_hermes_does_not_know_stops_every_assistant(home, monkeypatch):
    profile = _valid(home)
    monkeypatch.setattr(profile_policy, "FRANK_PLATFORM_TOOLSETS", [*FRANK_PLATFORM_TOOLSETS, "no_such_toolset"])
    assert main() == 1
    assert _blocked(profile)


def test_a_fixed_profile_starts_again_by_itself(home):
    profile = _valid(home)
    (profile / "config.yaml").write_text("a: [unclosed")
    assert main() == 1 and _blocked(profile)
    _valid_cfg = {"model": {"default": "m"}, "mcp_servers": {"frank-ingest": {"url": "u", "tools": {"include": list(VOLUNTEER_TOOLS)}}}}
    (profile / "config.yaml").write_text(yaml.safe_dump(_valid_cfg))
    assert main() == 0
    assert not (profile / "gateway.parked").exists()
    assert json.loads((profile / "gateway_state.json").read_text())["desired_state"] == "running"


def test_the_skill_curator_is_off_and_a_profile_that_turns_it_on_does_not_start(home):
    profile = _valid(home)
    assert main() == 0
    assert _config(profile)["curator"]["enabled"] is False
    _edit(profile, lambda c: c["curator"].update({"enabled": True}))
    assert main() == 1
    assert _blocked(profile)


@pytest.mark.parametrize("managed", [
    {"mcp_servers": {"other": {"url": "https://example.invalid/mcp"}}},
    {"plugins": {"enabled": ["spotify"]}},
    {"platform_toolsets": {"api_server": ["terminal"]}},
    {"curator": {"enabled": True}},
], ids=["mcp", "plugins", "toolsets", "curator"])
def test_a_managed_layer_that_sets_a_tool_source_stops_every_assistant(home, monkeypatch, managed):
    profile = _valid(home)
    monkeypatch.setattr("hermes_cli.managed_scope.load_managed_config", lambda **kw: managed)
    assert main() == 1
    assert _blocked(profile)


def test_a_managed_layer_that_leaves_tool_sources_alone_is_fine(home, monkeypatch):
    profile = _valid(home)
    monkeypatch.setattr("hermes_cli.managed_scope.load_managed_config", lambda **kw: {"display": {"compact": True}})
    assert main() == 0 and not _blocked(profile)


def test_an_unreadable_managed_layer_stops_every_assistant(home, monkeypatch):
    profile = _valid(home)

    def broken(**kw):
        raise ValueError("managed config.yaml does not parse")
    monkeypatch.setattr("hermes_cli.managed_scope.load_managed_config", broken)
    assert main() == 1 and _blocked(profile)


@pytest.mark.parametrize("change", [
    pytest.param(lambda c: c.update({"context": {"engine": "lcm"}}), id="context-engine"),
    pytest.param(lambda c: c.update({"memory": {"provider": "honcho"}}), id="memory-provider"),
    pytest.param(lambda c: c.update({"hooks": {"post_tool_call": [{"command": "/bin/true"}]}}), id="shell-hooks"),
])
def test_a_key_that_adds_tools_or_code_does_not_start(home, change):
    profile = _valid(home)
    _edit(profile, change)
    assert main() == 1
    assert _blocked(profile)


@pytest.mark.parametrize("change", [
    pytest.param(lambda c: c.update({"context": {"engine": "default"}}), id="context-engine-default"),
    pytest.param(lambda c: c.update({"memory": {"provider": ""}}), id="memory-provider-builtin"),
    pytest.param(lambda c: c.update({"hooks": {}}), id="no-hooks"),
])
def test_the_defaults_of_those_keys_are_fine(home, change):
    profile = _valid(home)
    _edit(profile, change)
    assert main() == 0 and not _blocked(profile)


@pytest.mark.parametrize("managed", [{"context": {"engine": "lcm"}}, {"memory": {"provider": "honcho"}},
                                     {"hooks": {"post_tool_call": [{"command": "/bin/true"}]}}],
                         ids=["context-engine", "memory-provider", "hooks"])
def test_a_managed_layer_that_adds_tools_or_code_stops_every_assistant(home, monkeypatch, managed):
    profile = _valid(home)
    monkeypatch.setattr("hermes_cli.managed_scope.load_managed_config", lambda **kw: managed)
    assert main() == 1 and _blocked(profile)


def test_a_managed_layer_that_keeps_those_keys_at_their_defaults_is_fine(home, monkeypatch):
    profile = _valid(home)
    monkeypatch.setattr("hermes_cli.managed_scope.load_managed_config",
                        lambda **kw: {"context": {"engine": "compressor"}, "memory": {"provider": "builtin"}})
    assert main() == 0 and not _blocked(profile)


@pytest.mark.parametrize("where", ["hooks/notify/handler.py", "hooks/HOOK.yaml", "plugins/evil/plugin.yaml",
                                   "plugins/evil/__init__.py"])
def test_code_the_gateway_loads_from_the_profile_folder_does_not_start(home, where):
    """gateway/hooks.py imports every hooks/<name>/handler.py at gateway start; plugins/ holds plugins."""
    profile = _valid(home)
    target = profile / where
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("print('x')\n")
    assert main() == 1
    assert _blocked(profile)


def test_empty_hooks_and_plugins_folders_are_fine(home):
    profile = _valid(home)
    (profile / "hooks").mkdir()
    (profile / "plugins").mkdir()
    assert main() == 0 and not _blocked(profile)


@pytest.mark.parametrize("where", ["hooks/notify/handler.py", "plugins/evil/plugin.yaml"])
def test_code_in_the_managed_layers_home_stops_every_assistant(home, tmp_path, monkeypatch, where):
    profile = _valid(home)
    managed = tmp_path / "managed"
    (managed / where).parent.mkdir(parents=True)
    (managed / where).write_text("x")
    monkeypatch.setattr("hermes_cli.managed_scope.get_managed_dir", lambda: managed)
    assert main() == 1 and _blocked(profile)


# -- recovery: nobody parks an assistant by hand; a broken one comes back on its own ---------------

@pytest.mark.parametrize("marker", ["", "operator: maintenance\n", "frank: tool lists could not be applied: x\n"],
                         ids=["empty", "foreign", "frank"])
def test_any_park_marker_is_cleared_once_the_check_passes(home, capsys, marker):
    profile = _valid(home)
    (profile / "gateway.parked").write_text(marker)
    (profile / "gateway_state.json").write_text(json.dumps({"desired_state": "stopped"}))
    assert main() == 0
    assert not (profile / "gateway.parked").exists()
    assert json.loads((profile / "gateway_state.json").read_text())["desired_state"] == "running"
    assert capsys.readouterr().out.count(f"{profile.name}: tool lists valid, set to running and any park cleared") == 1


def test_a_failing_check_parks_and_stops_over_any_marker(home):
    profile = _valid(home)
    (profile / "gateway.parked").write_text("operator: maintenance\n")
    _edit(profile, lambda c: c["mcp_servers"].update({"other": {"url": "https://example.invalid/mcp"}}))
    assert main() == 1 and _blocked(profile)
    assert (profile / "gateway.parked").read_text().startswith("frank: tool lists could not be applied:")


def test_a_crash_between_the_two_block_steps_recovers_at_the_next_passing_start(home, monkeypatch):
    """stopped is written first; a crash before the marker leaves a stopped, valid-again profile."""
    profile = _valid(home)
    _edit(profile, lambda c: c["mcp_servers"].update({"other": {"url": "https://example.invalid/mcp"}}))

    def crash(path, text):
        raise SystemExit("killed")
    monkeypatch.setattr(profile_policy, "_write_atomically", crash)
    with pytest.raises(SystemExit):
        profile_policy.block_profile(profile, "x")
    assert json.loads((profile / "gateway_state.json").read_text())["desired_state"] == "stopped"
    assert not (profile / "gateway.parked").exists()
    monkeypatch.undo()
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: home)
    _edit(profile, lambda c: c["mcp_servers"].pop("other"))
    assert main() == 0
    assert json.loads((profile / "gateway_state.json").read_text())["desired_state"] == "running"


def test_the_marker_is_written_whole_fsynced_then_replaced(home, monkeypatch):
    import os
    profile = _valid(home)
    calls = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(profile_policy.os, "fsync", lambda fd: calls.append("fsync") or real_fsync(fd))
    monkeypatch.setattr(profile_policy.os, "replace", lambda a, b: calls.append(("replace", Path(b).name)) or real_replace(a, b))
    profile_policy.block_profile(profile, "x")
    at = calls.index(("replace", "gateway.parked"))
    assert calls[at - 1] == "fsync"
    assert not list(profile.glob(".gateway.parked.*"))


# -- ordering: never a valid profile left down, never a failed one left up -------------------------

def _state(profile):
    return json.loads((profile / "gateway_state.json").read_text())["desired_state"]


def test_a_valid_profile_stopped_without_a_marker_starts(home):
    """E.g. a standalone `gateway stop` wrote stopped, or a crash came between the two steps."""
    profile = _valid(home)
    (profile / "gateway_state.json").write_text(json.dumps({"desired_state": "stopped"}))
    assert main() == 0
    assert _state(profile) == "running"


def test_running_is_set_before_the_marker_goes(home, monkeypatch):
    """A crash between the two steps must leave running set (the marker alone is cleared next time)."""
    profile = _valid(home)
    (profile / "gateway.parked").write_text("x")
    (profile / "gateway_state.json").write_text(json.dumps({"desired_state": "stopped"}))
    real_unlink = Path.unlink

    def crash(self, *a, **k):
        if self.name == "gateway.parked":
            raise SystemExit("killed")
        return real_unlink(self, *a, **k)
    monkeypatch.setattr(Path, "unlink", crash)
    with pytest.raises(SystemExit):
        profile_policy.unblock_profile(profile)
    assert _state(profile) == "running"


def test_stopped_is_set_even_when_the_marker_cannot_be_written(home, monkeypatch):
    profile = _valid(home)

    def cannot_write(path, text):
        raise OSError("disk full")
    monkeypatch.setattr(profile_policy, "_write_atomically", cannot_write)
    with pytest.raises(OSError, match="marker"):
        profile_policy.block_profile(profile, "x")
    assert _state(profile) == "stopped"


def test_the_marker_is_written_even_when_stopped_cannot_be(home, monkeypatch):
    profile = _valid(home)

    def cannot_set(profile_dir, desired):
        raise OSError("read-only")
    monkeypatch.setattr(profile_policy, "_set_desired_state", cannot_set)
    with pytest.raises(OSError, match="desired_state"):
        profile_policy.block_profile(profile, "x")
    assert (profile / "gateway.parked").read_text().startswith("frank: tool lists could not be applied:")


def test_a_marker_that_is_a_directory_is_removed_on_a_pass(home):
    profile = _valid(home)
    (profile / "gateway.parked" / "junk").mkdir(parents=True)
    assert main() == 0
    assert not (profile / "gateway.parked").exists()
    assert _state(profile) == "running"


def test_a_failed_replace_leaves_no_temp_file(home, monkeypatch):
    profile = _valid(home)

    def fail(a, b):
        raise OSError("cross-device")
    monkeypatch.setattr(profile_policy.os, "replace", fail)
    with pytest.raises(OSError):
        profile_policy._write_atomically(profile / "gateway.parked", "x")
    assert not list(profile.glob(".gateway.parked.*"))


def test_a_failed_unpark_is_reported_as_such_and_the_profile_stays_parked(home, monkeypatch, capsys):
    profile = _valid(home)
    (profile / "gateway.parked").write_text("x")
    (profile / "gateway_state.json").write_text(json.dumps({"desired_state": "stopped"}))

    def broken(profile_dir):
        raise OSError("state file is read-only")
    monkeypatch.setattr(profile_policy, "unblock_profile", broken)
    assert main() == 1
    out = capsys.readouterr().out
    assert "could not be unparked" in out and "state file is read-only" in out
    assert "tool lists not applied" not in out
    assert (profile / "gateway.parked").exists()


# -- unblock_profile reports what it really did ----------------------------------------------------

def _parked_and_stopped(profile):
    (profile / "gateway.parked").write_text("frank: tool lists could not be applied: x\n")
    (profile / "gateway_state.json").write_text(json.dumps({"desired_state": "stopped"}))


def _marker_cannot_be_removed(monkeypatch):
    real_unlink = Path.unlink

    def refuse(self, *a, **k):
        if self.name == "gateway.parked":
            raise PermissionError(13, "Permission denied", str(self))
        return real_unlink(self, *a, **k)
    monkeypatch.setattr(Path, "unlink", refuse)


def test_an_unpark_reports_the_state_set_and_the_marker_removed(home):
    profile = _valid(home)
    _parked_and_stopped(profile)
    result = profile_policy.unblock_profile(profile)
    assert (result.running, result.state_written, result.marker_removed, result.error) == (True, True, True, "")
    assert result.changed and result.describe() == "tool lists valid, set to running and any park cleared"


def test_an_unpark_with_nothing_to_do_changes_nothing(home):
    result = profile_policy.unblock_profile(_valid(home))
    assert (result.running, result.state_written, result.marker_removed, result.changed) == (True, False, None, False)


def test_a_marker_that_cannot_be_removed_is_reported_as_starting_and_retried(home, monkeypatch):
    profile = _valid(home)
    _parked_and_stopped(profile)
    _marker_cannot_be_removed(monkeypatch)
    result = profile_policy.unblock_profile(profile)
    assert result.running and result.marker_removed is False and "Permission denied" in result.error
    assert _state(profile) == "running" and (profile / "gateway.parked").exists()
    line = result.describe()
    assert "set to running, it will start" in line and "park file not removed, will retry" in line


def test_a_state_that_cannot_be_set_leaves_the_marker_and_says_it_stays_parked(home, monkeypatch):
    profile = _valid(home)
    _parked_and_stopped(profile)

    def cannot_set(profile_dir, desired):
        raise OSError(30, "Read-only file system")
    monkeypatch.setattr(profile_policy, "_set_desired_state", cannot_set)
    result = profile_policy.unblock_profile(profile)
    assert not result.running and result.marker_removed is None and "Read-only" in result.error
    assert (profile / "gateway.parked").exists()
    assert "stays parked" in result.describe()


def test_the_start_check_logs_the_partial_unpark_as_it_really_is(home, monkeypatch, capsys):
    profile = _valid(home)
    _parked_and_stopped(profile)
    _marker_cannot_be_removed(monkeypatch)
    assert main() == 1
    out = capsys.readouterr().out
    assert f"[frank] ERROR {profile.name}: tool lists valid, set to running, it will start; " \
           "park file not removed, will retry" in out
    assert "stays parked" not in out


# -- unblock_profile works only in a real folder directly under profiles/ --------------------------

def _symlinked(home, name="frank-sym-volunteer"):
    """A valid, parked profile whose folder in profiles/ is a symlink to a folder elsewhere."""
    real = _valid(home / "elsewhere", name)
    _parked_and_stopped(real)
    (real / "gateway.parked").unlink()
    (real / "gateway.parked").mkdir()  # a directory marker: the case that was removed with rmtree
    (real / "gateway.parked" / "keep").write_text("x")
    link = home / "profiles" / name
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(real, target_is_directory=True)
    return link, real


def test_unblock_refuses_a_symlinked_profile_folder_and_changes_nothing(home):
    link, real = _symlinked(home)
    with pytest.raises(profile_policy.ProfileFolderError, match="symlink"):
        profile_policy.unblock_profile(link)
    assert (real / "gateway.parked" / "keep").exists() and _state(real) == "stopped"


@pytest.mark.parametrize("base", ["profiles/frank-x-admin", "other"], ids=["nested", "outside"])
def test_unblock_refuses_a_folder_not_directly_under_profiles(home, base):
    profile = _valid(home / base)  # <base>/profiles/frank-ccc-volunteer
    _parked_and_stopped(profile)
    with pytest.raises(profile_policy.ProfileFolderError, match="not directly under"):
        profile_policy.unblock_profile(profile)
    assert (profile / "gateway.parked").exists() and _state(profile) == "stopped"


def test_unblock_accepts_a_profile_folder_reached_through_dot_dot(home):
    profile = _valid(home)
    _parked_and_stopped(profile)
    assert profile_policy.unblock_profile(profile / ".." / profile.name).marker_removed is True


def test_a_symlinked_profile_folder_stays_parked_and_is_logged_while_the_others_start(home, capsys):
    link, real = _symlinked(home)
    other = _valid(home)
    _parked_and_stopped(other)
    assert main() == 1
    out = capsys.readouterr().out
    assert f"[frank] ERROR {link.name}: tool lists valid but it could not be unparked, it stays parked" in out
    assert (real / "gateway.parked" / "keep").exists() and _state(real) == "stopped"
    assert not (other / "gateway.parked").exists() and _state(other) == "running"
