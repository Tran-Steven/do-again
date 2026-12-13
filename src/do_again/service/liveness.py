from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time
import tomllib
from pathlib import Path
from typing import Any

from ..browser import cdp
from ..browser import runtime as browser
from ..core.progress import blocker, ordered_requests, record_time as _record_time, reviewed_progress
from ..core.persistence import reserve_bytes
from ..core.schema import atomic_json, canonical_json, request_fingerprint
from . import wakes


def _settings(repo: Path) -> dict[str, Any]:
    path = repo / "do-again.toml"
    if not path.is_file():
        return {"continuous": False}
    content = tomllib.loads(path.read_text(encoding="utf-8"))
    section = content.get("do_again", {})
    if not isinstance(section, dict):
        raise ValueError("invalid do-again configuration")
    enabled = section.get("continuous", False)
    report = section.get("report_stalls", False)
    if not isinstance(enabled, bool) or not isinstance(report, bool):
        raise ValueError("continuous and report_stalls must be boolean")
    issue_repo = str(section.get("stall_issue_repo", "")).strip()
    if report and not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}", issue_repo):
        raise ValueError("stall_issue_repo must identify an owner/repository")
    idle_seconds = int(section.get("idle_seconds", 1800))
    recovery_seconds = int(section.get("recovery_seconds", 900))
    if idle_seconds < 60 or recovery_seconds < 60:
        raise ValueError("liveness intervals must be at least 60 seconds")
    return {
        "continuous": enabled,
        "report_stalls": report,
        "issue_repo": issue_repo,
        "idle_seconds": idle_seconds,
        "recovery_seconds": recovery_seconds,
    }


