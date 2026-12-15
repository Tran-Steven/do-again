from __future__ import annotations

import hashlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from importlib import resources
from pathlib import Path
from typing import Any, Callable, NoReturn
from xml.etree import ElementTree
from xml.parsers.expat import ExpatError

from ..core.control import (
    clean_control_head, control_stat, file_stamp, git_environment, origin_address, project_settings,
    read_journal, read_record_bytes, verified_control_address,
)
from ..core.schema import OperatorError
from ..supervisor.admission import reject_legacy_runtime
from ..platforms import (
    detect_platform, launchd_state, linux_service_definition_path, macos_service_definition_path,
    pid_alive,
)


class ServiceError(RuntimeError):
    pass


@dataclass(frozen=True)
class RuntimeLayout:
    repo: Path
    branch: str
    remote: str
    policy_source: Path | None
    browser_enabled: bool
    key: str
    label: str
    root: Path
    control_worktree: Path
    state_dir: Path
    policy_path: Path
    runtime_source: Path
    metadata_path: Path
    stdout_log: Path
    stderr_log: Path
    embedded_chat: bool = False


def _run(
    argv: list[str],
    *,
    cwd: Path | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    transport = argv[:2] == ["git", "-C"] and len(argv) > 3 and argv[3] in {"ls-remote", "fetch", "push"}
    manager = Path(argv[0]).stem.lower() in {"launchctl", "systemctl", "schtasks", "powershell"}
    try:
        options = {"env": git_environment()} if argv[0] == "git" else {}
        if transport:
            options["timeout"] = 90
        if manager:
            options["timeout"] = 15
        proc = subprocess.run(argv, cwd=cwd, text=True, capture_output=True, **options)
    except subprocess.TimeoutExpired as exc:
        if manager:
            raise ServiceError("service manager timed out, confirm the project state before retrying") from exc
        raise ServiceError("control transport timed out, inspect the remote before continuing") from exc
    except OSError as exc:
        if check:
            raise ServiceError(f"{argv[0]} is unavailable: {exc}") from exc
        return subprocess.CompletedProcess(argv, 127, "", str(exc))
    if check and proc.returncode != 0:
        if transport:
            raise ServiceError(f"control {argv[3]} failed, inspect the remote before continuing")
        if manager:
            raise ServiceError(f"{Path(argv[0]).name} failed ({proc.returncode}), verify project service state")
        detail = (proc.stderr or proc.stdout).strip()
        raise ServiceError(f"{' '.join(argv)} failed ({proc.returncode}): {detail}")
    return proc


def find_repo(path: str | Path = ".") -> Path:
    candidate = Path(path).expanduser().resolve()
    proc = _run(["git", "-C", str(candidate), "rev-parse", "--show-toplevel"], check=False)
    if proc.returncode != 0:
        raise ServiceError(f"not inside a Git repository: {candidate}")
    return Path(proc.stdout.strip()).resolve()


def _config_branch(repo: Path, branch: str) -> str:
    check = _run(["git", "check-ref-format", "--branch", branch], check=False)
    if check.returncode != 0:
        raise ServiceError("invalid control branch")
    current = _run(["git", "-C", str(repo), "branch", "--show-current"], check=False)
    if current.returncode == 0 and current.stdout.strip() == branch:
        raise ServiceError("control branch must be dedicated and cannot be the checked-out branch")
    return branch


def _config_policy_source(repo: Path, section: dict) -> Path | None:
    raw = section.get("policy")
    if raw is None or not str(raw).strip():
        return None
    candidate = Path(str(raw)).expanduser()
    if not candidate.is_absolute():
        candidate = repo / candidate
    source = candidate.resolve()
    try:
        source.relative_to(repo.resolve())
    except ValueError as exc:
        raise ServiceError("configured policy must be inside the repository") from exc
    if not source.is_file():
        raise ServiceError(f"configured policy does not exist: {source}")
    return source


def require_ordinary_project(repo: Path) -> None:
    if project_settings(repo).get("embedded_chat") is True:
        raise OperatorError("ordinary project setup and automation are disabled for embedded Chat")


def runtime_layout(repo: Path) -> RuntimeLayout:
    repo = repo.resolve()
    try:
        section = project_settings(repo)
    except OperatorError as exc:
        raise ServiceError(str(exc)) from exc
    branch = _config_branch(repo, section["control_branch"])
    remote = section["remote"]
    policy_source = _config_policy_source(repo, section)
    return _service_identity(repo, branch=branch, remote=remote, policy_source=policy_source,
                             browser_enabled=section["browser"], embedded_chat=section.get("embedded_chat") is True)


def _service_identity(repo: Path, *, branch: str = "", remote: str = "", policy_source: Path | None = None,
                      browser_enabled: bool = False, embedded_chat: bool = False) -> RuntimeLayout:
    """A missing or invalid mutable policy cannot prevent an operator stop."""
    repo = repo.resolve()
    key = hashlib.sha256(str(repo).encode("utf-8")).hexdigest()[:12]
    label = f"io.github.tran-steven.do-again.{key}"
    home = Path(os.environ.get("DO_AGAIN_HOME", str(Path.home() / ".do_again"))).expanduser().resolve()
    root = home / "projects" / key
    return RuntimeLayout(
        repo=repo,
        branch=branch,
        remote=remote,
        policy_source=policy_source,
        browser_enabled=browser_enabled,
        embedded_chat=embedded_chat,
        key=key,
        label=label,
        root=root,
        control_worktree=root / "control",
        state_dir=root / "state",
        policy_path=root / "policy.json",
        runtime_source=root / "runtime",
        metadata_path=root / "runtime.json",
        stdout_log=root / "logs" / "agent.out.log",
        stderr_log=root / "logs" / "agent.err.log",
    )


def read_browser_lease(
    root: Path, key: str, repo: Path | None, probe: Callable[[int], bool],
) -> tuple[dict | None, int | None]:
    """Observe the dedicated lease or its older project record without repairing either."""
    if not re.fullmatch(r"[0-9a-f]{12}", key):
        raise OperatorError("invalid browser lease key")
    dedicated = root / "leases" / (key + ".json")
    for folder in ("leases", "projects"):
        path = root / folder / (key + ".json")
        info = control_stat(root, path)
        if info is None:
            continue
        if info.st_nlink != 1:
            raise OperatorError("indirect browser lease")
        row = read_journal(path, "project browser lease")
        active, pid, name = row.get("active"), row.get("daemon_pid"), row.get("repo")
        if (row.get("key", key) != key or "repo" in row and (
                not isinstance(name, str) or not Path(name).is_absolute() or re.search(r"[\x00\ud800-\udfff]", name)
                or hashlib.sha256(name.encode()).hexdigest()[:12] != key
                or repo is not None and name != str(repo))):
            raise OperatorError("browser lease belongs to another project")
        registered = folder == "projects" and "active" not in row and "daemon_pid" not in row and name
        owner = None
        if active is True and name and type(pid) is int and 0 < pid < 2**31:
            alive = probe(pid)
            if type(alive) is not bool:
                raise OperatorError("unknown browser owner liveness")
            if alive:
                owner = pid
        elif not registered and not (active is False and pid is None):
            raise OperatorError("unverified browser lease owner")
        after = control_stat(root, path)
        if (after is None or file_stamp(after) != file_stamp(info)
                or path != dedicated and control_stat(root, dedicated) is not None):
            raise OperatorError("browser lease changed during observation")
        return row, owner
    return None, None


def browser_lease_pid(layout: RuntimeLayout) -> int | None:
    return read_browser_lease(layout.root.parents[1] / "browser", layout.key, layout.repo, pid_alive)[1]


def _default_policy() -> dict[str, Any]:
    text = resources.files("do_again").joinpath("default_policy.json").read_text(encoding="utf-8")
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ServiceError("bundled default policy is invalid")
    return value


def _branch_creation_args(remote: str, ref: str, head: str) -> list[str]:
    return ["push", "--no-follow-tags", "--recurse-submodules=no", f"--force-with-lease={ref}:",
            "--", remote, f"{head}^{{commit}}:{ref}"]


def _control_address(layout: RuntimeLayout) -> str:
    try:
        return origin_address(layout.repo, layout.remote)
    except OperatorError as exc:
        raise ServiceError(str(exc)) from exc


def _ensure_remote_control_branch(layout: RuntimeLayout, *, create: bool = True,
                                  address: str | None = None) -> str:
    if layout.embedded_chat:
        raise ServiceError("embedded Chat has no ordinary control branch")
    git = ["git", "-C", str(layout.repo)]
    address = address or _control_address(layout)
    ref = f"refs/heads/{layout.branch}"
    source = _run([*git, "rev-parse", "--verify", "HEAD^{commit}"], check=False) if create else None
    remote = _run([*git, "ls-remote", "--heads", layout.remote, ref], check=False)
    if remote.returncode:
        raise ServiceError("cannot verify the remote control branch")
    head, _, found = remote.stdout.strip().partition("\t")
    if not remote.stdout.strip():
        if source is None or source.returncode or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", source.stdout.strip()):
            raise ServiceError("the control branch is missing and has no approved starting commit")
        head = source.stdout.strip()
        if _control_address(layout) != address:
            raise ServiceError("control remote changed before branch creation")
        _run([*git, *_branch_creation_args(layout.remote, ref, head)])
    elif found != ref or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", head):
        raise ServiceError("unexpected remote control branch identity")
    _run([*git, "fetch", "--quiet", "--no-tags", layout.remote, ref])
    if (_run([*git, "rev-parse", "--verify", "FETCH_HEAD^{commit}"]).stdout.strip() != head
            or _control_address(layout) != address):
        raise ServiceError("control branch changed during setup")
    return head


def _ensure_control_worktree(layout: RuntimeLayout, *, head: str | None = None) -> None:
    if layout.embedded_chat:
        raise ServiceError("embedded Chat has no ordinary control checkout")
    control = layout.control_worktree
    created = not os.path.lexists(control)
    if created:
        control.parent.mkdir(parents=True, exist_ok=True)
        head = head or _ensure_remote_control_branch(layout, create=False)
        _run(["git", "-C", str(layout.repo), "worktree", "add", "--detach", str(control), f"{head}^{{commit}}"])
    _check_control_worktree(layout, expected=head if created else None)


def _check_control_worktree(layout: RuntimeLayout, *, expected: str | None = None) -> None:
    control = layout.control_worktree
    try:
        verified_control_address(layout.repo, control, layout.remote, detached=expected is not None)
        clean_control_head(control, layout.branch, expected)
    except OperatorError as exc:
        raise ServiceError(f"control worktree is dirty or unrelated: {exc}") from exc


_ignore_bytecode = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo")


def _matches_package(source: Path, target: Path) -> bool:
    if source.is_symlink() or target.is_symlink():
        return False
    if source.is_dir():
        names = {entry.name for entry in source.iterdir()}
        names -= _ignore_bytecode(str(source), names)
        return (target.is_dir() and all(entry.name in names for entry in target.iterdir())
                and all(_matches_package(source / name, target / name) for name in names))
    return (source.is_file() and target.is_file() and target.stat().st_nlink == 1
            and read_record_bytes(source) == read_record_bytes(target))


def ensure_packaged_runtime(folder: Path, *, install: bool) -> None:
    """Create a fresh package or reuse a verified copy. Preserve unrecognized and partial trees."""
    target = folder / "do_again"
    package = Path(__file__).resolve().parents[1]
    try:
        if (os.pathsep in str(folder) or folder.parent.is_symlink() or folder.is_symlink()
                or target.is_symlink() or target.resolve() == package
                or (folder.exists() and any(entry != target for entry in folder.iterdir()))):
            raise OperatorError("runtime directory is unsafe")
        if install and not target.exists():
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copytree(package, target, symlinks=True, ignore=_ignore_bytecode)
        if not _matches_package(package, target):
            raise OperatorError("runtime is missing or differs from this package")
    except OSError as exc:
        raise OperatorError("runtime could not be verified") from exc


def _legacy_disabled(repo: Path) -> NoReturn:
    try:
        reject_legacy_runtime(repo)
    except OperatorError as exc:
        raise ServiceError(str(exc)) from exc
    raise ServiceError("writable daemon installation and activation are retired")


prepare_runtime = _legacy_disabled
_install_macos = _install_linux = _install_windows = _legacy_disabled
_restart_macos = _restart_linux = _restart_windows = _legacy_disabled


def install_service(path: str | Path = ".") -> NoReturn:
    _legacy_disabled(find_repo(path))


def restart_service(path: str | Path = ".") -> NoReturn:
    _legacy_disabled(find_repo(path))


def run_foreground(path: str | Path = ".", *, once: bool = False) -> NoReturn:
    _legacy_disabled(find_repo(path))


def _agent_argv(layout: RuntimeLayout) -> list[str]:
    return [
        sys.executable,
        "-m",
        "do_again.service.daemon",
        "--repo",
        str(layout.repo),
        "--control-worktree",
        str(layout.control_worktree),
        "--branch",
        layout.branch,
        "--remote",
        layout.remote,
        "--policy",
        str(layout.policy_path),
        "--state-dir",
        str(layout.state_dir),
    ]


def _base_status(repo: Path, layout: RuntimeLayout) -> dict[str, Any]:
    info = detect_platform()
    return {
        "repo": str(repo),
        "platform": info.name,
        "service_manager": info.service_manager,
        "label": layout.label,
        "runtime_dir": str(layout.root),
        "control_worktree": str(layout.control_worktree),
        "installed": False,
        "running": False,
        "pid": None,
    }


def _domain() -> str:
    if not hasattr(os, "getuid"):
        raise ServiceError("launchd user domain is unavailable on this platform")
    return f"gui/{os.getuid()}"


def _launchctl(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return _run(["launchctl", *args], check=check)


def _macos_status(layout: RuntimeLayout) -> dict:
    result = _base_status(layout.repo, layout)
    result["installed"] = macos_service_definition_path(layout.label).is_file()
    probe = _launchctl("print", f"{_domain()}/{layout.label}", check=False)
    try:
        loaded, running, pid = launchd_state(layout.label, probe)
    except ValueError as exc:
        raise ServiceError(str(exc)) from exc
    return dict(result, running=running, pid=pid, stopped=not loaded)


def _linux_unit_name(layout: RuntimeLayout) -> str:
    return f"{layout.label}.service"


def _systemctl(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return _run(["systemctl", "--user", *args], check=check)


def _posix_launcher_path(layout: RuntimeLayout) -> Path:
    return layout.root / "run-agent.sh"


def _systemd_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _systemd_unit(layout: RuntimeLayout) -> str:
    launcher = _posix_launcher_path(layout)
    return (
        "[Unit]\n"
        f"Description=Do Again agent for {layout.repo.name}\n"
        "After=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart=/bin/sh {_systemd_quote(str(launcher))}\n"
        f"WorkingDirectory={_systemd_quote(str(layout.repo))}\n"
        "Restart=always\n"
        "RestartSec=5\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def _linux_status(layout: RuntimeLayout, *, strict: bool = False) -> dict:
    result = _base_status(layout.repo, layout)
    result["installed"] = linux_service_definition_path(layout.label).is_file()
    if not strict and not result["installed"]:
        return dict(result, running=None, stopped=None)
    proc = _systemctl("show", _linux_unit_name(layout), "--property=ActiveState,MainPID,LoadState", check=False)
    rows = [line.split("=", 1) for line in proc.stdout.splitlines()]
    fields = dict(rows) if len(rows) == 3 and all(len(row) == 2 for row in rows) else {}
    if (set(fields) != {"ActiveState", "MainPID", "LoadState"}
            or fields["LoadState"] not in ("loaded", "not-found", "masked")
            or proc.returncode and fields["LoadState"] != "not-found"
            or not re.fullmatch(r"[0-9]{1,10}", fields["MainPID"])):
        raise ServiceError("systemd could not verify the project service")
    pid = int(fields["MainPID"]) or None
    result["installed"] = result["installed"] or fields["LoadState"] != "not-found"
    active = fields["ActiveState"]
    if active not in ("active", "reloading", "activating", "deactivating", "inactive", "failed"):
        raise ServiceError("systemd returned an unknown project service state")
    stopped = active in ("inactive", "failed") and pid is None
    return dict(result, pid=pid, running=active == "active" and pid is not None, stopped=stopped)


def _schtasks(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return _run(["schtasks", *args], check=check)


def _windows_task_exists(layout: RuntimeLayout) -> bool:
    proc = _schtasks("/Query", "/TN", layout.label, check=False)
    if not proc.returncode:
        return True
    if proc.returncode == 1 and "cannot find the file specified" in (proc.stderr or proc.stdout).lower():
        return False
    raise ServiceError("Task Scheduler could not verify the project task")


def _windows_task_state(layout: RuntimeLayout) -> str:
    powershell = shutil.which("powershell.exe") or shutil.which("powershell")
    if powershell:
        task = layout.label.replace("'", "''")
        proc = _run(
            [
                powershell,
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                f"$t=Get-ScheduledTask -TaskName '{task}' -TaskPath '\\' -ErrorAction SilentlyContinue; "
                "if ($null -ne $t) { [Console]::Out.Write($t.State) }",
            ],
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip().lower()

    proc = _schtasks("/Query", "/TN", layout.label, "/FO", "LIST", "/V", check=False)
    if proc.returncode != 0:
        return ""
    match = re.search(r"(?im)^Status:\s*(.+?)\s*$", proc.stdout)
    return match.group(1).strip().lower() if match else ""


def _windows_status(layout: RuntimeLayout) -> dict:
    result = _base_status(layout.repo, layout)
    if not _windows_task_exists(layout):
        return dict(result, stopped=True)
    state = _windows_task_state(layout)
    if state not in ("running", "queued", "ready", "disabled"):
        raise ServiceError("Task Scheduler returned an unknown service state")
    return dict(result, installed=True, running=state == "running", stopped=state in ("ready", "disabled"))


def _require_supported_background_platform() -> str:
    info = detect_platform()
    if info.name not in {"macos", "linux", "windows"}:
        raise ServiceError(f"background service lifecycle is unsupported on {info.name}")
    return info.name


def _status(layout: RuntimeLayout, manager: str, *, strict: bool = False) -> dict:
    if manager == "macos":
        return _macos_status(layout)
    if manager == "linux":
        return _linux_status(layout, strict=strict)
    if manager == "windows":
        return _windows_status(layout)
    return dict(_base_status(layout.repo, layout), running=None, stopped=None)


def service_status(path: str | Path = ".") -> dict[str, Any]:
    return _status(_service_identity(find_repo(path)), detect_platform().name)


def _stop(layout: RuntimeLayout, manager: str) -> dict:
    current = _status(layout, manager, strict=True)
    if current.get("stopped") is True:
        return current
    if manager == "macos":
        _launchctl("bootout", f"{_domain()}/{layout.label}")
    elif manager == "linux":
        _systemctl("stop", _linux_unit_name(layout))
    else:
        _schtasks("/End", "/TN", layout.label)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        observed = _status(layout, manager, strict=True)
        if observed.get("stopped") is True:
            return observed
        time.sleep(0.1)
    raise ServiceError("could not confirm the project service stopped")


def stop_service(path: str | Path = ".") -> dict[str, Any]:
    return _stop(_service_identity(find_repo(path)), _require_supported_background_platform())


def _owned_launch_agent(layout: RuntimeLayout, data: bytes) -> bool:
    item = plistlib.loads(data)
    if not isinstance(item, dict) or item.get("Label") != layout.label or item.get("WorkingDirectory") != str(layout.repo):
        return False
    actual, expected = item.get("ProgramArguments"), _agent_argv(layout)
    environment = item.get("EnvironmentVariables")
    return ("Program" not in item and isinstance(environment, dict)
            and environment.get("PYTHONPATH") == str(layout.runtime_source)
            and environment.get("DO_AGAIN_HOME") == str(layout.root.parent.parent)
            and isinstance(actual, list) and len(actual) == len(expected)
            and all(isinstance(arg, str) and arg for arg in actual)
            and all(arg == expected[i] for i, arg in enumerate(actual)
                    if i > 0 and expected[i - 1] not in ("--branch", "--remote")))


def _registration(layout: RuntimeLayout, manager: str) -> tuple[Path | None, bytes] | None:
    """Recognize the original project registration without executing its launcher."""
    if manager == "windows":
        if not _windows_task_exists(layout):
            return None
        raw = _schtasks("/Query", "/TN", layout.label, "/XML").stdout
        try:
            actions = ElementTree.fromstring(raw).findall("{*}Actions/*")
        except (ValueError, ElementTree.ParseError) as exc:
            raise ServiceError("unreadable project task registration") from exc
        launcher = str(layout.root / "run-agent.cmd")
        if (len(actions) != 1 or actions[0].tag.split("}")[-1] != "Exec"
                or actions[0].findtext("{*}Command") not in (launcher, f'"{launcher}"')
                or actions[0].findtext("{*}Arguments")):
            raise ServiceError("scheduled task does not match this project")
        return None, raw.encode()
    definition = macos_service_definition_path if manager == "macos" else linux_service_definition_path
    path = definition(layout.label)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ServiceError("project service definition is inaccessible") from exc
    if info.st_nlink != 1:
        raise ServiceError("aliased project service definition")
    try:
        data = read_record_bytes(path)
        owned = _owned_launch_agent(layout, data) if manager == "macos" else data == _systemd_unit(layout).encode()
        if not owned or not os.path.samestat(info, path.lstat()):
            raise ServiceError("service definition does not match this project")
    except (OSError, OperatorError, ValueError, TypeError, ExpatError, plistlib.InvalidFileException) as exc:
        raise ServiceError("unreadable or indirect service definition") from exc
    return path, data


def uninstall_service(path: str | Path = ".") -> dict[str, Any]:
    """Remove only a verified manager registration. Retain the entire runtime for recovery."""
    layout = _service_identity(find_repo(path))
    manager = _require_supported_background_platform()
    registration = _registration(layout, manager)
    stopped = _stop(layout, manager)
    if registration is not None and manager == "linux":
        _systemctl("disable", _linux_unit_name(layout))
    if _registration(layout, manager) != registration:
        raise ServiceError("project registration changed during removal")
    if registration is not None:
        file, _ = registration
        if file is None:
            _schtasks("/Delete", "/TN", layout.label, "/F")
        else:
            try:
                file.unlink()
            except OSError as exc:
                raise ServiceError("project service definition could not be removed") from exc
            if manager == "linux":
                _systemctl("daemon-reload")
        stopped = _status(layout, manager, strict=True)
    if stopped.get("installed") is not False or stopped.get("stopped") is not True:
        raise ServiceError("could not verify service removal, inspect the retained runtime")
    return dict(stopped, runtime_retained=layout.root.exists())


def layout_as_dict(path: str | Path = ".") -> dict[str, Any]:
    return asdict(runtime_layout(find_repo(path)))
