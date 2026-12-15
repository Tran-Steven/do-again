"""Ownership, evidence and UI checks for one inactive Chat conversation."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import time
from typing import Callable

from ..core.control import CONTROL_RECORD_BYTES
from ..core.schema import unique_object
from . import cdp
from .dispatch import chat_id
from .errors import BrowserError, BrowserSubmissionUncertain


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
            with path.open("rb") as stream:
                raw = stream.read(CONTROL_RECORD_BYTES + 1)
            if len(raw) > CONTROL_RECORD_BYTES:
                continue
            text = raw.decode("utf-8")
            hits = ids.intersection(match[0] for match in re.finditer(r"[A-Za-z0-9_-]+", text))
            if not hits:
                continue
            payload = json.loads(text, object_pairs_hook=unique_object)
        except (OSError, ValueError, RecursionError):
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
