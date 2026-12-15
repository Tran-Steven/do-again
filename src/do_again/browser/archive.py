"""Ownership, evidence and UI checks for one inactive Chat conversation."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time
from typing import Callable

from ..core.control import control_stat, read_record, read_record_bytes
from ..core.schema import OperatorError, unique_object
from . import cdp
from .dispatch import chat_id
from .errors import BrowserError, BrowserSubmissionUncertain
from .storage import utc_now


def candidates(values: list[str] | None) -> set[str]:
    result = set()
    for value in values or ():
        if not isinstance(value, str) or not value or chat_id(f"https://chatgpt.com/c/{value}") != value:
            raise BrowserError("invalid conversation id")
        result.add(value)
    return result


def owned(registry: dict, repo: Path, key: str) -> dict[str, dict]:
    rows = registry.get("chats", [])
    if not isinstance(rows, list):
        raise BrowserError("invalid owned Chat registry")
    result = {}
    project = str(repo.resolve())
    for row in rows:
        identity = chat_id(row.get("chat_url")) if isinstance(row, dict) else ""
        if (not identity or identity in result or row.get("chat_id") != identity
                or row.get("repo") != project or row.get("project_key") != key
                or row.get("archive_state") not in ("active", "archived")):
            raise BrowserError("missing, conflicting or duplicate Chat ownership")
        result[identity] = row
    return result


def receipt_index(directory: Path, ids: set[str]) -> dict[str, list[dict]]:
    if not ids or not directory.is_dir() or directory.is_symlink():
        return {}
    evidence = {}
    for path in sorted(directory.glob("*.json")):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            raw = read_record_bytes(path)
            text = raw.decode("utf-8")
            hits = ids.intersection(match[0] for match in re.finditer(r"[A-Za-z0-9_-]+", text))
            if not hits:
                continue
            payload = json.loads(text, object_pairs_hook=unique_object)
        except (OSError, ValueError, RecursionError, OperatorError):
            continue
        if not isinstance(payload, dict):
            continue
        row = {
            "receipt": path.name, "request_id": payload.get("request_id"), "state": payload.get("state"),
            "operation": payload.get("operation"), "sha256": hashlib.sha256(raw).hexdigest(),
        }
        for identity in hits:
            evidence.setdefault(identity, []).append(row)
    return evidence


def history(repo: Path, previous, predecessor, directory: Path, profile: Path) -> dict[str, list[str]]:
    evidence = {}

    def record(url, source):
        identity = chat_id(url)
        if identity and source not in evidence.setdefault(identity, []):
            evidence[identity].append(source)

    record(previous, "project_previous_chat")
    record(predecessor, "rollover_predecessor")
    checkpoints = directory / "checkpoints"
    if not checkpoints.is_symlink():
        for path in sorted(checkpoints.glob("*.json")):
            try:
                checkpoint = read_record(path)
            except (OperatorError, OSError, ValueError, RecursionError):
                continue
            if checkpoint.get("repo") == str(repo):
                record(checkpoint.get("active_chat_url"), f"checkpoint:{path.name}")
    database = profile / "Default" / "History"
    try:
        if control_stat(profile, database) and database.is_file():
            with closing(sqlite3.connect(f"{database.as_uri()}?immutable=1", uri=True)) as connection:
                for url, in connection.execute(
                    "SELECT url FROM urls WHERE url LIKE ? ORDER BY last_visit_time DESC LIMIT 5000",
                    ("https://chatgpt.com/c/%",),
                ):
                    record(url, "dedicated_browser_history")
    except (OperatorError, sqlite3.Error, OSError, ValueError):
        pass
    return evidence


def inventory(repo, bound, registry, settled, selected, historical, receipts):
    rows = []
    selected = None if selected is None else dict.fromkeys(selected)
    for identity, chat in registry.items():
        active = identity in bound
        reason = ("currently_bound" if active else "already_archived" if chat["archive_state"] == "archived" else
                  "unresolved_chat_transition" if not settled else
                  "outside_selection" if selected is not None and identity not in selected else "verified_owned_inactive")
        rows.append(dict(chat_id=identity, chat_url=chat["chat_url"], provenance="owned_registry",
                         ownership_verified=True, active_bound=active, archive_state=chat["archive_state"],
                         eligible=reason == "verified_owned_inactive", reason=reason))
    ids = historical if selected is None else selected
    unknown = [key for key in ids if key not in registry]
    index = receipt_index(receipts, set(unknown))
    for identity in unknown:
        evidence, sources = index.get(identity, []), historical.get(identity, [])
        active = identity in bound
        reason = ("currently_bound" if active else "needs_content_verification" if evidence or sources
                  else "no_corroborating_receipts")
        rows.append(dict(chat_id=identity, chat_url=f"https://chatgpt.com/c/{identity}", active_bound=active,
                         provenance="historical_candidate", ownership_verified=False, archive_state="unverified",
                         eligible=False, reason=reason, evidence=evidence, historical_evidence=sources))
    return dict(schema_version=1, repo=str(repo), active_bound_chat_ids=sorted(bound), candidates=rows,
                generated_utc=utc_now())


def enqueue(items, eligible, project, predecessor):
    by_id = {item["chat_id"]: item for item in items}
    changed = []
    for identity, url in eligible.items():
        prior = by_id.get(identity, {})
        if prior and prior.get("state") not in {"blocked_active", "blocked_unowned"}:
            if (predecessor is not None and prior.get("state") in {"pending", "retry"}
                    and "predecessor_sha256" not in prior):
                prior["predecessor_sha256"] = predecessor
                changed.append(identity)
            continue
        item = dict(chat_id=identity, chat_url=url, project_key=project, state="pending",
                    attempts=prior.get("attempts", 0), queued_utc=utc_now(), last_error=None)
        if "predecessor_sha256" in prior or predecessor is not None:
            item["predecessor_sha256"] = prior.get("predecessor_sha256", predecessor)
        by_id[identity] = item
        changed.append(identity)
    return list(by_id.values()), changed


_HEADER = r"""
if (location.origin !== expected.origin || location.pathname !== expected.pathname) return 'changed_url';
const visible = el => el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden' &&
    !el.closest('nav,aside,article,[data-message-author-role],[data-conversation-role],[data-testid^="conversation-turn-"],#messages');
