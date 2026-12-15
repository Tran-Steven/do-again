from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        modern = self.path.startswith("/modern")
        legacy = self.path.startswith("/legacy")
        labeled = self.path.startswith("/labeled")
        body = b"<!doctype html><title>Do Again Browser Smoke</title><div>ready</div>"
        if modern or legacy or labeled:
            body = ("""<!doctype html><title>Do Again Browser Smoke</title>
<button aria-pressed="true">Chat</button>
<button aria-pressed="false">Work</button>
<button data-testid="model-switcher-dropdown-button">6.2 High</button>
<main id="messages"></main>
<div contenteditable="true" role="textbox" aria-label="Ask ChatGPT" style="width:600px;min-height:30px"></div>
<button aria-label="Send">Send</button>
<script>
const modern = """ + str(modern).lower() + """;
const labeled = """ + str(labeled).lower() + """;
const editor = document.querySelector('[contenteditable]');
window.enters = 0;
if (modern) {
  editor.id = 'prompt-textarea';
  new MutationObserver(() => {
    if (editor.firstElementChild?.tagName === 'P') return;
    const lines = editor.innerText.split('\\n');
    if (lines.length < 2) return;
    editor.replaceChildren(...lines.map(line => {
      const p = document.createElement('p');
      p.textContent = line;
      return p;
    }));
    window.paired = editor.innerText === lines.join('\\n\\n') && editor.textContent === lines.join('');
  }).observe(editor, {childList:true, characterData:true, subtree:true});
}
const addMessage = (role, text) => {
  const node = document.createElement('div');
  node.dataset.messageId = 'msg-' + document.querySelector('#messages').children.length;
  if (labeled) {
    const heading = document.createElement('h4');
    heading.textContent = role === 'user' ? 'You said:' : 'ChatGPT said:';
    node.append(heading);
  } else if (modern) {
    const heading = document.createElement('h4');
    heading.dataset.conversationRole = role;
    heading.textContent = role === 'user' ? 'You said:' : 'ChatGPT said:';
    node.append(heading);
  } else {
    node.dataset.messageAuthorRole = role;
  }
  const content = document.createElement('p');
  content.style.whiteSpace = 'pre-wrap';
  content.textContent = text;
  node.append(content);
  document.querySelector('#messages').append(node);
};
editor.addEventListener('keydown', event => {
  if (event.key !== 'Enter' || event.shiftKey) return;
  event.preventDefault();
  window.enters++;
  const text = editor.firstElementChild?.tagName === 'P'
    ? [...editor.children].map(p => p.textContent).join('\\n') : editor.innerText;
  if (!text) return;
  addMessage('user', text);
  editor.innerText = '';
  const reply = text.startsWith('Synthetic observation A') ? 'inspect control'
    : text.startsWith('Synthetic observation B') ? 'stop with conflict'
    : text.startsWith('DO_AGAIN_RECEIPTS_READY request_ids=fixture-001.')
    ? 'DO_AGAIN_RECEIPT_ACK token=' + 'a'.repeat(32) + '\\nfixture-001 succeeded ' + 'b'.repeat(64)
    : 'DO_AGAIN_BROWSER_OK';
  setTimeout(() => addMessage('assistant', reply), 100);
});
</script>""").encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


def wait_target(cdp_module, port: int, url: str):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        for target in cdp_module.targets(port):
            if target.url.startswith(url):
                return target
        time.sleep(0.1)
    raise RuntimeError(f"browser target did not appear: {url}")


