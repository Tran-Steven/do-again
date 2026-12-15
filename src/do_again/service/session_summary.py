"""Local, receipt-grounded, non-AI session recap.

This module deliberately never fetches ChatGPT conversation content or
presents a command's stdout as proof of a shipped feature.
"""
from __future__ import annotations

from collections import Counter
import re
import secrets
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..browser.errors import BrowserError
from ..core.persistence import replace_bytes, reserve_bytes
from ..core.progress import STOP_STATES, queue_snapshot, read_record, reviewed_progress
from ..core.schema import OperatorError, atomic_json
from . import wakes
from .runtime import RuntimeLayout


_WATCHDOG = STOP_STATES | {
    "disabled", "working", "generating", "idle_grace", "recovering", "waiting_for_execution", "waiting_for_ci",
    "idle_delivery_uncertain", "ci_delivery_uncertain", "ci_handoff_observed", "idle_handoff_observed",
    "stalled", "stalled_ci_handoff", "stalled_pending", "stalled_idle_handoff", "stalled_generating",
    "stalled_execution_handoff", "stalled_legacy_continuation_unverified", "stalled_context_limit",
    "stalled_ci_probe", "stalled_browser",
}
_BROWSER = {"ready", "starting", "queued", "recovering", "browser_unresponsive", "auth_required",
            "submission_uncertain"}


def _read(path: Path) -> dict[str, Any]:
    try:
        return read_record(path)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, OperatorError, RecursionError):
        return {"state": "unreadable"}


def _state(row: dict, allowed: set[str]) -> str:
    if not row:
        return "not_reported"
    state = row.get("state")
    return state if isinstance(state, str) and state in allowed else "unknown"


