"""Settings applied to every Frank profile at each container start (frank_control/profile_policy.py)."""
import stat

import yaml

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
    assert cfg["model"] == {"default": "pinned"} and cfg["mcp_servers"] == {"frank-ingest": {"url": "u"}}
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
    assert "frank-aaa-admin" in capsys.readouterr().err
    assert _config(good)["gateway"]["standalone"] is True
    assert "gateway" not in _config(other)
