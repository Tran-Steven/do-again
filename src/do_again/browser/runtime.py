from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import socket
import subprocess
import sys
import time
from contextlib import closing, nullcontext
from dataclasses import dataclass, replace
from functools import wraps
from pathlib import Path
from typing import Any, Callable

from ..core.control import control_stat, project_settings
from ..core.schema import OperatorError, request_fingerprint
from ..platforms import pid_alive
from . import archive, cdp, handoff
from .archive import archive_chat_via_ui as _archive_chat_via_ui
from .handoff import CHATGPT_URL, transfer_view as _checkpoint_transfer_view
from .dispatch import (
    chat_id as _chat_id, check_destination, observe_route, project_route as _route_file,
    reply_turn, valid_turn_id, verified_chat_route,
)
from .errors import BrowserAuthRequired, BrowserError, BrowserSubmissionUncertain
from .notifications import challenge, compatibility, marker_for
from .observations import (
    _answer_state, _assistant_snapshot, _bootstrap_acknowledged, _composer_state, _context_limit_warning,
    _conversation_pressure_chars, _normalize_assistant_text, _page_contains,
)
from .storage import (
    atomic_json as _atomic_json, file_lock as _file_lock,
    read_json as _read_json, utc_now as _utc_now,
)


@dataclass(frozen=True)
class BrowserPaths:
    root: Path
    profile: Path
    config: Path
    state: Path
    log: Path
    projects: Path
    lock: Path


def browser_paths() -> BrowserPaths:
    home = Path(
        os.environ.get("DO_AGAIN_HOME", str(Path.home() / ".do_again"))
    ).expanduser().resolve()
    root = home / "browser"
    return _paths(root, root / "profile")


def _paths(root: Path, profile: Path) -> BrowserPaths:
    return BrowserPaths(
        root=root,
        profile=profile,
        config=root / "config.json",
        state=root / "state.json",
        log=root / "browser.log",
        projects=root / "projects",
        lock=root / "startup.lock",
    )


def _default_config() -> dict[str, Any]:
    paths = browser_paths()
    return {
        "schema_version": 1,
        "browser_binary": None,
        "profile_dir": str(paths.profile),
        "port": 9223,
        "preferred_mode": "auto",
        "resolved_mode": None,
        "authenticated": False,
        "last_authenticated_utc": None,
        "last_headless_verified_utc": None,
        "rollover_char_threshold": 180000,
    }


def load_config() -> dict[str, Any]:
    paths = browser_paths()
    value = _default_config()
    if paths.config.is_file():
        value.update(_read_json(paths.config))
    return value


def save_config(config: dict[str, Any]) -> None:
    _atomic_json(browser_paths().config, config)


def load_state() -> dict[str, Any]:
    return _read_json(browser_paths().state)


def save_state(state: dict[str, Any]) -> None:
    _atomic_json(browser_paths().state, state)


def _pid_alive(pid: int | None) -> bool:
    return pid_alive(pid)


def discover_browser(config: dict[str, Any] | None = None) -> Path:
    config = config or load_config()
    candidates: list[str] = []
    env = os.environ.get("DO_AGAIN_BROWSER")
    if env:
        candidates.append(env)
    configured = config.get("browser_binary")
    if configured:
        candidates.append(str(configured))

    if sys.platform == "darwin":
        candidates.extend(
            [
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Chromium.app/Contents/MacOS/Chromium",
                "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
            ]
        )
    elif os.name == "nt":
        roots = [
            os.environ.get("LOCALAPPDATA", ""),
            os.environ.get("PROGRAMFILES", ""),
            os.environ.get("PROGRAMFILES(X86)", ""),
        ]
        for root in roots:
            if not root:
                continue
            candidates.extend(
                [
                    str(Path(root) / "Google/Chrome/Application/chrome.exe"),
                    str(Path(root) / "Chromium/Application/chrome.exe"),
                ]
            )
    else:
        for name in (
            "google-chrome",
            "google-chrome-stable",
            "chromium",
            "chromium-browser",
        ):
            found = shutil.which(name)
            if found:
                candidates.append(found)

    for candidate in candidates:
        path = Path(candidate).expanduser()
        if path.is_file():
            return path.resolve()

    raise BrowserError(
        "Chrome/Chromium was not found. Install Google Chrome or Chromium, "
        "or set DO_AGAIN_BROWSER to the browser executable."
    )


def _port_free(port: int) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(("127.0.0.1", int(port)))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def _select_port(config: dict[str, Any]) -> int:
    preferred = int(config.get("port") or 9223)
    if _port_free(preferred):
        return preferred
    for port in range(9224, 9324):
        if _port_free(port):
            return port
    raise BrowserError("no free localhost CDP port was found")


def _browser_command(
    binary: Path,
    profile: Path,
    port: int,
    mode: str,
    *,
    initial_url: str | None = None,
) -> list[str]:
    argv = [
        str(binary),
        f"--remote-debugging-port={port}",
        "--remote-debugging-address=127.0.0.1",
        f"--remote-allow-origins=http://127.0.0.1:{port}",
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-session-crashed-bubble",
        "--disable-default-apps",
    ]
    if mode == "headless":
        argv.extend(["--headless=new", "--window-size=1280,900"])
    elif mode == "background":
        argv.extend(["--no-startup-window", "--start-minimized"])
    elif mode != "visible":
        raise BrowserError(f"unsupported browser mode: {mode!r}")

    if initial_url:
        argv.append(initial_url)
    elif mode != "background":
        argv.append("about:blank")
    return argv


def _startup_lock(timeout: float = 120.0):
    return _file_lock(browser_paths().lock, timeout)


def _shared_operation(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        with _startup_lock():
            return function(*args, **kwargs)
    return wrapped


def _project_operation(function):
    @wraps(function)
    def wrapped(repo, *args, **kwargs):
        if project_settings(repo).get("embedded_chat"):
            raise BrowserError("use the assigned embedded controller for this project")
        path = browser_paths().root / "locks" / f"{_project_key(repo)}.lock"
        with _file_lock(path, timeout=600.0):
            return function(repo, *args, **kwargs)
    return wrapped


_browser_children: dict[tuple[int, str], subprocess.Popen[Any]] = {}
_BROWSER_HOLD = "Cannot verify the dedicated browser. Check and close that browser manually before retrying."


def _valid_process_record(state: dict[str, Any], profile: Path) -> bool:
    pid, port = state.get("pid"), state.get("port")
    return (type(pid) is int and 0 < pid < 2**31 and type(port) is int and 0 < port <= 65535
            and state.get("profile_dir") == str(profile) and profile.resolve() == profile)


def _owns_process(state: dict[str, Any], *, profile: Path | None = None, binary: Path | None = None,
                  before_close: Callable[[], None] | None = None) -> bool:
    instance, endpoint = state.get("instance"), state.get("browser_websocket_url")
    if (not _valid_process_record(state, profile or browser_paths().profile) or not isinstance(instance, str)
            or not re.fullmatch("[0-9a-f]{32}", instance)
            or (binary is not None and state.get("browser_binary") != str(binary))
            or not isinstance(endpoint, str) or not _pid_alive(state["pid"])):
        return False
    try:
        cdp._browser_instance(state["port"], endpoint, pid=state["pid"], profile=state["profile_dir"],
                              instance=instance, binary=str(binary) if binary else None, before_close=before_close)
        return True
    except (BrowserError, OSError):
        return False


def _owns_endpoint(state: dict[str, Any]) -> bool:
    return not state.get("launching") and not state.get("stopping_utc") and _owns_process(state)


def _browser_gone(state: dict[str, Any], *, wait: bool = False, paths: BrowserPaths | None = None) -> bool:
    paths = paths or browser_paths()
    if not state:
        return not paths.state.exists()
    if state.get("pid") is None:
        return (bool(state.get("stopped_utc")) and not state.get("browser_websocket_url")
                and not state.get("instance") and not state.get("launching") and not state.get("stopping_utc"))
    if not _valid_process_record(state, paths.profile):
        return False
    pid, port = state["pid"], state["port"]
    key = (pid, str(state.get("instance")))
    child = _browser_children.get(key)
    if child is not None:
        try:
            child.wait(timeout=1 if wait else 0)
        except subprocess.TimeoutExpired:
            return False
        _browser_children.pop(key, None)
    if _pid_alive(pid):
        return False
    if _port_free(port):
        return True
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
            return False
    except ConnectionRefusedError:
        return True
    except OSError:
        return False


def _wait_endpoint(port: int, process: subprocess.Popen[Any], timeout: float = 30.0, *, log: Path | None = None) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise BrowserError(
                f"automation browser exited during startup with rc={process.returncode}; "
                f"see {log or browser_paths().log}"
            )
        if cdp.endpoint_ready(port):
            return
        time.sleep(0.25)
    raise BrowserError(
        f"automation browser did not expose CDP on 127.0.0.1:{port}; "
        f"see {log or browser_paths().log}"
    )


@_shared_operation
def launch_browser(
    mode: str,
    *,
    initial_url: str | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    config = dict(config or load_config())
    paths = browser_paths()
    if paths.profile.resolve() != paths.profile:
        raise BrowserError("dedicated browser profile cannot be redirected")
    existing = load_state()
    if _owns_endpoint(existing):
        return existing
    if not _browser_gone(existing, wait=True):
        raise BrowserError(_BROWSER_HOLD)
    paths.profile.mkdir(parents=True, exist_ok=True)
    binary = discover_browser(config)
    port = _select_port(config)
    return _launch(paths, existing, mode, initial_url, binary, port, config=config)


def _dedicated_binding(paths: BrowserPaths, binary: Path, *, allow_missing: bool = False) -> dict:
    binding = {"root": str(paths.root)}
    for name, path, mask in (("owner", paths.root, 0o077), ("profile", paths.profile, 0o022)):
        if allow_missing and not os.path.lexists(path):
            continue
        info = path.lstat()
        if (not path.is_dir() or path.resolve() != path
                or (os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & mask))):
            raise BrowserError(_BROWSER_HOLD)
        binding[name] = [info.st_dev, info.st_ino]
    if (("owner" in binding and binding.get("profile") == binding["owner"])
            or binary.resolve() != binary or not binary.is_file() or not os.access(binary, os.X_OK)):
        raise BrowserError(_BROWSER_HOLD)
    return binding


def _dedicated_state(paths: BrowserPaths, binary: Path, port: int) -> dict:
    try:
        info = paths.state.lstat()
    except FileNotFoundError:
        return {}
    if (paths.state.is_symlink() or not paths.state.is_file() or info.st_nlink != 1 or info.st_size > 65536
            or (os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077))):
        raise BrowserError(_BROWSER_HOLD)
    state = _read_json(paths.state)
    if (state.get("schema_version") != 1 or state.get("dedicated") != _dedicated_binding(paths, binary)
            or state.get("mode") != "visible" or ("stopped_utc" in state and state.get("pid") is not None)
            or state.get("profile_dir") != str(paths.profile) or state.get("browser_binary") != str(binary)
            or type(state.get("port")) is not int or state["port"] != port):
        raise BrowserError(_BROWSER_HOLD)
    return state


