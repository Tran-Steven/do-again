"""Bounded observations of Chat controls and the visible conversation."""
from __future__ import annotations

import json
import re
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
const noEditor = document.readyState === 'complete' && !editors.length &&
  !document.querySelector(editorSelector + ',input:not([type="hidden"])');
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
const fallback = '[class*="user-message"],[class*="MarkdownRoot"]';
const bodies = new Map();
for (const el of document.querySelectorAll(roleSelector + ',h1,h2,h3,h4,h5,h6')) {
  let role = el.getAttribute('data-message-author-role') || el.getAttribute('data-conversation-role');
  let unit = el.hasAttribute('data-conversation-role') ? el.parentElement : el;
  if (!role) {
    if (el.closest(roleSelector + ',' + fallback + ',[contenteditable],pre,code,blockquote')) continue;
    const label = (el.innerText || el.textContent || '').trim();
    role = label === 'You said:' ? 'user' : label === 'ChatGPT said:' ? 'assistant' : '';
    if (!role) continue;
    unit = el.closest('[data-testid^="conversation-turn-"]') || el.parentElement;
    if (!unit || unit.querySelector(roleSelector)) continue;
  }
  const inner = unit.querySelector('[data-message-author-role]');
  if (el.hasAttribute('data-conversation-role') && inner) {
    if (inner.getAttribute('data-message-author-role') !== role) throw new Error('conflicting message labels');
    continue;
  }
  if (roles.has(unit) && roles.get(unit) !== role) throw new Error('ambiguous Chat message roles');
  roles.set(unit, role);
}
for (const el of document.querySelectorAll(fallback)) {
  if (el.closest(roleSelector + ',[contenteditable],pre,code,blockquote,aside,nav') ||
      el.parentElement?.closest(fallback)) continue;
  let ancestor = el;
  while (ancestor && !roles.has(ancestor)) ancestor = ancestor.parentElement;
  if (ancestor && !bodies.has(ancestor)) continue;
  const unit = el.closest('[data-message-id]');
  if (!unit) {
    if (el.closest('#messages,[aria-label="Conversation"],[data-testid^="conversation-turn-"]'))
      throw new Error('unbound legacy message');
    continue;
  }
  if (unit.querySelector(roleSelector)) continue;
  const user = el.matches('[class*="user-message"]');
  if (bodies.has(unit) || user === el.matches('[class*="MarkdownRoot"]') ||
      !/^[A-Za-z0-9_-]{1,160}$/.test(unit.dataset.messageId)) throw new Error('ambiguous legacy message');
  roles.set(unit, user ? 'user' : 'assistant');
  bodies.set(unit, el);
}
const ordered = [...roles.keys()];
if (bodies.size) ordered.sort((a,b) => a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1);
const messageNodes = role => role ? ordered.filter(el => roles.get(el) === role) : ordered;
const messageText = node => {
  const body = bodies.get(node) || node;
  return body.innerText || body.textContent || '';
};
const userText = node => bodies.has(node) ? messageText(node) : messageText(node).replace(/^You said:\s*\n/, '');
const assistantText = node => messageText(node).trim().replace(/^ChatGPT said:[\r\n]+/, '').trim();
const turnId = node => node && (node.getAttribute('data-message-id') ||
    node.querySelector('[data-message-id]')?.getAttribute('data-message-id')) || null;
