from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
import shutil
import re
import subprocess
import sys
import time
import tomllib
from pathlib import Path

from .browser import (
    BrowserAuthRequired,
    BrowserError,
    archive_queue_status,
    chat_cleanup_inventory,
    queue_verified_archives,
    browser_self_test,
    browser_status,
    deactivate_project,
    discover_browser,
    ensure_browser_running,
    ensure_project_chat,
    process_archive_queue,
    verify_candidate_chat,
    project_record,
    setup_browser,
    stop_browser,
    stop_if_unused,
)
from .browser.errors import BrowserSubmissionUncertain
from .browser.handoff import repository_marker
from .platforms import detect_platform
from .browser.runtime import use_background_fallback, _find_chatgpt_target
from .commands.control import cancel_request, retry_request, verify_project
from .commands.isolated import add_isolated_commands, run_isolated
from .core.control import CONTROL_RECORD_BYTES, LEDGER_RECORD_BYTES, control_stat, read_journal
from .core.persistence import replace_bytes, reserve_bytes
from .core.control import read_record_bytes
from .core.progress import receipt_status
from .core.schema import OperatorError, valid_record_id
from .supervisor import admission
from .service.rollout import staged_upgrade
from .service.session_summary import build_summary, render_summary, save_summary, session_start
from .service.runtime import (
    ServiceError,
    _check_control_worktree,
    _control_address,
    _default_policy,
    _ensure_control_worktree,
    _ensure_remote_control_branch,
    browser_lease_pid,
    find_repo,
    require_ordinary_project,
    run_foreground,
    runtime_layout,
    service_status,
    stop_service,
    uninstall_service,
)


def doctor(path: str = ".", *, fix: bool = False) -> int:
    info = detect_platform()
    checks: dict[str, bool] = {
        "python": sys.version_info >= (3, 11),
        "git": shutil.which("git") is not None,
        "platform": info.supported,
    }
    repairs: list[str] = []
    actions: list[str] = []
    browser_error: str | None = None
    layout = None
    repo = None

    try:
        repo = find_repo(path)
        layout = runtime_layout(repo)
        checks["repo"] = True
    except ServiceError as exc:
        checks["repo"] = False
        actions.append(f"project: {exc}")

    if layout is not None and layout.embedded_chat:
        print("delivery_role=embedded_chat")
        print("embedded_admission=not_checked")
        if fix:
            checks["ordinary_repairs"] = False
            actions.append("Ordinary service repairs are disabled for embedded Chat projects.")
    elif layout is not None:
        service: dict[str, object] = {}
        try:
            service = service_status(repo)
            checks["service_status"] = True
        except ServiceError as exc:
            checks["service_status"] = False
            actions.append(f"service: {exc}")

        runtime_dirs = [
            layout.root,
            layout.state_dir,
            layout.stdout_log.parent,
        ]
        missing_dirs = [p for p in runtime_dirs if not p.is_dir()]
        checks["runtime_dirs"] = not missing_dirs
        if fix and missing_dirs:
            for directory in missing_dirs:
                directory.mkdir(parents=True, exist_ok=True)
            repairs.append("created missing runtime directories")
            checks["runtime_dirs"] = True

        control_ok = False
        present = os.path.lexists(layout.control_worktree)
        if present:
            try:
                _check_control_worktree(layout)
                control_ok = True
            except (ServiceError, OSError):
                actions.append("control_worktree: existing control worktree is dirty or unhealthy")
        checks["control_worktree"] = control_ok

        if fix and not present:
            try:
                head = _ensure_remote_control_branch(layout, create=False)
                _ensure_control_worktree(layout, head=head)
                repairs.append("created missing control worktree")
                checks["control_worktree"] = True
            except ServiceError as exc:
                actions.append(f"control_worktree: {exc}")
        elif not present:
            actions.append("control_worktree: run do-again doctor --fix to create it")

        if service:
            installed = bool(service.get("installed"))
            running = bool(service.get("running"))
            checks["service_installed"] = installed
            checks["service_running"] = running
            if not installed or not running:
                actions.append("Keep the service stopped pending guarded migration. Legacy activation is disabled.")

        if layout.browser_enabled:
            try:
                browser_binary = discover_browser()
                checks["browser"] = True
            except BrowserError as exc:
                checks["browser"] = False
                browser_binary = None
                browser_error = str(exc)
                actions.append(f"browser: {exc}")

            if browser_binary is not None:
                try:
                    session = browser_status(verify_session=True)
                    checks["browser_auth"] = session.get("session_ready") is True and not session.get("auth_required")
                    if not session.get("running"):
                        actions.append("browser_auth: browser is stopped, run do-again browser start")
                    elif session.get("auth_required"):
                        actions.append("browser_auth: run do-again browser login")
                    elif not checks["browser_auth"]:
                        actions.append("browser_auth: no live authenticated ChatGPT composer was observed")
                except BrowserError as exc:
                    checks["browser_auth"] = False
                    actions.append(f"browser_auth: {exc}")

    for key, ok in checks.items():
        print(f"{'OK' if ok else 'FAIL'} {key}")
    print(f"platform_name={info.name}")
    print(f"service_manager={info.service_manager}")
    if layout is not None:
        print(f"repo={layout.repo}")
        print(f"browser_enabled={layout.browser_enabled}")
    if layout is not None and layout.browser_enabled and 'browser_binary' in locals():
        if browser_binary is not None:
            print(f"browser_binary={browser_binary}")
        if browser_error:
            print(f"browser_fix={browser_error}")
    for value in repairs:
        print(f"FIXED {value}")
    for value in actions:
        print(f"ACTION {value}")

    return 0 if all(checks.values()) else 1


