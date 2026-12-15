"""Bounded observations of Chat controls and the visible conversation."""
from __future__ import annotations

import json
from typing import Any

from . import cdp
from .errors import BrowserError


# Inspect selected controls outside message history. No text from assistant turns
# or user messages is searched for route settings. Never change the picker.
COMPOSER_JS = r"""
const present = selector => scoped(selector).filter(node => {
  const rect = node.getBoundingClientRect();
  if (!rect.width || !rect.height || getComputedStyle(node).visibility !== 'visible') return false;
  for (let n = node; n; n = n.parentElement) if (getComputedStyle(n).opacity === '0') return false;
  return true;
});
const enabled = node => !node.matches(':disabled,[disabled],[readonly]') &&
  !node.closest('[inert],[aria-hidden="true" i],[aria-disabled="true" i],[aria-readonly="true" i]') &&
  getComputedStyle(node).pointerEvents !== 'none';
const preferred = '#prompt-textarea,[data-testid="prompt-textarea"]';
const editorSelector = preferred + ',textarea,[contenteditable="true" i],[contenteditable=""],[contenteditable="plaintext-only" i]';
const editors = present(editorSelector);
const candidate = editors.length === 1 ? editors[0] : null;
const el = candidate && candidate.matches(preferred + ',textarea[placeholder],div[contenteditable="true"][role="textbox"]') &&
  (candidate.matches('textarea') || (candidate.isContentEditable && !('value' in candidate))) ? candidate : null;
const editable = !!el && enabled(el);
const form = el && (el.form || el.closest('form'));
const send = '[data-testid="send-button"],[data-testid="composer-submit-button"],#composer-submit-button,button[aria-label="Send prompt"],button[aria-label="Send message"],button[aria-label="Send"]';
const otherSubmit = 'button:not([type="button"]):not([type="reset"]),input[type="submit"],input[type="image"]';
const submitters = present(send + ',' + otherSubmit).filter(b =>
  b.matches(send) || (form && b.form === form));
const submit = submitters.length === 1 ? submitters[0] : null;
const submitBlocked = !editable || !submit || !submit.matches('button:not([type="reset"])') ||
  !submit.matches(send) || submit.form !== form || !enabled(submit) ||
  (submit.hasAttribute('aria-label') && !['Send', 'Send prompt', 'Send message'].includes(submit.getAttribute('aria-label')));
const value = el ? ('value' in el ? el.value : el.innerText) : null;
const exactDraft = expected => {
  if (!editable) return false;
  if ('value' in el || el.textContent === expected) return value === expected;
  const lines = expected.split('\n');
  if (lines.length < 2 || el.textContent !== lines.join('')) return false;
  if (!el.querySelector('p')) return value === expected;
  return el.childNodes.length === lines.length &&
    lines.every((line, i) => el.childNodes[i].nodeName === 'P' && el.childNodes[i].textContent === line) &&
    (value === expected || value === lines.join('\n\n'));
};
"""


_ROUTE_JS = r"""
const selected = scoped('[aria-selected="true"],[aria-pressed="true"],[aria-checked="true"]');
const labels = el => [el.getAttribute('aria-label'), el.innerText].filter(Boolean).map(s => s.trim());
const surfaces = selected.flatMap(labels).filter(s => /^(Chat|Work|Codex)$/.test(s));
const controls = scoped('[data-testid="model-switcher-dropdown-button"],button[aria-label*="model" i],button[aria-label*="effort" i],form button[aria-haspopup="menu"],[data-testid="composer"] button[aria-haspopup="menu"]').flatMap(labels);
const users = messageNodes('user');
const lastUser = users[users.length-1];
const latest = lastUser ? userText(lastUser) : '';
"""