def _read_state(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError("invalid liveness state")
    return value


def _activity(control: Path) -> tuple[str, float, bool]:
    requests = control / "automation/do_again/requests"
    receipts = control / "automation/do_again/receipts"
    done = {p.stem for p in receipts.glob("*.json")} if receipts.is_dir() else set()
    pending = any(p.stem not in done for p in requests.glob("*.json")) if requests.is_dir() else False
    latest = max(
        ((_record_time(path, "finished_at_utc"), path.name, path) for path in receipts.glob("*.json")),
        default=None,
    ) if receipts.is_dir() else None
    return (latest[2].stem, latest[0], pending) if latest is not None else ("", 0.0, pending)


def _decision(
    state: dict[str, Any],
    *,
    receipt_id: str,
    receipt_time: float,
    pending: bool,
    busy: bool,
    now: float,
    idle_seconds: int,
    recovery_seconds: int,
) -> tuple[dict[str, Any], str]:
    value = dict(state)
    if receipt_id != str(value.get("receipt_id", "")):
        value.update(receipt_id=receipt_id, queue_moved_at=receipt_time or now)
    value.setdefault("progress_at", receipt_time or now)
    value.setdefault("attempts", 0)
    if pending:
        value["state"] = "working"
        return value, "wait"
    if busy:
        value.setdefault("busy_since", now)
        if now - float(value["busy_since"]) >= max(1800, 2 * idle_seconds):
            value["state"] = "stalled_generating"
            return value, "report_busy"
        value["state"] = "generating"
        return value, "wait"
    value.pop("busy_since", None)
    if now - float(value["progress_at"]) < idle_seconds:
        value["state"] = "idle_grace"
        return value, "wait"
    attempts = int(value.get("attempts", 0))
    # A browser send can have succeeded before its CDP response timed out.
    # Never submit the same idle-continuation intent a second time merely
    # because no Git receipt has arrived; escalate for operator inspection.
    if attempts:
        if now - float(value.get("last_resume_at", 0)) < recovery_seconds:
            value["state"] = "recovering"
            return value, "wait"
        value["state"] = "stalled_idle_handoff"
        return value, "report"
    value["state"] = "continuation_due"
    return value, "resume"


def _report_stall(repo: Path, config: dict[str, Any], state: dict[str, Any], reason: str = "idle") -> dict[str, Any]:
    now = time.time()
    if not config["report_stalls"] or now < float(state.get("next_report_at", 0)):
        return state
    slug = re.sub(r"[^a-z0-9-]", "-", repo.name.lower())[:60]
    types = {
        "idle": "No-progress after bounded continuation",
        "busy": "Conversation generation stuck",
        "pending": "Unfinished request stuck",
        "ci": "CI handoff unacknowledged after browser submission",
    }
    title = f"[do-again] {types[reason]} ({slug})"
    repository = config["issue_repo"]
    try:
        lookup = subprocess.run(
            ["gh", "issue", "list", "--repo", repository, "--state", "open", "--limit", "1000", "--json", "number,title"],
            capture_output=True, text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        state["next_report_at"] = now + 3600
        state["issue_report"] = "unavailable"
        return state
    state["next_report_at"] = now + 3600
    if lookup.returncode != 0:
        state["issue_report"] = "unavailable"
        return state
    try:
        matches = json.loads(lookup.stdout)
    except (ValueError, TypeError):
        state["issue_report"] = "unavailable"
        return state
    for item in matches:
        if item.get("title") == title:
            state["issue_number"] = item["number"]
            state["issue_report"] = "existing"
            return state
    body = (
        "Do Again's native progress watchdog observed an active continuous project "
        "without verified development progress for a prolonged period.\n\n"
        f"Project: `{slug}`\n"
        f"Failure class: `{reason}`.\n"
        "The local watchdog identified a persistent no-progress condition.\n"
        "The watchdog has stopped prompting until new progress or an operator intervention.\n\n"
        "No candidate records, browser contents, or secrets are included. "
        "Please inspect the private runtime ledger locally and add a deterministic regression."
    )
    try:
        created = subprocess.run(
            ["gh", "issue", "create", "--repo", repository, "--title", title, "--body", body],
            capture_output=True, text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        state["issue_report"] = "unavailable"
        return state
    if created.returncode == 0:
        state["issue_report"] = "created"
        match = re.search(r"/issues/(\d+)", created.stdout)
        if match:
            state["issue_number"] = int(match.group(1))
    else:
        state["issue_report"] = "unavailable"
    return state


def _latest_goal(control: Path) -> dict[str, Any]:
    for _, request_id, request in reversed(ordered_requests(control, time.time())):
        continuation = request.get("continuation")
        if not isinstance(continuation, dict):
            continue
        goal_state = str(continuation.get("goal_state") or "in_progress")
        result = {
            "request_id": request_id,
            "request_fingerprint": request_fingerprint(request),
            "goal_state": goal_state,
            "goal_id": continuation.get("goal_id"),
        }
        base = control / "automation/do_again"
        cancellation = base / "cancellations" / (request_id + ".json")
        if cancellation.exists() or cancellation.is_symlink():
            result["goal_state"] = "cancelled"
        receipt_path = base / "receipts" / (request_id + ".json")
        if goal_state == "waiting_for_ci" and receipt_path.is_file():
            receipt = _read_state(receipt_path)
            result["accepted"] = (
                not receipt_path.is_symlink() and receipt.get("request_id") == request_id
                and receipt.get("state") == "succeeded"
                and receipt.get("request_fingerprint") == result["request_fingerprint"]
            )
        if isinstance(continuation.get("ci"), dict):
            result["ci"] = dict(continuation["ci"])
        return result
    return {}


def _github_actions_run(ci: dict[str, Any]) -> dict[str, Any]:
    repository = ci.get("repository")
    run_id = ci.get("run_id")
    head_sha = ci.get("head_sha")
    run_attempt = ci.get("run_attempt", 1)
    if (
        not isinstance(repository, str)
        or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}", repository)
        or any(part in {".", ".."} for part in repository.split("/"))
        or type(run_id) is not int
        or run_id <= 0
        or type(run_attempt) is not int or run_attempt <= 0
        or not isinstance(head_sha, str)
        or not re.fullmatch(r"[0-9a-fA-F]{40}", head_sha)
    ):
        return {"state": "invalid", "error": "invalid durable CI wait metadata"}
    expected_head = head_sha.lower()
    try:
        proc = subprocess.run(
            [
                "gh", "api",
                f"repos/{repository}/actions/runs/{run_id}",
                "--jq", "{status:.status,conclusion:.conclusion,head_sha:.head_sha,"
                        "id:.id,run_attempt:.run_attempt,repository:.repository.full_name}",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"state": "unavailable", "error": type(exc).__name__}
    if proc.returncode != 0:
        return {"state": "unavailable", "error": "github_actions_query_failed"}
    try:
        value = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return {"state": "unavailable", "error": "github_actions_invalid_response"}
    if not isinstance(value, dict):
        return {"state": "unavailable", "error": "github_actions_invalid_response"}
    actual_head = str(value.get("head_sha") or "").lower()
    if (actual_head != expected_head
            or type(value.get("id")) is not int or value["id"] != run_id
            or type(value.get("run_attempt")) is not int or value["run_attempt"] != run_attempt
            or str(value.get("repository")).lower() != repository.lower()):
        return {
            "state": "mismatch",
            "status": value.get("status"),
            "conclusion": value.get("conclusion"),
            "head_sha": actual_head,
        }
    status = str(value.get("status") or "")
    conclusion = value.get("conclusion")
    if status != "completed":
        return {"state": "waiting", "status": status, "head_sha": actual_head}
    if conclusion not in ("success", "failure", "cancelled", "timed_out", "action_required",
                          "neutral", "skipped", "stale", "startup_failure"):
        return {"state": "invalid", "error": "github_actions_unknown_conclusion"}
    return {
        "state": "terminal",
        "run_attempt": run_attempt,
        "status": status,
        "conclusion": conclusion,
        "head_sha": actual_head,
    }


def _legacy_ci_history(state: dict, state_dir: Path) -> None:
    fingerprint = state.get("ci_terminal_fingerprint")
    if not fingerprint or state.get("ci_history_version") == 2:
        return
    repo, run, head, _ = fingerprint.split(":")
    key = request_fingerprint({"repo": repo.lower(), "run": int(run), "head": head.lower()})
    path = state_dir / "wake-history" / f"legacy-{key}.json"
    try:
        reserve_bytes(path, canonical_json({k: v for k, v in state.items() if k.startswith("ci_")}) + b"\n")
    except FileExistsError:
        pass


def _ci_delivery(fence: wakes.Fence, goal: dict) -> wakes.Reservation:
    ci = goal["ci"]
    event = {"repo": ci["repository"].lower(), "run": ci["run_id"], "head": ci["head_sha"].lower(),
             "attempt": ci.get("run_attempt", 1), "goal_id": goal.get("goal_id")}
    return fence.reservation("ci", event)


def _handle_goal_lifecycle(
    repo: Path,
    control: Path,
    state_dir: Path,
    state: dict[str, Any],
    config: dict[str, Any],
    *,
    fence: wakes.Fence | None = None,
    goal: dict | None = None,
) -> tuple[dict[str, Any], str | None]:
    if goal is None:
        goal = _latest_goal(control)
    goal_state = str(goal.get("goal_state") or "in_progress")
    state["goal_state"] = goal_state
    if goal.get("goal_id") is not None:
        state["goal_id"] = goal.get("goal_id")
    else:
        state.pop("goal_id", None)

    if goal_state in {"completed", "validated_complete", "paused", "cancelled"}:
        state["state"] = goal_state
        return state, "stop"

    if goal_state == "blocked":
        state["state"] = "blocked"
        return state, "stop"

    if goal_state == "waiting_for_execution":
        # This lifecycle metadata lives in an old request. It cannot freeze
        # the entire continuous project forever after its own receipt and
        # later requests have completed. Check the actual Git-backed queue.
        goal_request_id = str(goal.get("request_id") or "")
        receipt_path = control / "automation/do_again/receipts" / (goal_request_id + ".json")
        latest_receipt_id, latest_receipt_time, pending = _activity(control)
        if pending:
            if _pending_stale(control, time.time()):
                state["state"] = "stalled_pending"
                state = _report_stall(repo, config, state, reason="pending")
                return state, "stop"
            state["state"] = "waiting_for_execution"
            return state, "wait"
        if receipt_path.is_file():
            completed_at = _record_time(receipt_path, "finished_at_utc")
            if (latest_receipt_id != goal_request_id and latest_receipt_time > completed_at) or (
                time.time() - completed_at >= config["recovery_seconds"]
            ):
                # No requests outstanding and the supposed execution has
                # already finished. Resume normal idle-watchdog accounting.
                state["stale_goal_superseded"] = goal_request_id
                state["goal_state"] = "in_progress"
                return state, None
        else:
            # An incoherent control snapshot is not authority to replay work.
            state["state"] = "stalled_execution_handoff"
            state["execution_error"] = "Waiting goal has no matching receipt or unfinished request"
            state = _report_stall(repo, config, state, reason="pending")
            return state, "stop"
        state["state"] = "waiting_for_execution"
        return state, "wait"

    if goal_state != "waiting_for_ci":
        return state, None

    ci = goal.get("ci")
    if not isinstance(ci, dict):
        state["state"] = "blocked"
        state["ci_error"] = "waiting_for_ci has no durable CI metadata"
        return state, "stop"
    if fence is None or not goal.get("accepted") or not goal.get("goal_id"):
        state["state"] = "blocked"
        state["ci_error"] = "CI goal needs a matching successful request, receipt and authority"
        return state, "stop"

    probe = _github_actions_run(ci)
    state["ci"] = {
        "repository": ci.get("repository"),
        "run_id": ci.get("run_id"),
        "run_attempt": ci.get("run_attempt", 1),
        "head_sha": ci.get("head_sha"),
        "probe_state": probe.get("state"),
        "status": probe.get("status"),
        "conclusion": probe.get("conclusion"),
    }
    state["ci_checked_at"] = time.time()

    if probe["state"] == "waiting":
        state["state"] = "waiting_for_ci"
        return state, "wait"
    if probe["state"] in {"unavailable", "mismatch", "invalid"}:
        state["state"] = "blocked"
        state["ci_error"] = probe.get("error") or probe["state"]
        return state, "stop"

    if (probe.get("state") != "terminal" or probe.get("status") != "completed"
            or probe.get("head_sha") != ci["head_sha"].lower()
            or probe.get("run_attempt", 1) != ci.get("run_attempt", 1)):
        state.update(state="blocked", ci_error="Unmatched CI result")
        return state, "stop"
    delivery = _ci_delivery(fence, goal)
    fingerprint = request_fingerprint(delivery.identity)
    event = delivery.identity["event"]
    legacy_key = request_fingerprint({k: event[k] for k in ("repo", "run", "head")})
    legacy = delivery.path.parent / f"legacy-{legacy_key}.json"
    if legacy.is_symlink() or legacy.exists():
        state.update(state="stalled_ci_handoff", ci_error="Earlier CI delivery lacks a bound attempt")
        return state, "stop"
    now = time.time()
    prior = delivery.read()
    action = wakes.transition(prior, now, config["recovery_seconds"])
    if prior is None and state.get("ci_delivery_identity") == fingerprint:
        state.update(state="stalled_ci_handoff", ci_error="CI reservation history is missing")
        return state, "stop"
    state.update(ci_delivery_identity=fingerprint, ci_history_version=2,
                 ci_terminal_fingerprint=f"{ci['repository']}:{ci['run_id']}:{ci['head_sha']}:{probe['conclusion']}")
    state.pop("ci_error", None)
    if prior is not None:
        # A terminal CI result is NOT evidence that the wake-up message was
        # accepted, acknowledged, or acted on. Never blindly replay it.
        # Persisted unknown delivery survives daemon restarts.
        state.update(ci_terminal_at=prior["reserved_at"], ci_delivery_phase=prior["phase"],
                     ci_delivery_marker=prior["marker"], ci_conclusion=prior["conclusion"])
        if (prior["conclusion"] != probe["conclusion"]
                or any(prior["binding"][k] != fence.binding[k] for k in ("branch", "chat_url", "route"))):
            state.update(state="stalled_ci_handoff", ci_error="CI conclusion or destination changed")
            return state, "stop"
        if action == "stall":
            state["state"] = "stalled_ci_handoff"
            state["ci_error"] = "CI is terminal, but no subsequent goal transition was verified"
            state = _report_stall(repo, config, state, reason="ci")
            return state, "stop"
        phase = str(state.get("ci_delivery_phase") or "unknown")
        state["state"] = ("ci_delivery_uncertain" if phase == "uncertain"
                          else "ci_handoff_observed" if phase == "observed"
                          else "recovering")
        return state, "reconcile_ci"

    # Persist before attempting any side-effect. A crash or uncertain send
    # can never trigger a second submission of the same terminal CI event.
    state["ci_terminal_at"] = now
    state["ci_conclusion"] = probe.get("conclusion")
    state["ci_delivery_phase"] = "uncertain"
    for key in ("ci_delivery_error", "ci_probe_error", "ci_dispatch"):
        state.pop(key, None)
    state["ci_delivery_marker"] = "DO_AGAIN_CI_GATE_COMPLETE token=" + hashlib.sha256(
        fingerprint.encode("utf-8")
    ).hexdigest()[:20]
    delivery.claim(fence, now, state["ci_delivery_marker"], conclusion=probe["conclusion"],
                   request_fingerprint=goal["request_fingerprint"])
    state["state"] = "ci_continuation_due"
    atomic_json(state_dir / "liveness.json", state)
    return state, "resume_ci"


def _pending_stale(control: Path, now: float, timeout: float = 7200.0) -> bool:
    requests = control / "automation/do_again/requests"
    receipts = control / "automation/do_again/receipts"
    if not requests.is_dir():
        return False
    return any(
        not (receipts / request.name).exists()
        and now - _record_time(request, "issued_at_utc") > timeout
        for request in requests.glob("*.json")
    )


def _idle_history(fence: wakes.Fence, value: dict, goal: dict, now: float) -> tuple[wakes.Reservation, dict | None]:
    revision = fence.binding["goal_revision"]
    reviewed = reviewed_progress(fence.control, fence.state, goal, revision, now)
    changed_goal = value.get("idle_goal_revision", revision) != revision
    if changed_goal:
        value.pop("progress_key", None)
    new_progress = (reviewed is not None and reviewed[0] != value.get("progress_key")
                    and (changed_goal or reviewed[1] > value.get("idle_resume_at", 0))
                    and reviewed[1] > value.get("progress_checked_at", 0))
    if changed_goal or new_progress:
        for key in tuple(value):
            if key.startswith("idle_") or key in ("attempts", "last_resume_at", "busy_since"):
                value.pop(key)
        value["progress_at"] = now
        if new_progress:
            value.update(progress_key=reviewed[0], progress_checked_at=reviewed[1])
    value["idle_goal_revision"] = revision
    reservation = fence.reservation("idle", {"progress": value.get("progress_key")})
    prior = reservation.read()
    if prior is not None:
        if any(prior["binding"][k] != fence.binding[k] for k in ("branch", "chat_url", "route")):
            raise browser.BrowserError("idle reservation belongs to a different destination")
        value.update(idle_resume_marker=prior["marker"], idle_resume_phase=prior["phase"], attempts=1,
                     idle_resume_at=min(value.get("idle_resume_at", now), prior["reserved_at"]))
    return reservation, prior


def check_liveness(repo: Path, control: Path, state_dir: Path) -> str:
    config = _settings(repo)
    if not config["continuous"]:
        return "disabled"
    path = state_dir / "liveness.json"
    value = _read_state(path)
    _legacy_ci_history(value, state_dir)
    revision = wakes.queue_revision(control, state_dir)
    if revision is None:
        return "working"
    receipt_id, receipt_time, pending = _activity(control)
    goal = _latest_goal(control)
    if receipt_id and value.get("last_checked_receipt") != receipt_id:
        key = blocker(control, receipt_id)
        if key:
            count = value.get("blocker_repeats", 0) if key == value.get("last_blocker") else 0
            value.update(last_blocker=key, blocker_repeats=count + 1)
        value["last_checked_receipt"] = receipt_id

    def unchanged() -> bool:
        return (_settings(repo) == config and _latest_goal(control) == goal
                and _activity(control) == (receipt_id, receipt_time, pending))

    def dispatch_fence() -> wakes.Fence:
        return wakes.Fence(repo, control, state_dir, revision, wakes.authority(repo), unchanged)
    # In-flight local execution has priority over any external CI event.
    # Never wake the agent to mutate the repo while a claimed request runs.
    # A claimed execution must not be interrupted by a CI wake-up, but an
    # explicit paused/completed/blocked goal still needs to be honored.
    fence = None
    if pending and goal.get("goal_state") == "waiting_for_ci":
        lifecycle_action = None
    else:
        if goal.get("goal_state") == "waiting_for_ci":
            fence = dispatch_fence()
        value, lifecycle_action = _handle_goal_lifecycle(repo, control, state_dir, value, config,
                                                         fence=fence, goal=goal)
    if lifecycle_action in {"stop", "wait"}:
        atomic_json(path, value)
        return str(value["state"])
    if lifecycle_action == "reconcile_ci":
        # Read-only evidence check of the one registered project chat.
        # A visible wake-up marker is not model acknowledgement; without a
        # newer request or goal transition, bounded escalation still applies.
        try:
            session = browser.ensure_browser_running(verify_auth=True)
            url = fence.binding["chat_url"]
            if url:
                target = browser._find_chatgpt_target(int(session["port"]), url)
                if target and browser._page_contains(target, str(value["ci_delivery_marker"])):
                    delivery = _ci_delivery(fence, goal)
                    row = delivery.read()
                    if row["phase"] != "observed":
                        delivery.update(row, phase="observed")
                    value["ci_delivery_phase"] = "observed"
                    value["state"] = "ci_handoff_observed"
                    value.pop("ci_probe_error", None)
        except (browser.BrowserError, TimeoutError, OSError) as exc:
            value["ci_probe_error"] = type(exc).__name__
        atomic_json(path, value)
        return str(value["state"])
    if lifecycle_action == "resume_ci":
        delivery = _ci_delivery(fence, goal)
        row = delivery.read()
        session = browser.ensure_browser_running(verify_auth=True)
        url = fence.binding["chat_url"]
        if not url:
            raise browser.BrowserError("project has no bound automation chat")
        target = browser._find_chatgpt_target(int(session["port"]), url)
        if target is None:
            target = cdp.create_target(int(session["port"]), url, background=True)
            target, _ = browser.wait_for_authenticated(
                int(session["port"]), target=target, chat_url=url, timeout=30.0
            )
        conclusion = str(value.get("ci_conclusion") or "unknown")
        prompt = (
            str(value["ci_delivery_marker"]) + ": The exact GitHub Actions run recorded in the durable "
            f"waiting_for_ci goal reached terminal conclusion {conclusion!r}. Re-read the "
            "existing goal and CI evidence, verify the expected head/PR state, and continue "
            "exactly once. If CI failed, diagnose before mutation. If CI succeeded, perform "
            "the already-approved next gated action. Do not create a parallel goal and do not "
            "claim completion without receipts/live proof."
        )
        value["state"] = "ci_delivery_uncertain"
        value["last_resume_at"] = time.time()
        atomic_json(path, value)

        def record_ci_dispatch() -> None:
            nonlocal row
            row = delivery.update(row, dispatch=dict(value["ci_dispatch"]))
            atomic_json(path, value)

        try:
            # This only proves the browser submit step, never consumption.
            value["ci_dispatch"] = {}
            browser.send_message(target, prompt, wait_for_response=False, expected_chat_url=url,
                                 required_route=fence.binding["route"], evidence=value["ci_dispatch"],
                                 before_dispatch=lambda: fence.guard(record_ci_dispatch), verify_reservation=True)
        except Exception as exc:
            # The browser may have clicked before disconnecting. Reconcile
            # the bound conversation; do NOT send again on restart.
            value["ci_delivery_phase"] = "uncertain"
            value["ci_delivery_error"] = type(exc).__name__
            atomic_json(path, value)
            raise
        delivery.update(row, phase="submitted_unverified")
        value["ci_delivery_phase"] = "submitted_unverified"
        value["state"] = "recovering"
        atomic_json(path, value)
        return str(value["state"])
    if pending:
        new_state, _ = _decision(
            value, receipt_id=receipt_id, receipt_time=receipt_time, pending=True,
            busy=False, now=time.time(), idle_seconds=config["idle_seconds"],
            recovery_seconds=config["recovery_seconds"],
        )
        if _pending_stale(control, time.time()):
            new_state["state"] = "stalled_pending"
            new_state = _report_stall(repo, config, new_state, reason="pending")
        atomic_json(path, new_state)
        return str(new_state["state"])
    # Escalation must not depend on a healthy browser/CDP connection. An
    # unknown send can remain invisible to all DOM probes indefinitely.
    fence = dispatch_fence()
    idle, prior = _idle_history(fence, value, goal, time.time())
    if receipt_id != value.get("receipt_id"):
        value.update(receipt_id=receipt_id, queue_moved_at=receipt_time or time.time())
    marker = str(value.get("idle_resume_marker") or "")
    action = wakes.transition(
        {"reserved_at": value.get("idle_resume_at")} if marker else None,
        time.time(), config["recovery_seconds"],
    )
    if action == "stall":
        value["state"] = "stalled_idle_handoff"
        value["idle_resume_error"] = "No verified decision or accepted goal revision before handoff deadline"
        value = _report_stall(repo, config, value, reason="idle")
        atomic_json(path, value)
        return str(value["state"])
    if int(value.get("attempts", 0)) and not marker:
        value["state"] = "stalled_legacy_continuation_unverified"
        value["idle_resume_error"] = "Old continuation lacks delivery marker; manual reconciliation required"
        value = _report_stall(repo, config, value, reason="idle")
        atomic_json(path, value)
        return str(value["state"])
    session = browser.ensure_browser_running(verify_auth=True)
    url = fence.binding["chat_url"]
    if not url:
        raise browser.BrowserError("project has no bound automation chat")
    target = browser._find_chatgpt_target(int(session["port"]), url)
    if target is None:
        target = cdp.create_target(int(session["port"]), url, background=True)
        target, _ = browser.wait_for_authenticated(int(session["port"]), target=target, chat_url=url, timeout=30.0)
    busy = bool(browser._assistant_snapshot(target).get("busy"))
    # A prior intent can have been accepted despite an unknown CDP result.
    # Read only the exact bound conversation, never submit again on restart.
    if action == "observe":
        try:
            if browser._page_contains(target, marker):
                if prior is not None and prior["phase"] != "observed":
                    idle.update(prior, phase="observed")
                value["idle_resume_phase"] = "observed"
                value.pop("idle_resume_probe_error", None)
        except (browser.BrowserError, TimeoutError, OSError) as exc:
            value["idle_resume_probe_error"] = type(exc).__name__
        value["state"] = ("idle_handoff_observed" if value.get("idle_resume_phase") == "observed"
                          else "idle_delivery_uncertain" if value.get("idle_resume_phase") == "uncertain"
                          else "recovering")
        atomic_json(path, value)
        return str(value["state"])
    value, action = _decision(
        value, receipt_id=receipt_id, receipt_time=receipt_time, pending=False,
        busy=busy, now=time.time(), idle_seconds=config["idle_seconds"],
        recovery_seconds=config["recovery_seconds"],
    )
    if action == "resume":
        if browser._context_limit_warning(target):
            raise browser.BrowserError("context limit requires rollover before continuation")
        prompt = (
            "DO_AGAIN_LIVENESS_CONTINUE: This project has an active continuous development "
            "goal, but no verified decision has appeared within the configured "
            "idle window. Re-read your current task, operator-control evidence, and goal; "
            "choose exactly one scoped high-value next development step with an acceptance "
            "test and issue a Do Again request. Do not claim progress without its receipt. "
            "If truly complete, explicitly explain the proof and tell the operator to disable "
            "continuous mode. If blocked, identify the precise blocker and do not repeat an "
            "unchanged action. Never submit real applications without separate authorization."
        )
        # Persist a deterministic marker before any uncertain browser side
        # effect, so a crash/restart cannot duplicate this continuation.
        marker = "DO_AGAIN_LIVENESS_CONTINUE token=" + request_fingerprint(idle.identity)[:20]
        value["attempts"] = 1
        value["last_resume_at"] = time.time()
        value["idle_resume_at"] = value["last_resume_at"]
        value["idle_resume_marker"] = marker
        value["idle_resume_phase"] = "uncertain"
        value["state"] = "idle_delivery_uncertain"
        row = idle.claim(fence, value["idle_resume_at"], marker)
        atomic_json(path, value)

        def record_idle_dispatch() -> None:
            nonlocal row
            row = idle.update(row, dispatch=dict(value["idle_dispatch"]))
            atomic_json(path, value)

        try:
            value["idle_dispatch"] = {}
            browser.send_message(target, marker + ": " + prompt, wait_for_response=False,
                                 expected_chat_url=url, required_route=fence.binding["route"],
                                 evidence=value["idle_dispatch"],
                                 before_dispatch=lambda: fence.guard(record_idle_dispatch), verify_reservation=True)
        except Exception as exc:
            value["idle_resume_probe_error"] = type(exc).__name__
            atomic_json(path, value)
            raise
        idle.update(row, phase="submitted_unverified")
        value["idle_resume_phase"] = "submitted_unverified"
        value["state"] = "recovering"
    elif action in {"report", "report_busy"}:
        value = _report_stall(repo, config, value, reason="busy" if action == "report_busy" else "idle")
    atomic_json(path, value)
    return str(value["state"])
