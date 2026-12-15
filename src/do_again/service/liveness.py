from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from ..browser import cdp
from ..browser import runtime as browser
from ..core.agent import Agent
from ..core.control import project_settings
from ..core.progress import STOP_STATES, QueueSnapshot, queue_snapshot, read_record, reviewed_progress
from ..core.persistence import reserve_bytes
from ..core.schema import OperatorError, atomic_json, canonical_json, checked_ci, request_fingerprint, unique_object
from . import wakes


def _settings(repo: Path) -> dict[str, Any]:
    section = project_settings(repo)
    enabled = section.get("continuous", False)
    report = section.get("report_stalls", False)
    if not isinstance(enabled, bool) or not isinstance(report, bool):
        raise ValueError("continuous and report_stalls must be boolean")
    issue_repo = str(section.get("stall_issue_repo", "")).strip()
    if report and (not re.fullmatch(r"[A-Za-z0-9_.][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9_.-]{1,100}", issue_repo)
                   or any(part in (".", "..") for part in issue_repo.split("/"))):
        raise ValueError("stall_issue_repo must identify an owner/repository")
    idle_seconds = int(section.get("idle_seconds", 1800))
    recovery_seconds = int(section.get("recovery_seconds", 900))
    if idle_seconds < 60 or recovery_seconds < 60:
        raise ValueError("liveness intervals must be at least 60 seconds")
    return {
        "continuous": enabled,
        "browser": section["browser"],
        "control_branch": section["control_branch"],
        "remote": section["remote"],
        "report_stalls": report,
        "issue_repo": issue_repo,
        "idle_seconds": idle_seconds,
        "recovery_seconds": recovery_seconds,
    }


def _read_state(path: Path) -> dict[str, Any]:
    try:
        return read_record(path)
    except FileNotFoundError:
        return {}


