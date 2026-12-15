from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
import shutil
import re
import subprocess
import sys
import time
import uuid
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
from .browser import cdp, runtime as browser_runtime
from .browser.errors import BrowserSubmissionUncertain
from .platforms.detect import detect_platform
from .browser.runtime import send_message, use_background_fallback, _find_chatgpt_target, _assistant_snapshot
from .core import read_canary
from .core.persistence import reserve_bytes, sync_directory
from .core.control import (
    CANCELLATION_BYTES, cancellation_status, control_stat, read_record, single_path_commit, valid_cancellation,
)
from .core.progress import STOP_STATES, queue_snapshot, receipt_status
from .core.schema import OperatorError, REQUEST_ID_RE, canonical_json, parse_utc, request_fingerprint, unique_object, validate_request
from .service import wakes
from .supervisor import admission
from .service.isolated_cycle import FIXED_TEST_SUITES
from .service.rollout import staged_upgrade
from .service.session_summary import build_summary, render_summary, save_summary, session_start
from .service.runtime import (
    ServiceError,
    _default_policy,
    _ensure_control_worktree,
    _ensure_remote_control_branch,
    find_repo,
    install_service,
    restart_service,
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

    if layout is not None:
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
        if layout.control_worktree.exists():
            probe = subprocess.run(
                ["git", "-C", str(layout.control_worktree), "rev-parse", "--show-toplevel"],
                text=True,
                capture_output=True,
            )
            if probe.returncode == 0:
                dirty = subprocess.run(
                    ["git", "-C", str(layout.control_worktree), "status", "--porcelain"],
                    text=True,
                    capture_output=True,
                )
                control_ok = dirty.returncode == 0 and not dirty.stdout.strip()
                if not control_ok:
                    actions.append("control_worktree: existing control worktree is dirty or unhealthy")
        checks["control_worktree"] = control_ok

        if fix and not control_ok and not layout.control_worktree.exists():
            try:
                _ensure_remote_control_branch(layout)
                _ensure_control_worktree(layout)
                repairs.append("created missing control worktree")
                checks["control_worktree"] = True
            except ServiceError as exc:
                actions.append(f"control_worktree: {exc}")
        elif not control_ok and not layout.control_worktree.exists():
            actions.append("control_worktree: run do-again doctor --fix to create it")

        if service:
            installed = bool(service.get("installed"))
            running = bool(service.get("running"))
            checks["service_installed"] = installed
            checks["service_running"] = running
            if not installed:
                actions.append("service: run do-again install")
            elif not running:
                actions.append("service: run do-again start")
            # Never auto-install/restart here: those copy/replace runtime and are explicit lifecycle actions.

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
                    shared = browser_status(verify_session=False)
                    if shared.get("running"):
                        session = browser_status(verify_session=True)
                        authenticated = bool(session.get("authenticated"))
                        checks["browser_auth"] = authenticated
                        if not authenticated:
                            actions.append("browser_auth: run do-again browser login")
                    else:
                        checks["browser_auth"] = False
                        actions.append("browser_auth: browser is stopped; run do-again browser start")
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
    print(f"browser_enabled={layout.browser_enabled}")
    if layout.browser_enabled:
        shared = browser_status(verify_session=False)
        browser = browser_status(verify_session=bool(shared.get("running")))
        record = project_record(repo)
        print(f"browser_running={browser.get('running')}")
        print(f"browser_mode={browser.get('mode')}")
        print(f"browser_authenticated={browser.get('authenticated')}")
        print(f"browser_session_ready={browser.get('session_ready')}")
        if record.get("chat_url"):
            print(f"automation_chat={record.get('chat_url')}")
        delivery_path = layout.state_dir / "browser_status.json"
        if delivery_path.is_file():
            try:
                delivery = json.loads(delivery_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                delivery = {}
            if isinstance(delivery, dict):
                print(f"browser_delivery_state={delivery.get('state')}")
                print(f"browser_pending_receipts={delivery.get('pending_receipts', 0)}")
                if delivery.get("error"):
                    print(f"browser_delivery_error={delivery.get('error')}")
        liveness_path = layout.state_dir / "liveness.json"
        if liveness_path.is_file():
            try:
                liveness = json.loads(liveness_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                liveness = {}
            if isinstance(liveness, dict):
                print(f"liveness_state={liveness.get('state', 'unknown')}")
                print(f"liveness_last_progress={liveness.get('progress_at')}")
                print(f"liveness_recovery_attempts={liveness.get('attempts', 0)}")
                if liveness.get("issue_report"):
                    print(f"liveness_issue_report={liveness['issue_report']}")
                if liveness.get("issue_number"):
                    print(f"liveness_issue_number={liveness['issue_number']}")
        stale_path = layout.state_dir / "stale_request_blocked.json"
        if stale_path.is_file():
            try:
                stale = json.loads(stale_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                stale = {}
            if isinstance(stale, dict) and stale.get("request_id"):
                print("stale_request_blocked=true")
                print(f"stale_request_id={stale['request_id']}")
                print(f"stale_request_reason={stale.get('reason', 'unknown')}")
        if browser.get("auth_required"):
            print("browser_action=run do-again setup")
    return 0


def init_project(path: str) -> int:
    target = Path(path).expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)
    config = target / "do-again.toml"
    policy = target / "do-again-policy.json"

    if not policy.exists():
        policy.write_text(
            json.dumps(_default_policy(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    if not config.exists():
        config.write_text(
            '[do_again]\n'
            'control_branch = "operator-control"\n'
            'remote = "origin"\n'
            'policy = "do-again-policy.json"\n'
            'browser = true\n',
            encoding="utf-8",
        )
    print(str(config))
    return 0


def _set_browser_enabled(repo: Path, enabled: bool) -> None:
    config = repo / "do-again.toml"
    text = config.read_text(encoding="utf-8")
    value = "true" if enabled else "false"
    if re.search(r"(?m)^browser\s*=\s*(?:true|false)\s*$", text):
        text = re.sub(
            r"(?m)^browser\s*=\s*(?:true|false)\s*$",
            f"browser = {value}",
            text,
            count=1,
        )
    else:
        marker = "[do_again]\n"
        if marker not in text:
            raise ServiceError("do-again.toml is missing [do_again]")
        text = text.replace(marker, marker + f"browser = {value}\n", 1)
    config.write_text(text, encoding="utf-8")


def _check_remote(repo: Path, remote: str) -> str:
    url = subprocess.run(
        ["git", "-C", str(repo), "remote", "get-url", remote],
        text=True,
        capture_output=True,
    )
    if url.returncode != 0 or not url.stdout.strip():
        raise ServiceError(
            f"Git remote {remote!r} is not configured; add a remote before running setup"
        )

    probe = subprocess.run(
        ["git", "-C", str(repo), "ls-remote", remote, "HEAD"],
        text=True,
        capture_output=True,
        timeout=30,
    )
    if probe.returncode != 0:
        detail = (probe.stderr or probe.stdout).strip()
        raise ServiceError(f"cannot reach Git remote {remote!r}: {detail}")
    return url.stdout.strip()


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
            # Never log in, create chats, mutate project configuration or
            # claim setup success when the shipped background executor is
            # intentionally disabled. This is a readiness check, not a
            # fallback to the unsafe legacy runner.
            admission.reject_legacy_runtime(repo)
        init_project(str(repo))
        _set_browser_enabled(repo, browser)
        layout = runtime_layout(repo)
        remote_url = _check_remote(repo, layout.remote)
        _ensure_remote_control_branch(layout)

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

        if install_background:
            value = install_service(repo)
            if not value.get("installed") or not value.get("running"):
                raise ServiceError("background service did not start; run do-again status for diagnostics")
            if browser:
                browser_info = ensure_browser_running(verify_auth=True)
        else:
            value = service_status(repo)
    except (
        ServiceError,
        BrowserError,
        BrowserAuthRequired,
        OperatorError,
        subprocess.TimeoutExpired,
    ) as exc:
        print(f"do-again: setup failed: {exc}", file=sys.stderr)
        return 1

    print("SETUP_CONFIGURED")
    print("verification=not_run")
    print(f"repo={repo}")
    print(f"remote={layout.remote}")
    print(f"remote_url={remote_url}")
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
    if install_background:
        print(f"background_installed={value.get('installed')}")
        print(f"background_running={value.get('running')}")
        print("next=do-again status")
    else:
        print("background_installed=false")
        print("next=do-again run")
    return 0


def _verification_git(layout, *args, timeout=10.0):
    return subprocess.run(["git", "-C", str(layout.control_worktree), *args], capture_output=True,
                          timeout=timeout, env=dict(os.environ, GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1",
                                                    GIT_TERMINAL_PROMPT="0"))


def _verification_binding(layout) -> dict:
    record = project_record(layout.repo)
    url = str(record.get("chat_url") or "")
    if not browser_runtime._chat_id(url):
        raise ServiceError("project has no bound automation chat; run do-again setup")
    remote = _verification_git(layout, "remote", "get-url", layout.remote)
    if (remote.returncode or not remote.stdout.strip() or record.get("remote_url") != remote.stdout.decode().strip()
            or record.get("control_branch") != layout.branch or record.get("repo") != str(layout.repo)):
        raise ServiceError("verification project, remote or control branch differs from the bound chat")
    return dict(project=str(layout.repo), control=str(layout.control_worktree), branch=layout.branch,
                remote=record["remote_url"], chat_url=url, route=browser_runtime.project_route(layout.repo))


def _verification_request(rid: str, issued: datetime) -> dict:
    return dict(schema_version=1, request_id=rid, operation="status", issued_at_utc=issued.isoformat(),
                expires_at_utc=(issued + timedelta(minutes=5)).isoformat(), args={}, expected={},
                limits={"timeout_seconds": 30})


def _verification_prompt(request: dict, branch: str) -> str:
    return (
        "Do Again setup verification. Create exactly one control request at "
        f"automation/do_again/requests/{request['request_id']}.json on {branch} "
        "with this exact JSON, then do not create any other request for this verification: "
        + json.dumps(request, sort_keys=True)
    )


def _verification_target(chat_url: str, timeout: float):
    browser = ensure_browser_running(verify_auth=True)
    port = int(browser.get("port") or 0)
    if not port:
        raise BrowserError("automation browser did not report a CDP port")
    target = _find_chatgpt_target(port, chat_url)
    if target is None:
        target = cdp.create_target(port, chat_url, background=True)
    context_deadline = time.monotonic() + 20
    while True:
        try:
            ready = cdp.evaluate(target, "document.readyState", timeout=5.0)
            if ready in {"interactive", "complete"}:
                break
        except BrowserError as exc:
            if not any(part in str(exc) for part in (
                "Cannot find default execution context", "Execution context was destroyed",
            )):
                raise
        if time.monotonic() >= context_deadline:
            raise BrowserError("ChatGPT tab did not become ready. No verification prompt was sent.")
        time.sleep(0.4)
    idle_deadline = time.monotonic() + min(timeout, 45.0)
    while True:
        snapshot = _assistant_snapshot(target)
        if not isinstance(snapshot, dict) or type(snapshot.get("busy")) is not bool:
            raise BrowserError("ChatGPT activity is unknown. No verification prompt was sent.")
        if not snapshot["busy"]:
            return target
        if time.monotonic() >= idle_deadline:
            raise BrowserError("ChatGPT is still generating. No verification prompt was sent.")
        time.sleep(1.0)


def _verification_authority(layout) -> str:
    if service_status(layout.repo).get("running") is not True:
        raise ServiceError("a new verification requires the approved background service to be running")
    try:
        return request_fingerprint(admission.require_active(layout.repo, timeout=3.0))
    except OperatorError as exc:
        raise ServiceError("verification requires active project admission") from exc


def _send_verification(layout, binding: dict, pending: Path, timeout: float) -> None:
    authority = _verification_authority(layout)
    target = _verification_target(binding["chat_url"], timeout)
    request = _verification_request("verify-" + uuid.uuid4().hex[:16], datetime.now(timezone.utc))
    prompt = _verification_prompt(request, layout.branch)
    identity = dict(schema_version=1, request=request, binding_sha256=request_fingerprint(binding), authority_sha256=authority,
                    prompt_sha256=hashlib.sha256(prompt.encode()).hexdigest())
    evidence = {}

    def reserve() -> None:
        if (runtime_layout(layout.repo) != layout or _verification_binding(layout) != binding
                or _verification_authority(layout) != authority):
            raise ServiceError("verification destination or service changed before dispatch")
        if (not wakes.verified_dispatch(dict(identity, binding=binding), evidence)
                or not evidence.get("target_id") or evidence["target_id"] != target.id):
            raise BrowserError("verification lacks exact Chat route, tab or prompt evidence")
        proof = {key: evidence[key] for key in ("observed_route", "required_route", "prior_matches", "prompt_sha256")}
        row = dict(identity, dispatch=proof, dispatch_sha256=request_fingerprint(evidence))
        reserve_bytes(pending, canonical_json(dict(row, reservation_sha256=request_fingerprint(row))) + b"\n")

    try:
        send_message(target, prompt, timeout=180.0, wait_for_response=False, expected_chat_url=binding["chat_url"],
                     required_route=binding["route"], evidence=evidence, before_dispatch=reserve, verify_reservation=True)
        if not pending.exists():
            raise BrowserSubmissionUncertain("missing verification reservation")
    except (BrowserSubmissionUncertain, TimeoutError, OSError) as exc:
        if not pending.exists():
            reserve_bytes(pending, canonical_json(identity) + b"\n")
        raise ServiceError("verification submission is uncertain. Re-run verify to reconcile without sending.") from exc


def _pending_request(row: dict, binding: dict) -> dict:
    request = row.get("request")
    rid = request.get("request_id") if isinstance(request, dict) else None
    if (not isinstance(rid, str) or not re.fullmatch(r"verify-[0-9a-f]{16}", rid)
            or type(row.get("schema_version")) is not int or row["schema_version"] != 1
            or not re.fullmatch(r"[a-f0-9]{64}", str(row.get("authority_sha256")))
            or not re.fullmatch(r"[a-f0-9]{64}", str(row.get("dispatch_sha256")))
            or row.get("binding_sha256") != request_fingerprint(binding)
            or row.get("reservation_sha256") != request_fingerprint({k: v for k, v in row.items() if k != "reservation_sha256"})
            or not isinstance(row.get("dispatch"), dict)):
        raise ServiceError("unresolved or changed setup verification. Inspect the private verification journal.")
    expected = _verification_request(rid, parse_utc(request.get("issued_at_utc")))
    prompt = _verification_prompt(expected, binding["branch"])
    if (request_fingerprint(request) != request_fingerprint(expected)
            or hashlib.sha256(prompt.encode()).hexdigest() != row.get("prompt_sha256")
            or not wakes.verified_dispatch(dict(row, binding=binding), dict(row["dispatch"], chat_url=binding["chat_url"]))):
        raise ServiceError("verification reservation does not match this request, prompt or Chat route")
    return expected


def _verification_records(layout, rid: str, remaining: float, *, kinds=("requests", "receipts")) -> tuple[str, dict]:
    ref = f"refs/remotes/{layout.remote}/{layout.branch}"
    fetched = _verification_git(layout, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", layout.remote,
                                f"refs/heads/{layout.branch}:{ref}", timeout=min(30.0, remaining))
    if fetched.returncode:
        return "", {}
    rev = _verification_git(layout, "rev-parse", "--verify", ref + "^{commit}")
    head = rev.stdout.strip().decode()
    if rev.returncode or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", head):
        raise ServiceError("verification fetch returned an invalid control commit")
    return head, _control_records_at(layout, head, rid, kinds)


def _control_records_at(layout, head: str, rid: str, kinds) -> dict:
    paths = {f"automation/do_again/{kind}/{rid}.json": kind for kind in kinds}
    listed = _verification_git(layout, "ls-tree", "-lz", head, "--", *paths)
    if listed.returncode:
        raise ServiceError("verification could not inspect the fetched control commit")
    records = {}
    for entry in listed.stdout.split(b"\0")[:-1]:
        meta, filename = entry.split(b"\t", 1)
        mode, kind, oid, size = meta.split()
        key = paths.get(filename.decode())
        limit = CANCELLATION_BYTES if key == "cancellations" else 1_048_576
        if (mode != b"100644" or kind != b"blob" or not key or key in records or int(size) > limit):
            raise ServiceError("verification requires bounded ordinary Git records")
        obj = _verification_git(layout, "cat-file", "blob", oid.decode())
        if obj.returncode or len(obj.stdout) != int(size):
            raise ServiceError("verification could not read the exact control record")
        records[key] = json.loads(obj.stdout, object_pairs_hook=unique_object)
    return records


def _verification_receipt(layout, request: dict, timeout: float) -> tuple[str, dict]:
    rid = request["request_id"]
    fingerprint = request_fingerprint(request)
    deadline = time.monotonic() + timeout
    seen = False
    while (remaining := deadline - time.monotonic()) > 0:
        head, records = _verification_records(layout, rid, remaining)
        if records and request_fingerprint(records.get("requests")) != fingerprint:
            raise ServiceError("verification needs the exact original request in the same commit as its receipt")
        seen = seen or "requests" in records
        if "receipts" in records:
            receipt = records["receipts"]
            ledger = read_record(layout.state_dir / "ledger" / f"{rid}.json")
            result = receipt.get("result") if isinstance(receipt, dict) else None
            if (not isinstance(receipt, dict) or receipt_status(rid, request, receipt) != "matched"
                    or receipt.get("operation") != "status" or ledger.get("state") != "terminal"
                    or ledger.get("request_fingerprint") != fingerprint
                    or request_fingerprint(ledger.get("receipt")) != request_fingerprint(receipt)):
                raise ServiceError("verification requires a matching execution ledger and Git receipt")
            if receipt["state"] == "succeeded" and (
                    not isinstance(result, dict) or result.get("operation") != "status"
                    or result.get("request_fingerprint") != fingerprint or receipt.get("error")
                    or not isinstance(result.get("result"), dict)):
                raise ServiceError("verification success lacks a bound status result")
            if receipt["state"] == "succeeded":
                started = parse_utc(receipt.get("started_at_utc"))
                finished = parse_utc(receipt.get("finished_at_utc"))
                if (not parse_utc(request["issued_at_utc"]) <= started <= parse_utc(request["expires_at_utc"])
                        or not started <= finished <= datetime.now(timezone.utc) + timedelta(minutes=5)):
                    raise ServiceError("verification status execution times do not match the request")
            return head, receipt
        time.sleep(max(0, min(1.0, deadline - time.monotonic())))
    missing = "receipt" if seen else "control request"
    raise ServiceError(f"verification timed out awaiting the {missing}. Re-run verify to check {rid} without sending.")


def verify_project(path: str = ".", *, timeout_seconds: float = 90.0) -> int:
    try:
        repo = find_repo(path)
        layout = runtime_layout(repo)
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ServiceError("verification timeout must be finite and positive")
        root = layout.state_dir / "verification"
        if layout.state_dir.is_symlink() or root.is_symlink():
            raise ServiceError("indirect verification state")
        pending = root / "pending.json"
        if not layout.browser_enabled and not pending.exists():
            raise ServiceError("end-to-end verification requires browser automation; enable it with do-again setup")
        with browser_runtime._file_lock(root / "verify.lock", timeout=0):
            binding = _verification_binding(layout)
            if not pending.exists() and not pending.is_symlink():
                if not layout.browser_enabled:
                    raise ServiceError("verification requires browser automation")
                _send_verification(layout, binding, pending, timeout_seconds)
            row = read_record(pending)
            request = _pending_request(row, binding)
            rid = request["request_id"]
            head, receipt = _verification_receipt(layout, request, timeout_seconds)
            if (_verification_binding(layout) != binding or runtime_layout(repo) != layout
                    or request_fingerprint(read_record(pending)) != request_fingerprint(row)):
                raise ServiceError("verification binding or journal changed during reconciliation")
            result = dict(row, receipt_sha256=request_fingerprint(receipt), state=receipt["state"])
            history = root / f"{rid}.json"
            try:
                reserve_bytes(history, canonical_json(dict(result, control_head=head)) + b"\n")
            except FileExistsError:
                previous = read_record(history)
                saved_head = previous.pop("control_head", None)
                if (not isinstance(saved_head, str) or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", saved_head)
                        or request_fingerprint(previous) != request_fingerprint(result)):
                    raise ServiceError("verification conflicts with existing completion evidence")
            pending.unlink()
            sync_directory(root)
            if receipt["state"] != "succeeded":
                raise ServiceError("verification request completed with state " + receipt["state"])
        print("SETUP_OK")
        print("verification=end_to_end")
        print(f"verification_request_id={rid}")
        print(f"automation_chat={binding['chat_url']}")
        return 0
    except (ServiceError, BrowserError) as exc:
        print(f"do-again: verify failed: {exc}", file=sys.stderr)
    except (OperatorError, subprocess.TimeoutExpired, OSError, ValueError, RecursionError, OverflowError) as exc:
        print(f"do-again: verify failed: {type(exc).__name__}. Inspect local verification evidence.", file=sys.stderr)
    return 1


def _ensure_project_browser(repo: Path) -> None:
    layout = runtime_layout(repo)
    if not layout.browser_enabled:
        return
    record = project_record(repo)
    if not record.get("chat_url"):
        raise BrowserError(
            "this project has no automation chat yet; run do-again setup first"
        )
    try:
        ensure_browser_running(verify_auth=True)
    except BrowserError as exc:
        print(f"do-again: browser unavailable; local execution will continue: {exc}", file=sys.stderr)

def _read_json_if_file(path: Path) -> dict[str, object] | None:
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def request_history(path: str = ".", *, limit: int = 20) -> int:
    try:
        repo = find_repo(path)
        layout = runtime_layout(repo)
        control = layout.control_worktree
        requests_dir = control / "automation/do_again/requests"
        receipts_dir = control / "automation/do_again/receipts"
        rows: list[dict[str, object]] = []
        ids: set[str] = set()
        if requests_dir.is_dir():
            ids.update(p.stem for p in requests_dir.glob("*.json"))
        if receipts_dir.is_dir():
            ids.update(p.stem for p in receipts_dir.glob("*.json"))
        for request_id in ids:
            request = _read_json_if_file(requests_dir / f"{request_id}.json") or {}
            receipt = _read_json_if_file(receipts_dir / f"{request_id}.json") or {}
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
    except ServiceError as exc:
        print(f"do-again: history: {exc}", file=sys.stderr)
        return 1


def trace_request(request_id: str, path: str = ".") -> int:
    try:
        repo = find_repo(path)
        layout = runtime_layout(repo)
        control = layout.control_worktree
        base = control / "automation/do_again"
        ledger_path = layout.state_dir / "ledger" / f"{request_id}.json"
        conflicts_dir = base / "conflicts"
        conflicts = []
        if conflicts_dir.is_dir():
            for p in sorted(conflicts_dir.glob(f"{request_id}-*.json")):
                value = _read_json_if_file(p)
                if value is not None:
                    conflicts.append(value)
        payload = {
            "repo": str(repo),
            "request_id": request_id,
            "request": _read_json_if_file(base / "requests" / f"{request_id}.json"),
            "claim": _read_json_if_file(base / "claims" / f"{request_id}.json"),
            "ledger": _read_json_if_file(ledger_path),
            "receipt": _read_json_if_file(base / "receipts" / f"{request_id}.json"),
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
    except ServiceError as exc:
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


def _control_guard(layout, head: str | None = None) -> None:
    branch = _verification_git(layout, "branch", "--show-current")
    if branch.returncode or branch.stdout.strip().decode() not in {"", layout.branch}:
        raise ServiceError("control checkout switched to another branch")
    status = _verification_git(layout, "status", "--porcelain")
    if status.returncode or status.stdout:
        raise ServiceError("control checkout changed or contains local work")
    if head is not None:
        check = _verification_git(layout, "rev-parse", "--verify", "HEAD")
        if check.returncode or check.stdout.strip().decode() != head:
            raise ServiceError("control checkout changed during publication")


def _operator_snapshot(layout, rid: str) -> tuple[str, dict]:
    control = layout.control_worktree
    if control.is_symlink() or layout.state_dir.is_symlink():
        raise ServiceError("indirect control or local state")
    head, records = _verification_records(layout, rid, 30, kinds=("requests", "claims", "receipts", "cancellations"))
    request = records.get("requests")
    if not head or not isinstance(request, dict) or request.get("request_id") != rid:
        raise ServiceError("could not verify the exact remote request")
    return head, records


def _advance_control(layout, head: str, request: dict) -> None:
    control, rid = layout.control_worktree, request["request_id"]
    _control_guard(layout)
    if _verification_git(layout, "merge", "--ff-only", "--no-edit", "--no-autostash",
                         "--no-overwrite-ignore", head).returncode:
        raise ServiceError("control checkout needs reconciliation")
    _control_guard(layout, head)
    path = control / "automation/do_again/requests" / f"{rid}.json"
    if control_stat(control, path) is None or request_fingerprint(read_record(path)) != request_fingerprint(request):
        raise ServiceError("local request differs from remote control evidence")


def _publish_operator_record(layout, head: str, relative: Path, value: dict, message: str, check) -> None:
    raw = canonical_json(value)
    if len(raw) > 1_048_576:
        raise ServiceError("control record is too large to verify")
    commit = single_path_commit(layout.control_worktree, head, relative, raw, message, immutable=True)
    _control_guard(layout, head)
    check()
    try:
        _verification_git(layout, "push", "--no-follow-tags", layout.remote,
                          f"{commit}:refs/heads/{layout.branch}", timeout=30)
    except subprocess.TimeoutExpired:
        pass


def _cancel_guard(layout, rid: str) -> None:
    control = layout.control_worktree
    root = control / "automation/do_again"
    paths = ((control, root / "claims"), (control, root / "receipts"), (layout.state_dir, layout.state_dir / "ledger"))
    for base, directory in paths:
        if control_stat(base, directory / f"{rid}.json") is not None:
            raise ServiceError("request has a claim, receipt or local execution evidence")


def _cancel_snapshot(layout, rid: str) -> tuple[str, dict, dict | None]:
    head, records = _operator_snapshot(layout, rid)
    request = records["requests"]
    if "claims" in records or "receipts" in records:
        raise ServiceError("request is already claimed or terminal")
    marker = records.get("cancellations")
    if "cancellations" in records and not valid_cancellation(rid, request, marker):
        raise ServiceError("invalid or unrelated cancellation marker")
    _advance_control(layout, head, request)
    _cancel_guard(layout, rid)
    expected = "requested" if marker is not None else "absent"
    if cancellation_status(layout.control_worktree, rid, request) != expected:
        raise ServiceError("local cancellation evidence conflicts with the remote request")
    return head, request, marker


def cancel_request(request_id: str, path: str = ".", *, reason: str | None = None) -> int:
    try:
        if not REQUEST_ID_RE.fullmatch(request_id):
            raise ServiceError("invalid request id")
        layout = runtime_layout(find_repo(path))
        head, request, existing = _cancel_snapshot(layout, request_id)
        marker = existing
        if marker is None:
            marker = dict(schema_version=1, request_id=request_id, request_fingerprint=request_fingerprint(request),
                          state="cancelled_before_execution", reason=reason or "cancelled by operator",
                          cancelled_at_utc=datetime.now(timezone.utc).isoformat())
            if len(canonical_json(marker)) > CANCELLATION_BYTES or not valid_cancellation(request_id, request, marker):
                raise ServiceError("invalid or oversized cancellation")
            relative = Path("automation/do_again/cancellations") / f"{request_id}.json"
            _publish_operator_record(layout, head, relative, marker, f"Do Again cancel {request_id}",
                                     lambda: _cancel_guard(layout, request_id))
            _, _, confirmed = _cancel_snapshot(layout, request_id)
            if confirmed != marker:
                raise ServiceError("cancellation publication could not be confirmed")
        public = {k: marker[k] for k in ("schema_version", "request_id", "request_fingerprint", "state")}
        public.update(cancelled_at_utc=parse_utc(marker["cancelled_at_utc"]).isoformat(),
                      already_requested=existing is not None)
        print(json.dumps(public, indent=2, sort_keys=True))
        return 0
    except ServiceError as exc:
        print(f"do-again: cancel: {exc}", file=sys.stderr)
        return 1
    except (OSError, OperatorError, ValueError, OverflowError, RecursionError, subprocess.SubprocessError):
        print("do-again: cancel: could not verify cancellation evidence", file=sys.stderr)
        return 1


def _retry_guard(layout, request: dict, receipt: dict) -> None:
    rid = request["request_id"]
    if cancellation_status(layout.control_worktree, rid, request) != "absent":
        raise ServiceError("reconcile cancellation evidence before considering further work")
    path = layout.state_dir / "ledger" / f"{rid}.json"
    if control_stat(layout.state_dir, path) is None:
        return
    ledger = read_record(path)
    if (ledger.get("state") != "terminal" or ledger.get("request_fingerprint") != request_fingerprint(request)
            or not isinstance(ledger.get("receipt"), dict)
            or request_fingerprint(ledger["receipt"]) != request_fingerprint(receipt)):
        raise ServiceError("local execution and terminal receipt do not match")


def _retry_parent(layout, rid: str) -> tuple[str, dict, dict]:
    head, records = _operator_snapshot(layout, rid)
    request, receipt = records["requests"], records.get("receipts")
    if (not isinstance(receipt, dict) or receipt_status(rid, request, receipt) != "matched"
            or receipt.get("state") not in ("failed", "blocked")
            or receipt.get("operation") != request.get("operation")
            or "cancellations" in records):
        raise ServiceError("retry requires a matching failed or blocked receipt without cancellation")
    claim = records.get("claims")
    if "claims" in records and (not isinstance(claim, dict) or claim.get("request_id") != rid
                                 or claim.get("request_fingerprint") != receipt["request_fingerprint"]):
        raise ServiceError("the claim does not match the failed request")
    started = parse_utc(receipt.get("started_at_utc"))
    finished = parse_utc(receipt.get("finished_at_utc"))
    if not parse_utc(request.get("issued_at_utc")) <= started <= finished <= datetime.now(timezone.utc):
        raise ServiceError("could not verify execution order")
    progress = request.get("continuation")
    stopped = ("paused", "completed", "validated_complete", "cancelled")
    if ((progress is not None and (not isinstance(progress, dict) or progress.get("goal_state") in stopped))
            or request.get("operation") == "isolated_patch"):
        raise ServiceError("this operation requires a new scoped request")
    if request.get("operation") == "read_file":
        try:
            read_canary.validate(request, rid, receipt["request_fingerprint"], fresh=False)
        except OperatorError:
            pass
        else:
            raise ServiceError("a one-request read fixture cannot be retried")
    _advance_control(layout, head, request)
    _retry_guard(layout, request, receipt)
    return head, request, receipt


def _retry_body(request: dict, receipt: dict, new_id: str, issued: datetime) -> dict:
    rid = request["request_id"]
    duration = parse_utc(request.get("expires_at_utc")) - parse_utc(request["issued_at_utc"])
    if issued < parse_utc(receipt["finished_at_utc"]) or not timedelta(0) < duration <= timedelta(hours=24):
        raise ServiceError("could not preserve the original retry interval")
    progress = dict(request.get("continuation") or {})
    progress.pop("ci", None)
    acknowledged = progress.get("acknowledged_receipts", [])
    if not isinstance(acknowledged, list):
        raise ServiceError("invalid original acknowledgments")
    if rid not in acknowledged:
        acknowledged = [*acknowledged, rid]
    progress.update(acknowledged_receipts=acknowledged, goal_state="in_progress")
    if "review_notice" not in progress and "summary" not in progress:
        progress["summary"] = f"Retry of {rid} after terminal state {receipt['state']}."
    link = dict(request_id=rid, request_fingerprint=receipt["request_fingerprint"],
                receipt_sha256=request_fingerprint(receipt))
    return dict(request, request_id=new_id, issued_at_utc=issued.isoformat(),
                expires_at_utc=(issued + duration).isoformat(), continuation=progress, retry_of=link)


def _existing_retry(layout, head: str, request: dict, receipt: dict, new_id: str) -> dict | None:
    entries = _control_records_at(layout, head, new_id, ("requests", "claims", "receipts", "cancellations"))
    if not entries:
        return None
    child = entries.get("requests")
    if not isinstance(child, dict):
        raise ServiceError("retry history lacks its request")
    expected = _retry_body(request, receipt, new_id, parse_utc(child.get("issued_at_utc")))
    if request_fingerprint(child) != request_fingerprint(expected):
        raise ServiceError("the existing retry differs from its original request or receipt")
    return child


def _check_retry_history(layout, request: dict) -> None:
    control = layout.control_worktree
    goal_id = (request.get("continuation") or {}).get("goal_id")
    queue = queue_snapshot(control, time.time(), goal_id=goal_id)
    if request["request_id"] not in queue.receipts:
        raise ServiceError("cannot verify the parent in local history")
    if queue.goal.get("request_id") != request["request_id"] and queue.goal.get("goal_state") in STOP_STATES:
        raise ServiceError("a later stop supersedes this attempt. Inspect the latest goal before issuing work")
    directory = control / "automation/do_again/requests"
    for path in directory.glob("retry-????????????????.json"):
        if not re.fullmatch("retry-[0-9a-f]{16}", path.stem):
            continue
        info = control_stat(control, path)
        if info is None or not path.is_file() or info.st_size > 1_048_576:
            raise ServiceError("cannot verify previous retry history")
        prior = read_record(path)
        progress = prior.get("continuation") or {}
        if (isinstance(progress, dict) and request["request_id"] in progress.get("acknowledged_receipts", [])
                and prior.get("operation") == request.get("operation")):
            raise ServiceError(f"inspect the earlier retry {path.stem} before issuing further work")


def retry_request(request_id: str, path: str = ".") -> int:
    try:
        if not REQUEST_ID_RE.fullmatch(request_id):
            raise ServiceError("invalid request id")
        layout = runtime_layout(find_repo(path))
        head, request, receipt = _retry_parent(layout, request_id)
        new_id = "retry-" + request_fingerprint({"retry_parent": request_id})[:32]
        existing = _existing_retry(layout, head, request, receipt, new_id)
        if existing is None:
            _check_retry_history(layout, request)
            child = _retry_body(request, receipt, new_id, datetime.now(timezone.utc))
            policy = read_record(layout.policy_path) if layout.policy_path.exists() else _default_policy()
            validate_request(child, max_ttl_seconds=int(policy.get("max_request_ttl_seconds", 3600)))
            relative = Path("automation/do_again/requests") / f"{new_id}.json"
            _publish_operator_record(layout, head, relative, child, f"Do Again retry {request_id} as {new_id}",
                                     lambda: _retry_guard(layout, request, receipt))
            tip, original, terminal = _retry_parent(layout, request_id)
            confirmed = _existing_retry(layout, tip, original, terminal, new_id)
            if not confirmed or request_fingerprint(confirmed) != request_fingerprint(child):
                raise ServiceError("retry could not be confirmed. Reconcile the original ID before proceeding")
        print(json.dumps(dict(original_request_id=request_id, new_request_id=new_id, previous_state=receipt["state"],
                              already_requested=existing is not None), indent=2, sort_keys=True))
        return 0
    except ServiceError as exc:
        print(f"do-again: retry: {exc}", file=sys.stderr)
        return 1
    except (OSError, OperatorError, ValueError, TypeError, OverflowError, RecursionError, subprocess.SubprocessError):
        print("do-again: retry: could not verify the request and its terminal evidence", file=sys.stderr)
        return 1


def _service_action(action: str, path: str) -> int:
    try:
        repo = find_repo(path)
        layout = runtime_layout(repo)
        report_since = session_start(layout) if action == "stop" else None

        if action in {"install", "start", "restart"}:
            admission.reject_legacy_runtime(repo)
            _ensure_project_browser(repo)

        if action == "install":
            value = install_service(repo)
        elif action == "start":
            current = service_status(repo)
            if current.get("running"):
                value = current
            elif current.get("installed"):
                value = restart_service(repo)
            else:
                value = install_service(repo)
        elif action == "stop":
            value = stop_service(repo)
            if layout.browser_enabled:
                deactivate_project(repo)
                stop_if_unused()
        elif action == "restart":
            value = restart_service(repo)
        elif action == "uninstall":
            value = uninstall_service(repo)
            if layout.browser_enabled:
                deactivate_project(repo)
                stop_if_unused()
        else:
            raise ServiceError(f"unsupported service action: {action}")
    except (ServiceError, BrowserError, BrowserAuthRequired, OperatorError) as exc:
        print(f"do-again: {exc}", file=sys.stderr)
        return 1
    _print_service_status(value)
    if action == "stop" and report_since is not None:
        try:
            data = build_summary(layout, since=report_since)
            content = render_summary(data)
            saved = save_summary(layout, data, content)
            print("\n" + content + f"Saved recap: {saved}")
        except (OSError, ValueError) as exc:
            # Stopping safely always takes priority over a best-effort recap.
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
    if projects_root.is_dir():
        for metadata_path in sorted(projects_root.glob("*/runtime.json")):
            try:
                metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(metadata, dict):
                continue
            repo_text = str(metadata.get("repo") or "")
            if not repo_text:
                continue
            repo = Path(repo_text)
            name = repo.name or repo_text
            service = "missing"
            try:
                value = service_status(repo)
                if value.get("running"):
                    service = "running"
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


def _browser_action(action: str, *, mode: str = "auto", run_test: bool = True) -> int:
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
            return 0 if not value.get("auth_required") else 2
        if action == "login":
            value = setup_browser(mode=mode, run_iteration_test=run_test)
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
            value = chat_cleanup_inventory(repo, candidate_ids=candidates or [])
        elif action == "status":
            value = archive_queue_status(repo)
        elif action == "cleanup":
            value = queue_verified_archives(
                repo,
                candidate_ids=candidates or [],
                apply=apply,
            )
        elif action == "verify":
            rows = [
                verify_candidate_chat(repo, chat_id)
                for chat_id in (candidates or [])
            ]
            value = {"repo": str(repo), "results": rows}
        elif action == "run":
            value = process_archive_queue(repo)
        else:
            raise BrowserError(f"unsupported chats action: {action}")
        print(json.dumps(value, indent=2, sort_keys=True))
        return 0
    except (BrowserError, ServiceError) as exc:
        print(f"do-again: chats: {exc}", file=sys.stderr)
        return 1


_ISOLATED_SERVICES = (
    "isolated-install", "isolated-start", "isolated-stop",
    "isolated-service-status", "isolated-service-run",
)
_ISOLATED_LOCAL_ERRORS = (OperatorError, OSError, ValueError, subprocess.SubprocessError)
_ISOLATED_DONE = {"completed_bounded_cycles", "model_declared_complete"}


def _add_isolated_commands(sub) -> None:
    def workspace(name, description, *, source=False):
        parser = sub.add_parser(name, help=description)
        parser.add_argument("--source" if source else "--repo", type=Path, required=True)
        parser.add_argument("--control-worktree", type=Path, required=True)
        parser.add_argument("--state-dir", type=Path, required=True)
        parser.add_argument("--branch", required=True)
        parser.add_argument("--image", required=True)
        return parser

    def goal(parser, *, file_help=None):
        parser.add_argument("--goal", required=True)
        parser.add_argument("--file", action="append", required=True, help=file_help)
        parser.add_argument("--test-suite", choices=tuple(FIXED_TEST_SUITES), required=True)

    def default_source(parser):
        parser.add_argument("--source", type=Path, default=Path("."))

    cycle = sub.add_parser("isolated-cycle", help="Explicit offline patch+test experiment (not autonomous planning)")
    cycle.add_argument("manifest", type=Path)
    cycle.add_argument("--repo", type=Path, default=Path("."))
    cycle.add_argument("--image", required=True, help="Preinstalled container image pinned to @sha256 digest")
    cycle.add_argument("--output", type=Path, required=True)

    worker = workspace("isolated-worker", "Run isolated patch-only requests from a dedicated Git control branch")
    worker.add_argument("--once", action="store_true", help="Run one queue scan and exit (default: keep polling)")

    plan = workspace("isolated-plan", "Plan one fenced patch in the existing ChatGPT project conversation")
    goal(plan, file_help="Explicit approved source path (1-5)")

    report = workspace("isolated-report", "Deliver one verified Git execution receipt to its bound ChatGPT conversation")
    report.add_argument("--request-id", required=True)

    once = workspace("isolated-once", "Run one bounded ChatGPT plan, isolated execution, and receipt acknowledgment")
    goal(once)

    sandbox = sub.add_parser(
        "isolated-sandbox", help="Create a private isolated source snapshot without changing the original",
    )
    sandbox.add_argument("--source", type=Path, required=True)
    sandbox.add_argument("--state-dir", type=Path, required=True)

    advance = workspace("isolated-advance", "Commit an acknowledged tested patch only into the private snapshot")
    advance.add_argument("--request-id", required=True)

    auto = workspace("isolated-auto", "Run 1-10 bounded autonomous coding cycles in a private source snapshot", source=True)
    goal(auto)
    auto.add_argument("--cycles", type=int, default=3)

    enroll = sub.add_parser(
        "isolated-enroll", help="Prepare a separate, restricted Git control branch and private project config",
    )
    default_source(enroll)
    enroll.add_argument("--image", required=True)
    goal(enroll)
    enroll.add_argument("--cycles", type=int, default=10)

    default_source(sub.add_parser(
        "isolated-run-enrolled", help="Run the bounded isolated coding workflow from private enrollment",
    ))
    default_source(sub.add_parser(
        "isolated-enrollment-status", help="Inspect private isolated enrollment without sending ChatGPT messages",
    ))
    for command in _ISOLATED_SERVICES:
        default_source(sub.add_parser(command))


def _isolated_json(label, operation, /, *values, completed=None,
                   errors=_ISOLATED_LOCAL_ERRORS + (BrowserError,), **options) -> int:
    try:
        result = operation(*values, **options)
    except errors as exc:
        print(f"do-again: isolated {label} blocked: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if completed is None or result["state"] in completed else 2


def _run_isolated(args: argparse.Namespace) -> int:
    def workspace():
        return dict(control_worktree=args.control_worktree, state_dir=args.state_dir,
                    branch=args.branch, image=args.image)

    def selection():
        return dict(goal=args.goal, files=args.file, test_command=list(FIXED_TEST_SUITES[args.test_suite]))

    if args.command == "isolated-cycle":
        from .service.isolated_cycle import run_isolated_cycle

        def cycle():
            manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
            return run_isolated_cycle(args.repo, manifest, image=args.image, output_dir=args.output)

        return _isolated_json("cycle", cycle, errors=_ISOLATED_LOCAL_ERRORS)
    if args.command == "isolated-worker":
        from .service.isolated_worker import create_isolated_worker
        try:
            agent = create_isolated_worker(repo=args.repo, **workspace())
            return agent.run(once=args.once)
        except _ISOLATED_LOCAL_ERRORS as exc:
            print(f"do-again: isolated worker blocked: {exc}", file=sys.stderr)
            return 1
    if args.command == "isolated-plan":
        from .service.isolated_planner import plan_isolated_request
        return _isolated_json("plan", plan_isolated_request, repo=args.repo, **workspace(), **selection())
    if args.command == "isolated-report":
        from .service.isolated_receipts import report_isolated_receipt
        return _isolated_json("receipt", report_isolated_receipt, repo=args.repo, **workspace(),
                              request_id=args.request_id)
    if args.command == "isolated-once":
        from .service.isolated_flow import run_isolated_once
        return _isolated_json("cycle", run_isolated_once, repo=args.repo, **workspace(), **selection(),
                              completed=("completed",))
    if args.command == "isolated-sandbox":
        from .service.isolated_sandbox import create_isolated_sandbox
        return _isolated_json("sandbox", create_isolated_sandbox, source_repo=args.source,
                              state_dir=args.state_dir, errors=_ISOLATED_LOCAL_ERRORS)
    if args.command == "isolated-advance":
        from .service.isolated_worker import create_isolated_worker
        from .service.isolated_sandbox import advance_isolated_sandbox

        def advance():
            agent = create_isolated_worker(repo=args.repo, **workspace())
            return advance_isolated_sandbox(agent, request_id=args.request_id)

        return _isolated_json("advance", advance, errors=_ISOLATED_LOCAL_ERRORS)
    if args.command == "isolated-auto":
        from .service.isolated_auto import run_isolated_auto
        return _isolated_json("auto", run_isolated_auto, source_repo=args.source, **workspace(), **selection(),
                              cycles=args.cycles, completed=_ISOLATED_DONE)
    if args.command == "isolated-enroll":
        from .service.isolated_enrollment import enroll_isolated_project
        return _isolated_json("enrollment", enroll_isolated_project, source_repo=args.source, image=args.image,
                              goal=args.goal, files=args.file, test_suite=args.test_suite, cycles=args.cycles)
    if args.command == "isolated-run-enrolled":
        from .service.isolated_enrollment import run_enrolled_isolated
        return _isolated_json("run", run_enrolled_isolated, args.source, completed=_ISOLATED_DONE)
    if args.command == "isolated-enrollment-status":
        from .service.isolated_enrollment import enrolled_config

        def status():
            layout, config = enrolled_config(args.source)
            state = {
                "state": "configured",
                "source_repo": str(layout["source_repo"]),
                "branch": config["branch"],
                "control_worktree": config["control_worktree"],
                "state_dir": config["state_dir"],
                "cycles": config["cycles"],
                "automatic_merge": False,
                "production_deployed": False,
            }
            progress = layout["state_dir"] / "isolated-auto.json"
            if progress.is_file() and not progress.is_symlink():
                state["progress"] = json.loads(progress.read_text(encoding="utf-8"))
            return state

        return _isolated_json("status", status, errors=(OperatorError, OSError, ValueError))
    if args.command in _ISOLATED_SERVICES:
        from .service.isolated_launchd import (
            install_isolated_service, start_isolated_service, stop_isolated_service,
            isolated_service_status, serve_isolated_enrollment,
        )
        functions = {
            "isolated-install": install_isolated_service,
            "isolated-start": start_isolated_service,
            "isolated-stop": stop_isolated_service,
            "isolated-service-status": isolated_service_status,
            "isolated-service-run": serve_isolated_enrollment,
        }
        return _isolated_json("service", functions[args.command], args.source)
    return 2


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="do-again",
        description="Policy-controlled local execution for AI coding agents.",
        epilog="Start here: do-again setup",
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
        help="Set up the project, ChatGPT browser runtime, and background agent",
    )
    setup_parser.add_argument("path", nargs="?", default=".")
    setup_parser.add_argument(
        "--no-service",
        action="store_true",
        help="Configure the project without installing a background service",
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
        help="Safely stage and roll out this project's copied service runtime",
    )
    upgrade_parser.add_argument("path", nargs="?", default=".")
    upgrade_parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply only when the project is provably quiescent; otherwise defer without restart",
    )
    upgrade_parser.add_argument(
        "--offline",
        action="store_true",
        help="Stage only a stopped project's runtime, preserving unstarted queued requests without starting service",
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
        ("start", "Start this project's Do Again runtime"),
        ("stop", "Stop this project's Do Again runtime"),
        ("restart", "Restart this project's Do Again runtime"),
    ):
        command = sub.add_parser(name, help=help_text)
        command.add_argument("path", nargs="?", default=".")

    sub.add_parser("list", help="Show all configured Do Again projects")

    for name in ("install", "uninstall"):
        command = sub.add_parser(name)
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
    chats_discover.add_argument("--candidate", action="append", default=[])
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
    chats_cleanup = chats_sub.add_parser(
        "cleanup",
        help="Queue verified-owned inactive chats; dry-run unless --apply is used",
    )
    chats_cleanup.add_argument("path", nargs="?", default=".")
    chats_cleanup.add_argument("--candidate", action="append", default=[])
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
        help="Open the dedicated profile for interactive authentication",
    )
    browser_login.add_argument(
        "--mode",
        choices=("auto", "headless", "background"),
        default="auto",
    )
    browser_login.add_argument("--skip-test", action="store_true")

    _add_isolated_commands(sub)

    args = parser.parse_args()
    if args.command is None:
        parser.print_help()
        return 0
    if args.command.startswith("isolated-"):
        return _run_isolated(args)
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
        return _browser_action(
            args.browser_command,
            mode=getattr(args, "mode", "auto"),
            run_test=not getattr(args, "skip_test", False),
        )
    if args.command == "chats":
        return _chat_cleanup_action(
            args.chats_command,
            args.path,
            candidates=getattr(args, "candidate", []),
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