const ids = ordered.map(turnId).filter(Boolean);
if (new Set(ids).size !== ids.length) throw new Error('duplicate message identity');
const exactTurns = (nodes, text) => nodes.filter(node => userText(node) === text).length;
"""


_CONTROLS_JS = _MESSAGE_NODES_JS + r"""
const visible = el => el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
const scoped = selector => Array.from(document.querySelectorAll(selector)).filter(el => {
  if (!visible(el) || el.closest('[data-testid^="conversation-turn-"],article,#messages,[data-message-id],pre,code,blockquote')) return false;
  for (let node = el; node; node = node.parentElement) if (roles.has(node)) return false;
  return true;
});
const busy = scoped('[data-testid="stop-button"],button[aria-label="Stop generating"],button[aria-label="Stop response"],button[aria-label="Stop"]').some(el => !el.disabled);
"""


_NOTICES_JS = r"""
const normalize = text => (text || '').replace(/\s+/g,' ').trim().toLowerCase();
const uiNotices = phrases => {
  const hits = new Set();
  if (!document.body) return hits;
  const exclude = roleSelector + ',' + fallback +
    ',[data-message-id],nav,aside,[role="navigation"],[data-testid*="sidebar"],pre,code,blockquote,q,' +
    'script,style,noscript,template,textarea,input,[contenteditable],#prompt-textarea,[data-testid="prompt-textarea"],' +
    '[inert],[hidden],[aria-hidden="true" i]';
  const walker = document.createTreeWalker(document.body,NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT,{
    acceptNode: node => {
      if (node.nodeType === Node.TEXT_NODE) return NodeFilter.FILTER_ACCEPT;
      if (roles.has(node) || node.matches(exclude) || getComputedStyle(node).opacity === '0')
        return NodeFilter.FILTER_REJECT;
      return NodeFilter.FILTER_SKIP;
    }
  });
  const labels = new Map();
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const parent = node.parentElement;
    if (!parent || !visible(parent)) continue;
    const region = parent.closest('[role="alert"],[role="status"],[aria-live],[data-testid*="error"],p,button') || parent;
    const previous = labels.get(region) || '';
    if (previous.length <= 900) labels.set(region,previous + ' ' + node.data.slice(0,901));
  }
  for (const label of labels.values()) {
    const text = normalize(label);
    if (text.length <= 900) for (const phrase of phrases) if (text.includes(phrase)) hits.add(phrase);
  }
  return hits;
};
"""


_DIGEST_JS = r"""
const sha256 = async bytes => {
  const hash = new Uint8Array(await crypto.subtle.digest('SHA-256',bytes));
  return Array.from(hash,b => b.toString(16).padStart(2,'0')).join('');
};
"""


def page_status(target: cdp.Target, *, include_user: bool = False) -> dict[str, Any]:
    """Observe UI state and progress. Only explicit handoff recovery may read the latest user turn."""
    if type(include_user) is not bool:
        raise BrowserError("explicit handoff observation required")
    expression = ("(async () => {" + _CONTROLS_JS + COMPOSER_JS + _NOTICES_JS + _DIGEST_JS
                  + "const includeUser = " + json.dumps(include_user) + ";" + r"""
const url = location.href;
const buttons = present('button,a,[role="button"],[role="link"]').filter(node =>
  !node.closest('[contenteditable],[inert],[aria-hidden="true" i]'));
const labelIs = (node,pattern) => [node.getAttribute('aria-label'),node.innerText].some(v => pattern.test(normalize(v)));
const menu = buttons.some(node => enabled(node) && node.matches('button,[role="button"]') &&
  (node.matches('[data-testid="profile-button"],[data-testid="profile-menu-button"],[data-testid="accounts-profile-button"]') ||
   labelIs(node,/^(open profile menu|profile menu|add files|add files and more)$/)));
const transient = ['network error','error generating','something went wrong'];
const limits = ['access temporarily limited','temporarily limited access to your conversations','requests too quickly'];
const notices = uiNotices([...transient,...limits,'conversation has been deleted','start new chat','log in to continue']);
const login = notices.has('log in to continue') ||
  buttons.some(node => labelIs(node,/^(log in|sign in|sign up|create an account)$/));
const challenge = present('iframe[src*="challenges.cloudflare.com"],.cf-turnstile').length > 0 ||
  (!editable && /^(just a moment|verify you are human|checking your browser)[.… ]*$/i.test(document.title.trim()));
const deleted = notices.has('conversation has been deleted') && notices.has('start new chat');
const limited = limits.some(phrase => notices.has(phrase));
const failure = transient.find(phrase => notices.has(phrase));
if (deleted && (failure || login || challenge || limited)) throw new Error('ambiguous conversation notice');
const users = messageNodes('user'), assistants = messageNodes('assistant');
const result = {url, prompt:editable, empty:editable && value === '', no_editor:noEditor,
  hydrated:editable && document.readyState === 'complete' && menu && !login && !challenge,
  login,challenge,busy,limited,
  binding_notice:login ? 'login' : deleted ? 'conversation has been deleted / start new chat' : failure || '',
  user_count:users.length,assistant_count:assistants.length,latest_role:roles.get(ordered.at(-1)) || '',
  latest_assistant_sha256:''};