def _decision(
    state: dict[str, Any],
    *,
    receipt_id: str,
    receipt_time: float,
    pending: bool,
    busy: bool | None,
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
    if busy is False:
        value.pop("busy_since", None)
    attempts = int(value.get("attempts", 0))
    # A browser send can have succeeded before its CDP response timed out.
    # Never submit the same idle-continuation intent a second time merely
    # because no Git receipt has arrived; escalate for operator inspection.
    if attempts:
        reserved = value.get("idle_resume_at", value.get("last_resume_at"))
        if wakes.transition({"reserved_at": reserved}, now, recovery_seconds) == "observe":
            value["state"] = "recovering"
            return value, "wait"
        value["state"] = "stalled_idle_handoff"
        return value, "report"
    if now - float(value["progress_at"]) < idle_seconds:
        value["state"] = "idle_grace"
        return value, "wait"
    value["state"] = "continuation_due"
    return value, "resume"


_STALLS = {
    "stalled_idle_handoff": "idle", "stalled_legacy_continuation_unverified": "idle",
    "stalled_generating": "busy", "stalled_pending": "pending", "stalled_execution_handoff": "pending",
    "stalled_ci_handoff": "ci", "stalled_ci_probe": "ci_probe", "stalled_browser": "browser",
}


def _legacy_stall(fence: wakes.Fence, family: str, key: str) -> bool:
    """A closed pre-upgrade ticket cannot prove a fresh attempt for the first observed revision."""
    path = fence.state / "stall-reports" / ("legacy-" + family + ".json")
    try:
        fence.guard(lambda: reserve_bytes(path, canonical_json({"key": key})))
        return True
    except FileExistsError:
        first = read_record(path).get("key")
        if not isinstance(first, str) or not re.fullmatch("[a-f0-9]{64}", first):
            raise OperatorError("unreadable legacy incident boundary")
        return first == key


def _report_stall(fence: wakes.Fence, config: dict, state: dict, reason: str) -> None:
    """Opt-in reports get one durable attempt per project, destination, goal revision and failure class."""
    repository = config["issue_repo"]
    project = request_fingerprint([str(fence.repo.resolve()), repository.lower()])
    key = request_fingerprint([project, fence.binding["goal_revision"], reason])
    now = time.time()
    if state.get("issue_key") == key and now < state.get("next_report_at", 0):
        return
    state.pop("issue_number", None)
    state.update(issue_key=key, next_report_at=now + 3600, issue_report="unavailable")
    path = fence.state / "stall-reports" / (key + ".json")
    prior = _read_state(path)
    if prior:
        if prior.get("key") != key:
            raise OperatorError("unrelated stall report")
        state["issue_report"] = "uncertain"
        if type(prior.get("number")) is int and prior["number"] > 0:
            state.update(issue_number=prior["number"], issue_report="existing")
            return
    types = {
        "idle": "No-progress after bounded continuation",
        "busy": "Conversation generation stuck",
        "pending": "Unfinished request stuck",
        "ci": "CI handoff unacknowledged after browser submission",
        "ci_probe": "CI status could not be verified",
        "browser": "Bound conversation unavailable before dispatch",
    }
    prefix = f"[do-again] {types[reason]}"
    slug = re.sub(r"[^a-z0-9-]", "-", fence.repo.name.lower())[:60]
    group = f"{prefix} (project {project[:12]})"
    title = f"{group} [{key[:16]}]"
    legacy = (group, f"{prefix} ({slug})")
    fence.guard(lambda: None)
    try:
        lookup = subprocess.run(
            ["gh", "issue", "list", "--repo", repository, "--state", "all", "--limit", "1000",
             "--json", "number,title,state"],
            capture_output=True, text=True, timeout=30, check=False,
        )
        if lookup.returncode:
            return
        rows = json.loads(lookup.stdout, object_pairs_hook=unique_object)
    except (OSError, subprocess.TimeoutExpired, ValueError, RecursionError):
        return
    if (not isinstance(rows, list) or any(
            not isinstance(row, dict) or type(row.get("number")) is not int or row["number"] < 1
            or not isinstance(row.get("title"), str) or row.get("state") not in ("OPEN", "CLOSED") for row in rows)):
        return
    number = next((row["number"] for row in rows if row["title"] == title), None)
    if number is None and (prior or len(rows) >= 1000):
        return
    if number is None:
        number = next((row["number"] for row in rows if row["state"] == "OPEN"
                       and (row["title"] in legacy or row["title"].startswith(group + " ["))), None)
        if (number is None and any(row["title"] in legacy for row in rows)
                and _legacy_stall(fence, request_fingerprint([project, reason]), key)):
            state["issue_report"] = "legacy_unverified"
            return
    claim = {"key": key, "number": number}
    if not prior:
        try:
            fence.guard(lambda: reserve_bytes(path, canonical_json(claim)))
        except FileExistsError:
            state["issue_report"] = "uncertain"
            return
    if number is not None:
        if prior:
            atomic_json(path, claim)
        state.update(issue_number=number, issue_report="existing")
        return
    state["issue_report"] = "uncertain"
    body = (
        f"Do Again detected a persistent {reason} stall. Inspect the private project watchdog and "
        "delivery journals before resuming. No candidate records, browser contents, or secrets are included."
    )
    fence.guard(lambda: None)
    try:
        created = subprocess.run(
            ["gh", "issue", "create", "--repo", repository, "--title", title, "--body", body],
            capture_output=True, text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return
    match = re.fullmatch(r"https://github\.com/" + re.escape(repository) + r"/issues/([1-9][0-9]{0,18})",
                         created.stdout.strip(), re.I)
    if not created.returncode and match:
        number = int(match[1])
        atomic_json(path, dict(claim, number=number))
        state.update(issue_number=number, issue_report="created")


def _latest_goal(control: Path) -> dict[str, Any]:
    return queue_snapshot(control, time.time()).goal


def _github_actions_run(ci: dict[str, Any]) -> dict[str, Any]:
    try:
        ci = checked_ci(ci)
    except OperatorError:
        return {"state": "invalid", "error": "invalid durable CI wait metadata"}
    repository = ci["repository"]
    run_id = ci["run_id"]
    run_attempt = ci.get("run_attempt", 1)
    expected_head = ci["head_sha"]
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
        value = json.loads(proc.stdout, object_pairs_hook=unique_object)
    except (ValueError, RecursionError):
        return {"state": "unavailable", "error": "github_actions_invalid_response"}
    if not isinstance(value, dict):
        return {"state": "unavailable", "error": "github_actions_invalid_response"}
    actual_head = value.get("head_sha")
    actual_head = actual_head.lower() if isinstance(actual_head, str) else None
    if (actual_head != expected_head
            or type(value.get("id")) is not int or value["id"] != run_id
            or type(value.get("run_attempt")) is not int or value["run_attempt"] != run_attempt
            or str(value.get("repository")).lower() != repository.lower()):
        return {"state": "mismatch", "error": "github_actions_identity_mismatch"}
    status = value.get("status")
    conclusion = value.get("conclusion")
    if status != "completed":
        if status not in ("queued", "pending", "requested", "in_progress", "waiting") or conclusion is not None:
            return {"state": "invalid", "error": "github_actions_inconsistent_status"}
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


def _ci_delivery(fence: wakes.Fence, ci: dict) -> tuple[wakes.Reservation, dict | None]:
    event = {"repo": ci["repository"].lower(), "run": ci["run_id"], "attempt": ci.get("run_attempt", 1)}
    delivery = fence.reservation("ci", event)
    prior = delivery.read()
    if prior is not None:
        return delivery, prior
    for old, row in fence.goal_history("ci"):
        if all(old.identity["event"].get(k) == v for k, v in event.items()):
            return old, row
    return delivery, None


def _unbound_ci_attempt(directory: Path, ci: dict) -> bool:
    for path in directory.glob("legacy-*.json"):
        fingerprint = read_record(path).get("ci_terminal_fingerprint")
        if not isinstance(fingerprint, str) or fingerprint.count(":") != 3:
            return True
        repo, run, _, _ = fingerprint.split(":")
        if repo.lower() == ci["repository"].lower() and int(run) == ci["run_id"]:
            return True
    return False


def _handle_goal_lifecycle(
    repo: Path,
    control: Path,
    state_dir: Path,
    state: dict[str, Any],
    config: dict[str, Any],
    *,
    queue: QueueSnapshot | None = None,
) -> tuple[dict[str, Any], str | None]:
    queue = queue or queue_snapshot(control, time.time())
    goal = queue.goal
    goal_state = str(goal.get("goal_state") or "in_progress")
    state["goal_state"] = goal_state
    if goal.get("goal_id") is not None:
        state["goal_id"] = goal.get("goal_id")
    else:
        state.pop("goal_id", None)

    state.pop("queue_error", None)
    if goal_state in STOP_STATES:
        state["state"] = goal_state
        return state, "stop"

    if queue.invalid:
        state.update(state="blocked", queue_error="Inconsistent or unreadable queue evidence")
        return state, "stop"

    if goal_state == "waiting_for_execution":
        # This lifecycle metadata lives in an old request. It cannot freeze
        # the entire continuous project forever after its own receipt and
        # later requests have completed. Check the actual Git-backed queue.
        goal_request_id = str(goal.get("request_id") or "")
        latest_receipt_time, latest_receipt_id = queue.latest
        if queue.pending:
            if queue.stale(time.time()):
                state["state"] = "stalled_pending"
                return state, "stop"
            state["state"] = "waiting_for_execution"
            return state, "wait"
        completed_at = queue.finished.get(goal_request_id)
        if completed_at is not None:
            if (latest_receipt_id != goal_request_id and latest_receipt_time > completed_at
                    and goal.get("goal_id") and queue.latest_bound) or (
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
            return state, "stop"
        state["state"] = "waiting_for_execution"
        return state, "wait"

    if goal_state == "waiting_for_ci" and not queue.pending:
        if not goal.get("accepted") or not goal.get("goal_id"):
            state.update(state="blocked", ci_error="CI needs a matching successful request and receipt")
            return state, "stop"
        return state, "ci"
    return state, None


def _pending_stale(control: Path, now: float, timeout: float = 7200.0) -> bool:
    return queue_snapshot(control, now).stale(now, timeout)


def _idle_history(fence: wakes.Fence, value: dict, goal: dict, now: float) -> tuple[wakes.Reservation, dict | None]:
    revision = fence.binding["goal_revision"]
    reviewed = reviewed_progress(fence.control, fence.state, goal, revision, now)
    changed = value.get("idle_goal_revision", revision) != revision
    if changed:
        for name in ("progress_key", "progress_checked_at", "idle_resume_at"):
            value.pop(name, None)
    key = value.get("progress_key")
    reservation = fence.reservation("idle", {"progress": key})
    prior = reservation.read()
    candidate = reviewed and not reviewed.matches(key)
    if candidate or changed or prior is None:
        latest = max(fence.goal_history("idle"), key=lambda pair: pair[1]["reserved_at"], default=None)
        if latest is not None:
            reservation, prior = latest
            key = reservation.identity["event"]["progress"]
    threshold = max(value.get("idle_resume_at", 0), prior["reserved_at"] if prior else 0)
    if (reviewed and not reviewed.matches(key) and reviewed.finished_at > threshold
            and reviewed.finished_at >= value.get("progress_checked_at", 0)):
        proposed = fence.reservation("idle", {"progress": reviewed.key})
        if not any(fence.reservation("idle", {"progress": old}).read() is not None
                   for old in reviewed.equivalent_keys):
            changed = changed or not reviewed.matches(value.get("progress_key"))
            key, value["progress_checked_at"] = reviewed.key, reviewed.finished_at
            reservation, prior = proposed, None
    if changed:
        for name in tuple(value):
            if name.startswith("idle_") or name in ("attempts", "last_resume_at", "busy_since"):
                value.pop(name)
        value["progress_at"] = now
    value.update(idle_goal_revision=revision, progress_key=key)
    if prior is not None:
        if any(prior["binding"][k] != fence.binding[k] for k in ("branch", "chat_url", "route")):
            raise browser.BrowserError("idle reservation belongs to a different destination")
        deadline_base = prior["reserved_at"]
        if value.get("idle_resume_marker") == prior["marker"]:
            deadline_base = min(value.get("idle_resume_at", deadline_base), deadline_base)
        value.update(idle_resume_marker=prior["marker"], idle_resume_phase=prior["phase"],
                     attempts=1, idle_resume_at=deadline_base)
    return reservation, prior


def _deferred(value: dict, kind: str, key: str, now: float) -> bool:
    pending = value.get(kind)
    if not pending or pending["key"] != key:
        value.pop(kind, None)
        return False
    if pending["checked_at"] <= now < min(pending["retry_at"], pending["checked_at"] + 300):
        value["state"] = pending["state"]
        return True
    return False


def _postpone(value: dict, kind: str, key: str, now: float, recovery: int, *, waiting=False) -> None:
    """Back off read-only probes. A cached observation can delay work but never authorize it."""
    last = value.get(kind, {})
    if last.get("waiting") != waiting:
        last = {}
    deadline = last.get("deadline", now + recovery)
    delay = min(120 if waiting else 300, 2 * last.get("delay", 15))
    next_probe = now + delay
    if waiting:
        state = "waiting_for_ci"
    elif now >= deadline or now < last.get("checked_at", now):
        state = "stalled_browser" if kind == "browser_retry" else "stalled_ci_probe"
    else:
        state = "recovering" if kind == "browser_retry" else "blocked"
        next_probe = min(next_probe, deadline)
    value["state"] = state
    value[kind] = dict(key=key, checked_at=now, deadline=deadline, delay=delay,
                       retry_at=next_probe, waiting=waiting, state=state)


def _target(fence: wakes.Fence, *, create: bool):
    if create:
        status = browser.ensure_browser_running(verify_auth=True)
    else:
        status = browser.browser_status(verify_session=False)
        if status.get("running") is not True or status.get("auth_required") is not False:
            return None
    port = int(status["port"])
    url = fence.binding["chat_url"]
    target = browser._find_chatgpt_target(port, url)
    if target is None and create:
        key = request_fingerprint([fence.binding["project"], fence.binding["goal_revision"], url])
        path = fence.state / "target-open" / (key + ".json")
        try:
            fence.guard(lambda: reserve_bytes(path, canonical_json({"opened_for": key, "reserved_at": time.time()})))
        except FileExistsError:
            raise browser.BrowserError("reconcile the previous target opening") from None
        target = cdp.create_target(port, url, background=True)
        target, _ = browser.wait_for_authenticated(port, target=target, chat_url=url, timeout=30.0)
    return target


def _observe(fence: wakes.Fence, value: dict, delivery: wakes.Reservation, prior: dict) -> None:
    kind = delivery.identity["kind"]
    prefix = "idle_resume" if kind == "idle" else "ci"
    phase = "idle_resume_phase" if kind == "idle" else "ci_delivery_phase"
    value[phase] = prior["phase"]
    if prior["phase"] != "observed":
        try:
            target = _target(fence, create=False)
            if target is not None and browser._page_contains(target, prior["marker"]) is True:
                delivery.update(prior, phase="observed")
                value[phase] = "observed"
            value.pop(prefix + "_probe_error", None)
        except (browser.BrowserError, TimeoutError, OSError) as exc:
            value[prefix + "_probe_error"] = type(exc).__name__
    value["state"] = {"uncertain": kind + "_delivery_uncertain",
                      "submitted_unverified": "recovering", "observed": kind + "_handoff_observed"}[value[phase]]


def _ready_target(fence: wakes.Fence, value: dict, config: dict, now: float):
    destination = request_fingerprint({"project": fence.binding["project"],
                                       "chat": browser._chat_id(fence.binding["chat_url"])})
    if value.get("full_conversation") == destination and now < value.get("recheck_context_at", 0):
        value["state"] = "stalled_context_limit"
        return None
    value.pop("full_conversation", None)
    value.pop("recheck_context_at", None)
    key = request_fingerprint([destination, fence.binding["goal_revision"], fence.binding["route"]])
    if _deferred(value, "browser_retry", key, now):
        return None
    fence.guard(lambda: None)
    try:
        prior = value.get("browser_retry")
        passive = bool(prior and (prior["delay"] > 30 or not prior["checked_at"] <= now < prior["deadline"]
                                  or value.get("browser_probe_error") == "BrowserAuthRequired"))
        target = _target(fence, create=not passive)
        if passive:
            probe = browser._prompt_probe(target) if target else {}
            if probe.get("prompt") is not True or probe.get("login") is not False or probe.get("challenge") is not False:
                raise browser.BrowserError("waiting for the bound conversation")
            browser.check_destination(fence.binding["chat_url"], probe.get("url"))
        snapshot = browser._assistant_snapshot(target)
        if not isinstance(snapshot, dict) or type(snapshot.get("busy")) is not bool:
            value.update(state="blocked", browser_probe_error="Missing conversation activity evidence")
            return None
        if "url" in snapshot:
            try:
                browser.check_destination(fence.binding["chat_url"], snapshot["url"])
            except browser.BrowserError:
                value.update(state="blocked", browser_probe_error="The observed chat differs from the bound conversation")
                return None
        full = not snapshot["busy"] and browser._context_limit_warning(target)
    except (browser.BrowserError, TimeoutError, OSError) as exc:
        value["browser_probe_error"] = type(exc).__name__
        _postpone(value, "browser_retry", key, time.time(), config["recovery_seconds"])
        return None
    value.pop("browser_probe_error", None)
    value.pop("browser_retry", None)
    if snapshot["busy"]:
        updated, _ = _decision(value, receipt_id=value.get("receipt_id", ""), receipt_time=0,
                               pending=False, busy=True, now=now, idle_seconds=config["idle_seconds"],
                               recovery_seconds=config["recovery_seconds"])
        value.update(updated)
        return None
    value.pop("busy_since", None)
    if full:
        value.update(state="stalled_context_limit", full_conversation=destination,
                     recheck_context_at=now + config["recovery_seconds"])
        return None
    return target


def _send(fence: wakes.Fence, value: dict, delivery: wakes.Reservation, target, text: str, **extra) -> None:
    kind = delivery.identity["kind"]
    marker = wakes.marker_for(delivery.identity)
    prompt = marker + ": " + text
    now = time.time()
    row = delivery.claim(fence, now, marker, prompt_sha256=hashlib.sha256(prompt.encode()).hexdigest(), **extra)
    phase = "idle_resume_phase" if kind == "idle" else "ci_delivery_phase"
    error = "idle_resume_probe_error" if kind == "idle" else "ci_delivery_error"
    if kind == "idle":
        value.update(attempts=1, idle_resume_at=now, idle_resume_marker=marker)
    else:
        value.update(ci_delivery_marker=marker, ci_terminal_at=now,
                     ci_delivery_identity=request_fingerprint(delivery.identity), ci_history_version=2)
    value.update(state=kind + "_delivery_uncertain", last_resume_at=now)
    value[phase] = "uncertain"
    value.pop(error, None)
    proof = value[kind + "_dispatch"] = {}
    path = fence.state / "liveness.json"
    atomic_json(path, value)

    def record_dispatch() -> None:
        nonlocal row
        if "dispatch" in row or not wakes.verified_dispatch(row, proof):
            raise browser.BrowserError("unverified or repeated wake gesture")
        row = delivery.update(row, dispatch=dict(proof))
        atomic_json(path, value)

    try:
        browser.send_message(target, prompt, wait_for_response=False, expected_chat_url=fence.binding["chat_url"],
                             required_route=fence.binding["route"], evidence=proof,
                             before_dispatch=lambda: fence.guard(record_dispatch), verify_reservation=True)
    except Exception as exc:
        value[error] = type(exc).__name__
        atomic_json(path, value)
        raise
    delivery.update(row, phase="submitted_unverified")
    value[phase] = "submitted_unverified"
    value["state"] = "recovering"


def _ci_tick(fence: wakes.Fence, goal: dict, value: dict, config: dict) -> None:
    try:
        ci = checked_ci(goal.get("ci"))
    except OperatorError:
        value.update(state="blocked", ci_error="CI wait lacks valid durable metadata")
        return
    delivery, prior = _ci_delivery(fence, ci)
    if _unbound_ci_attempt(delivery.path.parent, ci):
        value.update(state="stalled_ci_handoff", ci_error="Earlier CI delivery lacks a bound attempt")
        return
    attempt = ci.get("run_attempt", 1)
    if prior is not None:
        event = prior["identity"]["event"]
        value.update(ci_terminal_at=prior["reserved_at"], ci_delivery_phase=prior["phase"],
                     ci_delivery_marker=prior["marker"], ci_conclusion=prior["conclusion"],
                     ci_delivery_identity=request_fingerprint(delivery.identity), ci_history_version=2)
        if (prior.get("head", event.get("head")) != ci["head_sha"]
                or prior.get("goal_id", event.get("goal_id")) != goal["goal_id"]
                or any(prior["binding"][k] != fence.binding[k] for k in ("branch", "chat_url", "route"))):
            value.update(state="stalled_ci_handoff", ci_error="CI attempt already reserved with different evidence")
            return
        if wakes.transition(prior, time.time(), config["recovery_seconds"]) == "stall":
            value.update(state="stalled_ci_handoff", ci_error="CI is terminal, but no subsequent goal transition was verified")
            return
        if prior["phase"] == "observed":
            _observe(fence, value, delivery, prior)
            return
    elif value.get("ci_delivery_identity") == request_fingerprint(delivery.identity):
        value.update(state="stalled_ci_handoff", ci_error="CI reservation history is missing")
        return

    probe_key = request_fingerprint([delivery.identity, ci["head_sha"]])
    if prior is None and _deferred(value, "ci_retry", probe_key, time.time()):
        return
    probe = _github_actions_run(ci)
    now = time.time()
    value["ci"] = dict(ci, run_attempt=attempt, probe_state=probe.get("state"),
                       status=probe.get("status"), conclusion=probe.get("conclusion"))
    value["ci_checked_at"] = now
    value.pop("ci_error", None)
    if prior is not None:
        if (probe.get("state") != "terminal" or probe.get("conclusion") != prior["conclusion"]
                or probe.get("head_sha") != ci["head_sha"] or probe.get("run_attempt", 1) != attempt):
            value.update(state="stalled_ci_handoff", ci_error="CI result changed or unavailable after reservation")
            return
        _observe(fence, value, delivery, prior)
        return
    if probe.get("state") == "waiting":
        _postpone(value, "ci_retry", probe_key, now, config["recovery_seconds"], waiting=True)
        return
    if probe.get("state") in ("unavailable", "invalid", "mismatch"):
        value["ci_error"] = probe.get("error") or "Unmatched CI result"
        _postpone(value, "ci_retry", probe_key, now, config["recovery_seconds"])
        return
    value.pop("ci_retry", None)
    if (probe.get("state") != "terminal" or probe.get("status") != "completed"
            or probe.get("head_sha") != ci["head_sha"] or probe.get("run_attempt", 1) != attempt):
        value.update(state="blocked", ci_error=probe.get("error") or "Unmatched CI result")
        return

    target = _ready_target(fence, value, config, now)
    if target is None:
        return
    conclusion = probe["conclusion"]
    value.update(ci_conclusion=conclusion,
                 ci_terminal_fingerprint=f"{ci['repository']}:{ci['run_id']}:{ci['head_sha']}:{conclusion}")
    _send(fence, value, delivery, target, (
        f"GitHub Actions {ci['repository']} run {ci['run_id']} attempt {attempt} on {ci['head_sha']} "
        f"finished with conclusion {conclusion!r}. Re-read the waiting_for_ci request {goal['request_id']} "
        "and verify the same revision and current gate before continuing exactly once. On success only, "
        "take the next already-approved step. Otherwise diagnose before mutation. Report the evidence, "
        "the decision it changes and any remaining blocker. Do not start a parallel goal."
    ), conclusion=conclusion, head=ci["head_sha"], goal_id=goal["goal_id"],
          request_fingerprint=goal["request_fingerprint"])


def _idle_tick(fence: wakes.Fence, queue: QueueSnapshot, value: dict, config: dict) -> None:
    now = time.time()
    idle, prior = _idle_history(fence, value, queue.goal, now)
    marker = value.get("idle_resume_marker")
    if value.get("attempts") and not marker:
        value.update(state="stalled_legacy_continuation_unverified",
                     idle_resume_error="Old continuation lacks delivery marker; manual reconciliation required")
        return
    at, rid = queue.latest
    updated, action = _decision(value, receipt_id=rid, receipt_time=at, pending=False, busy=None,
                                now=now, idle_seconds=config["idle_seconds"], recovery_seconds=config["recovery_seconds"])
    value.update(updated)
    if marker:
        if action == "report" or prior is None:
            value.update(state="stalled_idle_handoff",
                         idle_resume_error="No verified decision or accepted goal revision before handoff deadline")
        else:
            _observe(fence, value, idle, prior)
        return
    if action != "resume":
        return
    target = _ready_target(fence, value, config, now)
    if target is None:
        return
    latest = queue.latest_bound
    context = ""
    if latest:
        context = f"Latest bound receipt: {latest['request_id']} ({latest['state']}). "
    if queue.latest_blocker and value.get("blocker_repeats", 0) > 1:
        context += "The same inputs and failure recurred. Diagnose the blocker before changing anything. "
    _send(fence, value, idle, target, (
        "No verified decision has appeared within the continuous goal's idle window. " + context +
        "Re-read the current goal and operator-control evidence. Choose one scoped next step with an "
        "acceptance test. Explain the uncertainty it resolves or the correction it verifies. If blocked, "
        "identify the blocker and do not repeat an unchanged action. Claim progress only with evidence. "
        "If complete, show proof and tell the operator to disable continuous mode. Never submit real "
        "applications without separate authorization."
    ))


def check_liveness(repo: Path, control: Path, state_dir: Path, *, agent: Agent | None = None) -> str:
    config = _settings(repo)
    if not config["continuous"]:
        return "disabled"
    checkout_unchanged = wakes.checkout_guard(agent, repo, control, state_dir, config)
    path = state_dir / "liveness.json"
    value = _read_state(path)
    _legacy_ci_history(value, state_dir)
    revision = wakes.queue_revision(control, state_dir)
    if revision is None:
        return "working"
    now = time.time()
    queue = queue_snapshot(control, now)
    receipt_time, receipt_id = queue.latest
    key = queue.latest_blocker
    repeats = sum(row["blocker"] == key for row in queue.receipts.values()) if key else 0
    value.update(last_checked_receipt=receipt_id, last_blocker=key, blocker_repeats=repeats)
    value, action = _handle_goal_lifecycle(repo, control, state_dir, value, config, queue=queue)

    def dispatch_fence() -> wakes.Fence:
        binding = wakes.authority(repo)
        if binding["branch"] != config["control_branch"]:
            raise browser.BrowserError("wake destination and control branch differ")
        return wakes.Fence(repo, control, state_dir, revision, binding,
                           lambda: _settings(repo) == config and checkout_unchanged())

    fence = None
    if action not in ("stop", "wait"):
        if queue.pending:
            value, _ = _decision(value, receipt_id=receipt_id, receipt_time=receipt_time, pending=True, busy=None,
                                 now=now, idle_seconds=config["idle_seconds"], recovery_seconds=config["recovery_seconds"])
            if queue.stale(now):
                value["state"] = "stalled_pending"
        else:
            fence = dispatch_fence()
            if action == "ci":
                _ci_tick(fence, queue.goal, value, config)
            else:
                _idle_tick(fence, queue, value, config)
    reason = _STALLS.get(value["state"])
    if config["report_stalls"] and reason:
        _report_stall(fence or dispatch_fence(), config, value, reason)
    atomic_json(path, value)
    return str(value["state"])
