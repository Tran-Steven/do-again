from __future__ import annotations

import os
from pathlib import Path
import plistlib
import subprocess
import sys
import time
from xml.parsers.expat import ExpatError

from ..core.control import read_journal, read_record_bytes
from ..platforms import launchd_state, macos_service_definition_path as service_definition_path
from .runtime import ensure_packaged_runtime
from ..core.schema import OperatorError, atomic_json, utc_now
from .isolated_enrollment import (
    _private_layout, enrolled_config, require_enrollment_binding, run_enrolled_isolated,
)


def _service_layout(source_repo: Path, *, activating: bool = False) -> tuple[dict, dict, str, Path]:
    layout, config = enrolled_config(source_repo) if activating else (_private_layout(source_repo), {})
    if sys.platform != "darwin" or not hasattr(os, "getuid"):
        raise OperatorError("isolated background installation currently requires macOS")
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        raise OperatorError("isolated background service must not run as root")
    label = "io.github.tran-steven.do-again.isolated." + layout["key"]
    return layout, config, label, service_definition_path(label)


def _launchctl(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(
            ["launchctl", *args], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OperatorError("macOS user launchctl is unavailable") from exc
    if check and proc.returncode:
        raise OperatorError("isolated launchd action failed: " + (proc.stderr or proc.stdout).strip()[:300])
    return proc


def _domain() -> str:
    return "gui/" + str(os.getuid())


def _probe(label: str) -> tuple[bool, bool | None, int | None]:
    try:
        return launchd_state(label, _launchctl("print", _domain() + "/" + label, check=False))
    except ValueError as exc:
        raise OperatorError(str(exc)) from exc


def _runtime_dir(layout: dict) -> Path:
    return layout["root"] / "runtime"


def _runtime_status(layout: dict) -> dict:
    path = layout["root"] / "run-status.json"
    if not path.exists() and not path.is_symlink():
        return {"state": "not_started"}
    return read_journal(path, "isolated runtime status")


def _verified_plist(path: Path, label: str) -> dict | None:
    if path.is_symlink() or path.parent.is_symlink():
        raise OperatorError("isolated launchd configuration is unsafe")
    if not path.exists():
        return None
    if not path.is_file() or path.stat().st_nlink != 1:
        raise OperatorError("isolated launchd configuration is unsafe")
    try:
        value = plistlib.loads(read_record_bytes(path))
    except (OSError, ValueError, plistlib.InvalidFileException, ExpatError) as exc:
        raise OperatorError("isolated launchd configuration is unreadable") from exc
    if not isinstance(value, dict) or value.get("Label") != label:
        raise OperatorError("existing launchd service is not owned by this isolated project")
    return value


def _expected_plist(layout: dict, label: str, python: str) -> dict:
    root = layout["root"]
    return {
        "Label": label,
        "ProgramArguments": [
            python, "-m", "do_again.cli", "isolated-service-run",
            "--source", str(layout["source_repo"]),
        ],
        "WorkingDirectory": str(root),
        "EnvironmentVariables": {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "PYTHONPATH": str(_runtime_dir(layout)),
            "PYTHONSAFEPATH": "1",
            "PYTHONNOUSERSITE": "1",
            "DO_AGAIN_HOME": str(root.parent.parent),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUNBUFFERED": "1",
        },
        "ProcessType": "Background",
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 10,
        "StandardOutPath": str(root / "logs" / "isolated.out.log"),
        "StandardErrorPath": str(root / "logs" / "isolated.err.log"),
    }


def _prepare_launch(source_repo: Path, *, install: bool):
    layout, config, label, plist = _service_layout(source_repo, activating=True)
    require_enrollment_binding(layout, config)
    python = str(Path(sys.executable).resolve())
    if not Path(python).is_file():
        raise OperatorError("isolated service Python executable is unavailable")
    expected = _expected_plist(layout, label, python)
    existing = _verified_plist(plist, label)
    if existing is None and not install:
        raise OperatorError("isolated service not installed; enroll and install first")
    if existing is not None and existing != expected:
        raise OperatorError("installed isolated service no longer matches its approved definition")
    ensure_packaged_runtime(_runtime_dir(layout), install=install)
    logs = layout["root"] / "logs"
    if logs.is_symlink():
        raise OperatorError("isolated service logs directory cannot be an alias")
    if install:
        logs.mkdir(mode=0o700, parents=True, exist_ok=True)
    if existing is None:
        plist.parent.mkdir(parents=True, exist_ok=True)
        with plist.open("xb") as stream:
            stream.write(plistlib.dumps(expected, sort_keys=True))
        os.chmod(plist, 0o644)
    def guard() -> None:
        current = _service_layout(source_repo, activating=True)
        if current != (layout, config, label, plist) or _verified_plist(plist, label) != expected:
            raise OperatorError("isolated launch authorization changed during preparation")
        require_enrollment_binding(layout, config)

    return label, plist, guard


def _activate(source_repo: Path, *, install: bool) -> dict:
    label, plist, guard = _prepare_launch(source_repo, install=install)
    loaded, running, _ = _probe(label)
    if running is None:
        raise OperatorError("isolated service activity is unknown, refusing activation")
    if not loaded or not install and not running:
        guard()
        if loaded:
            _launchctl("kickstart", _domain() + "/" + label)
        else:
            _launchctl("bootstrap", _domain(), str(plist))
    status = isolated_service_status(source_repo)
    if not status["launchd_loaded"]:
        raise OperatorError("isolated service registration was not confirmed")
    return status


def install_isolated_service(source_repo: Path) -> dict:
    return _activate(source_repo, install=True)


def start_isolated_service(source_repo: Path) -> dict:
    return _activate(source_repo, install=False)


def stop_isolated_service(source_repo: Path) -> dict:
    _, _, label, _ = _service_layout(source_repo)
    if _probe(label)[0]:
        _launchctl("bootout", _domain() + "/" + label)
    status = isolated_service_status(source_repo)
    if status["launchd_loaded"] or status["process_running"] is not False:
        raise OperatorError("isolated service stop was not confirmed")
    return status


def isolated_service_status(source_repo: Path) -> dict:
    layout, _, label, plist = _service_layout(source_repo)
    loaded, running, pid = _probe(label)
    return {
        "state": "installed" if _verified_plist(plist, label) is not None else "not_installed",
        "label": label,
        "installed": plist.exists(),
        "launchd_loaded": loaded,
        "process_running": running,
        "pid": pid,
        "source_repo": str(layout["source_repo"]),
        "run": _runtime_status(layout),
    }


def serve_isolated_enrollment(source_repo: Path, *, poll_seconds: int = 30,
                              max_rechecks: int = 60) -> dict:
    if not 0 <= poll_seconds <= 300 or not 0 <= max_rechecks <= 60:
        raise OperatorError("isolated receipt poll policy is invalid")
    try:
        layout, config = enrolled_config(source_repo)
    except Exception as exc:
        layout = _private_layout(source_repo)
        status = layout["root"] / "run-status.json"
        blocked = {
            "schema_version": 1,
            "state": "blocked",
            "source_repo": str(layout["source_repo"]),
            "error": type(exc).__name__ + ": " + str(exc)[:500],
            "completed_at_utc": utc_now().isoformat(),
        }
        atomic_json(status, blocked)
        return blocked
    status = layout["root"] / "run-status.json"
    initial = {
        "schema_version": 1,
        "state": "running",
        "source_repo": str(layout["source_repo"]),
        "pid": os.getpid(),
        "started_at_utc": utc_now().isoformat(),
    }
    atomic_json(status, initial)
    try:
        result = run_enrolled_isolated(source_repo)
        rechecks = 0
        while result["state"] == "awaiting_receipt" and rechecks < max_rechecks:
            atomic_json(status, {
                **initial,
                "state": "awaiting_receipt",
                "request_id": result.get("request_id"),
                "completed_cycles": result.get("completed_cycles", 0),
                "rechecks": rechecks,
                "updated_at_utc": utc_now().isoformat(),
            })
            time.sleep(poll_seconds)
            rechecks += 1
            result = run_enrolled_isolated(source_repo)
        latest = {
            **initial,
            "state": result["state"],
            "completed_cycles": result.get("completed_cycles", 0),
            "request_id": result.get("request_id"),
            "rechecks": rechecks,
            "completed_at_utc": utc_now().isoformat(),
        }
    except Exception as exc:
        latest = {
            **initial,
            "state": "blocked",
            "error": type(exc).__name__ + ": " + str(exc)[:500],
            "completed_at_utc": utc_now().isoformat(),
        }
    atomic_json(status, latest)
    return latest