const label = el => (el.getAttribute('aria-label') || el.innerText || '').trim();
const options = Array.from(document.querySelectorAll('header button,[data-testid="conversation-options-button"]'))
    .filter(el => visible(el) && !el.disabled && /^(more|more options|conversation options)$/i.test(label(el)));
if (options.length !== 1) return 'unbound_menu';
const button = options[0];
"""

_OPEN = _HEADER + r"""
if (button.getAttribute('aria-expanded') === 'true') return 'already_open';
button.click();
return 'opened_menu';
"""

_ARCHIVE = _HEADER + r"""
const menus = Array.from(document.querySelectorAll('[role="menu"]')).filter(visible);
if (menus.length !== 1 || button.getAttribute('aria-expanded') !== 'true') return 'unbound_menu';
const menu = menus[0];
if (!(menu.id && button.getAttribute('aria-controls') === menu.id) &&
    !(button.id && menu.getAttribute('aria-labelledby') === button.id)) return 'unbound_menu';
const actions = Array.from(menu.querySelectorAll('button,[role="menuitem"]')).filter(el =>
    visible(el) && !el.disabled && el.getAttribute('aria-disabled') !== 'true' &&
    /^archive( chat| conversation)?$/i.test(label(el)));
if (actions.length !== 1) return 'unbound_action';
const acknowledged = () => Array.from(document.querySelectorAll('[role="status"],[role="alert"]'))
    .some(el => visible(el) && /^(chat|conversation) archived[.!]?(\s+undo)?$/i.test(label(el)));
if (acknowledged()) return 'old_acknowledgment';
actions[0].click();
for (let sample = 0; sample < 40; sample++) {
  if (acknowledged()) return 'archive_confirmed';
  await new Promise(resolve => setTimeout(resolve, 100));
}
return 'unconfirmed';
"""


def archive_chat_via_ui(target: cdp.Target, *, recheck: Callable[[], None]) -> str:
    prefix = "(async () => {const expected = new URL(" + json.dumps(target.url) + ");"
    opened = cdp.evaluate(target, prefix + _OPEN + "})()", timeout=10.0, user_gesture=True)
    if opened != "opened_menu":
        raise BrowserError("archive lacks an unambiguous conversation menu")
    time.sleep(0.2)
    recheck()
    try:
        result = cdp.evaluate(target, prefix + _ARCHIVE + "})()", timeout=10.0, user_gesture=True)
    except Exception as exc:
        raise BrowserSubmissionUncertain("archive action interrupted") from exc
    if result in ("changed_url", "unbound_menu", "unbound_action", "old_acknowledgment"):
        raise BrowserError("no verified archive action for this Chat conversation")
    if result != "archive_confirmed":
        raise BrowserSubmissionUncertain("archive lacks a new confirmation")
    return result
