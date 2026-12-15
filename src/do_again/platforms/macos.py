from __future__ import annotations

from pathlib import Path
import re
from subprocess import CompletedProcess


def service_definition_path(label: str) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"


def launchd_state(label: str, probe: CompletedProcess) -> tuple[bool, bool | None, int | None]:
    """Return registration, positive process state when known, and observed PID."""
    if probe.returncode:
        output = (probe.stderr or probe.stdout).lower()
        if not re.search(rf'could not find service\s+"{re.escape(label.lower())}"', output):
            raise ValueError("launchd could not verify the project service")
        return False, False, None
    owners = re.findall(r"(?m)^[ \t]*pid[ \t]*=[ \t]*([1-9]\d{0,9})[ \t]*$", probe.stdout)
    pid = int(owners[0]) if len(owners) == 1 else None
    state = re.search(r"(?m)^[ \t]*state[ \t]*=[ \t]*([^\n]+)$", probe.stdout)
    phase = state[1].strip().lower() if state else ""
    if phase == "running" and pid:
        return True, True, pid
    idle = phase in ("waiting", "exited", "not running") and not owners
    return True, False if idle else None, pid
