"""DEP-*: the script deploy-frank.yml sends to the VM, run for real against local containers.

Only names, the port, the backup directory and `docker pull` are substituted, and the data
directory is a docker volume, because its files belong to the container's user.
"""
import re
import subprocess
import uuid
from pathlib import Path

import pytest
from harness import SECRET, Stack, docker, image_from_env, wait_for

pytestmark = pytest.mark.upgrade
WORKFLOW = Path(__file__).parents[2] / ".github/workflows/deploy-frank.yml"


def script() -> str:
    text = WORKFLOW.read_text()
    body = re.search(r"cat > redeploy\.sh <<'SCRIPT'\n(.*?)\n\s*SCRIPT\n", text, re.S).group(1)
    return "\n".join(line[10:] for line in body.splitlines()) + "\n"


class Vm:
    """The VM's docker state: one named container, its data and its backups."""

    def __init__(self, tmp: Path):
        self.tmp, self.id = tmp, uuid.uuid4().hex[:8]
        self.repo = f"frank-dep-{self.id}"
        self.backups = tmp / "hermes-backups"
        self.s = Stack(f"{self.repo}:old", shared_gateway=True)  # production's command before this release
        self.s.name = f"frank-dep-{self.id}"
        self.s.volume = self.s.name
        docker("tag", image_from_env("FRANK_OLD_IMAGE"), f"{self.repo}:stale")
        docker("tag", image_from_env("FRANK_OLD_IMAGE"), f"{self.repo}:old")
        docker("tag", image_from_env("FRANK_IMAGE"), f"{self.repo}:new")

    def up(self):
        s = self.s
        docker("network", "create", s.tag)
        docker("volume", "create", s.volume)
        docker("run", "-d", "--name", s.stub, "--network", s.tag, "--network-alias",
               "contract-test.cognitiveservices.azure.com", "--network-alias", "app.frank.test", "-p",
               "127.0.0.1::9000", "-v", f"{Path(__file__).parent}/stub_server.py:/stub.py:ro",
               "--entrypoint", "python3", s.image, "/stub.py")
        s.stub_url = "http://" + docker("port", s.stub, "9000").splitlines()[0]
        s.start()
        self.port = docker("port", s.name, "8910").splitlines()[0].rsplit(":", 1)[1]

    def unpack(self, archive: Path, volume: str) -> None:
        docker("volume", "create", volume)
        docker("run", "--rm", "-v", f"{volume}:/to", "-v", f"{archive}:/backup.tgz:ro", "--entrypoint", "tar",
               image_from_env("FRANK_OLD_IMAGE"), "-C", "/to", "-xzpf", "/backup.tgz")

    def deploy(self, tag: str, break_backup: bool = False) -> subprocess.CompletedProcess:
        text = script()
        for old, new, count in (
            ("quincy-hermes", self.s.name, None), ("/opt/hermes-backups", str(self.backups), None),
            ("/opt/hermes-data:/opt/data", f"{self.s.volume}:/opt/data", 1), ("8910:8910", f"{self.port}:8910", 1),
            ("127.0.0.1:8910/", f"127.0.0.1:{self.port}/", 1), ('docker pull "$IMAGE"', f'docker tag {image_from_env("FRANK_IMAGE")} "$IMAGE"', 1),
            ("docker run -d", f"docker run -d --network {self.s.tag}", 1),
        ):
            assert text.count(old) == count if count else old in text, old
            text = text.replace(old, new)
        # Root on the VM reads the data directly; here a container does, writing to the same stdout file.
        tar = 'tar -C /opt/hermes-data -czf "$BACKUP.partial" .'
        assert text.count(tar) == 1
        text = text.replace(tar, 'echo half-written > "$BACKUP.partial"; false' if break_backup else (
            f"docker run --rm -v {self.s.volume}:/data:ro --entrypoint tar {image_from_env('FRANK_OLD_IMAGE')} "
            '-C /data -czf - . > "$BACKUP.partial"'))
        path = self.tmp / "redeploy.sh"
        path.write_text(text)
        done = subprocess.run(["bash", str(path), f"{self.repo}:{tag}"], capture_output=True, text=True, timeout=900)
        if done.returncode == 0:
            self.s.wait_healthy()
        return done

    def command(self) -> list[str]:
        return docker("inspect", self.s.name, "--format", "{{join .Config.Cmd \" \"}}").split()

    def env(self) -> set[str]:
        out = docker("inspect", self.s.name, "--format", "{{range .Config.Env}}{{println .}}{{end}}")
        return set(out.splitlines())

    def down(self):
        self.s.down()
        for tag in ("stale", "old", "new"):
            docker("rmi", f"{self.repo}:{tag}", check=False)


@pytest.fixture(scope="module")
def vm(tmp_path_factory):
    v = Vm(tmp_path_factory.mktemp("vm"))
    try:
        v.up()
        v.s.provision("camp-a")
        v.s.chat_when_ready("camp-a", "admin", "SAY:before the deploy")
        yield v
    finally:
        v.down()


OLDER_ARCHIVES = [f"2026010{n}T000000Z-older.tgz" for n in range(1, 5)]