_MESSAGE_NODES_JS = r"""
const roles = new Map();
const roleSelector = '[data-message-author-role],[data-conversation-role]';
for (const el of document.querySelectorAll(roleSelector + ',h1,h2,h3,h4,h5,h6')) {
  let role = el.getAttribute('data-message-author-role') || el.getAttribute('data-conversation-role');
  let unit = el.hasAttribute('data-conversation-role') ? el.parentElement : el;
  if (!role) {
    if (el.closest(roleSelector)) continue;
    const label = (el.innerText || el.textContent || '').trim();
    role = label === 'You said:' ? 'user' : label === 'ChatGPT said:' ? 'assistant' : '';
    if (!role) continue;
    unit = el.closest('[data-testid^="conversation-turn-"]') || el.parentElement;
    if (!unit || unit.querySelector(roleSelector)) continue;
  }
  if (roles.has(unit) && roles.get(unit) !== role) throw new Error('ambiguous Chat message roles');
  roles.set(unit, role);
}
const messageNodes = role => Array.from(roles.keys()).filter(el => !role || roles.get(el) === role);
const userText = node => (node.innerText || node.textContent || '').replace(/^You said:\s*\n/, '');
const turnId = node => node && (node.getAttribute('data-message-id') ||
    node.querySelector('[data-message-id]')?.getAttribute('data-message-id')) || null;
const exactTurns = (nodes, text) => nodes.filter(node => userText(node) === text).length;
"""


_CONTROLS_JS = _MESSAGE_NODES_JS + r"""
const visible = el => el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
const scoped = selector => Array.from(document.querySelectorAll(selector)).filter(el => {
  if (!visible(el) || el.closest('[data-testid^="conversation-turn-"],article,#messages')) return false;
  for (let node = el; node; node = node.parentElement) if (roles.has(node)) return false;
  return true;
});
const busy = scoped('[data-testid="stop-button"],button[aria-label="Stop generating"],button[aria-label="Stop response"],button[aria-label="Stop"]').some(el => !el.disabled);
"""


def _normalize_assistant_text(value: Any) -> str:
    text = str(value or "").strip()
    prefix = "ChatGPT said:"
    if text.startswith(prefix):
        remainder = text[len(prefix):]
        if remainder.startswith("\n") or remainder.startswith("\r"):
            return remainder.lstrip("\r\n").strip()
    return text


def _assistant_snapshot(target: cdp.Target) -> dict[str, Any]:
    expression = r"""(() => {""" + _CONTROLS_JS + r"""
return {count:messageNodes('assistant').length, busy, url:location.href};
})()"""
    value = cdp.evaluate(target, expression, timeout=15.0)
    return value if isinstance(value, dict) else {}


def _composer_state(target, text: str, *, focus: bool = False) -> dict:
    # Compare in the tab. Neither the prior draft nor other messages are returned.
    expression = ("(() => {" + _CONTROLS_JS + _ROUTE_JS + COMPOSER_JS
                  + "const expected = " + json.dumps(text) + ";"
                  + ("if (editable && value === '') el.focus({preventScroll:true});" if focus else "")
                  + r"""
const assistants = messageNodes('assistant');
return {url:location.href, surfaces, controls, users:users.length,
        assistants:assistants.length, last_assistant_id:turnId(assistants[assistants.length-1]),
        last_user_id:turnId(lastUser), matching_users:exactTurns(users, expected),
        busy, submit_blocked:submitBlocked, focused:editable && document.activeElement === el,
        empty:value === '', matches:exactDraft(expected),
        no_editor:document.readyState === 'complete' && !editors.length &&
            !document.querySelector(editorSelector + ',input:not([type="hidden"])'),
        accepted:latest === expected};
})()""")
    state = cdp.evaluate(target, expression, timeout=10, user_gesture=focus)
    if (not isinstance(state, dict) or type(state.get("users")) is not int
            or type(state.get("submit_blocked")) is not bool):
        raise BrowserError("ChatGPT composer observation unavailable")
    return state