def dedicated_browser(root: Path, *, profile: Path, binary: Path, port: int, initial_url: str | None = None) -> int:
    """Prove the dedicated PID without writes. Only explicit setup may start a visible browser."""
    try:
        if (type(port) is not int or not 0 < port <= 65535 or root == profile or root.parent != profile.parent
                or any(not path.is_absolute() or path.resolve() != path for path in (root, profile, binary))):
            raise BrowserError(_BROWSER_HOLD)
        if initial_url is not None:
            chat = _chat_id(initial_url)
            if not chat or initial_url != CHATGPT_URL + "c/" + chat:
                raise BrowserError(_BROWSER_HOLD)
        paths = _paths(root, profile)
        existing = _dedicated_state(paths, binary, port)
        if (existing and "launching" not in existing and "stopping_utc" not in existing
                and _owns_process(existing, profile=profile, binary=binary)):
            if _dedicated_state(paths, binary, port) != existing:
                raise BrowserError(_BROWSER_HOLD)
            return existing["pid"]
        if (initial_url is None or not _browser_gone(existing, paths=paths, wait=True)
                or not _port_free(port) or (not existing and os.path.lexists(paths.log))):
            raise BrowserError(_BROWSER_HOLD)
        before = _dedicated_binding(paths, binary, allow_missing=True)
        root.mkdir(mode=0o700, exist_ok=True)
        profile.mkdir(mode=0o700, exist_ok=True)
        binding = _dedicated_binding(paths, binary)
        if any(binding[key] != value for key, value in before.items()):
            raise BrowserError(_BROWSER_HOLD)
        with _file_lock(paths.lock, timeout=1.0):
            if (_dedicated_state(paths, binary, port) != existing or _dedicated_binding(paths, binary) != binding
                    or not _port_free(port) or paths.log.is_symlink()
                    or (paths.log.exists() and (not paths.log.is_file() or paths.log.stat().st_nlink != 1))
                    or any(os.path.lexists(profile / name) for name in
                           ("SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile"))):
                raise BrowserError(_BROWSER_HOLD)
            state = _launch(paths, existing, "visible", initial_url, binary, port, binding=binding)
            if _dedicated_state(paths, binary, port) != state:
                raise BrowserError(_BROWSER_HOLD)
            return state["pid"]
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
        raise BrowserError("Dedicated browser proof unavailable. Check its setup, process and fixed port.") from None


def _launch(paths: BrowserPaths, existing: dict, mode: str, initial_url: str | None, binary: Path, port: int,
            *, config: dict | None = None, binding: dict | None = None) -> dict[str, Any]:
    def publish(record: dict) -> None:
        nonlocal existing
        if binding is not None and (_dedicated_binding(paths, binary) != binding
                                    or _dedicated_state(paths, binary, port) != existing):
            raise BrowserError(_BROWSER_HOLD)
        _atomic_json(paths.state, record)
        existing = dict(record)

    instance = secrets.token_hex(16)
    argv = _browser_command(binary, paths.profile, port, mode, initial_url=initial_url)
    argv[1:1] = ["--enable-automation", f"--do-again-instance={instance}"]
    state = {
        "schema_version": 1,
        "launching": True,
        "instance": instance,
        "pid": None,
        "port": port,
        "mode": mode,
        "browser_binary": str(binary),
        "profile_dir": str(paths.profile),
        "started_utc": _utc_now(),
    }
    if binding is not None:
        state["dedicated"] = binding
    creationflags = 0
    if os.name == "nt":
        creationflags = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        creationflags |= int(getattr(subprocess, "DETACHED_PROCESS", 0))

    def open_log(name, flags):
        return os.open(name, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)

    with open(paths.log, "ab", buffering=0, opener=open_log if binding else None) as log_handle:
        if binding is not None:
            log_stat = os.fstat(log_handle.fileno())
            if log_stat.st_nlink != 1 or not os.path.samestat(log_stat, paths.log.lstat()):
                raise BrowserError(_BROWSER_HOLD)
        previous = existing
        publish(state)
        try:
            process = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=log_handle, stderr=log_handle,
                start_new_session=os.name != "nt", creationflags=creationflags, close_fds=os.name != "nt",
            )
        except OSError:
            state.pop("instance")
            state.pop("launching")
            state["stopped_utc"] = _utc_now()
            publish(previous or state)
            raise BrowserError("could not launch the dedicated browser") from None
    state["pid"] = process.pid
    key = (process.pid, instance)
    _browser_children[key] = process
    try:
        publish(state)
        _wait_endpoint(port, process, log=paths.log)
        state["browser_websocket_url"] = cdp.browser_websocket_url(port)
        if (not _owns_process(state, profile=paths.profile, binary=binary if binding is not None else None)
                or process.poll() is not None):
            raise BrowserError("could not confirm the launched browser identity")
        if config is not None:
            config.update(browser_binary=str(binary), profile_dir=str(paths.profile), port=port)
            save_config(config)
        state.pop("launching")
        publish(state)
        return state
    except Exception:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    raise BrowserError(_BROWSER_HOLD) from None
        _browser_children.pop(key, None)
        raise


@_shared_operation
def stop_browser(*, force: bool = False) -> None:
    state = load_state()

    def mark_stopping() -> None:
        if load_state() != state or not _pid_alive(state["pid"]):
            raise BrowserError(_BROWSER_HOLD)
        stopping = dict(state, stopping_utc=_utc_now())
        save_state(stopping)
        state.update(stopping)

    if not _browser_gone(state):
        if state.get("launching") or state.get("stopping_utc"):
            raise BrowserError(_BROWSER_HOLD)
        _owns_process(state, before_close=mark_stopping)
        if not state.get("stopping_utc"):
            raise BrowserError(_BROWSER_HOLD)
        deadline = time.monotonic() + (13 if force else 8)
        while not _browser_gone(state):
            if time.monotonic() >= deadline:
                raise BrowserError(_BROWSER_HOLD)
            time.sleep(0.1)
    if state.get("pid") is None:
        return
    if load_state() != state:
        raise BrowserError(_BROWSER_HOLD)
    state["pid"] = None
    for field in ("launching", "stopping_utc", "browser_websocket_url", "instance"):
        state.pop(field, None)
    state["stopped_utc"] = _utc_now()
    save_state(state)


def _find_chatgpt_target(port: int, chat_url: str | None = None) -> cdp.Target | None:
    rows = [item for item in cdp.targets(port) if item.url.startswith("https://chatgpt.com/")]
    if chat_url:
        chat_id = _chat_id(chat_url)
        matched = None
        for item in rows:
            if item.url == chat_url or (chat_id and _chat_id(item.url) == chat_id):
                try:
                    check_destination(chat_url, item.url)
                except BrowserError:
                    continue
                if matched is not None and chat_id:
                    raise BrowserError("more than one tab matches the bound Chat conversation")
                matched = item
        return matched
    return rows[0] if rows else None


def _prompt_probe(target: cdp.Target) -> dict[str, Any]:
    expression = r"""(() => {
const body = (document.body && document.body.innerText ? document.body.innerText : '').toLowerCase();
const prompt = document.querySelector('#prompt-textarea,[data-testid="prompt-textarea"],textarea,div[contenteditable="true"]');
const challenge = document.querySelector('iframe[src*="challenges.cloudflare.com"],.cf-turnstile');
const login = Array.from(document.querySelectorAll('button,a')).some(el => /^(log in|sign up|create an account)$/i.test((el.innerText || '').trim()));
return {
  url: location.href,
  title: document.title,
  prompt: !!prompt,
  challenge: !!challenge || /just a moment|verify you are human|checking your browser/i.test(document.title),
  login,
  readyState: document.readyState
};
})()"""
    value = cdp.evaluate(target, expression, timeout=15.0)
    return value if isinstance(value, dict) else {}


def _ensure_chatgpt_target(port: int, chat_url: str | None = None) -> cdp.Target:
    target = _find_chatgpt_target(port, chat_url)
    if target is not None:
        return target
    return cdp.create_target(port, chat_url or CHATGPT_URL, background=True)


def wait_for_authenticated(
    port: int,
    *,
    chat_url: str | None = None,
    timeout: float = 30.0,
    target: cdp.Target | None = None,
    create: bool = True,
) -> tuple[cdp.Target, dict[str, Any]]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    if target is None and create:
        target = _ensure_chatgpt_target(port, chat_url)
    expected = chat_url or (target.url if target and _chat_id(target.url) else None)
    while time.monotonic() < deadline:
        try:
            if target is None:
                target = _find_chatgpt_target(port, chat_url)
                if target is None:
                    time.sleep(0.5)
                    continue
            matches = [item for item in cdp.targets(port) if item.id == target.id]
            if len(matches) != 1 or matches[0].websocket_url != target.websocket_url:
                raise BrowserError("Chat authentication tab disappeared or changed")
            current = matches[0]
            if current.url.startswith(CHATGPT_URL):
                last = _prompt_probe(current)
                if (last.get("prompt") is True and last.get("challenge") is False
                        and last.get("login") is False):
                    if last.get("url") != current.url:
                        raise BrowserError("Chat destination changed during authentication")
                    if expected is not None:
                        check_destination(expected, current.url)
                    return current, last
        except (cdp.CdpError, OSError):
            if not cdp.endpoint_ready(port):
                raise BrowserError(
                    "the dedicated automation browser closed before ChatGPT "
                    "authentication completed"
                ) from None
        time.sleep(0.5)

    if last.get("challenge"):
        raise BrowserAuthRequired(
            "ChatGPT is showing a human-verification challenge. "
            "Run do-again browser login and complete it in the dedicated browser window."
        )
    if not last.get("login"):
        raise BrowserError("ChatGPT did not load a usable composer; check connectivity and retry")
    raise BrowserAuthRequired(
        "ChatGPT authentication is not ready in the dedicated Do Again profile. "
        "Run do-again browser login to sign in interactively."
    )


