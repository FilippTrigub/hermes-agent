"""How many campaigns this host accepts, how many it holds, and its available memory.

``FRANK_MAX_CAMPAIGNS`` is the cap. A missing or invalid value means ``DEFAULT_MAX_CAMPAIGNS``; only
an explicit ``0`` turns the cap off. A campaign uses one slot: its admin profile folder.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Optional

from fastapi import HTTPException

from frank_control import profile_policy

logger = logging.getLogger("frank_control")

DEFAULT_MAX_CAMPAIGNS = 7
_CAP_ENV = "FRANK_MAX_CAMPAIGNS"


def read_cap() -> Optional[int]:
    """The cap, or None when it is turned off. Read per call, like the service's other settings."""
    raw = os.environ.get(_CAP_ENV, "").strip()
    if raw.isascii() and raw.isdigit():
        return int(raw) or None
    if raw:
        logger.warning("%s=%r is not a whole number; using %d", _CAP_ENV, raw, DEFAULT_MAX_CAMPAIGNS)
    return DEFAULT_MAX_CAMPAIGNS


def count_campaigns(profiles_root: Path) -> int:
    """Used slots: campaigns with an admin profile. One directory listing, no file is read."""
    return sum(d.name.endswith("-admin") for d in profile_policy.frank_profile_dirs(profiles_root))


def refuse_when_full(slug: str, profiles_root: Path) -> None:
    """Raise the 503 that tells the caller this host holds its cap. For a campaign with no profile yet."""
    cap = read_cap()
    used = count_campaigns(profiles_root)
    if cap is not None and used >= cap:
        logger.warning("frank provision refused: campaign=%s reason=capacity cap=%d used=%d", slug, cap, used)
        raise HTTPException(status_code=503, detail={"reason": "capacity", "cap": cap, "used": used})


def mem_available_bytes(meminfo: Path = Path("/proc/meminfo")) -> int:
    """The kernel's ``MemAvailable``. Inside a container this is the host's figure."""
    for line in meminfo.read_text(encoding="ascii").splitlines():
        key, _, value = line.partition(":")
        if key == "MemAvailable":
            return int(value.split()[0]) * 1024  # the kernel's "kB" is KiB
    raise ValueError(f"no MemAvailable in {meminfo}")
