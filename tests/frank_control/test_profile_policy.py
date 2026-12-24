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


def test_a_fixed_profile_starts_again_but_an_operator_stop_stays(home):
    profile = _valid(home)
    (profile / "config.yaml").write_text("a: [unclosed")
    assert main() == 1 and _blocked(profile)
    _valid_cfg = {"model": {"default": "m"}, "mcp_servers": {"frank-ingest": {"url": "u", "tools": {"include": list(VOLUNTEER_TOOLS)}}}}
    (profile / "config.yaml").write_text(yaml.safe_dump(_valid_cfg))
    assert main() == 0
    assert not (profile / "gateway.parked").exists()
    assert json.loads((profile / "gateway_state.json").read_text())["desired_state"] == "running"

    stopped = _valid(home, "frank-eee-admin")
    (stopped / "gateway.parked").write_text("")
    (stopped / "gateway_state.json").write_text(json.dumps({"desired_state": "stopped"}))
    assert main() == 0
    assert (stopped / "gateway.parked").exists()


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


def test_a_failing_verify_keeps_an_operators_park_and_never_lifts_it(home):
    profile = _valid(home)
    (profile / "gateway.parked").write_text("operator: maintenance\n")
    _edit(profile, lambda c: c["mcp_servers"].update({"other": {"url": "https://example.invalid/mcp"}}))
    assert main() == 1
    assert (profile / "gateway.parked").read_text() == "operator: maintenance\n"
    _edit(profile, lambda c: c["mcp_servers"].pop("other"))
    assert main() == 0
    assert (profile / "gateway.parked").read_text() == "operator: maintenance\n"


def test_a_profile_frank_stopped_under_an_operators_park_starts_once_both_are_resolved(home, capsys):
    profile = _valid(home)
    (profile / "gateway.parked").write_text("operator: maintenance\n")
    _edit(profile, lambda c: c["mcp_servers"].update({"other": {"url": "https://example.invalid/mcp"}}))
    assert main() == 1 and _blocked(profile)
    # The operator lifts the park and the lists are fixed: frank's own stop is undone.
    (profile / "gateway.parked").unlink()
    _edit(profile, lambda c: c["mcp_servers"].pop("other"))
    assert main() == 0
    assert json.loads((profile / "gateway_state.json").read_text())["desired_state"] == "running"
    assert "valid again" in capsys.readouterr().out
    assert main() == 0  # nothing left over to undo


def test_an_operators_own_stop_is_left_alone_and_logged(home, capsys):
    profile = _valid(home)
    (profile / "gateway_state.json").write_text(json.dumps({"desired_state": "stopped"}))
    assert main() == 0
    assert json.loads((profile / "gateway_state.json").read_text())["desired_state"] == "stopped"
    out = capsys.readouterr().out
    assert out.count("stopped by its own state") == 1 and profile.name in out


def test_frank_writes_its_marker_whole_or_not_at_all(home, monkeypatch):
    """An empty marker would read as an operator's park; the write goes through a temp file and os.replace."""
    import os
    profile = _valid(home)
    replaced = []
    real_replace = os.replace
    monkeypatch.setattr(profile_policy.os, "replace", lambda a, b: replaced.append(Path(b).name) or real_replace(a, b))
    _edit(profile, lambda c: c["mcp_servers"].update({"other": {"url": "https://example.invalid/mcp"}}))
    assert main() == 1
    assert "gateway.parked" in replaced
    assert (profile / "gateway.parked").read_text().startswith("frank: tool lists could not be applied:")