def browser_status(*, verify_session: bool = False) -> dict[str, Any]:
    config = load_config()
    state = load_state()
    port = state.get("port", config.get("port", 9223))
    running = _owns_endpoint(state)
    hold = not running and not _browser_gone(state)
    result: dict[str, Any] = {
        "configured": browser_paths().config.is_file(),
        "running": running,
        "ownership_hold": hold,
        "pid": state.get("pid") if running else None,
        "port": port if type(port) is int and 0 < port <= 65535 else None,
        "mode": state.get("mode") if running else config.get("resolved_mode"),
        "profile_dir": str(browser_paths().profile),
        "browser_binary": config.get("browser_binary"),
        "authenticated": running and not verify_session and config.get("authenticated") is True,
        "session_ready": None,
        "auth_required": bool(config.get("auth_required")),
    }
    if hold:
        result.update(error=_BROWSER_HOLD, session_ready=False)
    if running and verify_session:
        try:
            target = _find_chatgpt_target(port)
            if target is None:
                result["error"] = "No open ChatGPT tab to inspect"
                return result
            wait_for_authenticated(port, target=target, timeout=8.0)
            if load_state() != state or not _owns_endpoint(state):
                result.update(running=False, pid=None, ownership_hold=True, session_ready=False, error=_BROWSER_HOLD)
            else:
                result.update(session_ready=True, authenticated=True)
        except BrowserAuthRequired as exc:
            result.update(session_ready=False, authenticated=False, auth_required=True)
            result["error"] = str(exc)
        except (BrowserError, OSError):
            result.update(session_ready=False, error="Unable to verify the current ChatGPT tab")
    return result


def _normal_mode(config: dict[str, Any]) -> str:
    preferred = str(config.get("preferred_mode") or "auto")
    resolved = str(config.get("resolved_mode") or "")
    if preferred == "headless":
        return "headless"
    if preferred == "background":
        return "background"
    if resolved in {"headless", "background"}:
        return resolved
    return "headless"


@_shared_operation
def ensure_browser_running(*, verify_auth: bool = True) -> dict[str, Any]:
    status = browser_status(verify_session=False)
    config = load_config()
    if status.get("ownership_hold") and not _browser_gone(load_state(), wait=True):
        raise BrowserError(_BROWSER_HOLD)
    if verify_auth and config.get("auth_required"):
        raise BrowserAuthRequired("ChatGPT authentication requires interaction; run do-again browser login")
    preferred = config.get("preferred_mode")
    if status["running"] and preferred in {"headless", "background"} and status.get("mode") != preferred:
        if not stop_if_unused():
            raise BrowserError("an active project needs the current browser mode")
        status["running"] = False
    if not status["running"]:
        mode = _normal_mode(config)
        try:
            launch_browser(mode, config=config)
        except BrowserError:
            if (mode != "headless" or preferred != "auto" or active_projects()
                    or not _browser_gone(load_state(), wait=True)):
                raise
            launch_browser("background", config=config)
            config = load_config()
            config["resolved_mode"] = "background"
            save_config(config)
    status = browser_status(verify_session=False)
    if status.get("running") is not True:
        raise BrowserError(_BROWSER_HOLD)
    if not verify_auth:
        return status
    try:
        return _verify_login(status, timeout=20.0)
    except BrowserAuthRequired:
        if status.get("mode") != "headless" or preferred != "auto" or not stop_if_unused():
            raise
        return _verify_login(launch_browser("background"))


def _verify_login(start: dict, *, timeout: float = 30.0) -> dict[str, Any]:
    prior = load_state()
    try:
        wait_for_authenticated(start["port"], timeout=timeout)
    except BrowserAuthRequired:
        if load_state() != prior:
            raise BrowserError(_BROWSER_HOLD) from None
        config = load_config()
        config.update(authenticated=False, auth_required=True)
        save_config(config)
        raise
    status = browser_status(verify_session=False)
    if (not status.get("running") or load_state() != prior
            or any(status.get(key) != start.get(key) for key in ("pid", "port", "mode"))):
        raise BrowserError(_BROWSER_HOLD)
    config = load_config()
    config.update(authenticated=True, auth_required=False, resolved_mode=status["mode"], last_authenticated_utc=_utc_now())
    if status["mode"] == "headless":
        config["last_headless_verified_utc"] = config["last_authenticated_utc"]
    save_config(config)
    status.update(authenticated=True, auth_required=False, session_ready=True)
    return status


@_shared_operation
def setup_browser(
    *,
    mode: str = "auto",
    run_iteration_test: bool = False,
) -> dict[str, Any]:
    if mode not in {"auto", "headless", "background"}:
        raise BrowserError(f"invalid browser mode: {mode}")
    config = load_config()
    config.update(preferred_mode=mode, browser_binary=str(discover_browser(config)),
                  profile_dir=str(browser_paths().profile))
    if config.get("authenticated") and not config.get("auth_required"):
        save_config(config)
        try:
            status = ensure_browser_running(verify_auth=True)
        except BrowserAuthRequired:
            pass
        else:
            if run_iteration_test:
                browser_self_test()
            return status

    if not stop_if_unused():
        raise BrowserError("finish active project browser sessions before interactive login")
    config.update(authenticated=False, auth_required=True)
    save_config(config)
    visible = launch_browser("visible", initial_url=CHATGPT_URL, config=config)
    prior = load_state()
    print("Sign into ChatGPT in the dedicated browser window and complete any human verification there.")
    wait_for_authenticated(visible["port"], timeout=600.0, create=False)
    if load_state() != prior:
        raise BrowserError(_BROWSER_HOLD)
    if not stop_if_unused():
        raise BrowserError("an active project needs the current browser")
    first = "background" if mode == "background" else "headless"
    try:
        status = _verify_login(launch_browser(first))
    except BrowserAuthRequired:
        if mode != "auto" or not stop_if_unused():
            raise
        status = _verify_login(launch_browser("background"))
    if run_iteration_test:
        browser_self_test()
    status["resolved_mode"] = status["mode"]
    return status


def _guarded_composer(state: dict, route: dict, required: dict | None) -> None:
    previous = state.get("last_user_id")
    if (state.get("busy") is not False or type(state.get("matching_users")) is not int
            or state["matching_users"] != 0 or state.get("focused") is not True
            or state["users"] < 0 or (not valid_turn_id(previous) if state["users"] else previous is not None)
            or not verified_chat_route(dict(observed_route=route, required_route=required), required)):
        raise BrowserError("guarded Chat dispatch needs a clear composer and exact visible route")


def _ready_to_dispatch(target, text: str, expected: str, route: dict,
                       required_route: dict | None, before: dict, *, guarded: bool = False, attempts: int = 9) -> dict:
    for attempt in range(attempts):
        if attempt:
            time.sleep(0.25)
        ready = _composer_state(target, text)
        check_destination(expected, ready.get("url", ""))
        if guarded:
            _guarded_composer(ready, route, required_route)
        if (not ready.get("matches") or not ready.get("focused") or ready.get("busy")
                or ready["users"] != before["users"] or ready.get("last_user_id") != before.get("last_user_id")
                or ready.get("matching_users") != before.get("matching_users")
                or ready.get("assistants") != before.get("assistants")
                or ready.get("last_assistant_id") != before.get("last_assistant_id")
                or observe_route(ready, required_route) != route):
            raise BrowserError("ChatGPT composer content, route or conversation changed before dispatch")
        if not ready.get("submit_blocked"):
            return ready
    raise BrowserError("ChatGPT send control remains disabled or ambiguous")