def _print_service_status(value: dict[str, object]) -> None:
    for key in (
        "platform",
        "service_manager",
        "repo",
        "label",
        "installed",
        "running",
        "stopped",
        "runtime_retained",
        "pid",
        "runtime_dir",
        "control_worktree",
    ):
        if key in value:
            print(f"{key}={value[key]}")


def status(path: str = ".") -> int:
    info = detect_platform()
    try:
        repo = find_repo(path)
    except ServiceError:
        print(f"platform={info.name}")
        print(f"service_manager={info.service_manager}")
        return 0
    try:
        value = service_status(repo)
        layout = runtime_layout(repo)
    except ServiceError as exc:
        print(f"do-again: {exc}", file=sys.stderr)
        return 1

    _print_service_status(value)
    if layout.embedded_chat:
        print("delivery_role=embedded_chat")
        print("embedded_admission=not_checked")
    print(f"browser_enabled={layout.browser_enabled}")
    if layout.browser_enabled:
        browser = browser_status(verify_session=True)
        record = project_record(repo)
        print(f"browser_running={browser.get('running')}")
        print(f"browser_mode={browser.get('mode')}")
        print(f"browser_authenticated={browser.get('authenticated')}")
        print(f"browser_session_ready={browser.get('session_ready')}")
        if record.get("chat_url"):
            print(f"automation_chat={record.get('chat_url')}")
        for name, fields in (
            ("browser_status", {"state": "browser_delivery_state", "pending_receipts": "browser_pending_receipts",
                                "error": "browser_delivery_error"}),
            ("liveness", {"state": "liveness_state", "progress_at": "liveness_last_progress",
                          "attempts": "liveness_recovery_attempts", "issue_report": "liveness_issue_report",
                          "issue_number": "liveness_issue_number"}),
            ("stale_request_blocked", {"request_id": "stale_request_id", "reason": "stale_request_reason"}),
        ):
            try:
                record = _journal_entry(layout.root, layout.state_dir / (name + ".json"))
            except OperatorError:
                print(f"{name}_evidence=unreadable")
                continue
            if record is None:
                continue
            if name == "stale_request_blocked" and record.get("request_id"):
                print("stale_request_blocked=true")
            for field, output in fields.items():
                if field in record and record[field] is not None:
                    print(f"{output}={record[field]}")
        if browser.get("auth_required"):
            print("browser_action=run do-again browser login")
    return 0


def init_project(path: str) -> int:
    target = Path(path).expanduser().resolve()
    config, policy = target / "do-again.toml", target / "do-again-policy.json"
    try:
        require_ordinary_project(target)
        target.mkdir(parents=True, exist_ok=True)
        if control_stat(target, policy) is None:
            reserve_bytes(policy, (json.dumps(_default_policy(), indent=2, sort_keys=True) + "\n").encode())
        if control_stat(target, config) is None:
            reserve_bytes(config, b'[do_again]\ncontrol_branch = "operator-control"\nremote = "origin"\n'
                                  b'policy = "do-again-policy.json"\nbrowser = true\n')
    except (OperatorError, OSError) as exc:
        print(f"do-again: init blocked: {exc}", file=sys.stderr)
        return 1
    print(str(config))
    return 0


