"""The deploy carries the container's settings over and applies /opt/hermes-env-changes once.

Runs the script deploy-frank.yml sends to the VM with a stand-in `docker`; the full deploy against real
containers is tests/frank_contracts/test_deploy.py.
"""
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

WORKFLOW = Path(__file__).parents[2] / ".github/workflows/deploy-frank.yml"
OLD, NEW = "o" * 64, "n" * 64
MODEL_KEY = "model-key-that-must-not-be-printed"
RUNNING = ["PATH=/usr/bin", "HERMES_PYTHON=/old/python", "HERMES_FRANK_CONTROL=true",
           f"FRANK_PROVISION_SECRET={OLD}", f"FRANK_MODEL_API_KEY={MODEL_KEY}",
           "FRANK_MODEL_BASE_URL=https://model.example.invalid/openai?api-version=1&x=a b"]
BAKED = ["PATH=/usr/bin", "HERMES_PYTHON=/old/python"]
DOCKER = '''#!/usr/bin/env python3
import json, os, sys
args, state = sys.argv[1:], os.environ["STATE"]
if args[:2] == ["image", "inspect"]:
    print("\\n".join(json.load(open(state + "/baked"))))
elif args[0] == "inspect":
    env = "range .Config.Env" in args[-1]
    print("\\n".join(json.load(open(state + "/running"))) if env else "registry/quincy-hermes:old")
elif args[0] == "run":
    if os.path.exists(state + "/run-fails"):
        sys.exit("cannot start")
    json.dump(args, open(state + "/run", "w"))
elif args[0] == "exec":
    sys.stdin.read()
'''


@pytest.fixture
def deploy(tmp_path):
    body = re.search(r"cat > redeploy\.sh <<'SCRIPT'\n(.*?)\n\s*SCRIPT\n", WORKFLOW.read_text(), re.DOTALL).group(1)
    text = "\n".join(line[10:] for line in body.splitlines()) + "\n"
    changes = tmp_path / "hermes-env-changes"
    for path in ("/opt/hermes-backups", "/opt/hermes-data", "/opt/hermes-env-changes"):
        assert path in text
        text = text.replace(path, str(tmp_path / path.rsplit("/", 1)[1]))
    (tmp_path / "hermes-data").mkdir()
    (tmp_path / "bin").mkdir()
    for name, content in {"docker": DOCKER, "curl": "#!/bin/sh\n", "sleep": "#!/bin/sh\n"}.items():
        (tmp_path / "bin" / name).write_text(content)
        (tmp_path / "bin" / name).chmod(0o755)
    (tmp_path / "running").write_text(json.dumps(RUNNING))
    (tmp_path / "baked").write_text(json.dumps(BAKED))
    script = tmp_path / "redeploy.sh"
    script.write_text(text)

    def run(change_lines=None):
        if change_lines is not None:
            changes.write_text(change_lines)
        (tmp_path / "run").unlink(missing_ok=True)
        done = subprocess.run(
            ["bash", str(script), "registry/quincy-hermes:new"], capture_output=True, text=True, timeout=60, check=False,
            stdin=subprocess.DEVNULL,
            env={"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "STATE": str(tmp_path)})
        for secret in (OLD, NEW, MODEL_KEY):
            assert secret not in done.stdout + done.stderr
        args = json.loads((tmp_path / "run").read_text()) if (tmp_path / "run").exists() else None
        settings = [args[i + 1] for i, arg in enumerate(args) if arg == "-e"] if args else None
        command = args[args.index("registry/quincy-hermes:new") + 1:] if args else None
        return done, settings, command
    run.changes, run.state = changes, tmp_path
    return run


CARRIED = RUNNING[2:]


def test_without_a_change_file_the_settings_are_carried_over_unchanged(deploy):
    done, settings, command = deploy()
    assert done.returncode == 0 and "FRANK_DEPLOY_OK" in done.stdout, done.stderr
    assert settings == CARRIED and command == ["sleep", "infinity"]


def test_a_change_file_adds_and_replaces_settings_once(deploy):
    done, settings, _ = deploy(f"FRANK_PROVISION_SECRET={NEW}\nFRANK_PROVISION_SECRET_PREVIOUS={OLD}\n")
    assert done.returncode == 0, done.stderr
    assert sorted(settings) == sorted([s for s in CARRIED if not s.startswith("FRANK_PROVISION_SECRET=")] + [
        f"FRANK_PROVISION_SECRET={NEW}", f"FRANK_PROVISION_SECRET_PREVIOUS={OLD}"])
    assert not deploy.changes.exists()


def test_a_bare_name_removes_that_setting_only(deploy):
    (deploy.state / "running").write_text(json.dumps([*RUNNING, f"FRANK_PROVISION_SECRET_PREVIOUS={OLD}"]))
    done, settings, _ = deploy("FRANK_PROVISION_SECRET_PREVIOUS")  # no newline at the end
    assert done.returncode == 0, done.stderr
    assert settings == CARRIED


def test_a_changed_shared_gateway_setting_also_changes_the_command(deploy):
    assert deploy("FRANK_SHARED_GATEWAY=true\n")[2] == ["gateway", "run"]
    (deploy.state / "running").write_text(json.dumps([*RUNNING, "FRANK_SHARED_GATEWAY=true"]))
    assert deploy()[2] == ["gateway", "run"]
    assert deploy("FRANK_SHARED_GATEWAY\n")[2] == ["sleep", "infinity"]


@pytest.mark.parametrize("lines", ["PATH=/evil\n", "FRANK_A=1\n\nFRANK_B=2\n", "export FRANK_A=1\n", f"{NEW}\n",
                                   "frank_a=1\n"])
def test_a_malformed_change_file_stops_the_deploy_before_anything_is_touched(deploy, lines):
    done, settings, _ = deploy(lines)
    assert done.returncode != 0 and "FRANK_DEPLOY_FAILED" in done.stdout
    assert settings is None and deploy.changes.exists()
    assert not (deploy.state / "hermes-backups").exists()


def test_the_change_file_is_kept_when_the_container_does_not_start(deploy):
    (deploy.state / "run-fails").touch()
    done, _, _ = deploy("FRANK_MAX_CAMPAIGNS=8\n")
    assert done.returncode != 0 and deploy.changes.exists()
