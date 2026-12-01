"""Terminate processes a test left running under its own temporary directory.

Service-script tests start detached supervisors whose own ``stop`` deliberately
refuses in many of the states they construct. Without this, every run leaked
long-lived ``ase-console-service.sh supervise`` processes on the developer's
machine. Only processes whose command line names this test's private tmp_path
are touched; the real ASE service never runs from a pytest temporary directory.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import time
from pathlib import Path

# Captured at import: tests may replace subprocess.run with a fake.
_RUN = subprocess.run
_KILL = os.kill


def processes_under(root: Path) -> tuple[int, ...]:
    marker = str(root.resolve())
    aliases = {marker, str(root)}
    if marker.startswith("/private/"):
        aliases.add(marker.removeprefix("/private"))
    listing = _RUN(
        ("ps", "-axo", "pid=,command="), capture_output=True, text=True, check=False
    ).stdout
    found = []
    for line in listing.splitlines():
        pid_text, _, command = line.strip().partition(" ")
        if (
            pid_text.isdigit()
            and int(pid_text) != os.getpid()
            and any(alias + os.sep in command or command.endswith(alias) for alias in aliases)
        ):
            found.append(int(pid_text))
    return tuple(found)


def reap_processes_under(root: Path, *, grace_seconds: float = 3.0) -> tuple[int, ...]:
    """SIGTERM, then SIGKILL after a grace period; returns the pids that were found."""
    found = processes_under(root)
    for pid in found:
        with contextlib.suppress(ProcessLookupError):
            _KILL(pid, signal.SIGTERM)
    deadline = time.monotonic() + grace_seconds
    remaining = found
    while remaining and time.monotonic() < deadline:
        time.sleep(0.1)
        remaining = tuple(pid for pid in remaining if _alive(pid))
    for pid in remaining:
        with contextlib.suppress(ProcessLookupError):
            _KILL(pid, signal.SIGKILL)
    return found


def _alive(pid: int) -> bool:
    try:
        _KILL(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