def _set_browser_enabled(repo: Path, enabled: bool) -> None:
    require_ordinary_project(repo)
    config = repo / "do-again.toml"
    original = read_record_bytes(config)
    text = original.decode()
    settings = tomllib.loads(text)
    section = settings.get("do_again", {})
    if section.get("embedded_chat") or config.lstat().st_nlink != 1:
        raise ServiceError("browser setup requires an ordinary unaliased project")
    if section.get("browser") is enabled:
        return
    header = re.search(r"(?m)^[ \t]*\[do_again\][ \t]*(?:#.*)?(?:\r?\n|$)", text)
    if not header:
        raise ServiceError("do-again.toml is missing [do_again]")
    body = text[header.end():]
    boundary = re.search(r"(?m)^[ \t]*\[", body)
    segment = body[:boundary.start()] if boundary else body
    value = str(enabled).lower()
    edited, changed = re.subn(r"(?m)^([ \t]*browser[ \t]*=[ \t]*)(?:true|false)\b",
                              r"\g<1>" + value, segment, count=1)
    if not changed:
        newline = "\r\n" if "\r\n" in text else "\n"
        edited = ("" if header[0].endswith("\n") else newline) + f"browser = {value}" + newline + segment
    updated = text[:header.end()] + edited + body[len(segment):]
    section["browser"] = enabled
    if tomllib.loads(updated) != settings or read_record_bytes(config) != original:
        raise ServiceError("configuration changed or requires a manual browser setting")
    replace_bytes(config, updated.encode())


def setup_project(
    path: str = ".",
    *,
    install_background: bool = True,
    browser: bool = True,
    browser_mode: str = "auto",
) -> int:
    try:
        repo = find_repo(path)
        if install_background:
            admission.reject_legacy_runtime(repo)
            raise ServiceError("background installation is disabled")
        if init_project(str(repo)):
            return 1
        _set_browser_enabled(repo, browser)
        layout = runtime_layout(repo)
        if layout.embedded_chat or layout.browser_enabled is not browser:
            raise ServiceError("project browser setting changed during setup")
        remote_url = _control_address(layout)
        _ensure_remote_control_branch(layout, address=remote_url)

        browser_info: dict[str, object] | None = None
        chat_info: dict[str, object] | None = None
        if browser:
            browser_info = setup_browser(
                mode=browser_mode,
                run_iteration_test=False,
            )
            try:
                chat_info = ensure_project_chat(repo, remote_url=remote_url, control_branch=layout.branch)
            except BrowserSubmissionUncertain:
                raise
            except BrowserError:
                if browser_mode != "auto" or browser_info.get("mode") != "headless":
                    raise
                browser_info = use_background_fallback()
                chat_info = ensure_project_chat(repo, remote_url=remote_url, control_branch=layout.branch)

        value = service_status(repo)
    except (
        ServiceError,
        BrowserError,
        OperatorError,
        OSError,
        ValueError,
        subprocess.TimeoutExpired,
    ) as exc:
        print(f"do-again: setup failed: {exc}", file=sys.stderr)
        return 1

    print("SETUP_CONFIGURED")
    print("verification=not_run")
    print(f"repo={repo}")
    print(f"remote={layout.remote}")
    print(f"remote_url={repository_marker(remote_url) or '[withheld]'}")
    print(f"control_branch={layout.branch}")
    print(f"config={repo / 'do-again.toml'}")
    print(f"policy={repo / 'do-again-policy.json'}")
    print(f"browser_enabled={browser}")
    if browser_info is not None:
        print(f"browser_mode={browser_info.get('mode') or browser_info.get('resolved_mode')}")
        print(f"browser_running={browser_info.get('running')}")
        print(f"browser_authenticated={browser_info.get('authenticated')}")
    if chat_info is not None:
        print(f"automation_chat={chat_info.get('chat_url')}")
    print(f"background_installed={value.get('installed')}")
    print(f"background_running={value.get('running')}")
    print("next=do-again status")
    return 0


def _journal_files(root: Path, directory: Path) -> list[Path]:
    if control_stat(root, directory) is None:
        return []
    return sorted(path for path in directory.iterdir() if path.suffix == ".json")


def _journal_entry(root: Path, path: Path, *, limit: int = CONTROL_RECORD_BYTES) -> dict | None:
    info = control_stat(root, path)
    if info is None:
        return None
    if info.st_nlink != 1:
        raise OperatorError("aliased request evidence")
    return read_journal(path, "request evidence", limit=limit)


