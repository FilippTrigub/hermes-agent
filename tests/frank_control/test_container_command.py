"""The container command decides whether the shared host gateway starts: only `gateway run` does it.

The data volume of a container that once ran it still records `desired_state: running` for it."""
import json

import pytest

from hermes_cli.container_boot import reconcile_profile_gateways

_WRAPPER = ["/init", "/opt/hermes/docker/main-wrapper.sh"]
_CAMPAIGN = "frank-camp-a-admin"


@pytest.fixture
def boot(tmp_path, monkeypatch):
    """Boot a volume whose root gateway, one campaign gateway and one adoptable profile last ran."""
    monkeypatch.setenv("HERMES_FRANK_CONTROL", "true")
    monkeypatch.delenv("HERMES_GATEWAY_NO_SUPERVISE", raising=False)
    home, scandir = tmp_path / "data", tmp_path / "scan"
    for name in (_CAMPAIGN, "adoptable"):
        profile = home / "profiles" / name
        profile.mkdir(parents=True)
        (profile / "SOUL.md").write_text("x", encoding="utf-8")
        (profile / "gateway_state.json").write_text(json.dumps({"desired_state": "running"}), encoding="utf-8")
    (home / "profiles" / _CAMPAIGN / "config.yaml").write_text("gateway:\n  standalone: true\n", encoding="utf-8")
    (home / "gateway_state.json").write_text(json.dumps({"desired_state": "running"}), encoding="utf-8")

    def run(*cmd):
        actions = reconcile_profile_gateways(hermes_home=home, scandir=scandir, container_argv=[*_WRAPPER, *cmd])
        return {a.profile: a.action for a in actions}
    return run


def test_an_idle_command_starts_the_campaign_gateways_and_not_the_shared_one(boot, caplog):
    assert boot("sleep", "infinity") == {"default": "registered", _CAMPAIGN: "started", "adoptable": "registered"}
    assert "ROOT slot" not in caplog.text  # nothing serves the adoptable profile, so nothing may claim to


def test_gateway_run_starts_the_shared_gateway_again(boot):
    boot("sleep", "infinity")
    assert boot("gateway", "run") == {"default": "started", _CAMPAIGN: "started", "adoptable": "registered"}


def test_an_idle_command_without_frank_control_keeps_the_saved_intent(boot, monkeypatch):
    monkeypatch.delenv("HERMES_FRANK_CONTROL")
    assert boot("sleep", "infinity")["default"] == "started"