@pytest.mark.contract("DEP-4")
def test_a_failed_backup_leaves_the_old_version_running(vm):
    vm.backups.mkdir(mode=0o755)
    vm.backups.chmod(0o755)
    for name in OLDER_ARCHIVES:
        (vm.backups / name).write_text("older archive")
    (vm.backups / "20251231T000000Z-cancelled.tgz.partial").write_text("left by a cancelled job")
    done = vm.deploy("new", break_backup=True)
    assert done.returncode != 0 and "FRANK_DEPLOY_OK" not in done.stdout
    # Half-written archives (this one, and one a cancelled job left) are gone; nothing older was pruned.
    assert sorted(p.name for p in vm.backups.iterdir()) == OLDER_ARCHIVES
    assert docker("inspect", vm.s.name, "--format", "{{.Config.Image}}") == f"{vm.repo}:old"
    vm.s.wait_healthy()
    vm.s.chat_when_ready("camp-a", "admin", "SAY:unharmed")


@pytest.mark.contract("DEP-1", "DEP-2", "DEP-3", "DEP-5")
def test_the_real_deploy_script_upgrades_the_vm(vm):
    operator_env = {e for e in vm.env() if e.startswith("FRANK_") or e == "HERMES_FRANK_CONTROL=true"}
    done = vm.deploy("new")
    assert done.returncode == 0, done.stderr[-3000:]
    assert f"FRANK_DEPLOY_OK {vm.repo}:new backup=" in done.stdout
    # DEP-1: operator settings survive, image-baked ones come from the new image only
    assert operator_env <= vm.env()
    baked = set(docker("image", "inspect", f"{vm.repo}:new", "--format",
                       "{{range .Config.Env}}{{println .}}{{end}}").splitlines())
    assert {e for e in vm.env() if e.startswith("HERMES_")} - baked == {"HERMES_FRANK_CONTROL=true"}
    # DEP-2: nothing secret in what Azure returns to a public workflow log
    for secret in (SECRET, vm.s.environment()["FRANK_MODEL_API_KEY"]):
        assert secret not in done.stdout + done.stderr
    # DEP-3: loopback only, and the previous image is still there
    assert docker("port", vm.s.name, "8910") == f"127.0.0.1:{vm.port}"
    tags = set(docker("images", vm.repo, "--format", "{{.Tag}}").split())
    assert tags == {"old", "new"}
    # DEP-6: the backup directory is owner-only and keeps the newest three archives, this one included
    assert vm.backups.stat().st_mode & 0o777 == 0o700
    kept = sorted(p.name for p in vm.backups.iterdir())
    assert len(kept) == 3 and kept[:2] == OLDER_ARCHIVES[2:] and kept[2].endswith("-old.tgz"), kept
    # DEP-7: without the setting the shared gateway is gone, though it ran on this data until now
    assert vm.command() == ["sleep", "infinity"]
    assert vm.s.gateway_processes() == ["frank-camp-a-admin", "frank-camp-a-volunteer"]
    # DEP-5: the deploy reported success only once every assistant answered a request
    assert "assistants answering: 2 of 2" in done.stdout
    for role in ("admin", "volunteer"):
        assert vm.s.chat("camp-a", role, "SAY:after").text == "after"


def answer_check() -> str:
    """The Python the deploy runs in the container to wait for every assistant."""
    return re.search(r"<<'PY'\n(.*?)\nPY\n", script(), re.S).group(1) + "\n"


@pytest.mark.contract("DEP-5")
def test_the_deploy_fails_while_an_assistant_does_not_answer(vm):
    ghost = "/opt/data/profiles/frank-ghost-admin"
    vm.s.sh(f"mkdir -p {ghost} && printf 'API_SERVER_PORT=28999\\nAPI_SERVER_KEY=x\\n' > {ghost}/.env")
    try:
        done = subprocess.run(["docker", "exec", "-i", vm.s.name, "/opt/hermes/.venv/bin/python", "-", "10"],
                              input=answer_check(), capture_output=True, text=True, timeout=60)
    finally:
        vm.s.sh(f"rm -r {ghost}")
    assert done.returncode != 0
    assert "not answering: frank-ghost-admin" in done.stdout
    assert "API_SERVER_KEY" not in done.stdout + done.stderr


@pytest.mark.contract("DEP-6", "RB-1")
def test_the_backup_the_deploy_made_restores_the_old_version(vm):
    archives = sorted(vm.backups.glob("*-old.tgz"))
    assert len(archives) == 1
    assert archives[0].stat().st_mode & 0o077 == 0
    docker("stop", vm.s.name)
    docker("rm", vm.s.name)
    vm.s.extra_volumes.append(vm.s.volume)
    vm.s.volume = vm.s.name + "-restored"
    vm.unpack(archives[0], vm.s.volume)
    vm.s.start(f"{vm.repo}:old")
    assert vm.s.chat_when_ready("camp-a", "admin", "SAY:rolled back").text == "rolled back"
    assert "before the deploy" in str(vm.s.sql("frank-camp-a-admin", "select content from messages"))


@pytest.mark.contract("DEP-7")
def test_the_setting_brings_the_shared_gateway_back_and_is_carried_over(vm):
    """Runs last in this module: it leaves the stack on the new image."""
    vm.s.env["FRANK_SHARED_GATEWAY"] = "true"
    vm.s.recreate(f"{vm.repo}:old")
    done = vm.deploy("new")
    assert done.returncode == 0, done.stderr[-3000:]
    assert vm.command() == ["gateway", "run"] and "FRANK_SHARED_GATEWAY=true" in vm.env()
    wait_for(lambda: "default" in vm.s.gateway_processes(), 60, "the shared gateway")
    for secret in (SECRET, vm.s.environment()["FRANK_MODEL_API_KEY"]):
        assert secret not in done.stdout + done.stderr