def _answer_state(target, text: str, expected_users: int) -> dict:
    # Observe the user, following answer and selected route in one DOM read.
    # Never return another turn's answer to a caller waiting on this request.
    expression = ("(() => {" + _CONTROLS_JS + _ROUTE_JS
                  + "const expected = " + json.dumps(text) + ";"
                  + "const expectedUsers = " + str(expected_users) + ";"
                  + r"""
const accepted = !!lastUser && users.length === expectedUsers && latest === expected;
const assistants = messageNodes('assistant');
const following = accepted ? assistants.filter(node =>
    lastUser.compareDocumentPosition(node) & Node.DOCUMENT_POSITION_FOLLOWING) : [];
const answer = following.length === 1 ? following[0] : null;
return {url:location.href, surfaces, controls, users:users.length, accepted,
        user_id:turnId(lastUser), previous_user_id:turnId(users[users.length-2]),
        assistant_id:turnId(answer), matching_users:exactTurns(users, expected),
        busy, count:assistants.length, following:following.length,
        latest:answer ? (answer.innerText || answer.textContent || '').trim() : ''};
})()""")
    state = cdp.evaluate(target, expression, timeout=15.0)
    if (not isinstance(state, dict) or state.get("accepted") is not True
            or any(type(state.get(k)) is not int for k in ("count", "users", "following"))
            or state["users"] != expected_users or state["following"] > 1):
        raise BrowserError("assistant reply is not bound to the accepted user turn")
    return state


def review_tail(target, turns) -> bool:
    """Compare only the exact contiguous turns. No page text leaves the tab."""
    if not 0 < len(turns) <= 12:
        raise BrowserError("invalid review length")
    expression = ("(async () => {" + _CONTROLS_JS + "const expected = " + json.dumps(target.url)
                  + ";const turns = " + json.dumps(turns) + ";" + r"""
if (busy || location.href !== expected) return false;
const nodes = messageNodes().slice(-2 * turns.length);
const digest = async text => {
  const bytes = new TextEncoder().encode(text);
  if (bytes.length > 65536) return null;
  const hash = new Uint8Array(await crypto.subtle.digest('SHA-256', bytes));
  return Array.from(hash, b => b.toString(16).padStart(2, '0')).join('');
};
for (const [idx, [user, assistant, promptHash, replyHash]] of turns.entries()) {
  const q = nodes[idx*2], a = nodes[idx*2+1];
  if (roles.get(q) !== 'user' || roles.get(a) !== 'assistant' ||
      turnId(q) !== user || turnId(a) !== assistant) return false;
  const reply = (a.innerText || a.textContent || '').trim().replace(/^ChatGPT said:[\r\n]+/, '').trim();
  if (await digest(userText(q)) !== promptHash || await digest(reply) !== replyHash) return false;
}
return true;
})()""")
    return cdp.evaluate(target, expression, timeout=5) is True


def _page_contains(target: cdp.Target, text: str) -> bool:
    needle = json.dumps(text)
    expected_url = json.dumps(target.url)
    expression = (
        "(() => {" + _MESSAGE_NODES_JS + r"""
const needle = """ + needle + r""";
const expected = new URL(""" + expected_url + r""");
if (location.origin !== expected.origin || location.pathname !== expected.pathname) return false;
const conversation = document.querySelector('[aria-label="Conversation"]') || document.body;
const users = messageNodes('user').filter(el => conversation.contains(el));
return users.some(el => {
  const content = userText(el).trim();
  if (needle.startsWith('DO_AGAIN_RECEIPTS_READY request_ids=')) {
    return content === needle || content.startsWith(needle + '. ');
  }
  if (needle.startsWith('DO_AGAIN_CI_GATE_COMPLETE token=') ||
      needle.startsWith('DO_AGAIN_LIVENESS_CONTINUE token=')) return content.startsWith(needle + ': ');
  if (needle.startsWith('DO_AGAIN_RECEIPT_READY request_id=')) return content.startsWith(needle);
  return content.includes(needle);
});
})()"""
    )
    return bool(cdp.evaluate(target, expression, timeout=10.0))