def send_message(
    target: cdp.Target,
    text: str,
    *,
    timeout: float = 180.0,
    wait_for_response: bool = True,
    before_dispatch: Callable[[], None] | None = None,
    before_press: Callable[[], bool] | None = None,
    expected_chat_url: str | None = None,
    required_route: dict | None = None,
    evidence: dict | None = None,
    verify_reservation: bool = False,
    dispatch_fence=None,
    predecessor: dict | None = None,
) -> dict[str, Any]:
    if dispatch_fence is not None and (not verify_reservation or before_press is None):
        raise BrowserError("a dispatch fence requires a checked reservation")
    baseline = _assistant_snapshot(target)
    if baseline.get("busy") is True:
        raise BrowserError("ChatGPT is still generating; retry delivery later")
    if baseline.get("busy") is not False:
        raise BrowserError("ChatGPT idle status is unavailable")
    if _context_limit_warning(target):
        raise BrowserError("ChatGPT conversation reached its context limit")
    if (wait_for_response or verify_reservation) and (
            type(baseline.get("count")) is not int or baseline["count"] < 0):
        raise BrowserError("assistant history is unavailable before submission")
    expected = target.url if expected_chat_url is None else expected_chat_url
    if expected_chat_url is not None and expected != CHATGPT_URL and not _chat_id(expected):
        raise BrowserError("invalid bound ChatGPT destination")
    check_destination(expected, target.url)
    before = _composer_state(target, text, focus=True)
    check_destination(expected, before.get("url", ""))
    route = observe_route(before, required_route)
    if verify_reservation:
        if before_dispatch is None or evidence is None or not valid_turn_id(getattr(target, "id", None)):
            raise BrowserError("guarded dispatch requires a reservation and evidence")
        _guarded_composer(before, route, required_route)
    if predecessor is not None and (
            not verify_reservation or before["users"] != predecessor["prior_user_turns"]
            or before.get("last_user_id") != predecessor["prior_user_id"]
            or before.get("assistants") != baseline["count"]
            or baseline["count"] != predecessor["prior_assistant_turns"]
            or before.get("last_assistant_id") != predecessor["prior_assistant_id"]):
        raise BrowserSubmissionUncertain("another turn intervened in this project review")
    if not before.get("empty") or not before.get("focused") or before.get("busy"):
        raise BrowserError("ChatGPT composer is unavailable or contains an existing draft")
    if expected == CHATGPT_URL and (before["users"] or baseline.get("count")):
        raise BrowserError("new ChatGPT destination already contains messages")
    dispatch_started = False
    try:
        cdp.insert_text(target, text)
        time.sleep(0.15)
        ready = _ready_to_dispatch(target, text, expected, route, required_route, before, guarded=verify_reservation)
        proof = dict(chat_url=ready["url"], target_id=getattr(target, "id", None),
                     prompt_sha256=hashlib.sha256(text.encode()).hexdigest(),
                     prior_assistant_turns=baseline.get("count"),
                     prior_user_id=ready.get("last_user_id"), prior_matches=ready.get("matching_users"),
                     required_route=required_route, observed_route=route, prior_user_turns=ready["users"])
        if predecessor is not None:
            proof["prior_assistant_id"] = ready["last_assistant_id"]
        if evidence is not None:
            evidence.update(proof)
        if before_dispatch is not None:
            before_dispatch()
        if verify_reservation:
            _ready_to_dispatch(target, text, expected, route, required_route, ready, guarded=True)
        if before_press is not None:
            if before_press() is not True:
                raise BrowserError("project authorization changed at submission")
        with (dispatch_fence() if dispatch_fence is not None else nullcontext()) as active:
            if before_press is not None:
                _ready_to_dispatch(target, text, expected, route, required_route, ready,
                                   guarded=verify_reservation, attempts=1)
            if dispatch_fence is not None and (not callable(active) or active() is not True):
                raise BrowserError("embedded admission expired before dispatch")
            dispatch_started = True
            if dispatch_fence is None:
                cdp.press_enter(target)
            else:
                cdp.press_enter(target, permit=active)
        for _ in range(20):
            time.sleep(0.1)
            sent = _composer_state(target, text)
            actual = sent.get("url", "")
            if expected == CHATGPT_URL and (actual == expected or actual.startswith(CHATGPT_URL + "c/local-")):
                continue
            check_destination(expected, actual, after=True)
            if sent.get("empty") is True and sent.get("accepted") is True and sent["users"] == before["users"] + 1:
                if observe_route(sent, required_route) != route:
                    raise BrowserError("composer route changed at acceptance")
                if (ready.get("matching_users") is not None
                        and (type(sent.get("matching_users")) is not int
                             or sent["matching_users"] != ready["matching_users"] + 1)):
                    raise BrowserError("user turn identity changed at acceptance")
                if verify_reservation and (not valid_turn_id(sent.get("last_user_id"))
                                           or sent["last_user_id"] == proof["prior_user_id"]):
                    raise BrowserError("missing new Chat user turn identity")
                break
        else:
            raise BrowserSubmissionUncertain(
                "ChatGPT did not confirm the exact turn after the single Enter gesture; "
                "delivery outcome must be reconciled before another submission"
            )
        if not wait_for_response:
            sent_record = {"response": "submitted", "chat_url": actual, "dispatch": proof}
            if verify_reservation:
                sent_record["user_id"] = sent["last_user_id"]
            return sent_record

        deadline = time.monotonic() + timeout
        previous = None
        identity = None
        while time.monotonic() < deadline:
            time.sleep(1.0)
            current = _answer_state(target, text, before["users"] + 1)
            check_destination(actual, str(current.get("url") or ""))
            if _context_limit_warning(target):
                raise BrowserError("ChatGPT conversation reached its context limit")
            if current["count"] > baseline["count"] + 1:
                raise BrowserError("multiple new assistant messages after one dispatch")
            answer = _normalize_assistant_text(current.get("latest"))
            if (current["count"] != baseline["count"] + 1 or current["following"] != 1
                    or current.get("busy") is not False or not answer):
                previous = None
                continue
            if verify_reservation:
                observed = reply_turn(current, proof)
                if observed[0] != sent["last_user_id"] or (identity and observed != identity):
                    raise BrowserError("Chat turn identity changed while waiting for the reply")
                identity = observed
            elif observe_route(current, required_route) != route:
                raise BrowserError("composer route changed while waiting for the reply")
            if answer == previous:
                proof.update(accepted_user_turns=current["users"],
                             reply_sha256=hashlib.sha256(answer.encode()).hexdigest())
                if expected == CHATGPT_URL:
                    proof["accepted_chat_url"] = current["url"]
                if evidence is not None:
                    evidence.update(proof)
                return {"dispatch": proof, "response": answer, "chat_url": current["url"]}
            previous = answer
        raise BrowserError("timed out waiting for ChatGPT to finish the browser iteration")

    except Exception as exc:
        if isinstance(exc, BrowserSubmissionUncertain):
            raise
        if dispatch_started:
            raise BrowserSubmissionUncertain(
                "ChatGPT submission outcome is uncertain after dispatch; "
                "inspect the exact bound conversation before retrying"
            ) from exc
        if isinstance(exc, cdp.CdpTimeoutError):
            raise BrowserError("ChatGPT composer preparation failed before submission") from exc
        raise


@_shared_operation
def browser_self_test(*, target: cdp.Target | None = None) -> dict[str, Any]:
    status = ensure_browser_running(verify_auth=True)
    port = int(status["port"])
    if target is None:
        target = cdp.create_target(port, CHATGPT_URL, background=True)
        target, _ = wait_for_authenticated(port, chat_url=CHATGPT_URL, timeout=30.0, target=target)
    evidence = {}
    result = send_message(
        target, "Reply with exactly DO_AGAIN_BROWSER_OK and nothing else.", timeout=120.0,
        expected_chat_url=CHATGPT_URL, evidence=evidence,
        before_press=lambda: verified_chat_route(evidence, None),
    )
    if result.get("response") != "DO_AGAIN_BROWSER_OK":
        raise BrowserSubmissionUncertain("the self-test did not receive the exact expected reply")
    return result


def _project_browser_dir(repo: Path) -> Path:
    path = browser_paths().root / "project_state" / _project_key(repo)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _owned_chat_registry_path(repo: Path) -> Path:
    return _project_browser_dir(repo) / "owned_chats.json"


def _rollover_transaction_path(repo: Path) -> Path:
    return _project_browser_dir(repo) / "rollover_transaction.json"


def _bootstrap_transaction_path(repo: Path) -> Path:
    return _project_browser_dir(repo) / "bootstrap_transaction.json"


def _transition_record(path: Path) -> dict:
    if path.is_symlink() or path.parent.is_symlink():
        raise BrowserSubmissionUncertain("indirect chat transition record")
    try:
        return _read_json(path)
    except BrowserError as exc:
        raise BrowserSubmissionUncertain("unreadable chat transition record") from exc


def _verify_current_binding(repo: Path, record: dict, tx: dict, route: dict | None) -> None:
    token, kind = tx["handoff_token"], tx["kind"]
    url = tx.get("successor_chat_url")
    original = dict(record, chat_url=tx.get("predecessor_chat_url"))
    if (not isinstance(url, str) or not _chat_id(url) or record.get("chat_url") != url
            or record.get("repo") != str(repo.resolve()) or record.get("key") != _project_key(repo)
            or tx.get("binding_sha256") != request_fingerprint(handoff.binding_fields(original))
            or tx.get("required_route") != record.get("required_chat_route")
            or tx.get("required_route") != route):
        raise BrowserSubmissionUncertain("changed Chat transition binding")
    handoff.verify_transition_dispatch(tx, tx.get("dispatch"), accepted=True)
    if kind == "rollover":
        checkpoint = _checkpoint_path(repo, token)
        if (record.get("previous_chat_url") != tx.get("predecessor_chat_url")
                or str(checkpoint) != tx.get("checkpoint_path")
                or record.get("last_checkpoint_path") != str(checkpoint)
                or checkpoint.is_symlink() or checkpoint.parent.is_symlink() or not checkpoint.is_file()
                or _sha256_file(checkpoint) != tx.get("checkpoint_sha256")):
            raise BrowserSubmissionUncertain("changed handoff checkpoint")
    owned = _transition_record(_owned_chat_registry_path(repo)).get("chats")
    rows = [row for row in owned if isinstance(row, dict)
            and row.get("chat_id") == _chat_id(url)] if isinstance(owned, list) else []
    if (len(rows) != 1 or rows[0].get("chat_url") != url or rows[0].get("project_key") != _project_key(repo)
            or rows[0].get("repo") != str(repo.resolve()) or rows[0].get("handoff_token") != token
            or rows[0].get("created_reason") != kind):
        raise BrowserSubmissionUncertain("missing owned successor proof")