def _date(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        value = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        return value.astimezone(timezone.utc) if value.tzinfo else None
    except (ValueError, OverflowError):
        return None


def session_start(layout: RuntimeLayout, now: datetime | None = None) -> datetime:
    """Use daemon's durable startup timestamp, otherwise a labeled 24h window."""
    now = now or datetime.now(timezone.utc)
    status = _read(layout.control_worktree / "automation/do_again/agent_status.json")
    started = _date(status.get("started_at_utc"))
    if started and started <= now:
        return started
    return now - timedelta(hours=24)


def _title(request_id: str) -> str:
    # This is a human-readable label for a request ID, *not* a feature claim.
    words = [x for x in re.split(r"[-_]+", request_id) if x]
    words = [w for w in words if not re.fullmatch(r"20\d{6}|\d{1,4}|p\d+", w)]
    if len(words) > 3:
        words = words[1:]  # omit project prefix
    return " ".join(words[:9]).strip() or request_id


def _wake_evidence(layout: RuntimeLayout, start: float, end: float) -> tuple[dict[str, int], list[dict]]:
    routes = Counter()
    counts = dict(idle=0, ci=0, uncertain=0, submitted_unverified=0, observed=0, verified_routes=0, invalid=0)
    project = str(layout.repo.resolve())
    for kind in ("ci", "idle"):
        try:
            for row in wakes.history(layout.state_dir, kind):
                if row["identity"]["project"] != project or row["reserved_at"] > end:
                    counts["invalid"] += 1
                elif row["reserved_at"] >= start:
                    counts[kind] += 1
                    counts[row["phase"]] += 1
                    if wakes.verified_dispatch(row, row.get("dispatch")):
                        observed = row["dispatch"]["observed_route"]
                        routes[observed["model"], observed["effort"], row["binding"]["route"] is not None] += 1
                        counts["verified_routes"] += 1
                    elif "dispatch" in row:
                        counts["invalid"] += 1
        except (OSError, ValueError, OverflowError, BrowserError, RecursionError):
            counts["invalid"] += 1
    return counts, [dict(model=model, effort=effort, pinned=pinned, checks=checks)
                    for (model, effort, pinned), checks in sorted(routes.items())]


def _review_status(layout: RuntimeLayout, live: dict, queue, start: float, end: float) -> str:
    path = layout.state_dir / "progress_review.json"
    if not path.exists() and not path.is_symlink():
        return "none"
    revision = live.get("idle_goal_revision")
    if queue.invalid or not isinstance(revision, str) or not revision:
        return "unverified"
    try:
        review = reviewed_progress(layout.control_worktree, layout.state_dir, queue.goal, revision, end)
    except (OSError, ValueError, OperatorError, OverflowError, RecursionError):
        return "unverified"
    if (review is None or not review.matches(live.get("progress_key"))
            or live.get("progress_checked_at") != review.finished_at):
        return "unverified"
    return review.kind if review.finished_at >= start else "outside_window"


def delivery_snapshot(layout: RuntimeLayout) -> tuple[dict, list[str]]:
    """The recap and upgrade checks must agree about unresolved delivery."""
    state = layout.state_dir
    path = state / "browser_status.json"
    browser = _read(path)
    status = "unknown" if not browser and (path.is_symlink() or path.exists()) else _state(browser, _BROWSER)
    reported = browser.get("pending_receipts", 0)
    if type(reported) is not int or reported < 0:
        status, reported = "unknown", 0
    uncertain = state / "browser_submission_uncertain.json"
    holds = state / "browser_delivery_holds"
    outbox = state / "browser_outbox"
    blocked = uncertain.exists() or uncertain.is_symlink() or holds.is_symlink() or outbox.is_symlink()
    try:
        blocked = blocked or (holds.exists() and any(holds.iterdir()))
        queued = (sorted(p.stem for p in outbox.iterdir() if p.name.endswith(".json"))
                  if not outbox.is_symlink() and outbox.exists() else [])
    except OSError:
        blocked, queued = True, []
    pending = max(reported, len(queued))
    if status in {"ready", "not_reported"} and (blocked or pending):
        status = "held" if blocked else "queued"
    return dict(browser_delivery_state=status, browser_pending_receipts=pending,
                browser_delivery_held=blocked or status not in {"ready", "not_reported"}
                or status == "not_reported" and layout.browser_enabled), queued


def _subject(text: str) -> str:
    if (not re.fullmatch(r"[\w .,()#'!:+-]{1,140}", text)
            or re.search(r"(?:password|token|secret|bearer|private.key|[A-Za-z0-9_]{32})", text, re.I)):
        return "Commit subject withheld"
    return text


def build_summary(
    layout: RuntimeLayout,
    *,
    since: datetime,
    now: datetime | None = None,
    max_items: int = 6,
) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    if since.tzinfo is None or now.tzinfo is None or since > now:
        raise ValueError("session summary requires a valid timezone-aware interval")
    if type(max_items) is not int or max_items < 1:
        raise ValueError("session summary requires a positive item count")
    start, end = since.timestamp(), now.timestamp()
    queue = queue_snapshot(layout.control_worktree, end)
    wake, routes = _wake_evidence(layout, start, end)
    completed, failed, cancelled, pending = [], [], [], []
    evidence = dict(matched=0, legacy=0, invalid=queue.invalid, incomplete=0)
    cancellation = dict(requested=0, invalid=sum(value == "invalid" for value in queue.cancellations.values()))
    blockers = Counter()
    for rid, at in queue.pending.items():
        marker = queue.cancellations.get(rid)
        state = "pending"
        if marker == "requested":
            cancellation["requested"] += 1
            state = "cancellation_requested"
        elif marker == "invalid":
            state = "cancellation_unverified"
        pending.append(dict(request_id=rid, title=_title(rid), state=state,
                            timestamp=datetime.fromtimestamp(at, timezone.utc).isoformat()))
    for rid, receipt in queue.receipts.items():
        binding = receipt["binding"]
        timestamp = _date(receipt.get("finished_at_utc"))
        if binding == "orphan" or timestamp is None or not receipt.get("state") or timestamp > now:
            evidence["incomplete"] += 1
            continue
        if timestamp < since:
            continue
        if queue.cancellations.get(rid) == "invalid" and receipt["state"] != "cancelled":
            continue
        evidence[binding] += 1
        if receipt["blocker"]:
            blockers[receipt["blocker"]] += 1
        group = {"succeeded": completed, "cancelled": cancelled}.get(receipt["state"], failed)
        group.append(dict(request_id=rid, title=_title(rid), state=receipt["state"],
                          timestamp=timestamp.isoformat(), binding=binding))
    for group in (completed, failed, cancelled):
        group.sort(key=lambda row: row["timestamp"], reverse=True)
    evidence["repeated_blockers"] = sum(n - 1 for n in blockers.values())

    # Git commits are evidence of code changes, but not necessarily by Do Again.
    # Never include diff contents, command stdout, applicant data, or credentials.
    commits: list[str] = []
    cmd = [
        "git", "-C", str(layout.repo), "log",
        "--since=" + since.isoformat(),
        "--until=" + now.isoformat(),
        "--no-merges", "--format=%s", "-n", str(max_items),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=8)
        if proc.returncode == 0:
            commits = [_subject(line.strip()) for line in proc.stdout.splitlines()
                       if line.strip()][:max_items]
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        pass
    live = _read(layout.state_dir / "liveness.json")
    issue = live.get("issue_number")
    ledger = layout.state_dir / "incidents"
    incidents = [] if ledger.is_symlink() else sorted(path.name for path in ledger.glob("*.json"))
    return {
        "schema_version": 1,
        "project": layout.repo.name,
        "window_start_utc": since.isoformat(),
        "window_end_utc": now.isoformat(),
        "totals": {
            "succeeded": len(completed),
            "failed_or_blocked": len(failed),
            "cancelled": len(cancelled),
            "pending": len(pending),
        },
        "recent_completed": completed[:max_items],
        "recent_failed": failed[:max_items],
        "recent_cancelled": cancelled[:max_items],
        "recent_pending": pending[:max_items],
        "recent_project_commits": commits,
        "receipt_evidence": evidence,
        "cancellation_evidence": cancellation,
        "wake_evidence": wake,
        "chat_route_evidence": routes,
        "latest_review": _review_status(layout, live, queue, start, end),
        "watchdog_state": _state(live, _WATCHDOG),
        "watchdog_issue_number": issue if type(issue) is int and issue > 0 else None,
        **delivery_snapshot(layout)[0],
        "local_incident_files": [name for name in incidents[-max_items:]
                                 if re.fullmatch(r"(?:browser-submission-unacknowledged|runtime-upgrade-[a-f0-9]{20})\.json", name)],
        "local_incident_count": len(incidents) + int(ledger.is_symlink()),
        "disclaimer": (
            "A receipt records an execution result. "
            "Git commits may include non-Do Again changes. Neither alone "
            "proves features deployed or end-to-end behavior. Route checks and visible markers "
            "cannot establish that a model answered or made a useful decision."
        ),
    }


def render_summary(data: dict[str, Any]) -> str:
    totals = data["totals"]
    evidence = data["receipt_evidence"]
    cancellation = data.get("cancellation_evidence", {})
    requested = cancellation.get("requested", 0)
    invalid = cancellation.get("invalid", 0)
    delivery = data["browser_delivery_state"]
    if delivery == "ready" and (data["browser_delivery_held"] or data["browser_pending_receipts"]):
        delivery = "held" if data["browser_delivery_held"] else "queued"
    cancellation_total = f"{totals['cancelled']} cancelled · " if "cancelled" in totals else ""
    wake = data["wake_evidence"]
    watchdog = data["watchdog_state"]
    review = {
        "uncertainty_reduced": "a reviewed observation narrowed the alternatives",
        "correction_applied": "a reviewed correction changed the Git revision",
        "outside_window": "the recorded decision falls outside this window",
        "unverified": "the recorded review could not be verified",
        "none": "no review is recorded",
    }[data["latest_review"]]
    lines = [
        "# Do Again — Work recap",
        "",
        f"**Project:** {data['project']}",
        f"**Window:** {data['window_start_utc']} → {data['window_end_utc']}",
        "",
        "## At a glance",
        f"- {totals['succeeded']} reported successful · "
        f"{totals['failed_or_blocked']} failed/blocked · "
        f"{cancellation_total}{totals['pending']} pending",
        f"- Watchdog: {data['watchdog_state']} · Browser delivery: "
        f"{delivery} ({data['browser_pending_receipts']} queued)",
        "",
        "## Evidence in this window",
        f"- {evidence['matched']} receipts matched request fingerprints · {evidence['legacy']} legacy receipts",
        f"- {evidence['repeated_blockers']} repeated failures with matching inputs, goal and disposition",
        f"- {wake['idle']} idle and {wake['ci']} CI wake reservations · {wake['verified_routes']} with "
        "observed Chat model and effort evidence",
        *(f"- Chat {route['model']} · {route['effort']} · {route['checks']} pre-dispatch checks · "
          + ("matched the project pin" if route["pinned"] else "no project pin")
          for route in data.get("chat_route_evidence", [])),
        f"- {wake['uncertain']} uncertain · {wake['submitted_unverified']} submitted without confirmation · "
        f"{wake['observed']} visible wake markers",
        f"- Latest operator review only — {review}",
        "",
        "## Code changes in this window",
    ]
    if data["recent_project_commits"]:
        lines.extend("- " + subject for subject in data["recent_project_commits"])
    else:
        lines.append("- No project commits recorded in this window")
    lines += ["", "## Completed requests (with receipts)"]
    if data["recent_completed"]:
        lines.extend("- " + item["title"] + " (" + item["request_id"] + ")"
                     + (" · legacy, fingerprint unverified" if item["binding"] == "legacy" else "")
                     for item in data["recent_completed"])
    else:
        lines.append("- None recorded")
    if data.get("recent_cancelled"):
        lines += ["", "## Reported cancellations"]
        lines.extend("- " + item["request_id"]
                     + (" · legacy, fingerprint unverified" if item["binding"] == "legacy" else "")
                     for item in data["recent_cancelled"])
    lines += ["", "## Remaining / needs attention"]
    before = len(lines)
    if requested:
        lines.append(f"- Cancellations awaiting a terminal receipt · {requested}")
    if invalid:
        lines.append(f"- Conflicting or unverified cancellation records · {invalid}")
    if evidence["legacy"]:
        lines.append("- Legacy receipts have unverified request fingerprints")
    for item in data["recent_pending"]:
        label = {"cancellation_requested": "Cancellation requested",
                 "cancellation_unverified": "Cancellation unverified"}.get(item.get("state"), "Pending request")
        lines.append(f"- {label}: {item['request_id']}")
    if (watchdog.startswith("stalled") or watchdog.endswith(("_uncertain", "_observed"))
            or watchdog in {"blocked", "unknown", "recovering"}):
        lines.append("- Watchdog needs attention: " + data["watchdog_state"])
    if data.get("watchdog_issue_number"):
        lines.append(f"- Watchdog incident: #{data['watchdog_issue_number']}")
    if data["browser_pending_receipts"]:
        lines.append(f"- {data['browser_pending_receipts']} receipts need delivery/reconciliation")
    if data["browser_delivery_held"]:
        lines.append("- Browser delivery is unresolved. Inspect the private journal before resuming.")
    if data["local_incident_count"]:
        lines.append(f"- {data['local_incident_count']} local incident record(s) require review")
    excluded = evidence["invalid"] + evidence["incomplete"]
    if excluded:
        lines.append(f"- {excluded} invalid, incomplete or unrelated queue records excluded across local history")
    if wake["invalid"] or data["latest_review"] == "unverified":
        lines.append("- Some wake or review evidence could not be verified")
    if wake["uncertain"] or wake["submitted_unverified"]:
        lines.append("- Inspect uncertain wake reservations before retrying any action")
    if before == len(lines):
        lines.append("- No additional alerts in the available local records")
    lines += ["", "## Failed attempts (history, may have been superseded)"]
    if data["recent_failed"]:
        lines.extend("- " + item["request_id"] for item in data["recent_failed"])
    else:
        lines.append("- None recorded in this window")
    lines += ["", "## Suggested next step"]
    reconcile = (requested or invalid or excluded or evidence["legacy"] or wake["invalid"]
                 or wake["uncertain"] or wake["submitted_unverified"] or data["latest_review"] == "unverified")
    reconcile_delivery = data["browser_pending_receipts"] or data["browser_delivery_held"]
    if reconcile or reconcile_delivery:
        if reconcile:
            lines.append("- Reconcile request, cancellation and receipt records without running or retrying affected requests")
        if reconcile_delivery:
            lines.append("- Reconcile receipt delivery before resuming or upgrading")
    elif watchdog == "stalled_context_limit":
        lines.append("- Verify the successor conversation and context handoff before continuing")
    elif watchdog.startswith("stalled"):
        lines.append("- Inspect the watchdog incident and verify a fresh execution receipt")
    elif data["recent_pending"]:
        lines.append("- Inspect the oldest pending request and confirm its current authorization")
    else:
        lines.append("- Review completed changes and verify end-to-end behavior before calling features shipped")
    lines += ["", "## What this confirms", data["disclaimer"], ""]
    return "\n".join(lines)


def save_summary(layout: RuntimeLayout, data: dict[str, Any], rendered: str) -> Path:
    """Only write local state. Never upload private recaps to control/GitHub."""
    path = layout.state_dir / "session_reports"
    end = datetime.fromisoformat(data["window_end_utc"]).astimezone(timezone.utc)
    report_path = path / f"{end:%Y%m%dT%H%M%S%fZ}-{secrets.token_hex(4)}.md"
    content = rendered.encode("utf-8")
    reserve_bytes(report_path, content)
    replace_bytes(path / "latest.md", content)
    atomic_json(path / "latest.json", data)
    return report_path