def _bootstrap_acknowledged(target: cdp.Target, header: str) -> bool:
    expression = ("(() => {" + _MESSAGE_NODES_JS + "const expected = new URL(" + json.dumps(target.url)
                  + "); const header = " + json.dumps(header) + ";" + r"""
if (location.origin !== expected.origin || location.pathname !== expected.pathname) return false;
const [first, second] = messageNodes();
if (roles.get(first) !== 'user' || roles.get(second) !== 'assistant') return false;
const prompt = userText(first).trim().replace(/\r?\n+/g, '\n');
if (!prompt.startsWith(header.replace(/\n+/g, '\n') + '\n')) return false;
const reply = (second.innerText || second.textContent || '').trim().replace(/^ChatGPT said:\s*\n/, '');
if (prompt.endsWith('\nReply exactly: DO_AGAIN_PROJECT_READY')) return reply === 'DO_AGAIN_PROJECT_READY';
const token = prompt.match(/\nHandoff token: ([a-zA-Z0-9_-]{1,128})\n/);
return !!token && reply === 'DO_AGAIN_HANDOFF_READY ' + token[1] && prompt.endsWith('reply exactly: ' + reply);
})()""")
    return cdp.evaluate(target, expression, timeout=10.0) is True


def _context_limit_warning(target: cdp.Target, *, strict: bool = False) -> str:
    expression = r"""(() => {""" + _MESSAGE_NODES_JS + r"""
const phrases = [
  "you've reached the maximum length for this conversation",
  "you’ve reached the maximum length for this conversation",
  "maximum length for this conversation",
  "maximum conversation length",
  "conversation is too long",
  "keep talking by starting a new chat",
  "start a new chat to continue"
];
const norm = value => String(value || '').replace(/\s+/g, ' ').trim().toLowerCase();
const matches = value => {
  const text = norm(value);
  return phrases.some(p => text.includes(p));
};
if (!matches(document.body ? document.body.innerText : '')) return '';
const visible = el => {
  if (!el || !(el instanceof Element)) return false;
  const r = el.getBoundingClientRect();
  const st = getComputedStyle(el);
  return r.width > 0 && r.height > 0 && st.visibility !== 'hidden' && st.display !== 'none';
};
const ancestors = new Set();
for (const unit of roles.keys()) {
  for (let node = unit.parentElement; node && !ancestors.has(node); node = node.parentElement) ancestors.add(node);
}
const excluded = '#prompt-textarea,[data-testid="prompt-textarea"],textarea,[contenteditable="true"],pre,code';
const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_ELEMENT, {
  acceptNode: el => roles.has(el) || el.matches(excluded) ? NodeFilter.FILTER_REJECT :
                    ancestors.has(el) ? NodeFilter.FILTER_SKIP : NodeFilter.FILTER_ACCEPT
});
for (let el = walker.nextNode(); el; el = walker.nextNode()) {
  if (!visible(el) || el.querySelector(excluded)) continue;
  const text = norm(el.innerText || el.textContent);
  if (!text || text.length > 900 || !matches(text)) continue;
  const turn = el.closest('[data-testid^="conversation-turn-"]');
  if (turn && turn.querySelector(roleSelector) && !el.matches('[role="alert"],[data-testid*="error"]')) continue;
  return phrases.find(phrase => text.includes(phrase));
}
return '';
})()"""
    value = cdp.evaluate(target, expression, timeout=10.0)
    if strict and not isinstance(value, str):
        raise BrowserError("conversation warning status is unavailable")
    return str(value or "").strip()


def _conversation_pressure_chars(target: cdp.Target, *, strict: bool = False) -> int:
    expression = "(() => {" + _MESSAGE_NODES_JS + r"""
const nodes = messageNodes();
return nodes.reduce((sum, el) => sum + String(el.innerText || el.textContent || '').length, 0);
})()"""
    try:
        value = cdp.evaluate(target, expression, timeout=10.0)
    except Exception as exc:
        if strict:
            raise BrowserError("conversation size is unavailable") from exc
        # Proactive rollover is best-effort. A transient metrics read must not
        # block receipt delivery; the context-limit warning remains the hard fallback.
        return 0
    if strict and (type(value) is not int or value < 0):
        raise BrowserError("conversation size is unavailable")
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0
