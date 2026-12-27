"""The build step of deploy-frank.yml names the pushed image by its digest, and every action is pinned.

Runs the step with stand-ins for `az` and `docker`.
"""
import os
import re
import subprocess
from pathlib import Path

WORKFLOW = (Path(__file__).parents[2] / ".github/workflows/deploy-frank.yml").read_text()
COMMIT, DIGEST = "c" * 40, "sha256:" + "d" * 64
DOCKER = '''#!/bin/bash
echo "$*" >> "$STATE/calls"
case "$*" in
  "buildx imagetools inspect"*) [ -e "$STATE/built" ] ;;
  *--metadata-file*) while [ "$1" != --metadata-file ]; do shift; done; echo "$METADATA" > "$2" ;;
esac
'''


def _build(tmp_path, metadata):
    step = WORKFLOW[WORKFLOW.index("- name: Build and push image"):]
    body = re.search(r"\n {8}run: \|\n((?: {10}.*\n|\n)+)", step + "\n").group(1)
    script = re.sub(r"(?m)^ {10}", "", body)
    assert "${{" not in script
    (tmp_path / "bin").mkdir()
    for name, content in {"docker": DOCKER, "az": "#!/bin/sh\n"}.items():
        (tmp_path / "bin" / name).write_text(content)
        (tmp_path / "bin" / name).chmod(0o755)
    done = subprocess.run(
        ["bash", "-e", "-c", script], capture_output=True, text=True, cwd=tmp_path, check=False,
        env={"PATH": f"{tmp_path}/bin:{os.environ['PATH']}", "STATE": str(tmp_path), "METADATA": metadata,
             "RUNNER_TEMP": str(tmp_path), "GITHUB_SHA": COMMIT, "IMAGE": "registry.example/quincy-hermes"})
    return done, (tmp_path / "calls").read_text()


def test_the_run_names_the_digest_of_the_image_it_pushed(tmp_path):
    done, calls = _build(tmp_path, f'{{"containerimage.digest": "{DIGEST}"}}')
    assert done.returncode == 0, done.stderr
    assert f"--push --metadata-file {tmp_path}/image.json -t registry.example/quincy-hermes:{COMMIT} ." in calls
    assert f"::notice title=Image digest::registry.example/quincy-hermes:{COMMIT}@{DIGEST}\n" in done.stdout


def test_a_build_without_a_valid_digest_fails(tmp_path):
    done, _ = _build(tmp_path, '{"containerimage.digest": "latest"}')
    assert done.returncode != 0 and "::notice" not in done.stdout


def test_every_action_is_pinned_to_a_commit():
    uses = re.findall(r"uses: (.*)", WORKFLOW)
    assert uses
    for action in uses:
        assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40} # v\d+\.\d+\.\d+", action), action


def test_a_commit_that_is_built_already_is_neither_pushed_again_nor_named(tmp_path):
    (tmp_path / "built").touch()
    done, calls = _build(tmp_path, "{}")
    assert done.returncode == 0, done.stderr
    assert "--push" not in calls and "::notice" not in done.stdout