def _check_transitions(repo: Path, *, recover: bool = False) -> tuple[dict, dict | None]:
    record = project_record(repo)
    proofs = record.get("transition_proofs", {})
    if (not isinstance(proofs, dict) or set(proofs) - {"bootstrap", "rollover"}
            or "pending_handoff_token" in record):
        raise BrowserSubmissionUncertain("pending or invalid Chat transition")
    route = _bound_route(repo, record)
    current = "rollover" if "rollover" in proofs else "bootstrap"
    for kind, path in (("bootstrap", _bootstrap_transaction_path(repo)), ("rollover", _rollover_transaction_path(repo))):
        tx = _transition_record(path)
        phase = tx.get("state")
        if kind not in proofs:
            if not tx and not path.exists():
                continue
            if phase in {"prepared", "failed"} and not any(key in tx for key in
                    ("dispatch", "dispatch_reserved", "reply_sha256")) and not tx.get("successor_chat_url"):
                continue
            raise BrowserSubmissionUncertain("previous Chat transition needs reconciliation")
        token = tx.get("handoff_token")
        if (phase not in {"acknowledged", "bound"} or tx.get("kind") != kind
                or not isinstance(token, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", token)
                or proofs[kind] != handoff.transition_identity(tx)):
            raise BrowserSubmissionUncertain("changed or missing Chat transition proof")
        if kind != current:
            if phase != "bound":
                raise BrowserSubmissionUncertain("unresolved previous Chat transition")
            continue
        if record.get("last_handoff_token") != token:
            raise BrowserSubmissionUncertain("changed Chat transition token")
        _verify_current_binding(repo, record, tx, route)
        if phase == "acknowledged":
            if not recover:
                raise BrowserSubmissionUncertain("pending Chat transition recovery")
            tx.update(state="bound", recovered_binding=True, updated_utc=_utc_now(),
                      archive_state="pending" if kind == "rollover" else "not_applicable")
            _atomic_json(path, tx)
    if "last_handoff_token" in record and not proofs:
        raise BrowserSubmissionUncertain("missing Chat transition proof")
    if not record.get("chat_url"):
        owned = _transition_record(_owned_chat_registry_path(repo)).get("chats", [])
        if not isinstance(owned, list) or any(not isinstance(row, dict) or row.get("handoff_token") for row in owned):
            raise BrowserSubmissionUncertain("missing project binding for owned Chat successor")
    return record, route


def _bound_route(repo: Path, record: dict) -> dict | None:
    route = _route_file(repo)
    if record.get("required_chat_route") is not None and record["required_chat_route"] != route:
        raise BrowserError("bound project Chat route was removed or changed")
    return route


def project_route(repo: Path) -> dict | None:
    _, route = _check_transitions(repo)
    return route


def check_project_target(repo: Path, url: str, route: dict | None) -> None:
    record, observed = _check_transitions(repo)
    if record.get("chat_url") != url or observed != route or project_record(repo) != record:
        raise BrowserError("project conversation or Chat route changed before dispatch")


def _checkpoint_path(repo: Path, token: str) -> Path:
    return _project_browser_dir(repo) / "checkpoints" / f"{token}.json"


def _record_owned_chat(
    repo: Path,
    chat_url: str,
    *,
    created_reason: str,
    handoff_token: str | None = None,
) -> dict[str, Any]:
    registry = _transition_record(_owned_chat_registry_path(repo))
    owned = archive.owned(registry, repo, _project_key(repo))
    chats = list(owned.values())
    chat_id = _chat_id(chat_url)
    if not chat_id:
        raise BrowserError("cannot register owned chat without a conversation id")
    existing = owned.get(chat_id)
    if existing is None:
        existing = {
            "chat_id": chat_id,
            "chat_url": chat_url,
            "repo": str(repo.resolve()),
            "project_key": _project_key(repo),
            "created_reason": created_reason,
            "created_utc": _utc_now(),
            "archive_state": "active",
        }
        if handoff_token:
            existing["handoff_token"] = handoff_token
        chats.append(existing)
    registry = {"schema_version": 1, "chats": chats, "updated_utc": _utc_now()}
    _atomic_json(_owned_chat_registry_path(repo), registry)
    return existing


def _archive_queue_path(repo: Path) -> Path:
    return _project_browser_dir(repo) / "archive_queue.json"


def _all_bound_chat_ids() -> set[str]:
    bound: set[str] = set()
    projects = browser_paths().projects
    if projects.is_symlink():
        raise BrowserError("indirect Chat project directory")
    try:
        paths = list(projects.iterdir())
    except FileNotFoundError:
        return bound
    except OSError as exc:
        raise BrowserError("Chat bindings are unavailable") from exc
    for path in paths:
        if path.suffix != ".json":
            continue
        record = _transition_record(path)
        url = record.get("chat_url")
        if url is not None:
            identity = _chat_id(url)
            if not identity:
                raise BrowserError("unavailable project conversation binding")
            bound.add(identity)
    return bound


def _candidate_receipt_evidence(repo: Path, chat_id: str) -> list[dict[str, Any]]:
    receipts = _control_worktree_for_repo(repo) / "automation/do_again/receipts"
    return archive.receipt_index(receipts, {chat_id}).get(chat_id, [])


def _dedicated_browser_history_chat_ids() -> list[str]:
    history = browser_paths().profile / "Default" / "History"
    if not history.is_file():
        return []
    try:
        with closing(sqlite3.connect(f"{history.as_uri()}?immutable=1", uri=True)) as connection:
            urls = connection.execute(
                "SELECT url FROM urls WHERE url LIKE ? ORDER BY last_visit_time DESC LIMIT 5000",
                ("https://chatgpt.com/c/%",),
            ).fetchall()
    except (sqlite3.Error, OSError, ValueError):
        return []
    return list(dict.fromkeys(
        chat_id for (url,) in urls if (chat_id := _chat_id(str(url)))
    ))


def _historical_chat_evidence(repo: Path) -> dict[str, list[str]]:
    repo = repo.resolve()
    evidence: dict[str, list[str]] = {}

    def record(url: object, source: str) -> None:
        chat_id = _chat_id(str(url or ""))
        if chat_id and source not in evidence.setdefault(chat_id, []):
            evidence[chat_id].append(source)

    record(project_record(repo).get("previous_chat_url"), "project_previous_chat")
    record(
        _read_json(_rollover_transaction_path(repo)).get("predecessor_chat_url"),
        "rollover_predecessor",
    )
    for path in sorted((_project_browser_dir(repo) / "checkpoints").glob("*.json")):
        try:
            checkpoint = _read_json(path)
        except BrowserError:
            continue
        if checkpoint.get("repo") == str(repo):
            record(checkpoint.get("active_chat_url"), f"checkpoint:{path.name}")
    for chat_id in _dedicated_browser_history_chat_ids():
        record(f"https://chatgpt.com/c/{chat_id}", "dedicated_browser_history")
    return evidence


def chat_cleanup_inventory(
    repo: Path,
    *,
    candidate_ids: list[str] | None = None,
) -> dict[str, Any]:
    repo = repo.resolve()
    selected = archive.candidates(candidate_ids)
    registry = _transition_record(_owned_chat_registry_path(repo))
    owned = archive.owned(registry, repo, _project_key(repo))
    bound = _all_bound_chat_ids()
    settled = True
    if owned:
        try:
            _check_transitions(repo)
        except BrowserError:
            settled = False
    rows = []
    for chat_id, chat in owned.items():
        active = chat_id in bound
        archived = chat["archive_state"] == "archived"
        rows.append({
            "chat_id": chat_id, "chat_url": chat["chat_url"], "provenance": "owned_registry",
            "ownership_verified": True, "active_bound": active, "archive_state": chat["archive_state"],
            "eligible": settled and not active and not archived and (candidate_ids is None or chat_id in selected),
            "reason": ("currently_bound" if active else "already_archived" if archived else
                       "unresolved_chat_transition" if not settled else
                       "outside_selection" if candidate_ids is not None and chat_id not in selected else "verified_owned_inactive"),
        })
    historical = {} if candidate_ids is not None and selected <= owned.keys() else _historical_chat_evidence(repo)
    ids = historical if candidate_ids is None else candidate_ids
    unknown = [identity for identity in dict.fromkeys(ids) if identity not in owned]
    directory = _control_worktree_for_repo(repo) / "automation/do_again/receipts"
    index = archive.receipt_index(directory, set(unknown))
    for chat_id in unknown:
        evidence = index.get(chat_id, [])
        history = historical.get(chat_id, [])
        active = chat_id in bound
        rows.append(
            {
                "chat_id": chat_id,
                "chat_url": f"https://chatgpt.com/c/{chat_id}",
                "provenance": "historical_candidate",
                "ownership_verified": False,
                "active_bound": active,
                "archive_state": "unverified",
                "eligible": False,
                "reason": (
                    "currently_bound"
                    if active
                    else "needs_content_verification"
                    if evidence or history
                    else "no_corroborating_receipts"
                ),
                "evidence": evidence,
                "historical_evidence": history,
            }
        )
    return {
        "schema_version": 1,
        "repo": str(repo),
        "active_bound_chat_ids": sorted(bound),
        "candidates": rows,
        "generated_utc": _utc_now(),
    }


def archive_queue_status(repo: Path) -> dict[str, Any]:
    value = _transition_record(_archive_queue_path(repo))
    items = value.get("items", [])
    if (not isinstance(items, list) or any(not isinstance(item, dict)
            or type(item.get("attempts", 0)) is not int or item.get("attempts", 0) < 0 for item in items)
            or len(archive.candidates([item.get("chat_id") for item in items])) != len(items)):
        raise BrowserError("invalid or duplicate archive queue entries")
    return {
        "schema_version": 1,
        "repo": str(repo.resolve()),
        "items": items,
        "updated_utc": value.get("updated_utc"),
    }


@_project_operation
def queue_verified_archives(
    repo: Path,
    *,
    candidate_ids: list[str] | None = None,
    apply: bool = False,
    predecessor_sha256: str | None = None,
) -> dict[str, Any]:
    if predecessor_sha256 is not None and (
        not isinstance(predecessor_sha256, str) or not re.fullmatch("[0-9a-f]{64}", predecessor_sha256)
        or not candidate_ids or len(candidate_ids) != 1
    ):
        raise BrowserError("a predecessor fingerprint requires a single archive target")
    inventory = chat_cleanup_inventory(repo, candidate_ids=candidate_ids)
    eligible = [row for row in inventory["candidates"] if row.get("eligible")]
    queue = archive_queue_status(repo)
    items = list(queue["items"])
    existing = {str(item.get("chat_id") or ""): item for item in items}
    queued: list[str] = []

    if apply:
        for row in eligible:
            chat_id = str(row["chat_id"])
            prior = existing.get(chat_id)
            if prior and prior.get("state") not in {"blocked_active", "blocked_unowned"}:
                if (predecessor_sha256 is not None and prior.get("state") in {"pending", "retry"}
                        and "predecessor_sha256" not in prior):
                    prior["predecessor_sha256"] = predecessor_sha256
                    queued.append(chat_id)
                continue
            item = {
                "chat_id": chat_id,
                "chat_url": row.get("chat_url"),
                "project_key": _project_key(repo),
                "state": "pending",
                "attempts": prior.get("attempts", 0) if prior else 0,
                "queued_utc": _utc_now(),
                "last_error": None,
            }
            if prior and "predecessor_sha256" in prior:
                item["predecessor_sha256"] = prior["predecessor_sha256"]
            elif predecessor_sha256 is not None:
                item["predecessor_sha256"] = predecessor_sha256
            if prior:
                items[items.index(prior)] = item
            else:
                items.append(item)
            existing[chat_id] = item
            queued.append(chat_id)
        if queued:
            _check_transitions(repo)
            _atomic_json(
                _archive_queue_path(repo),
                {"schema_version": 1, "items": items, "updated_utc": _utc_now()},
            )

    return {
        "dry_run": not apply,
        "eligible_chat_ids": [str(row["chat_id"]) for row in eligible],
        "queued_chat_ids": queued,
        "inventory": inventory,
        "queue": archive_queue_status(repo),
    }


def _chat_has_bootstrap_markers(
    target: cdp.Target,
    *,
    repo: Path,
    remote_url: str,
    control_branch: str,
) -> bool:
    if not handoff.repository_marker(remote_url):
        return False
    return _bootstrap_acknowledged(target, _bootstrap_header(repo, remote_url, control_branch))


def _verify_historical_chat_ownership(
    repo: Path,
    chat_url: str,
    *,
    port: int,
) -> dict[str, Any]:
    record = project_record(repo)
    remote_url = str(record.get("remote_url") or "")
    control_branch = str(record.get("control_branch") or "operator-control")
    if not remote_url:
        raise BrowserError("project browser record is missing remote_url")
    target = _find_chatgpt_target(port, chat_url)
    created = False
    if target is None:
        target = cdp.create_target(port, chat_url, background=True)
        created = True
    try:
        live, _ = wait_for_authenticated(
            port, chat_url=chat_url, timeout=30.0, target=target
        )
        check_destination(chat_url, live.url)
        if live.id != target.id:
            raise BrowserError("historical Chat tab changed")
        owned = _chat_has_bootstrap_markers(
            live,
            repo=repo,
            remote_url=remote_url,
            control_branch=control_branch,
        )
        return {
            "owned": owned,
            "chat_url": chat_url,
            "evidence": "bootstrap_markers" if owned else "bootstrap_markers_missing",
        }
    finally:
        if created:
            cdp.close_target(port, target.id)


@_project_operation
def verify_candidate_chat(
    repo: Path,
    chat_id: str,
) -> dict[str, Any]:
    repo = repo.resolve()
    archive.candidates([chat_id])
    if chat_id in _all_bound_chat_ids():
        return {
            "chat_id": chat_id,
            "verified": False,
            "reason": "currently_bound",
        }
    evidence = _candidate_receipt_evidence(repo, chat_id)
    history = _historical_chat_evidence(repo).get(chat_id, [])
    if not evidence and not history:
        return {
            "chat_id": chat_id,
            "verified": False,
            "reason": "no_corroborating_receipts_or_history",
        }
    status = ensure_browser_running(verify_auth=True)
    result = _verify_historical_chat_ownership(
        repo,
        f"https://chatgpt.com/c/{chat_id}",
        port=int(status["port"]),
    )
    if not result.get("owned"):
        return {
            "chat_id": chat_id,
            "verified": False,
            "reason": "bootstrap_markers_missing",
            "receipt_evidence": evidence,
            "historical_evidence": history,
        }
    _record_owned_chat(
        repo,
        f"https://chatgpt.com/c/{chat_id}",
        created_reason="historical_verified",
    )
    registry = _read_json(_owned_chat_registry_path(repo))
    chats = registry.get("chats") if isinstance(registry.get("chats"), list) else []
    for row in chats:
        if str(row.get("chat_id") or "") == chat_id:
            row["verified_from"] = (
                "bootstrap_markers_and_receipts" if evidence
                else "bootstrap_markers_and_history"
            )
            row["historical_evidence"] = history
            row["verified_utc"] = _utc_now()
            break
    registry["updated_utc"] = _utc_now()
    _atomic_json(_owned_chat_registry_path(repo), registry)
    return {
        "chat_id": chat_id,
        "verified": True,
        "reason": (
            "bootstrap_markers_and_receipts" if evidence
            else "bootstrap_markers_and_history"
        ),
        "receipt_evidence": evidence,
        "historical_evidence": history,
    }


class _PredecessorChanged(BrowserError):
    pass


def _verify_archive_activity(port: int, helper: cdp.Target, item: dict) -> None:
    try:
        tabs = [tab for tab in cdp.targets(port)
                if tab.id != helper.id and _chat_id(tab.url) == item["chat_id"]]
        if (len(tabs) == 1
                and _predecessor_fingerprint(tabs[0], item["chat_url"]) == item["predecessor_sha256"]):
            return
    except Exception as exc:
        raise _PredecessorChanged("cannot verify predecessor activity") from exc
    raise _PredecessorChanged("predecessor tab or conversation changed")


@_project_operation
def process_archive_queue(repo: Path, *, candidate_ids: list[str] | None = None) -> dict[str, Any]:
    repo = repo.resolve()
    selected = archive.candidates(candidate_ids)
    path = _archive_queue_path(repo)
    queue = archive_queue_status(repo)
    pending = [row for row in queue["items"] if row.get("state") in ("pending", "retry")
               and (candidate_ids is None or row["chat_id"] in selected)]
    if not pending:
        return queue

    _check_transitions(repo)
    key = _project_key(repo)
    registry_path = _owned_chat_registry_path(repo)
    registry = _transition_record(registry_path)
    owned = archive.owned(registry, repo, key)
    saved = request_fingerprint(queue)
    port = None

    def persist():
        nonlocal saved
        if request_fingerprint(archive_queue_status(repo)) != saved:
            raise BrowserSubmissionUncertain("archive queue changed during processing")
        queue["updated_utc"] = _utc_now()
        _atomic_json(path, {k: queue[k] for k in ("schema_version", "items", "updated_utc")})
        saved = request_fingerprint(queue)

    for item in pending:
        identity = item["chat_id"]
        row = owned.get(identity)
        if not row:
            item.update(state="blocked_unowned", last_error="missing verified Chat ownership")
        elif identity in _all_bound_chat_ids():
            item.update(state="blocked_active", last_error="chat is currently bound to a project")
        elif (item.get("project_key") != key or item.get("chat_url") != row["chat_url"]
              or row["archive_state"] != "active"):
            item.update(state="blocked_changed", last_error="archive target does not match active ownership")
        else:
            def recheck(*, before_click=True):
                _check_transitions(repo)
                if (identity in _all_bound_chat_ids() or _transition_record(registry_path) != registry
                        or request_fingerprint(archive_queue_status(repo)) != saved):
                    raise BrowserError("archive binding or reservation changed")
                if before_click and "predecessor_sha256" in item:
                    _verify_archive_activity(port, live, item)

            target = None
            try:
                item["attempts"] = int(item.get("attempts") or 0) + 1
                if port is None:
                    port = int(ensure_browser_running(verify_auth=True)["port"])
                url = row["chat_url"]
                created = cdp.create_target(port, url, background=True)
                live, _ = wait_for_authenticated(port, chat_url=url, timeout=30.0, target=created)
                check_destination(url, live.url)
                if live.id != created.id:
                    raise BrowserError("archive target tab changed")
                target = live
                recheck()
                item.update(state="dispatching", last_error=None)
                persist()
                if _archive_chat_via_ui(live, recheck=recheck) != "archive_confirmed":
                    raise BrowserSubmissionUncertain("archive click was not independently confirmed")
                try:
                    recheck(before_click=False)
                except BrowserError as exc:
                    raise BrowserSubmissionUncertain("archive evidence changed after the click") from exc
            except _PredecessorChanged as exc:
                item.update(state="blocked_changed", last_error=str(exc))
            except BrowserSubmissionUncertain:
                item.update(state="archive_uncertain", last_error="inspect the original archive action before retrying")
            except BrowserError as exc:
                item.update(state="retry", last_error=str(exc)[:512])
            except Exception as exc:
                state = "archive_uncertain" if item.get("state") == "dispatching" else "retry"
                item.update(state=state, last_error=type(exc).__name__)
            else:
                when = _utc_now()
                item.update(state="archived", archived_utc=when, last_error=None)
                row.update(archive_state="archived", archived_utc=when)
                registry["updated_utc"] = when
                _atomic_json(registry_path, registry)
            finally:
                if target is not None and item.get("state") not in {"dispatching", "archive_uncertain"}:
                    cdp.close_target(port, target.id)
        persist()
    return archive_queue_status(repo)


def _control_worktree_for_repo(repo: Path) -> Path:
    home = Path(
        os.environ.get("DO_AGAIN_HOME", str(Path.home() / ".do_again"))
    ).expanduser().resolve()
    return home / "projects" / _project_key(repo) / "control"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _build_rollover_checkpoint(
    repo: Path,
    record: dict[str, Any],
    *,
    token: str,
    objective: str = "Continue the existing Do Again automation goal from Git and receipts.",
) -> dict[str, Any]:
    return handoff.checkpoint(repo.resolve(), _control_worktree_for_repo(repo), record, token, objective, _utc_now())


def _rollover_needed(target: cdp.Target, *, planned_chars: int = 0, strict: bool = False,
                     threshold: int | None = None) -> bool:
    warning = _context_limit_warning(target, strict=True) if strict else _context_limit_warning(target)
    if warning:
        return True
    if threshold is None:
        threshold = load_config().get("rollover_char_threshold")
    if strict:
        if type(threshold) is not int or threshold < 20000 or type(planned_chars) is not int or planned_chars < 0:
            raise BrowserError("invalid review context allowance")
        return _conversation_pressure_chars(target, strict=True) + planned_chars >= threshold
    threshold = max(20000, int(threshold or 180000))
    return _conversation_pressure_chars(target) + min(planned_chars, threshold // 2) >= threshold


def _send_transition(repo, record, port, prompt, expected, path, *, checkpoint=None, revision=None, poll_head=None):
    previous = str(record.get("chat_url") or "")
    route = project_route(repo)
    reason = "rollover" if checkpoint is not None else "bootstrap"
    token = checkpoint["handoff_token"] if checkpoint is not None else secrets.token_hex(16)
    tx = {
        "schema_version": 1, "kind": reason, "handoff_token": token, "state": "prepared",
        "predecessor_chat_url": previous or None, "successor_chat_url": None,
        "created_utc": _utc_now(), "archive_state": "not_started",
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        "prompt_bytes": len(prompt.encode()), "required_route": route,
        "binding_sha256": request_fingerprint(handoff.binding_fields(record)),
    }
    if checkpoint is not None:
        tx.update(checkpoint_path=str(_checkpoint_path(repo, token)),
                  checkpoint_sha256=_sha256_file(_checkpoint_path(repo, token)))

    stored = _transition_record(path)
    opening = reserved = False

    def verify_storage():
        if request_fingerprint(_transition_record(path)) != request_fingerprint(stored):
            raise BrowserSubmissionUncertain("changed or lost chat transition record")

    def persist(state, **values):
        nonlocal stored
        verify_storage()
        tx.update(values, state=state, updated_utc=_utc_now())
        try:
            _atomic_json(path, tx)
        except OSError:
            if _transition_record(path) == tx:
                stored = tx.copy()
            raise
        stored = tx.copy()
        verify_storage()

    def check_binding(*, verify_source=False):
        current = project_record(repo)
        if (handoff.binding_fields(record) != handoff.binding_fields(current) or _bound_route(repo, current) != route
                or current.get("pending_handoff_token") != (token if opening else None)
                or current.get("transition_proofs") != record.get("transition_proofs")):
            raise BrowserError("project binding changed during chat transition")
        if checkpoint is not None:
            if _sha256_file(_checkpoint_path(repo, token)) != tx["checkpoint_sha256"]:
                raise BrowserError("rollover checkpoint changed during chat transition")
            if verify_source:
                control = _control_worktree_for_repo(repo)
                if handoff.rollover_head(repo, control, current, poll_head) != checkpoint["control_head"]:
                    raise BrowserError("control history changed during rollover")
                handoff.verify_source(repo, control, checkpoint, revision)
        return current

    current = check_binding()
    if stored.get("state") != "bound":
        persist("opening")
    _atomic_json(_project_record_path(repo), dict(current, pending_handoff_token=token))
    opening = True
    check_binding()
    verify_storage()
    try:
        created = cdp.create_target(port, CHATGPT_URL, background=True)
    except Exception as exc:
        raise BrowserSubmissionUncertain("inspect the pending Chat tab opening before retrying") from exc
    try:
        target, _ = wait_for_authenticated(port, chat_url=CHATGPT_URL, timeout=30.0, target=created)
        if target.id != created.id:
            raise BrowserError("successor Chat tab changed before dispatch")
        dispatch = {}

        def reserve():
            nonlocal reserved
            if reserved:
                raise BrowserSubmissionUncertain("reused chat transition reservation")
            check_binding(verify_source=True)
            verify_storage()
            tx["successor_target_id"] = target.id
            handoff.verify_transition_dispatch(tx, dispatch)
            reserved = True
            persist("dispatching", dispatch_reserved=True, dispatch=json.loads(json.dumps(dispatch)))
            check_binding(verify_source=True)

        def still_current():
            check_binding(verify_source=True)
            verify_storage()
            return reserved and tx["state"] == "dispatching" and tx.get("dispatch") == dispatch

        result = send_message(target, prompt, timeout=180.0, before_dispatch=reserve, before_press=still_current,
                              expected_chat_url=CHATGPT_URL, required_route=route,
                              evidence=dispatch, verify_reservation=True)
        if not reserved or tx["state"] != "dispatching":
            raise BrowserSubmissionUncertain("missing Chat transition reservation")
        verify_storage()
        check_binding()
        url = str(result.get("chat_url") or "")
        answer = str(result.get("response") or "").strip()
        if answer != expected:
            persist("failed", rejection="unexpected_reply", successor_chat_url=url or None)
            raise BrowserError("successor chat did not acknowledge the exact handoff token"
                               if checkpoint is not None else "ChatGPT bootstrap did not return the exact readiness marker")
        check_destination(CHATGPT_URL, url, after=True)
        if _chat_id(url) == _chat_id(previous) or _chat_id(url) in _all_bound_chat_ids():
            raise BrowserError("successor chat did not bind a distinct conversation URL")
        reply = hashlib.sha256(answer.encode()).hexdigest()
        accepted = dict(tx["dispatch"], accepted_chat_url=url, reply_sha256=reply, accepted_user_turns=1)
        if (request_fingerprint(dispatch) != request_fingerprint(accepted)
                or request_fingerprint(result.get("dispatch")) != request_fingerprint(accepted)):
            raise BrowserSubmissionUncertain("changed Chat transition dispatch evidence")
        handoff.verify_transition_dispatch(dict(tx, successor_chat_url=url, reply_sha256=reply), accepted, accepted=True)
        persist("successor_created", successor_chat_url=url, reply_sha256=reply, dispatch=accepted)
        persist("acknowledged")
        _record_owned_chat(repo, url, created_reason=reason, handoff_token=token)
        updated = dict(check_binding(verify_source=True), chat_url=url, updated_utc=_utc_now(), last_handoff_token=token)
        updated.pop("pending_handoff_token")
        updated["transition_proofs"] = {**record.get("transition_proofs", {}), reason: handoff.transition_identity(tx)}
        if route is not None:
            updated["required_chat_route"] = route
        if checkpoint is not None:
            updated.update(previous_chat_url=previous, rollover_count=int(record.get("rollover_count") or 0) + 1,
                           last_rollover_utc=_utc_now(), last_checkpoint_path=tx["checkpoint_path"])
        _verify_current_binding(repo, updated, tx, _bound_route(repo, updated))
        verify_storage()
        _atomic_json(_project_record_path(repo), updated)
        if project_record(repo) != updated:
            raise BrowserSubmissionUncertain("Chat transition binding did not persist")
        persist("bound", archive_state="pending" if previous else "not_applicable")
        return replace(target, url=url), updated, tx
    except Exception as exc:
        uncertain = isinstance(exc, BrowserSubmissionUncertain) or (reserved and tx["state"] != "failed")
        if tx["state"] not in {"failed", "bound"} and (uncertain or stored.get("state") != "bound"):
            persist("submission_uncertain" if uncertain else "failed", error_type=type(exc).__name__)
        if not uncertain:
            closed = cdp.close_target(port, created.id)
            if not reserved:
                if closed is not True:
                    raise BrowserSubmissionUncertain("inspect the unconfirmed Chat tab closure") from exc
                current = check_binding()
                verify_storage()
                current.pop("pending_handoff_token")
                _atomic_json(_project_record_path(repo), current)
            raise
        if isinstance(exc, BrowserSubmissionUncertain):
            raise
        raise BrowserSubmissionUncertain(
            "Chat transition reached dispatch. Inspect the recorded successor before retrying"
        ) from exc


def _check_predecessor(target, previous, *, refresh=False):
    check_destination(previous, target.url)
    state = _composer_state(target, "")
    check_destination(previous, state.get("url"))
    clear = state.get("empty") is True or refresh and state.get("no_editor") is True
    if state.get("busy") is not False or not clear:
        raise BrowserError("rollover requires an idle predecessor with no draft")
    return state


def _predecessor_fingerprint(target, previous):
    state = _check_predecessor(target, previous)
    users, last = state.get("users"), state.get("last_user_id")
    if type(users) is not int or users < 1 or not valid_turn_id(last) or not target.id:
        raise BrowserError("predecessor turn identity unavailable")
    return request_fingerprint(dict(tab=target.id, users=users, last_user_id=last, chat_id=_chat_id(previous)))


def _retire_predecessor(repo, transaction, port, old_target, target):
    previous = transaction["predecessor_chat_url"]
    try:
        registry = _transition_record(_owned_chat_registry_path(repo))
        previous_id = _chat_id(previous)
        owned = archive.owned(registry, repo, _project_key(repo))
        if previous_id not in owned or owned[previous_id]["chat_url"] != previous:
            transaction["archive_state"] = "blocked_unowned"
        elif previous_id in _all_bound_chat_ids():
            transaction["archive_state"] = "blocked_active"
        elif old_target is not None and old_target.id != target.id:
            expected = _predecessor_fingerprint(old_target, previous)
            queue_verified_archives(repo, candidate_ids=[previous_id], apply=True, predecessor_sha256=expected)
            items = process_archive_queue(repo, candidate_ids=[previous_id]).get("items", [])
            archived = next((row for row in items if row.get("chat_id") == previous_id), {})
            transaction["archive_state"] = archived.get("state") or "pending"
            if archived.get("last_error"):
                transaction["archive_error"] = archived["last_error"]
            if transaction["archive_state"] == "archived" and previous_id not in _all_bound_chat_ids():
                try:
                    if _predecessor_fingerprint(old_target, previous) != expected:
                        raise BrowserError("predecessor changed after archiving")
                except BrowserError:
                    transaction["archive_error"] = "preserved the original tab after an activity or destination change"
                else:
                    cdp.close_target(port, old_target.id)
    except Exception as exc:
        transaction.update(archive_state="retry", archive_error=f"{type(exc).__name__}: {exc}"[:512])
    path = _rollover_transaction_path(repo)
    current = _transition_record(path)
    if current.get("state") != "bound" or handoff.transition_identity(current) != handoff.transition_identity(transaction):
        raise BrowserSubmissionUncertain("changed Chat transition during predecessor retirement")
    transaction["updated_utc"] = _utc_now()
    _atomic_json(path, transaction)


@_project_operation
def _rollover_project_chat(
    repo: Path,
    record: dict[str, Any],
    *,
    port: int,
    old_target: cdp.Target | None = None,
    poll_head: handoff.PollHead | None = None,
) -> tuple[cdp.Target, dict[str, Any]]:
    _check_transitions(repo)
    remote = str(record.get("remote_url") or "")
    branch = str(record.get("control_branch") or "operator-control")
    previous = str(record.get("chat_url") or "")
    if not remote or not _chat_id(previous):
        raise BrowserError("project browser record is missing remote_url or bound chat")
    if old_target is not None:
        check_destination(previous, old_target.url)
    token = secrets.token_hex(16)
    control = _control_worktree_for_repo(repo)
    head = handoff.rollover_head(repo, control, record, poll_head)
    revision = handoff.control_revision(control)
    checkpoint = _build_rollover_checkpoint(repo, record, token=token)
    checkpoint["control_head"] = head
    checkpoint["durable_checkpoint_path"] = str(_checkpoint_path(repo, token))
    _atomic_json(_checkpoint_path(repo, token), checkpoint)
    prefix = _bootstrap_prompt(repo, remote, branch, readiness_marker=None)
    prompt = handoff.prompt(prefix, checkpoint)
    target, updated, tx = _send_transition(repo, record, port, prompt, "DO_AGAIN_HANDOFF_READY " + token,
                                           _rollover_transaction_path(repo), checkpoint=checkpoint, revision=revision,
                                           poll_head=poll_head)
    _retire_predecessor(repo, tx, port, old_target, target)
    return target, updated


def _project_key(repo: Path) -> str:
    return hashlib.sha256(str(repo.resolve()).encode("utf-8")).hexdigest()[:12]


def _project_record_path(repo: Path) -> Path:
    return browser_paths().projects / f"{_project_key(repo)}.json"


def project_record(repo: Path) -> dict[str, Any]:
    return _read_json(_project_record_path(repo))


@_project_operation
def register_project(
    repo: Path,
    *,
    remote_url: str | None = None,
    control_branch: str | None = None,
    chat_url: str | None = None,
) -> dict[str, Any]:
    repo = repo.resolve()
    value = project_record(repo)
    route = _bound_route(repo, value)
    if value.get("transition_proofs") or value.get("pending_handoff_token"):
        _check_transitions(repo)
        for field, new in (("chat_url", chat_url), ("remote_url", remote_url), ("control_branch", control_branch)):
            if new is not None and new != value.get(field):
                raise BrowserError("cannot replace a verified Chat binding during registration")
    if route is not None:
        value["required_chat_route"] = route
    value.update(
        {
            "schema_version": 1,
            "key": _project_key(repo),
            "repo": str(repo),
            "updated_utc": _utc_now(),
        }
    )
    if remote_url is not None:
        value["remote_url"] = remote_url
    if control_branch is not None:
        value["control_branch"] = control_branch
    if chat_url is not None:
        value["chat_url"] = chat_url
    _atomic_json(_project_record_path(repo), value)
    return value


def _bootstrap_header(repo: Path, remote_url: str, control_branch: str) -> str:
    return f"""Do Again automation workspace bootstrap.

Project: {repo.name}
Repository: {handoff.repository_marker(remote_url) or '[remote withheld]'}
Control branch: {control_branch}"""


def _bootstrap_prompt(
    repo: Path,
    remote_url: str,
    control_branch: str,
    *,
    readiness_marker: str | None = "DO_AGAIN_PROJECT_READY",
) -> str:
    prompt = _bootstrap_header(repo, remote_url, control_branch) + """

When development work is requested in this conversation, use the Do Again request/receipt loop for local execution. Submit scoped request JSON files under automation/do_again/requests on the control branch, read matching receipts under automation/do_again/receipts, inspect failures, and iterate until the goal is actually complete. Do not claim a local action succeeded without a receipt."""
    if readiness_marker:
        prompt += f"\n\nReply exactly: {readiness_marker}"
    return prompt


def _bootstrap_new_chat(repo: Path, record: dict, port: int) -> dict:
    prompt = _bootstrap_prompt(repo, record["remote_url"], record["control_branch"])
    _, updated, _ = _send_transition(repo, record, port, prompt, "DO_AGAIN_PROJECT_READY",
                                     _bootstrap_transaction_path(repo))
    return updated


@_project_operation
def ensure_project_chat(
    repo: Path,
    *,
    remote_url: str,
    control_branch: str,
) -> dict[str, Any]:
    repo = repo.resolve()
    saved, _ = _check_transitions(repo, recover=True)
    if saved.get("chat_url") and (saved.get("remote_url", remote_url) != remote_url
                                   or saved.get("control_branch", control_branch) != control_branch):
        raise BrowserError("cannot reuse a chat for a different repository or control branch")
    record = register_project(repo, remote_url=remote_url, control_branch=control_branch)
    chat_url = str(record.get("chat_url") or "")
    if chat_url and not _chat_id(chat_url):
        raise BrowserError("invalid project conversation")
    port = int(ensure_browser_running(verify_auth=True)["port"])
    if not chat_url:
        return _bootstrap_new_chat(repo, record, port)
    target = _find_chatgpt_target(port, chat_url)
    opening = None
    if target is None:
        from .exchange import reserve_target

        revision = request_fingerprint(handoff.binding_fields(record))
        try:
            opening = reserve_target(_project_browser_dir(repo), record["key"], revision, chat_url)
            target = cdp.create_target(port, chat_url, background=True)
        except Exception as exc:
            raise BrowserSubmissionUncertain("inspect the pending project tab opening") from exc
    live, _ = wait_for_authenticated(port, chat_url=chat_url, timeout=30.0, target=target)
    check_destination(chat_url, live.url)
    if target.id != live.id or _check_transitions(repo)[0] != record:
        raise BrowserSubmissionUncertain("project tab or binding changed during setup")
    if opening is not None:
        from .exchange import finish_target

        finish_target(*opening)
    return record


def _project_lease(root: Path, key: str, repo: Path | None = None) -> tuple[dict | None, int | None]:
    from ..service.runtime import read_browser_lease

    try:
        return read_browser_lease(root, key, repo, _pid_alive)
    except (OperatorError, OSError) as exc:
        raise BrowserError("cannot verify project browser lease") from exc


@_project_operation
@_shared_operation
def activate_project(repo: Path, *, daemon_pid: int | None = None) -> dict[str, Any]:
    repo = repo.resolve()
    root, key = browser_paths().root, _project_key(repo)
    pid = os.getpid() if daemon_pid is None else daemon_pid
    if type(pid) is not int or not 0 < pid < 2**31:
        raise BrowserError("invalid project browser owner")

    def require_available():
        owner = _project_lease(root, key, repo)[1]
        if owner is not None and (owner != pid or owner != os.getpid()):
            raise BrowserError("another process owns the project browser lease")

    require_available()
    value = register_project(repo)
    value.update(active=True, daemon_pid=pid, activated_utc=_utc_now())
    require_available()
    _atomic_json(root / "leases" / f"{key}.json", value)
    return value


@_shared_operation
def deactivate_project(repo: Path) -> dict[str, Any]:
    repo = repo.resolve()
    root, key = browser_paths().root, _project_key(repo)
    value, owner = _project_lease(root, key, repo)
    if owner is None or value is None:
        return {}
    if owner != os.getpid():
        raise BrowserError("another process owns the project browser lease")
    value.update(active=False, daemon_pid=None, deactivated_utc=_utc_now())
    _atomic_json(root / "leases" / f"{key}.json", value)
    return value


@_shared_operation
def active_projects() -> list[dict[str, Any]]:
    root = browser_paths().root
    keys = set()
    try:
        for directory in (root / "leases", root / "projects"):
            if control_stat(root, directory) is not None:
                keys.update(path.stem for path in directory.iterdir() if path.name.endswith(".json"))
    except (OperatorError, OSError) as exc:
        raise BrowserError("cannot enumerate project browser leases") from exc
    active: list[dict[str, Any]] = []
    for key in sorted(keys):
        value, owner = _project_lease(root, key)
        if value is None:
            raise BrowserError("project browser lease disappeared during inspection")
        if owner is not None:
            active.append(value)
    return active


@_shared_operation
def stop_if_unused() -> bool:
    if active_projects():
        return False
    stop_browser(force=True)
    return True


def running_port() -> int | None:
    """Observe the owned browser without starting, switching or closing it."""
    status = browser_status(verify_session=False)
    if status.get("running") is not True or status.get("auth_required") is not False:
        return None
    port = status.get("port")
    if type(port) is not int or not 0 < port < 65536:
        raise BrowserError("missing owned browser port")
    return port


@_project_operation
def notify_receipts(
    repo: Path,
    receipts: list[dict[str, Any]],
    *,
    before_dispatch: Callable[[str], None] | None = None,
    before_open: Callable[[str], None] | None = None,
    before_press: Callable[[], bool] | None = None,
    reuse_only: bool = False,
    evidence: dict | None = None,
    reservation_id: str | None = None,
    poll_head: handoff.PollHead | None = None,
) -> dict[str, Any]:
    return _notify(repo, receipts, single=False, before_dispatch=before_dispatch,
                   before_open=before_open, before_press=before_press, reuse_only=reuse_only,
                   evidence=evidence, reservation_id=reservation_id, poll_head=poll_head)


@_project_operation
def notify_receipt(repo: Path, receipt: dict[str, Any]) -> dict[str, Any]:
    return _notify(repo, [receipt], single=True)


def _notify(repo: Path, receipts: list[dict], *, single: bool,
            before_dispatch: Callable[[str], None] | None = None,
            before_open: Callable[[str], None] | None = None, reuse_only: bool = False,
            before_press: Callable[[], bool] | None = None,
            evidence: dict | None = None, reservation_id: str | None = None,
            poll_head: handoff.PollHead | None = None) -> dict:
    if not receipts:
        return {"response": "nothing_to_deliver", "chat_url": ""}
    route = project_route(repo)
    record = project_record(repo)
    chat_url = str(record.get("chat_url") or "")
    if not _chat_id(chat_url):
        raise BrowserError("project has no bound automation chat; run do-again setup")
    control_branch = str(record.get("control_branch", "operator-control"))
    if reservation_id is None:
        marker, message = compatibility(receipts, control_branch, single=single)
    else:
        if before_dispatch is None or before_press is None or evidence is None:
            raise BrowserSubmissionUncertain("missing durable receipt reservation")
        marker = marker_for([row["request_id"] for row in receipts])
        message, _ = challenge(receipts, control_branch, reservation_id, "notification")
    port = running_port() if reuse_only else int(ensure_browser_running(verify_auth=True)["port"])
    if port is None:
        raise BrowserError("waiting for the owned browser to recover")
    target = _find_chatgpt_target(port, chat_url)
    if target is None:
        if reuse_only:
            raise BrowserError("waiting for the bound conversation")
        if reservation_id is not None:
            if before_open is None:
                raise BrowserError("opening a receipt target needs a durable reservation")
            check_project_target(repo, chat_url, route)
            before_open(chat_url)
        target = cdp.create_target(port, chat_url, background=True)
    reserved = False

    def record_dispatch() -> None:
        nonlocal reserved
        check_project_target(repo, record["chat_url"], route)
        if str(project_record(repo).get("control_branch", "operator-control")) != control_branch:
            raise BrowserError("control branch changed before receipt notification")
        if evidence is not None:
            evidence["control_branch"] = control_branch
        if before_dispatch is not None:
            reserved = True
            before_dispatch(str(record["chat_url"]))

    def submit() -> dict:
        check_destination(record["chat_url"], target.url)
        if _page_contains(target, marker):
            return {"response": "marker_visible", "chat_url": target.url}
        return send_message(
            target, message, timeout=180.0, wait_for_response=False,
            expected_chat_url=record["chat_url"], required_route=route,
            before_dispatch=record_dispatch, before_press=before_press, evidence=evidence,
            verify_reservation=reservation_id is not None,
        )

    rollover = _context_limit_warning(target) if single else _rollover_needed(target)
    if rollover:
        _check_predecessor(target, chat_url)
        if _page_contains(target, marker):
            return {"response": "marker_visible", "chat_url": target.url}
        target, record = _rollover_project_chat(repo, record, port=port, old_target=target, poll_head=poll_head)
    target, _ = wait_for_authenticated(port, chat_url=record["chat_url"], timeout=30.0, target=target)
    try:
        return submit()
    except BrowserSubmissionUncertain:
        raise
    except BrowserError:
        if rollover or reserved or not _context_limit_warning(target):
            raise
        _check_predecessor(target, chat_url)
        if _page_contains(target, marker):
            return {"response": "marker_visible", "chat_url": target.url}
        target, record = _rollover_project_chat(repo, project_record(repo), port=port, old_target=target,
                                                poll_head=poll_head)
        return submit()