def request_history(path: str = ".", *, limit: int = 20) -> int:
    try:
        repo = find_repo(path)
        layout = runtime_layout(repo)
        control = layout.control_worktree
        root = layout.root.parent.parent
        requests_dir = control / "automation/do_again/requests"
        receipts_dir = control / "automation/do_again/receipts"
        rows: list[dict[str, object]] = []
        ids = {p.stem for folder in (requests_dir, receipts_dir) for p in _journal_files(root, folder)}
        for request_id in sorted(ids):
            if not valid_record_id(request_id):
                raise OperatorError("unsafe history record identity")
            saved = _journal_entry(root, requests_dir / f"{request_id}.json")
            result = _journal_entry(root, receipts_dir / f"{request_id}.json")
            if saved is not None and saved.get("request_id", request_id) != request_id:
                raise OperatorError("history request identity mismatch")
            if result is not None and receipt_status(request_id, saved, result) == "conflict":
                raise OperatorError("conflicting history receipt")
            request, receipt = saved or {}, result or {}
            stamp = str(
                receipt.get("finished_at_utc")
                or receipt.get("started_at_utc")
                or request.get("issued_at_utc")
                or ""
            )
            rows.append(
                {
                    "request_id": request_id,
                    "operation": receipt.get("operation") or request.get("operation"),
                    "state": receipt.get("state") or "pending",
                    "timestamp": stamp or None,
                }
            )
        rows.sort(key=lambda row: str(row.get("timestamp") or ""), reverse=True)
        if limit > 0:
            rows = rows[:limit]
        print(json.dumps({"repo": str(repo), "history": rows}, indent=2, sort_keys=True))
        return 0
    except (ServiceError, OperatorError, OSError) as exc:
        print(f"do-again: history: {exc}", file=sys.stderr)
        return 1


def trace_request(request_id: str, path: str = ".") -> int:
    try:
        if not valid_record_id(request_id):
            raise OperatorError("invalid request identity")
        repo = find_repo(path)
        layout = runtime_layout(repo)
        control = layout.control_worktree
        root = layout.root.parent.parent
        base = control / "automation/do_again"
        ledger_path = layout.state_dir / "ledger" / f"{request_id}.json"
        conflicts_dir = base / "conflicts"
        conflicts = []
        for entry in _journal_files(root, conflicts_dir):
            if entry.stem.startswith(request_id + "-"):
                value = _journal_entry(root, entry)
                if value is not None and value.get("request_id", request_id) == request_id:
                    conflicts.append(value)
        payload = {
            "repo": str(repo),
            "request_id": request_id,
            "request": _journal_entry(root, base / "requests" / f"{request_id}.json"),
            "claim": _journal_entry(root, base / "claims" / f"{request_id}.json"),
            "ledger": _journal_entry(root, ledger_path, limit=LEDGER_RECORD_BYTES),
            "receipt": _journal_entry(root, base / "receipts" / f"{request_id}.json"),
            "conflicts": conflicts,
        }
        for receipt in (payload["receipt"], (payload["ledger"] or {}).get("receipt")):
            if isinstance(receipt, dict) and receipt.get("state") == "cancelled":
                for field in ("reason", "error", "traceback"):
                    receipt.pop(field, None)
        if not any(
            payload[key]
            for key in ("request", "claim", "ledger", "receipt", "conflicts")
        ):
            print(f"do-again: trace: unknown request id: {request_id}", file=sys.stderr)
            return 2
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    except (ServiceError, OperatorError, OSError) as exc:
        print(f"do-again: trace: {exc}", file=sys.stderr)
        return 1


def _tail_text(path: Path, lines: int) -> str:
    if not path.is_file():
        return ""
    try:
        data = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    if lines <= 0:
        return "\n".join(data)
    return "\n".join(data[-lines:])


def show_logs(
    path: str = ".",
    *,
    follow: bool = False,
    lines: int = 100,
    stream: str = "both",
) -> int:
    try:
        repo = find_repo(path)
        layout = runtime_layout(repo)
        selected = []
        if stream in {"stdout", "both"}:
            selected.append(("stdout", layout.stdout_log))
        if stream in {"stderr", "both"}:
            selected.append(("stderr", layout.stderr_log))
        for label, log_path in selected:
            print(f"== {label}: {log_path} ==")
            tail = _tail_text(log_path, lines)
            if tail:
                print(tail)
        if not follow:
            return 0

        positions = {}
        for _, log_path in selected:
            try:
                positions[log_path] = log_path.stat().st_size
            except OSError:
                positions[log_path] = 0
        try:
            while True:
                for label, log_path in selected:
                    try:
                        with log_path.open("r", encoding="utf-8", errors="replace") as handle:
                            handle.seek(positions[log_path])
                            chunk = handle.read()
                            positions[log_path] = handle.tell()
                    except OSError:
                        continue
                    if chunk:
                        for line in chunk.rstrip("\n").splitlines():
                            print(f"[{label}] {line}", flush=True)
                time.sleep(0.5)
        except KeyboardInterrupt:
            return 0
    except ServiceError as exc:
        print(f"do-again: logs: {exc}", file=sys.stderr)
        return 1