def wait_title(cdp_module, target, expected: str, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = cdp_module.evaluate(target, "document.title")
            if last == expected:
                return
        except Exception:
            pass
        time.sleep(0.1)
    raise RuntimeError(
        f"browser page did not become ready: expected title {expected!r}, got {last!r}"
    )


def verify_receipt_turn(fixture, route: dict, first: str) -> None:
    from do_again.browser.observations import _composer_state, review_tail
    from do_again.browser import cdp
    from do_again.browser.errors import BrowserError
    from do_again.browser.notifications import challenge
    from do_again.browser.runtime import send_message
    from do_again.service.receipt_proof import stable_turn

    receipt = {"request_id": "fixture-001", "state": "succeeded", "request_fingerprint": "b"*64}
    prompt, expected = challenge([receipt], "operator-control", "a"*32, "notification")
    proof, reservations = {}, []
    try:
        send_message(fixture, prompt, timeout=15.0, required_route=route, evidence=proof,
                     before_dispatch=lambda: reservations.append(dict(proof)), verify_reservation=True)
        if fixture.url.endswith("/legacy"):
            cdp.evaluate(fixture, "editor.style.whiteSpace = 'pre-wrap'")
            before = _composer_state(fixture, prompt, focus=True)
            if not before["empty"] or not before["focused"]:
                raise BrowserError("native pre-wrap fixture is not empty")
            cdp.insert_text(fixture, prompt)
            time.sleep(0.15)
            state = _composer_state(fixture, prompt)
            if not state["matches"] or not state["focused"] or state["submit_blocked"]:
                raise BrowserError("native pre-wrap receipt was not exact")
            cdp.evaluate(fixture, "editor.innerText = ''; editor.style.removeProperty('white-space')")
    except BrowserError as exc:
        shape = cdp.evaluate(fixture, r"""(text => {
const rendered = editor.innerText, raw = editor.textContent, lines = text.split('\n');
return {modern, labeled, enters, paired:window.paired, focused:editor === document.activeElement,
        style:getComputedStyle(editor).whiteSpace, rawLines:raw.split('\n').map(s=>s.length),
        renderedLines:rendered.split('\n').map(s=>s.length), expectedLines:lines.map(s=>s.length),
        nodes:[...editor.childNodes].slice(0,10).map(n => n.nodeName),
        lengths:[text.length, rendered.length, raw.length],
        exact:rendered === text, doubled:rendered === lines.join('\n\n'),
        literal:raw === text, flattened:raw === lines.join('')};
})(""" + json.dumps(prompt) + ")")
        raise RuntimeError(f"loopback receipt observation failed {shape}") from exc
    if len(reservations) != 1 or stable_turn(fixture, fixture.url, reservations[0], prompt, expected) is None:
        raise RuntimeError("bound receipt acknowledgment missing")
    if not cdp.evaluate(fixture, "window.enters === 2 && (!modern || window.paired === true)"):
        raise RuntimeError("receipt delivery missed the paired paragraph fixture or repeated Enter")
    def sha(text):
        return hashlib.sha256(text.encode()).hexdigest()
    turns = [("msg-0", "msg-1", sha(first), sha("DO_AGAIN_BROWSER_OK")),
             ("msg-2", "msg-3", sha(prompt), sha(expected))]
    if not review_tail(fixture, turns):
        raise RuntimeError("two exact review exchanges were not observed")
    cdp.evaluate(fixture, "document.querySelector('#messages').children[1].lastChild.textContent += ' changed'")
    if review_tail(fixture, turns) or not review_tail(fixture, turns[1:]):
        raise RuntimeError("an altered early answer was accepted or an unaffected pair was lost")
    cdp.evaluate(fixture, "document.querySelector('#messages').lastElementChild.previousElementSibling.lastChild.textContent += ' suffix'")
    if review_tail(fixture, turns[1:]):
        raise RuntimeError("an edited prompt was accepted")
    if stable_turn(fixture, fixture.url, reservations[0], prompt, expected) is not None:
        raise RuntimeError("altered receipt suffix was accepted")


def verify_composer(fixture, route: dict) -> None:
    from do_again.browser import cdp, runtime
    from do_again.browser.errors import BrowserError

    prompt = "request_id=alpha\nUse exact spaces\ntoken=abc123"

    def remove_submit():
        cdp.evaluate(fixture, """document.querySelector('button[aria-label="Send"]').remove()""")
        return True

    try:
        runtime.send_message(fixture, prompt, wait_for_response=False, required_route=route, before_press=remove_submit)
    except BrowserError as exc:
        if "send control" not in str(exc):
            raise
    else:
        raise RuntimeError("a missing final submit control was accepted")
    if cdp.evaluate(fixture, "window.enters") != 2:
        raise RuntimeError("Enter was pressed after losing the submit control")
    before = runtime._composer_state(fixture, prompt)
    cdp.evaluate(fixture, """editor.outerHTML = '<form id="composer"></form>'""")
    paragraphs = '<div id="prompt-textarea" contenteditable="true"><p>' + prompt.replace("\n", "</p><p>") + "</p></div>"
    textarea = '<textarea id="prompt-textarea">' + prompt + '</textarea>'
    send = '<button data-testid="send-button" aria-label="Send">Send</button>'
    cases = {
        "paired paragraphs": (True, paragraphs + send),
        "pre-wrap paragraphs": (True, paragraphs.replace("<p>", '<p style="white-space:pre-wrap;margin:0">') + send),
        "changed request": (False, paragraphs.replace("alpha", "ALPHA") + send),
        "changed token": (False, paragraphs.replace("abc123", "abc124") + send),
        "collapsed space": (False, paragraphs.replace("Use exact", "Use  exact") + send),
        "trailing space": (False, paragraphs.replace("abc123", "abc123 ") + send),
        "hidden token": (False, paragraphs.replace("abc123", "abc123<span hidden>x</span>") + send),
        "missing": (False, paragraphs),
        "duplicate": (False, paragraphs + send + send),
        "implicit second submit": (False, paragraphs + '<button>Other</button>' + send),
        "conflicting label": (False, paragraphs + send.replace('aria-label="Send"', 'aria-label="Voice"')),
        "invisible": (False, paragraphs + send.replace("<button", '<button style="opacity:0"')),
        "disabled": (False, paragraphs + send.replace("<button", "<button disabled")),
        "aria disabled": (False, paragraphs + send.replace("<button", '<button aria-disabled="true"')),
        "extra editor": (False, paragraphs + '<textarea placeholder="draft"></textarea>' + send),
        "hidden duplicate": (True, paragraphs + send + send.replace("<button", "<button hidden")),
        "textarea changed breaks": (False, textarea.replace("\n", "\n\n") + send),
        "textarea": (True, textarea + send),
    }
    for name, (allowed, markup) in cases.items():
        cdp.evaluate(fixture, "document.querySelector('#composer').innerHTML = " + json.dumps(markup)
                     + "; document.querySelector('#prompt-textarea').focus()")
        try:
            runtime._ready_to_dispatch(fixture, prompt, fixture.url, route, route, before, attempts=1)
        except BrowserError:
            if allowed:
                raise
        else:
            if not allowed:
                raise RuntimeError(f"invalid composer accepted for {name}")


def verify_mixed_history(fixture, route: dict) -> None:
    from do_again.browser import cdp, runtime

    cdp.evaluate(fixture, r"""(() => {
document.body.insertAdjacentHTML('beforeend',
    '<div data-message-id="old"><h4>You said:</h4><p>older question</p></div>' +
    '<div data-message-author-role="assistant"><div role="alert">maximum length for this conversation</div>' +
    '<button aria-pressed="true">Work</button><button aria-label="Stop">Stop</button></div>' +
    '<div data-message-id="current" data-message-author-role="user">latest question</div>');
})()""")
    current = runtime._composer_state(fixture, "latest question")
    if (not current["accepted"] or current["last_user_id"] != "current" or current["busy"]
            or runtime.observe_route(current, route) != route or runtime._context_limit_warning(fixture)
            or "latest" in runtime._assistant_snapshot(fixture)):
        raise RuntimeError("message markup changed the observed controls, warning or turn order")


def verify_page_status(fixture) -> None:
    from do_again.browser import cdp, runtime
    from do_again.browser.errors import BrowserError

    if not fixture.url.startswith("http://127.0.0.1:"):
        raise RuntimeError("page observation requires a loopback fixture")
    answer = "network error, access temporarily limited, conversation has been deleted, start new chat"
    cdp.evaluate(fixture, r"""(() => {
document.body.innerHTML = '<main id="messages">' +
  '<div data-message-id="u"><div class="old-user-message">fixture handoff</div></div>' +
  '<div data-message-id="a"><div class="old-MarkdownRoot"><div class="MarkdownRoot"></div></div>' +
  '<button aria-label="Log in">Log in</button><button aria-label="Stop">Stop</button>' +
  '<p role="alert">maximum length for this conversation</p></div></main>' +
  '<textarea id="prompt-textarea">local draft</textarea><button id="menu" disabled>Open profile menu</button>' +
  '<div id="notice" role="alert"></div>';
document.querySelector('.MarkdownRoot').textContent = """ + json.dumps(answer) + r""";
})()""")
    row = runtime.page_status(fixture)
    if (not row["prompt"] or any(row[k] for k in ("no_editor", "empty", "login", "challenge", "busy", "limited",
                                                 "hydrated", "binding_notice"))
            or (row["user_count"], row["assistant_count"], row["latest_role"]) != (1, 1, "assistant")
            or row["latest_assistant_sha256"] != hashlib.sha256(answer.encode()).hexdigest()
            or any(text in json.dumps(row) for text in ("fixture handoff", "local draft", answer, "latest_user"))
            or runtime._context_limit_warning(fixture, strict=True)):
        raise RuntimeError("legacy history escaped the observation boundary")
    cdp.evaluate(fixture, "document.querySelector('#menu').disabled=false; document.querySelector('textarea').value=''")
    status = runtime.page_status(fixture, include_user=True)
    if (status.get("latest_user") != "fixture handoff" or not status["hydrated"] or not status["empty"]
            or runtime._composer_state(fixture, "fixture handoff")["last_user_id"] != "u"
            or runtime._answer_state(fixture, "fixture handoff", 1)["assistant_id"] != "a"):
        raise RuntimeError("the explicit handoff and message anchors differ")
    for markup, key, expected in (
        ("Conversation has been deleted", "binding_notice", ""),
        ("Conversation has been deleted <button>Start new chat</button>", "binding_notice",
         "conversation has been deleted / start new chat"),
        ("Network error", "binding_notice", "network error"),
        ("Error generating a reply", "binding_notice", "error generating"),
        ("Something went wrong", "binding_notice", "something went wrong"),
        ("<button>Log in</button>", "binding_notice", "login"),
        ("<div class=cf-turnstile>Verify</div>", "challenge", True),
        ("<button aria-label=Stop>Stop</button>", "busy", True),
        ("Access temporarily limited", "limited", True),
        ("You made requests too quickly", "limited", True),
    ):
        cdp.evaluate(fixture, "document.querySelector('#notice').innerHTML=" + json.dumps(markup))
        if runtime.page_status(fixture)[key] != expected:
            raise RuntimeError("visible status was not classified")
    cdp.evaluate(fixture, """document.querySelector('#notice').innerHTML='<textarea placeholder="second"></textarea>';
document.querySelector('#menu').textContent='Add files and more'""")
    ambiguous = runtime.page_status(fixture)
    if any(ambiguous[key] for key in ("prompt", "empty", "no_editor", "hydrated")):
        raise RuntimeError("ambiguous editors were treated as usable or absent")
    cdp.evaluate(fixture, r"""document.querySelector('#notice').replaceChildren();
document.querySelector('#messages').insertAdjacentHTML('beforeend',
 '<div data-message-id="b" data-message-author-role="user"><span class="user-message"></span></div>');
document.querySelector('.user-message').textContent='\u00e9'.repeat(16385)""")
    row = runtime.page_status(fixture)
    if (row["user_count"], row["latest_role"], row["hydrated"]) != (2, "user", True):
        raise RuntimeError("mixed message labels were counted twice or the Add files control was missed")
    try:
        runtime.page_status(fixture, include_user=True)
    except BrowserError:
        pass
    else:
        raise RuntimeError("oversized handoff text left the tab")
    cdp.evaluate(fixture, "document.querySelector('textarea').remove()")
    if not runtime.page_status(fixture)["no_editor"]:
        raise RuntimeError("missing editor was not identified")
    cdp.evaluate(fixture, """document.querySelector('[data-message-id="a"]').insertAdjacentHTML('beforeend',
 '<div class="MarkdownRoot">conflicting assistant body</div>')""")
    try:
        runtime.page_status(fixture)
    except BrowserError:
        return
    raise RuntimeError("two legacy bodies claimed one turn")


def verify_historical_chat(fixture) -> None:
    from do_again.browser import cdp, handoff, runtime

    args = (Path("sample"), "https://github.com/example/sample.git", "operator-control")
    header = runtime._bootstrap_header(*args)
    prompt = handoff.prompt(runtime._bootstrap_prompt(*args, readiness_marker=None), {"handoff_token": "abc"})

    def insert(first, second):
        cdp.evaluate(fixture, "document.querySelector('#messages').replaceChildren(); addMessage('user', "
                     + json.dumps(first) + "); addMessage('assistant', " + json.dumps(second) + ")")

    insert(prompt, "DO_AGAIN_HANDOFF_READY wrong")
    if runtime._bootstrap_acknowledged(fixture, header):
        raise RuntimeError("historical handoff accepted a different token")
    insert(prompt, "DO_AGAIN_HANDOFF_READY abc")
    if (not runtime._bootstrap_acknowledged(fixture, header)
            or runtime._bootstrap_acknowledged(fixture, header + "-other")):
        raise RuntimeError("historical handoff was not bound to its exact project header")
    insert(runtime._bootstrap_prompt(*args), "DO_AGAIN_PROJECT_READY")
    if not runtime._bootstrap_acknowledged(fixture, header):
        raise RuntimeError("historical bootstrap pair not recognized")


def verify_archive_menu(fixture) -> None:
    from do_again.browser import cdp, runtime
    from do_again.browser.errors import BrowserError

    cdp.evaluate(fixture, r"""(() => {
document.body.insertAdjacentHTML('beforeend',
    '<header><button id="options" aria-expanded="false" aria-controls="actions">More options</button></header>' +
    '<aside><button id="unrelated">Archive</button></aside>' +
    '<div id="actions" role="menu" hidden><button role="menuitem">Archive chat</button></div>' +
    '<div role="status" id="result"></div>');
const options = document.querySelector('#options');
const menu = document.querySelector('#actions');
const result = document.querySelector('#result');
document.querySelector('#unrelated').onclick = () => { result.dataset.wrong = 'true'; };
options.onclick = () => { options.setAttribute('aria-expanded', 'true'); menu.hidden = false; };
menu.querySelector('button').onclick = () => { result.textContent = 'Chat archived'; };
})()""")
    try:
        runtime._archive_chat_via_ui(fixture, recheck=lambda: cdp.evaluate(fixture, "history.replaceState(null, '', '/other')"))
    except BrowserError:
        pass
    else:
        raise RuntimeError("archive accepted navigation between the menu and action")
    if cdp.evaluate(fixture, "document.querySelector('#result').textContent"):
        raise RuntimeError("archive clicked after a redirect")
    cdp.evaluate(fixture, "history.replaceState(null, '', " + json.dumps(fixture.url)
                 + "); document.querySelector('#options').setAttribute('aria-expanded','false');"
                 + " document.querySelector('#actions').hidden=true")
    if (runtime._archive_chat_via_ui(fixture, recheck=lambda: None) != "archive_confirmed"
            or cdp.evaluate(fixture, "document.querySelector('#result').dataset.wrong")):
        raise RuntimeError("archive lost its menu binding")


def review_step(root, fixture, contract, *, interrupt=False):
    from unittest.mock import patch
    from do_again.browser import cdp, exchange

    def render(prior):
        return ("Synthetic observation B\nControl shows one attempt." if prior else
                "Synthetic observation A\nTwo attempts recorded.")

    def interpret(text, prior):
        if text != ("stop with conflict" if prior else "inspect control"):
            raise RuntimeError("unexpected synthetic decision")
        return dict(action="stop" if prior else "continue", finding=text)

    review = exchange.Review(**contract)
    if not fixture.url.startswith("http://127.0.0.1:") or not fixture.url.endswith("/modern-restart"):
        raise RuntimeError("loopback recovery fixture required")
    press = cdp.press_enter

    def lose_confirmation(target):
        press(target)
        os._exit(74)

    def fixture_id(url):
        return "synthetic" if url == fixture.url else ""

    with (patch.object(exchange, "chat_id", fixture_id), patch.object(exchange.runtime, "_chat_id", fixture_id),
          patch.object(cdp, "press_enter", lose_confirmation if interrupt else press)):
        row = review.advance(root, fixture, guard=lambda: True, render=render, interpret=interpret)
        if row["state"] == "stop" and review.verify_completed(
                root, render=render, validate=lambda decision, prior: decision == interpret(decision["finding"], prior)) != row:
            raise RuntimeError("saved synthetic decisions changed")
        return row


def verify_crash_recovery(root, fixture, route):
    from do_again.browser import cdp
    contract = dict(key="synthetic-restart", plan_sha256="e"*64, destination=fixture.url, route=route,
                    deadline=int(time.time())+90, turns=2, total_bytes=2048)
    start = ("import json,runpy,sys; from pathlib import Path; from do_again.browser.cdp import Target; "
             "root,tab,plan=json.load(sys.stdin); "
             "runpy.run_path(sys.argv[1])['review_step'](Path(root),Target(**tab),plan,interrupt=True)")
    child = subprocess.run([sys.executable, "-B", "-c", start, str(Path(__file__).resolve())],
                           input=json.dumps([str(root), vars(fixture), contract]), text=True, timeout=45)
    if child.returncode != 74 or not (root / "pending.json").is_file():
        raise RuntimeError("client did not exit between Enter and confirmation")
    for expected, count in (("submitted", 1), ("ready", 1), ("submitted", 2), ("stop", 2), ("stop", 2)):
        if (expected, count) != ("submitted", 2):
            limit = time.monotonic() + 10
            while cdp.evaluate(fixture, "document.querySelector('#messages').children.length") < 2*count:
                if time.monotonic() >= limit:
                    raise RuntimeError("synthetic reply did not appear")
                time.sleep(0.1)
        row = review_step(root, fixture, contract)
        if row["state"] != expected or cdp.evaluate(fixture, "window.enters") != count:
            raise RuntimeError(f"recovery expected {expected} at {count} gestures, got {row['state']}")
    if len(list(root.glob("*.claim"))) != 2 or (root / "pending.json").exists():
        raise RuntimeError("review did not settle exactly two claims")
    print("Loopback review recovered after process exit with two distinct turns and two Enter gestures.")


def kill_browser(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            text=True,
            capture_output=True,
            check=False,
        )
    else:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def main() -> int:
    from unittest.mock import patch
    from do_again.browser import runtime
    command = runtime._browser_command

    def loopback_command(*args, **kwargs):
        initial = kwargs.get("initial_url")
        if initial and not initial.startswith("http://127.0.0.1:"):
            raise RuntimeError("browser fixture requires loopback")
        argv = command(*args, **kwargs)
        argv[1:1] = [
            "--use-mock-keychain", "--password-store=basic", "--disable-background-networking",
            "--disable-component-update", "--disable-sync", "--disable-client-side-phishing-detection",
            "--proxy-server=http://127.0.0.1:1", "--proxy-bypass-list=127.0.0.1",
        ]
        return argv

    with patch.object(runtime, "_browser_command", loopback_command):
        return run_smoke()


def verify_dedicated_browser(root, base_url):
    from unittest.mock import patch
    from do_again.browser import cdp, runtime

    paths = runtime._paths(root / "owner", root / "dedicated-profile")
    port = runtime._select_port({})
    options = dict(profile=paths.profile, binary=runtime.discover_browser(), port=port)
    url = base_url + "c/owned"
    if not base_url.startswith("http://127.0.0.1:"):
        raise RuntimeError("local browser fixture required")
    with (patch.object(runtime, "CHATGPT_URL", base_url),
          patch.object(runtime, "_chat_id", lambda candidate: "owned" if candidate == url else "")):
        try:
            pid = runtime.dedicated_browser(paths.root, initial_url=url, **options)
            target = wait_target(cdp, port, url)
            wait_title(cdp, target, "Do Again Browser Smoke")
            original = paths.state.read_bytes()
            for initial in (None, url):
                if (runtime.dedicated_browser(paths.root, initial_url=initial, **options) != pid
                        or paths.state.read_bytes() != original
                        or [tab.id for tab in cdp.targets(port) if tab.url == url] != [target.id]):
                    raise RuntimeError("dedicated observation changed owner or opened another tab")
        finally:
            with patch.object(runtime, "browser_paths", return_value=paths):
                runtime.stop_browser(force=True)
    print("Verified dedicated process, profile, exact port and single loopback tab")


def run_smoke() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--background",
        action="store_true",
        help="Also exercise the non-headless background fallback.",
    )
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="do-again-browser-smoke-") as tmp:
        os.environ["DO_AGAIN_HOME"] = str(Path(tmp) / "home")

        from do_again.browser import cdp
        from do_again.browser.errors import BrowserError
        from do_again.browser.runtime import (
            _answer_state,
            _context_limit_warning,
            _page_contains,
            activate_project,
            deactivate_project,
            ensure_browser_running,
            launch_browser,
            load_config,
            save_config,
            send_message,
            stop_browser,
            stop_if_unused,
        )

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}/"

        try:
            config = load_config()
            config["resolved_mode"] = "headless"
            config["preferred_mode"] = "auto"
            config["port"] = server.server_port
            save_config(config)

            first = launch_browser("headless", initial_url=url, config=config)
            if int(first["port"]) == server.server_port:
                raise RuntimeError("browser reused an occupied port")
            target = wait_target(cdp, int(first["port"]), url)
            wait_title(cdp, target, "Do Again Browser Smoke")
            persisted = cdp.evaluate(
                target,
                "localStorage.setItem('do_again_smoke','yes'); "
                "localStorage.getItem('do_again_smoke')",
            )
            if persisted != "yes":
                raise RuntimeError("could not write persistent browser storage")

            for variant in ("legacy", "modern", "labeled"):
                fixture = cdp.create_target(int(first["port"]), url + variant, background=True)
                wait_title(cdp, fixture, "Do Again Browser Smoke")
                prompt = "DO_AGAIN_RECEIPT_READY request_id=smoke state=succeeded. Quoted: maximum length for this conversation."
                route = {"surface": "Chat", "model": "GPT-6.2", "effort": "High"}
                result = send_message(fixture, prompt, timeout=15.0, required_route=route)
                if result["dispatch"]["observed_route"] != route:
                    raise RuntimeError("selected route was not bound to the send")
                if result.get("response") != "DO_AGAIN_BROWSER_OK":
                    raise RuntimeError(f"{variant} composer/response fixture failed: {result!r}")
                if (result["dispatch"].get("accepted_user_turns") != 1 or
                        result["dispatch"].get("reply_sha256") != hashlib.sha256(b"DO_AGAIN_BROWSER_OK").hexdigest()):
                    raise RuntimeError(f"{variant} reply binding failed")
                if not _page_contains(fixture, "DO_AGAIN_RECEIPT_READY request_id=smoke state="):
                    raise RuntimeError(f"{variant} visible receipt text was not detected")
                if _page_contains(fixture, "request_id=not-posted state="):
                    raise RuntimeError(f"{variant} reported an unposted receipt")
                verify_receipt_turn(fixture, route, prompt)
                if variant == "modern":
                    verify_composer(fixture, route)
                cdp.evaluate(fixture, "addMessage('user', 'another turn'); addMessage('assistant', 'unrelated')")
                try:
                    _answer_state(fixture, prompt, 1)
                except BrowserError:
                    pass
                else:
                    raise RuntimeError(f"{variant} accepted a reply to a later user")
                if _context_limit_warning(fixture):
                    raise RuntimeError(f"{variant} quoted limit text caused a false rollover")
                verify_historical_chat(fixture)
                verify_mixed_history(fixture, route)
                if variant == "modern":
                    verify_archive_menu(fixture)
                cdp.evaluate(fixture, "const alert = document.createElement('div'); alert.setAttribute('role','alert'); alert.textContent='maximum length for this conversation'; document.body.append(alert)")
                if not _context_limit_warning(fixture):
                    raise RuntimeError(f"{variant} limit alert was not detected")
                if variant == "labeled":
                    verify_page_status(fixture)
                cdp.close_target(int(first["port"]), fixture.id)
            fixture = cdp.create_target(int(first["port"]), url + "modern-restart", background=True)
            wait_title(cdp, fixture, "Do Again Browser Smoke")
            verify_crash_recovery(Path(tmp) / "turns", fixture, route)
            cdp.close_target(int(first["port"]), fixture.id)
            project_a = Path(tmp) / "project-a"
            project_b = Path(tmp) / "project-b"
            project_a.mkdir()
            project_b.mkdir()
            activate_project(project_a)
            activate_project(project_b)
            deactivate_project(project_a)
            if stop_if_unused() or not cdp.endpoint_ready(int(first["port"])):
                raise RuntimeError("stopping one project terminated the shared browser")
            deactivate_project(project_b)
            if not stop_if_unused() or cdp.endpoint_ready(int(first["port"])):
                raise RuntimeError("last project stop did not close the shared browser")

            second = launch_browser("headless", initial_url=url, config=load_config())
            target = wait_target(cdp, int(second["port"]), url)
            wait_title(cdp, target, "Do Again Browser Smoke")
            if cdp.evaluate(target, "localStorage.getItem('do_again_smoke')") != "yes":
                raise RuntimeError("browser profile state did not persist across restart")

            old_pid = int(second["pid"])
            old_port = int(second["port"])
            kill_browser(old_pid)
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and cdp.endpoint_ready(old_port):
                time.sleep(0.1)
            if cdp.endpoint_ready(old_port):
                raise RuntimeError("forced browser crash did not terminate CDP")

            recovered = ensure_browser_running(verify_auth=False)
            if not recovered.get("running"):
                raise RuntimeError("browser runtime did not recover after forced crash")
            if int(recovered.get("pid") or 0) == old_pid:
                raise RuntimeError("browser recovery did not start a new process")
            stop_browser(force=True)

            if args.background:
                background = launch_browser("background", config=load_config())
                target = cdp.create_target(int(background["port"]), url, background=True)
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    try:
                        if cdp.evaluate(target, "document.title") == "Do Again Browser Smoke":
                            break
                    except Exception:
                        pass
                    time.sleep(0.2)
                else:
                    raise RuntimeError("background fallback target did not become ready")
                stop_browser(force=True)
                if sys.platform == "darwin" and os.getenv("RUNNER_ENVIRONMENT") == "github-hosted":
                    verify_dedicated_browser(Path(tmp).resolve(), url)

            print("BROWSER_SMOKE_OK")
            return 0
        except Exception as exc:
            # Preserve synthetic startup evidence before temporary profile removal.
            log = Path(tmp) / "home/browser/browser.log"
            if log.is_file():
                tail = log.read_bytes()[-32768:].decode("utf-8", errors="replace")
                tail = "".join(char for char in tail if char in "\n\t" or ord(char) >= 32)
                exc.add_note("Synthetic browser log (last 32 KiB):\n" + tail)
            raise
        finally:
            try:
                stop_browser(force=True)
            except Exception:
                pass
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    raise SystemExit(main())
