"""Fail closed on an ambiguous project destination, draft, or required UI selection."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from urllib.parse import urlsplit

from ..core.schema import unique_object
from .errors import BrowserError


def chat_id(url: str) -> str:
    parts = urlsplit(url)
    if (parts.scheme, parts.netloc) != ("https", "chatgpt.com"):
        return ""
    match = re.fullmatch(r"/(?:g/[^/]+/)?c/([A-Za-z0-9_-]+)/?", parts.path)
    return match[1] if match and not match[1].startswith("local-") else ""


def check_destination(expected: str, observed: str, *, after: bool = False) -> None:
    """New-chat navigation is valid only after the dispatch gesture."""
    if not expected or not observed:
        raise BrowserError("missing browser destination evidence")
    before, live = urlsplit(expected), urlsplit(observed)
    if (before.scheme, before.netloc) == ("https", "chatgpt.com"):
        if chat_id(expected):
            if chat_id(expected) == chat_id(observed) and before.path.rstrip("/") == live.path.rstrip("/"):
                return
        elif before.path in {"", "/"}:
            if (after and chat_id(observed)) or (not after and observed == expected):
                return
    elif before.scheme == "http" and before.hostname == "127.0.0.1" and expected == observed:
        return  # The existing offline browser smoke fixture has no ChatGPT navigation.
    raise BrowserError("live tab differs from the authorized ChatGPT destination")


def _qualified_route(route: object) -> bool:
    return (isinstance(route, dict) and set(route) == {"surface", "model", "effort"}
            and route["surface"] == "Chat" and isinstance(route["model"], str)
            and re.fullmatch(r"GPT-[0-9]+[.][0-9]+", route["model"]) is not None
            and route["effort"] in ("Low", "Medium", "High", "Extra High"))


def verified_chat_route(proof: dict, required: dict | None) -> bool:
    """A complete observation must match the recorded pin, including explicit absence."""
    return (isinstance(proof, dict) and "required_route" in proof and proof["required_route"] == required
            and _qualified_route(proof.get("observed_route"))
            and (required is None or proof["observed_route"] == required))


def _committed_pin(path: Path) -> str | None:
    repo = path.parent
    try:
        (repo / ".git").lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise BrowserError("unavailable project Git metadata") from exc

    def inspect(*args):
        return subprocess.run(
            ["git", "--no-lazy-fetch", "--no-replace-objects", "-C", str(repo), *args],
            capture_output=True, timeout=5,
            env={k: v for k, v in os.environ.items() if k not in {
                "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
                "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_INDEX_FILE",
            }},
        )

    try:
        entry = inspect("ls-tree", "-z", "HEAD", "--", path.name)
        if entry.returncode:
            if (inspect("rev-parse", "--quiet", "--verify", "HEAD").returncode == 1
                    and inspect("symbolic-ref", "--quiet", "HEAD").returncode == 0):
                return None
            raise BrowserError("unavailable committed project Chat route")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BrowserError("cannot verify committed project Chat route") from exc
    if not entry.stdout:
        return None
    match = re.fullmatch(rb"100(?:644|755) blob ([a-f0-9]{40}|[a-f0-9]{64})\t" + re.escape(path.name.encode())
                         + rb"\0", entry.stdout)
    if not match:
        raise BrowserError("unsafe committed project Chat route")
    return match[1].decode()


def project_route(repo: Path) -> dict | None:
    """A pin can restrict a send. It never enables service, browser or execution access."""
    path = Path(repo) / "do-again-chat-route.json"
    committed = _committed_pin(path)
    try:
        original = path.lstat()
    except FileNotFoundError:
        if committed:
            raise BrowserError("committed project Chat route pin was removed")
        return None
    except OSError as exc:
        raise BrowserError("unavailable project Chat route pin") from exc
    if not stat.S_ISREG(original.st_mode) or not 0 < original.st_size <= 1024:
        raise BrowserError("unsafe project Chat route pin")
    try:
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            raw = stream.read(1025)
            after = path.lstat()
        if (not os.path.samestat(original, opened) or not os.path.samestat(opened, after)
                or original.st_mtime_ns != after.st_mtime_ns or len(raw) != original.st_size):
            raise BrowserError("project Chat route pin changed while reading")
        if committed:
            digest = hashlib.sha1 if len(committed) == 40 else hashlib.sha256
            if digest(f"blob {len(raw)}\0".encode() + raw).hexdigest() != committed:
                raise BrowserError("committed project Chat route pin was changed")
        policy = json.loads(raw, object_pairs_hook=unique_object)
    except (OSError, ValueError, RecursionError) as exc:
        raise BrowserError("unreadable project Chat route pin") from exc
    if not _qualified_route(policy):
        raise BrowserError("invalid project Chat route pin")
    return policy


def observe_route(state: dict, required: dict | None) -> dict:
    if any(not isinstance(state.get(k, []), list)
           or not all(isinstance(x, str) for x in state.get(k, [])) for k in ("surfaces", "controls")):
        raise BrowserError("invalid composer control evidence")
    surfaces = set(state.get("surfaces", []))
    if surfaces - {"Chat"}:
        raise BrowserError("another surface is selected instead of ordinary Chat")
    models, efforts = set(), set()
    for text in state.get("controls", []):
        if re.search(r"\b(Work|Pro|Codex)\b", text, re.I):
            raise BrowserError("unexpected composer route")
        label = " ".join(text.strip().split())
        if re.search(r"\b(Latest|Auto)\b", label, re.I):
            raise BrowserError("automatic model selection does not establish the required model")
        match = re.fullmatch(
            r"(?:(?:Model|Switch model|Current model)[,: ]+)?(?:GPT[- ]?)?"
            r"([0-9]+[.][0-9]+)(?:[ ,·-]+(Low|Medium|High|Extra High))?", label, re.I)
        if match:
            models.add("GPT-" + match[1])
            if match[2]:
                efforts.add(match[2].title())
            continue
        match = re.fullmatch(r"(?:(?:Reasoning effort|Effort)[,: ]+)?(Low|Medium|High|Extra High)", label, re.I)
        if match:
            efforts.add(match[1].title())
        elif re.search(r"GPT|\d+\.\d+|\b(Low|Medium|High)\b", label, re.I):
            raise BrowserError("unrecognized composer selection conflicts with a required route")
    observed = {key: next(iter(values)) if len(values) == 1 else None
                for key, values in (("surface", surfaces), ("model", models), ("effort", efforts))}
    if required is not None and observed != required:
        raise BrowserError("required Chat surface, model and effort were not uniquely verified")
    return observed


# Inspect selected controls outside message history. No text from assistant turns
# or user messages is searched for route settings. Never change the picker.
COMPOSER_JS = r"""
const visible = el => el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
const scoped = selector => Array.from(document.querySelectorAll(selector)).filter(el =>
  visible(el) && !el.closest('[data-message-author-role],[data-testid^="conversation-turn-"],article,#messages'));
const preferred = scoped('#prompt-textarea,[data-testid="prompt-textarea"]');
const editors = preferred.length ? preferred :
  scoped('textarea[placeholder],div[contenteditable="true"][role="textbox"]');
const el = editors.length === 1 ? editors[0] : null;
const value = el ? ('value' in el ? el.value : el.innerText) : null;
const selected = scoped('[aria-selected="true"],[aria-pressed="true"],[aria-checked="true"]');
const labels = el => [el.getAttribute('aria-label'), el.innerText].filter(Boolean).map(s => s.trim());
const surfaces = selected.flatMap(labels).filter(s => /^(Chat|Work|Codex)$/.test(s));
const controls = scoped('[data-testid="model-switcher-dropdown-button"],button[aria-label*="model" i],button[aria-label*="effort" i],form button[aria-haspopup="menu"],[data-testid="composer"] button[aria-haspopup="menu"]').flatMap(labels);
const users = messageNodes('user');
const lastUser = users[users.length-1];
const latest = lastUser ? (lastUser.innerText || lastUser.textContent || '').replace(/^You said:\s*\n/, '') : '';
const stop = document.querySelector('[data-testid="stop-button"],button[aria-label="Stop generating"],button[aria-label="Stop response"]');
"""