def _service_action(action: str, path: str) -> int:
    report_since = layout = None
    try:
        repo = find_repo(path)
        if action in {"install", "start", "restart"}:
            admission.reject_legacy_runtime(repo)
            raise ServiceError("legacy service activation is disabled")
        if action not in {"stop", "uninstall"}:
            raise ServiceError(f"unsupported service action: {action}")
        try:
            layout = runtime_layout(repo)
            if action == "stop" and not layout.embedded_chat:
                report_since = session_start(layout)
        except (ServiceError, OperatorError, ValueError, OSError) as exc:
            print(f"do-again: optional project details unavailable: {exc}", file=sys.stderr)
        value = stop_service(repo) if action == "stop" else uninstall_service(repo)
        if (value.get("running") is not False or value.get("stopped") is not True or value.get("pid") is not None
                or action == "uninstall" and value.get("installed") is not False):
            raise ServiceError("service change is unconfirmed, retaining the project browser lease")
        if layout is not None and layout.browser_enabled:
            if browser_lease_pid(layout) is not None:
                raise ServiceError("a live browser owner remains, retaining the project lease")
            deactivate_project(repo)
            stop_if_unused()
    except (ServiceError, BrowserError, OperatorError, OSError) as exc:
        print(f"do-again: {exc}", file=sys.stderr)
        return 1
    _print_service_status(value)
    if layout is not None and report_since is not None:
        try:
            data = build_summary(layout, since=report_since)
            content = render_summary(data)
            require_ordinary_project(repo)
            saved = save_summary(layout, data, content)
            print("\n" + content + f"Saved recap: {saved}")
        except (OSError, ValueError, OperatorError, ServiceError) as exc:
            print(f"do-again: session recap unavailable: {exc}", file=sys.stderr)
    return 0


def project_summary(path: str = ".", *, hours: float = 24.0, json_output: bool = False) -> int:
    if not (0 < hours <= 24 * 365):
        print("do-again: summary: hours must be between 0 and 8760", file=sys.stderr)
        return 2
    try:
        repo = find_repo(path)
        layout = runtime_layout(repo)
        now = datetime.now(timezone.utc)
        data = build_summary(layout, since=now - timedelta(hours=hours), now=now)
        print(json.dumps(data, indent=2, sort_keys=True) if json_output else render_summary(data))
        return 0
    except (ServiceError, OSError, ValueError) as exc:
        print(f"do-again: summary: {exc}", file=sys.stderr)
        return 1


def list_projects() -> int:
    home = Path(
        os.environ.get("DO_AGAIN_HOME", str(Path.home() / ".do_again"))
    ).expanduser().resolve()
    projects_root = home / "projects"
    rows: list[tuple[str, str, str, str]] = []
    if not projects_root.is_symlink() and projects_root.is_dir():
        for project in sorted(projects_root.iterdir()):
            if project.is_symlink() or not project.is_dir():
                continue
            try:
                metadata = _journal_entry(home, project / "runtime.json")
            except OperatorError:
                continue
            if not metadata:
                continue
            repo_text = str(metadata.get("repo") or "")
            if not repo_text:
                continue
            repo = Path(repo_text)
            name = repo.name or repo_text
            service = "missing"
            try:
                value = service_status(repo)
                if value.get("running") is True:
                    service = "running"
                elif value.get("stopped", True) is not True:
                    service = "unconfirmed"
                elif value.get("installed"):
                    service = "stopped"
                else:
                    service = "not-installed"
            except Exception:
                service = "unavailable"

            browser = "off"
            if bool(metadata.get("browser_enabled")):
                record = project_record(repo)
                shared = browser_status(verify_session=False)
                if record.get("chat_url") and shared.get("running"):
                    # A running, authenticated browser is NOT proof that this
                    # project's bound conversation exists. This check is
                    # read-only and never creates a tab or sends a message.
                    try:
                        target = _find_chatgpt_target(
                            int(shared["port"]), str(record["chat_url"]))
                        browser = str(shared.get("mode") or "running") if target else "tab-missing"
                    except (BrowserError, KeyError, OSError, TypeError, ValueError):
                        browser = "unavailable"
                elif record.get("chat_url"):
                    browser = "stopped"
                else:
                    browser = "not-configured"
            rows.append((name, service, browser, repo_text))

    if not rows:
        print("No Do Again projects found.")
        return 0

    print("PROJECT\tSERVICE\tBROWSER\tREPOSITORY")
    for name, service, browser, repo in rows:
        print(f"{name}\t{service}\t{browser}\t{repo}")
    return 0


