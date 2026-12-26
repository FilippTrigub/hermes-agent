"""Re-check every frank profile's tool lists while frank-control runs (SEC-5).

The container-start check (``profile_policy.main``), provisioning and refresh verify a profile's tool
lists at those moments only. Between them a gateway can come back on lists nobody checked: s6
restarts a crashed gateway without a check, a file changes on disk, frank-control itself restarts.
This loop closes that window to one round.

A round, in a worker thread (gateway stops and starts are child processes, and the event loop
serves every campaign's chat):

* **failing lists** (any error during the check counts): the gateway is stopped first, through s6,
  which needs no disk, and only if it is up; then ``desired_state: stopped`` and the park marker
  are written, if they are not on disk already and the disk allows. One profile's error never skips
  the others.
* **blocked, lists now pass**: checked again right before the start, then unblocked and started; at
  most one profile per round. A profile whose lists fail is never started.
* **nothing changed**: no child process and no write. A still-failing profile that is already
  stopped is probed with a TCP connect to its own port, not with ``s6-svstat``.

``check_profile`` is the one per-profile check; ``app._verify_or_block`` (provisioning and refresh)
uses it too. ``profile_lock`` keeps the loop and a provision or refresh of the same profile apart;
there is no lock across profiles.

``/health`` reports ``blocked`` and ``checked_age_s`` from this module's memory: counts only, no
names, because the endpoint is public.
"""
from __future__ import annotations

import logging
import os
import threading
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from frank_control import profile_policy

logger = logging.getLogger("frank_control")

DEFAULT_RECHECK_INTERVAL_S = 60.0
_INTERVAL_ENV = "FRANK_RECHECK_INTERVAL_S"


def recheck_interval_s() -> float:
    """Seconds between rounds: ``FRANK_RECHECK_INTERVAL_S`` when it is a positive number, else 60."""
    raw = os.environ.get(_INTERVAL_ENV, "").strip()
    try:
        value = float(raw) if raw else DEFAULT_RECHECK_INTERVAL_S
    except ValueError:
        value = 0.0
    if value > 0:
        return value
    logger.warning("%s=%r is not a positive number of seconds; using %.0f", _INTERVAL_ENV, raw,
                   DEFAULT_RECHECK_INTERVAL_S)
    return DEFAULT_RECHECK_INTERVAL_S


_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()  # guards the dict only, never held while a profile is checked


def profile_lock(name: str) -> threading.Lock:
    """The one lock for this profile name: held by the loop while it checks or recovers the profile,
    and by provisioning while it creates or refreshes it."""
    with _locks_guard:
        return _locks.setdefault(name, threading.Lock())


@dataclass(frozen=True)
class Gateway:
    """How to see and drive one profile's gateway. ``is_up`` and ``stop``/``start`` may spawn a
    process; ``is_listening`` must not (it is the steady-state probe)."""
    is_up: Callable[[str], bool]
    is_listening: Callable[[Path], bool]
    stop: Callable[[str], bool]
    start: Callable[[str], None]


@dataclass(frozen=True)
class Check:
    """One profile's check. ``stopped``: None when no stop was needed, else whether it worked.
    ``block_error``: why the block files could not be written, empty when they were (or already were)."""
    name: str
    passed: bool
    reason: str = ""
    stopped: Optional[bool] = None
    block_error: str = ""


def check_profile(
    profile_dir: Path,
    *,
    stop_if: Callable[[], bool],
    stop: Callable[[str], bool],
    held: Callable[[], AbstractContextManager] = nullcontext,
) -> Check:
    """Verify the profile's tool lists; when they fail, stop its gateway (if ``stop_if()``) and then
    block it. The caller holds ``profile_lock``. ``held`` wraps the stop, for held-time accounting."""
    name = profile_dir.name
    try:
        profile_policy.verify_tool_lists(profile_dir)
    except Exception as exc:  # health: allow BLE001 -- any error in the check is a failing check (SEC-5)
        reason = str(exc) or type(exc).__name__
    else:
        return Check(name=name, passed=True)

    stopped: Optional[bool] = None
    try:
        if stop_if():
            with held():
                stopped = bool(stop(name))
    except Exception:  # health: allow BLE001 -- a failed stop is reported; the block below must still run
        stopped = False
    block_error = ""
    try:
        if not profile_policy.is_fully_blocked(profile_dir):
            profile_policy.block_profile(profile_dir, reason)
    except Exception as exc:  # health: allow BLE001 -- reported in the result; the stop already ran
        block_error = str(exc) or type(exc).__name__
    return Check(name=name, passed=False, reason=reason, stopped=stopped, block_error=block_error)