if (includeUser) {
  if (users.length && !/^[A-Za-z0-9_-]{1,160}$/.test(turnId(users.at(-1)) || ''))
    throw new Error('unbound handoff turn');
  const latest = users.length ? userText(users.at(-1)) : '';
  if (latest.length > 32768 || new TextEncoder().encode(latest).length > 32768)
    throw new Error('handoff turn exceeds its limit');
  result.latest_user = latest;
}
if (assistants.length) {
  const bytes = new TextEncoder().encode(assistantText(assistants.at(-1)));
  result.latest_assistant_sha256 = await sha256(bytes);
}
if (url !== location.href) throw new Error('conversation changed');
return result;
})()""")
    row = cdp.evaluate(target, expression, timeout=15.0)
    flags = {"prompt", "empty", "no_editor", "hydrated", "login", "challenge", "busy", "limited"}
    keys = flags | {"url", "binding_notice", "user_count", "assistant_count", "latest_role", "latest_assistant_sha256"}
    if include_user:
        keys.add("latest_user")
    if (not isinstance(row, dict) or set(row) != keys or any(type(row[k]) is not bool for k in flags)
            or not isinstance(row["url"], str) or not 0 < len(row["url"]) <= 4096
            or any(type(row[k]) is not int or row[k] < 0 for k in ("user_count", "assistant_count"))
            or row["binding_notice"] not in ("", "login", "network error", "error generating", "something went wrong",
                                             "conversation has been deleted / start new chat")
            or (row["binding_notice"] == "login") != row["login"]
            or row["latest_role"] not in ("", "user", "assistant")
            or bool(row["latest_role"]) != bool(row["user_count"] + row["assistant_count"])
            or row["latest_role"] and not row[row["latest_role"] + "_count"]
            or not isinstance(row["latest_assistant_sha256"], str)
            or not re.fullmatch("[a-f0-9]{64}" if row["assistant_count"] else "", row["latest_assistant_sha256"])
            or (row["prompt"] and row["no_editor"]) or (not row["prompt"] and (row["hydrated"] or row["empty"]))
            or row["hydrated"] and (row["login"] or row["challenge"])
            or include_user and (not isinstance(row["latest_user"], str) or len(row["latest_user"].encode()) > 32768
                                 or not row["user_count"] and row["latest_user"])):
        raise BrowserError("ambiguous Chat page observation")
    return row


def usable_prompt(status):
    return (status.get("prompt") is True and status.get("login") is False and status.get("challenge") is False
            and status.get("limited") is False and status.get("binding_notice") == "")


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
        no_editor:noEditor,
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
        latest:answer ? messageText(answer).trim() : ''};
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
    expression = ("(async () => {" + _CONTROLS_JS + _DIGEST_JS + "const expected = " + json.dumps(target.url)
                  + ";const turns = " + json.dumps(turns) + ";" + r"""
if (busy || location.href !== expected) return false;
const nodes = messageNodes().slice(-2 * turns.length);
const digest = async text => {
  const bytes = new TextEncoder().encode(text);
  if (bytes.length > 65536) return null;
  return sha256(bytes);
};
for (const [idx, [user, assistant, promptHash, replyHash]] of turns.entries()) {
  const q = nodes[idx*2], a = nodes[idx*2+1];
  if (roles.get(q) !== 'user' || roles.get(a) !== 'assistant' ||
      turnId(q) !== user || turnId(a) !== assistant) return false;
  const reply = assistantText(a);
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
const reply = assistantText(second);
if (prompt.endsWith('\nReply exactly: DO_AGAIN_PROJECT_READY')) return reply === 'DO_AGAIN_PROJECT_READY';
const token = prompt.match(/\nHandoff token: ([a-zA-Z0-9_-]{1,128})\n/);
return !!token && reply === 'DO_AGAIN_HANDOFF_READY ' + token[1] && prompt.endsWith('reply exactly: ' + reply);
})()""")
    return cdp.evaluate(target, expression, timeout=10.0) is True


def _context_limit_warning(target: cdp.Target, *, strict: bool = False) -> str:
    expression = r"""(() => {""" + _CONTROLS_JS + _NOTICES_JS + r"""
const phrases = [
  "you've reached the maximum length for this conversation",
  "you’ve reached the maximum length for this conversation",
  "maximum length for this conversation",
  "maximum conversation length",
  "conversation is too long",
  "keep talking by starting a new chat",
  "start a new chat to continue"
];
const notices = uiNotices(phrases);
return phrases.find(p => notices.has(p)) || '';
})()"""
    value = cdp.evaluate(target, expression, timeout=10.0)
    if strict and not isinstance(value, str):
        raise BrowserError("conversation warning status is unavailable")
    return str(value or "").strip()


def _conversation_pressure_chars(target: cdp.Target, *, strict: bool = False) -> int:
    expression = "(() => {" + _MESSAGE_NODES_JS + r"""
const nodes = messageNodes();
return nodes.reduce((sum, el) => sum + messageText(el).length, 0);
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