def _browser_action(action: str, *, mode: str = "auto") -> int:
    try:
        if action == "status":
            value = browser_status(verify_session=True)
            for key in (
                "configured", "running", "pid", "port", "mode",
                "profile_dir", "browser_binary", "authenticated",
                "session_ready", "auth_required", "chat_url", "error",
            ):
                if key in value:
                    print(f"{key}={value.get(key)}")
            return 2 if value.get("auth_required") or value.get("running") and value.get("session_ready") is not True else 0
        if action == "login":
            value = setup_browser(mode=mode, run_iteration_test=False)
            print(f"browser_mode={value.get('mode') or value.get('resolved_mode')}")
            print(f"browser_running={value.get('running')}")
            print(f"browser_authenticated={value.get('authenticated')}")
            return 0
        if action == "start":
            value = ensure_browser_running(verify_auth=True)
            print(f"browser_mode={value.get('mode')}")
            print(f"browser_running={value.get('running')}")
            print(f"browser_authenticated={value.get('authenticated')}")
            return 0
        if action == "stop":
            stop_browser(force=True)
            print("browser_running=False")
            return 0
        if action == "test":
            value = browser_self_test()
            print("BROWSER_TEST_OK")
            print(f"chat_url={value.get('chat_url')}")
            return 0
        raise BrowserError(f"unsupported browser action: {action}")
    except (BrowserError, BrowserAuthRequired) as exc:
        print(f"do-again: browser: {exc}", file=sys.stderr)
        return 1