def _log_failure(check: Check) -> None:
    gateway = {None: "its gateway was not running", True: "its gateway was stopped",
               False: "its gateway could not be stopped and may still serve"}[check.stopped]
    block = f"; it could not be parked ({check.block_error})" if check.block_error else ""
    logger.error("profile %s: tool lists not valid, %s%s: %s", check.name, gateway, block, check.reason)


class Reconciler:
    """The loop's state between rounds. ``run_round`` blocks (run it in a worker thread); ``health``
    only reads memory."""

    def __init__(self, profiles_root: Callable[[], Path], gateway: Gateway, *, clock: Callable[[], float]):
        self._profiles_root = profiles_root
        self._gateway = gateway
        self._clock = clock
        self._started_at = clock()
        self._completed_at: Optional[float] = None
        self._failing: frozenset[str] = frozenset()
        self._blocked: frozenset[str] = frozenset()
        self._last_recovered = ""

    def health(self) -> dict:
        since = self._completed_at if self._completed_at is not None else self._started_at
        return {"ok": True, "blocked": len(self._blocked), "checked_age_s": round(self._clock() - since, 1)}

    def run_round(self) -> None:
        failing: set[str] = set()
        waiting: dict[str, Path] = {}
        for profile_dir in profile_policy.frank_profile_dirs(self._profiles_root()):
            name = profile_dir.name
            try:
                with profile_lock(name):
                    if not self._check(profile_dir):
                        failing.add(name)
                    elif name in self._blocked or profile_policy.is_blocked(profile_dir):
                        # In memory too: a gateway stopped on a read-only folder has no block on disk.
                        waiting[name] = profile_dir
            except Exception:  # one profile's error never skips the others
                logger.exception("profile %s: re-check failed", name)
                failing.add(name)
        recovered, failed_again = self._recover_one(waiting)
        self._failing = frozenset(failing | failed_again)
        self._blocked = frozenset(self._failing | (set(waiting) - recovered))
        self._completed_at = self._clock()

    def _check(self, profile_dir: Path) -> bool:
        name = profile_dir.name
        newly_failing = name not in self._failing
        # Newly failing: ask s6 (a change, so a process is fine). Already failing and stopped: a TCP
        # connect to its port tells whether something brought it back, without a process.
        probe = (lambda: self._gateway.is_up(name)) if newly_failing else (
            lambda: self._gateway.is_listening(profile_dir))
        check = check_profile(profile_dir, stop_if=probe, stop=self._gateway.stop)
        if not check.passed and (newly_failing or check.stopped is not None):
            _log_failure(check)
        return check.passed

    def _recover_one(self, waiting: dict[str, Path]) -> tuple[set[str], set[str]]:
        """Start at most one blocked profile whose lists pass, the next after the last one tried.
        Returns (names no longer blocked, names whose lists failed the check right before the start)."""
        if not waiting:
            return set(), set()
        names = sorted(waiting)
        name = next((n for n in names if n > self._last_recovered), names[0])
        self._last_recovered = name
        profile_dir = waiting[name]
        try:
            with profile_lock(name):
                check = check_profile(profile_dir, stop_if=lambda: self._gateway.is_up(name),
                                      stop=self._gateway.stop)
                if not check.passed:  # changed again since the round's check: never started
                    _log_failure(check)
                    return set(), {name}
                try:
                    result = profile_policy.unblock_profile(profile_dir)
                except Exception as exc:  # refused or failed: nothing was changed, so it stays parked
                    logger.error("profile %s: tool lists valid but it could not be unparked, it stays parked: %s",
                                 name, exc)
                    return set(), set()
                (logger.error if result.error else logger.info)("profile %s: %s", name, result.describe())
                if not result.running:
                    return set(), set()
                try:
                    self._gateway.start(name)
                except Exception:  # stays blocked in memory, so a later round tries again
                    logger.exception("profile %s: its gateway could not be started, will retry", name)
                    return set(), set()
                return (set() if profile_policy.is_blocked(profile_dir) else {name}), set()
        except Exception:  # one profile's error never stops the loop
            logger.exception("profile %s: recovery failed", name)
            return set(), set()
