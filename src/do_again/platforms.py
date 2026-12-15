from __future__ import annotations

import os
import platform
import re
from dataclasses import dataclass
from pathlib import Path
from subprocess import CompletedProcess


@dataclass(frozen=True)
class PlatformInfo:
    name: str
    service_manager: str
    supported: bool


def detect_platform() -> PlatformInfo:
    name = platform.system().lower()
    if name == "darwin":
        return PlatformInfo(name="macos", service_manager="launchd", supported=True)
    if name == "linux":
        return PlatformInfo(name="linux", service_manager="systemd", supported=True)
    if name == "windows":
        return PlatformInfo(name="windows", service_manager="task-scheduler", supported=True)
    return PlatformInfo(name=name or "unknown", service_manager="unknown", supported=False)


def linux_service_definition_path(name: str) -> Path:
    return Path.home() / ".config" / "systemd" / "user" / f"{name}.service"


def macos_service_definition_path(label: str) -> Path:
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


def _windows_pid_alive(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.OpenProcess(0x00100000, False, pid)
    if not handle:
        return ctypes.get_last_error() == 5
    try:
        return kernel.WaitForSingleObject(handle, 0) == 0x00000102
    finally:
        kernel.CloseHandle(handle)


def pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        return _windows_pid_alive(pid)
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except (OSError, ValueError):
        return False
    return True