def _chat_cleanup_action(
    action: str,
    path: str,
    *,
    candidates: list[str] | None = None,
    apply: bool = False,
) -> int:
    try:
        repo = find_repo(path)
        if action == "discover":
            value = chat_cleanup_inventory(repo, candidate_ids=candidates)
        elif action == "status":
            value = archive_queue_status(repo)
        elif action == "cleanup":
            value = queue_verified_archives(
                repo,
                candidate_ids=candidates,
                apply=apply,
            )
        elif action == "verify":
            rows = [
                verify_candidate_chat(repo, chat_id)
                for chat_id in (candidates or [])
            ]
            value = {"repo": str(repo), "results": rows}
        elif action == "run":
            value = process_archive_queue(repo, candidate_ids=candidates)
        else:
            raise BrowserError(f"unsupported chats action: {action}")
        print(json.dumps(value, indent=2, sort_keys=True))
        if action == "run":
            outcomes = {item["chat_id"]: item["state"] for item in value["items"]}
            selected = outcomes if candidates is None else candidates
            if any(outcomes.get(identity) != "archived" for identity in selected):
                return 2
        return 0
    except (BrowserError, ServiceError) as exc:
        print(f"do-again: chats: {exc}", file=sys.stderr)
        return 1


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="do-again",
        description="Policy-controlled local execution for AI coding agents.",
        epilog="Start here: do-again doctor",
    )
    sub = parser.add_subparsers(
        dest="command",
        metavar="{setup,verify,start,status,summary,history,trace,logs,cancel,retry,stop,restart,upgrade,list,doctor,browser}",
    )

    doctor_parser = sub.add_parser(
        "doctor", help="Check runtime prerequisites and optionally repair safe local state"
    )
    doctor_parser.add_argument("path", nargs="?", default=".")
    doctor_parser.add_argument(
        "--fix",
        action="store_true",
        help="Repair safe deterministic state only; never reinstall/restart services or bypass browser auth",
    )

    setup_parser = sub.add_parser(
        "setup",
        help="Configure the project with --no-service. The background installer is held",
    )
    setup_parser.add_argument("path", nargs="?", default=".")
    setup_parser.add_argument(
        "--no-service",
        action="store_true",
        help="Configure the Git branch and open a project conversation unless --no-browser is set",
    )
    setup_parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Skip the ChatGPT browser runtime",
    )
    setup_parser.add_argument(
        "--browser-mode",
        choices=("auto", "headless", "background"),
        default="auto",
        help="Advanced: choose browser runtime mode (default: auto)",
    )
    verify_parser = sub.add_parser(
        "verify",
        help="Verify the ChatGPT-to-control-to-local-to-receipt round trip",
    )
    verify_parser.add_argument("path", nargs="?", default=".")
    verify_parser.add_argument(
        "--timeout",
        type=float,
        default=90.0,
        help="Maximum seconds to wait for the end-to-end verification receipt",
    )
    status_parser = sub.add_parser("status", help="Show project, service, and browser status")
    status_parser.add_argument("path", nargs="?", default=".")
    summary_parser = sub.add_parser(
        "summary", help="Read a concise, receipt-grounded work recap without stopping the service"
    )
    summary_parser.add_argument("path", nargs="?", default=".")
    summary_parser.add_argument("--hours", type=float, default=24.0)
    summary_parser.add_argument("--json", action="store_true", help="Machine-readable local report")
    upgrade_parser = sub.add_parser(
        "upgrade",
        help="Inspect the copied service runtime and unresolved execution evidence",
    )
    upgrade_parser.add_argument("path", nargs="?", default=".")
    upgrade_parser.add_argument(
        "--apply",
        action="store_true",
        help="Report upgrade blockers. Legacy runtime changes remain disabled",
    )
    upgrade_parser.add_argument(
        "--offline",
        action="store_true",
        help="Assess a stopped service while preserving unclaimed requests",
    )
    history_parser = sub.add_parser(
        "history", help="Show recent durable Do Again request history"
    )
    history_parser.add_argument("path", nargs="?", default=".")
    history_parser.add_argument("--limit", type=int, default=20)
    trace_parser = sub.add_parser(
        "trace", help="Show request, claim, ledger, receipt, and conflict state"
    )
    trace_parser.add_argument("request_id")
    trace_parser.add_argument("path", nargs="?", default=".")
    logs_parser = sub.add_parser(
        "logs", help="Show agent logs; use --follow to stream new lines"
    )
    logs_parser.add_argument("path", nargs="?", default=".")
    logs_parser.add_argument("--follow", action="store_true")
    logs_parser.add_argument("--lines", type=int, default=100)
    logs_parser.add_argument(
        "--stream", choices=("stdout", "stderr", "both"), default="both"
    )
    cancel_parser = sub.add_parser(
        "cancel", help="Cancel a request only if it is still demonstrably unclaimed"
    )
    cancel_parser.add_argument("request_id")
    cancel_parser.add_argument("path", nargs="?", default=".")
    cancel_parser.add_argument("--reason", help="Reason recorded on the Git control branch. Omit private details.")
    retry_parser = sub.add_parser(
        "retry", help="Create or locate one linked retry of a verified failed or blocked request"
    )
    retry_parser.add_argument("request_id")
    retry_parser.add_argument("path", nargs="?", default=".")

    init_parser = sub.add_parser("init")
    init_parser.add_argument("path", nargs="?", default=".")

    for name, help_text in (
        ("start", "Legacy start is disabled"),
        ("stop", "Stop this project's Do Again runtime"),
        ("restart", "Legacy restart is disabled"),
    ):
        command = sub.add_parser(name, help=help_text)
        command.add_argument("path", nargs="?", default=".")

    sub.add_parser("list", help="Show all configured Do Again projects")

    for name, help_text in (("install", "Legacy installer held for guarded migration"),
                            ("uninstall", "Remove this project's service registration and preserve its runtime")):
        command = sub.add_parser(name, help=help_text)
        command.add_argument("path", nargs="?", default=".")

    chats_parser = sub.add_parser(
        "chats",
        help="Discover and safely clean up Do Again-owned automation chats",
    )
    chats_sub = chats_parser.add_subparsers(dest="chats_command", required=True)
    chats_discover = chats_sub.add_parser(
        "discover",
        help="Dry-run chat ownership/provenance inventory",
    )
    chats_discover.add_argument("path", nargs="?", default=".")
    chats_discover.add_argument("--candidate", action="append")
    chats_status = chats_sub.add_parser(
        "status",
        help="Show persisted archive queue status",
    )
    chats_status.add_argument("path", nargs="?", default=".")
    chats_verify = chats_sub.add_parser(
        "verify",
        help="Verify historical candidates using bootstrap markers plus receipts",
    )
    chats_verify.add_argument("path", nargs="?", default=".")
    chats_verify.add_argument("--candidate", action="append", required=True)
    chats_run = chats_sub.add_parser(
        "run",
        help="Process the persisted archive queue for verified-owned inactive chats",
    )
    chats_run.add_argument("path", nargs="?", default=".")
    chats_run.add_argument("--candidate", action="append", help="Limit processing to this queued conversation")
    chats_cleanup = chats_sub.add_parser(
        "cleanup",
        help="Queue verified-owned inactive chats; dry-run unless --apply is used",
    )
    chats_cleanup.add_argument("path", nargs="?", default=".")
    chats_cleanup.add_argument("--candidate", action="append")
    chats_cleanup.add_argument("--apply", action="store_true")

    run_parser = sub.add_parser("run")
    run_parser.add_argument("path", nargs="?", default=".")
    run_parser.add_argument("--once", action="store_true")

    browser_parser = sub.add_parser(
        "browser",
        help="Advanced browser runtime diagnostics and controls",
    )
    browser_sub = browser_parser.add_subparsers(dest="browser_command", required=True)
    browser_sub.add_parser("status", help="Inspect browser/session health")
    browser_sub.add_parser("start", help="Start the shared automation browser")
    browser_sub.add_parser("stop", help="Stop the shared automation browser")
    browser_sub.add_parser("test", help="Run a one-message ChatGPT browser self-test")
    browser_login = browser_sub.add_parser(
        "login",
        help="Sign in to the dedicated profile without sending a message",
    )
    browser_login.add_argument(
        "--mode",
        choices=("auto", "headless", "background"),
        default="auto",
    )
    browser_login.add_argument("--skip-test", action="store_true", help=argparse.SUPPRESS)

    cycle = sub.add_parser("isolated-cycle", help="Explicit offline patch+test experiment (not autonomous planning)")
    cycle.add_argument("manifest", type=Path)
    cycle.add_argument("--repo", type=Path, default=Path("."))
    cycle.add_argument("--image", required=True, help="Preinstalled container image pinned to @sha256 digest")
    cycle.add_argument("--output", type=Path, required=True)

    add_isolated_commands(sub)

    args = parser.parse_args()
    if args.command is None:
        parser.print_help()
        return 0
    if args.command == "isolated-cycle":
        from .service.isolated_cycle import run_isolated_cycle
        try:
            manifest = read_journal(args.manifest, "isolated patch manifest")
            result = run_isolated_cycle(args.repo, manifest, image=args.image, output_dir=args.output)
        except (OperatorError, OSError, ValueError, subprocess.SubprocessError) as exc:
            print(f"do-again: isolated cycle blocked: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    if args.command.startswith("isolated-"):
        return run_isolated(args)
    if args.command == "doctor":
        return doctor(args.path, fix=args.fix)
    if args.command == "setup":
        return setup_project(
            args.path,
            install_background=not args.no_service,
            browser=not args.no_browser,
            browser_mode=args.browser_mode,
        )
    if args.command == "verify":
        return verify_project(args.path, timeout_seconds=args.timeout)
    if args.command == "status":
        return status(args.path)
    if args.command == "summary":
        return project_summary(args.path, hours=args.hours, json_output=args.json)
    if args.command == "upgrade":
        try:
            value = staged_upgrade(args.path, apply=args.apply, offline=args.offline)
        except ServiceError as exc:
            print(f"do-again: upgrade: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(value, indent=2, sort_keys=True))
        return 0 if value.get("applied") or not args.apply else 2
    if args.command == "history":
        return request_history(args.path, limit=args.limit)
    if args.command == "trace":
        return trace_request(args.request_id, args.path)
    if args.command == "logs":
        return show_logs(
            args.path,
            follow=args.follow,
            lines=args.lines,
            stream=args.stream,
        )
    if args.command == "cancel":
        return cancel_request(args.request_id, args.path, reason=args.reason)
    if args.command == "retry":
        return retry_request(args.request_id, args.path)
    if args.command == "list":
        return list_projects()
    if args.command == "init":
        return init_project(args.path)
    if args.command in {"start", "stop", "restart", "install", "uninstall"}:
        return _service_action(args.command, args.path)
    if args.command == "browser":
        return _browser_action(args.browser_command, mode=getattr(args, "mode", "auto"))
    if args.command == "chats":
        return _chat_cleanup_action(
            args.chats_command,
            args.path,
            candidates=getattr(args, "candidate", None),
            apply=bool(getattr(args, "apply", False)),
        )
    if args.command == "run":
        try:
            return run_foreground(args.path, once=args.once)
        except ServiceError as exc:
            print(f"do-again: {exc}", file=sys.stderr)
            return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
