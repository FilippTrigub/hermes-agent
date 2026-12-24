"""Contract suite for the Frank deployment. See docs/frank-contracts.md for what each ID means.

    FRANK_IMAGE=<image> python -m pytest tests/frank_contracts --confcutdir=tests/frank_contracts
    FRANK_OLD_IMAGE=<production image, built from frank-quincy-integration> adds the upgrade,
    rollback and deploy contracts.

Needs docker, pytest and nothing from Hermes itself. No network call leaves the private docker
network except what Hermes does on its own; the model and the MCP server are stubs.
"""
import signal
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from harness import Stack, image_from_env  # noqa: E402

collect_ignore = ["harness.py", "stub_server.py"]


def pytest_collection_modifyitems(config, items):
    for item in items:
        if item.get_closest_marker("upgrade"):
            need = ("FRANK_IMAGE", "FRANK_OLD_IMAGE")
        else:
            need = ("FRANK_IMAGE",)
        missing = [v for v in need if not image_from_env(v)]
        if missing:
            item.add_marker(pytest.mark.skip(reason=f"set {' and '.join(missing)}"))


def pytest_configure(config):
    # A terminated run must still reach the fixtures' teardown, or its containers stay behind.
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    config.addinivalue_line("markers", "contract(*ids): contract IDs from docs/frank-contracts.md")
    config.addinivalue_line("markers", "upgrade: needs both the old and the new image")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    marker = item.get_closest_marker("contract")
    report.contract_ids = list(marker.args) if marker else []


def pytest_terminal_summary(terminalreporter):
    rows = {}
    for status in ("passed", "skipped", "failed", "error"):
        for report in terminalreporter.stats.get(status, []):
            for cid in getattr(report, "contract_ids", []):
                if status in ("failed", "error") or cid not in rows:
                    rows[cid] = status.upper()
    if rows:
        terminalreporter.section("contracts")
        for cid in sorted(rows):
            terminalreporter.write_line(f"{cid:8} {rows[cid]}")


@pytest.fixture(scope="session")
def stack():
    """Two provisioned campaigns on one container; tests must not break it for each other."""
    s = Stack(image_from_env("FRANK_IMAGE"))
    try:
        s.up()
        for slug in ("camp-a", "camp-b"):
            s.provision(slug)
        for slug in ("camp-a", "camp-b"):
            for role in ("admin", "volunteer"):
                s.chat_when_ready(slug, role)
        yield s
    finally:
        s.down()


@pytest.fixture
def fresh_stack():
    """A container a test may restart, kill or reconfigure."""
    s = Stack(image_from_env("FRANK_IMAGE"))
    try:
        s.up()
        yield s
    finally:
        s.down()
