"""Disconnected DOM and receipt fixtures for the real runtime and outbox."""
from __future__ import annotations

import hashlib
import os
import re
from unittest.mock import patch

from do_again.browser import cdp
from do_again.browser import runtime as browser
from do_again.service import daemon, receipt_proof


PIN = {"surface": "Chat", "model": "GPT-6.2", "effort": "High"}


def planning_turn(chat, prompt="synthetic request", answer="synthetic answer", required=None):
    proof = dict(target_id="synthetic-tab", chat_url=chat, prior_matches=0, prior_user_turns=2,
                 prior_assistant_turns=2, prior_user_id="user-2", accepted_user_turns=3,
                 observed_route=required or PIN, required_route=required,
                 prompt_sha256=hashlib.sha256(prompt.encode()).hexdigest(),
                 reply_sha256=hashlib.sha256(answer.encode()).hexdigest())
    return dict(dispatch=proof, prompt_sha256=proof["prompt_sha256"], response_sha256=proof["reply_sha256"],
                required_chat_route=required, dispatched_at_utc="2026-01-01T00:00:01Z",
                recorded_at_utc="2026-01-01T00:00:00Z", conversation_id=browser._chat_id(chat))


def isolated_sender(callback):
    if not callable(callback) or callback is browser.send_message:
        return callback

    def send(target, prompt, *, before_dispatch, evidence, **kwargs):
        def reserve():
            proof = planning_turn(target.url, prompt, required=kwargs.get("required_route"))["dispatch"]
            evidence.update({k: v for k, v in proof.items() if k not in {"accepted_user_turns", "reply_sha256"}})
            before_dispatch()
            if kwargs["before_press"]() is not True:
                raise AssertionError("isolated dispatch authorization required")

        value = callback(target, prompt, before_dispatch=reserve, evidence=evidence, **kwargs)
        if evidence and isinstance(value, dict) and isinstance(value.get("response"), str):
            evidence.update(accepted_user_turns=3, reply_sha256=hashlib.sha256(value["response"].encode()).hexdigest())
        return value

    return send

def offline_pass(workspace, image, argv):
    from do_again.service.isolated_cycle import _test_report
    return _test_report(argv, b"Ran 1 test in 0.001s\n\nOK\n", 1)

def terminal(rid, state=None):
    digest = hashlib.sha256(rid.encode()).hexdigest()
    row = {"request_id": rid, "request_fingerprint": digest, "state": "succeeded"}
    if state is not None:
        daemon.atomic_json(state / "ledger" / f"{rid}.json", {
            "state": "terminal", "request_fingerprint": digest, "receipt": row,
        })
    return row


def answer(prompt, receipts, url, *, prior=4):
    header = re.search(r"DO_AGAIN_RECEIPT_ACK token=[a-f0-9]{32}", prompt)[0]
    lines = [" ".join(r[key] for key in ("request_id", "state", "request_fingerprint")) for r in receipts]
    if "result.result.sha256" in prompt:
        result = receipts[0]["result"]["result"]
        lines[0] += f" {result['size_bytes']} {result['sha256']}"
    return dict(url=url, users=prior + 1, accepted=True, following=1, count=prior + 1,
                matching_users=1, user_id=f"question-{prior+1}", assistant_id=f"answer-{prior+1}",
                previous_user_id=f"question-{prior}" if prior else None, busy=False,
                surfaces=["Chat"], controls=["GPT-6.2 High"], latest="\n".join([header, *lines]))


class _SurfaceClock:
    def __init__(self, clock, *delays):
        self.clock = clock
        self.delays = delays

    def __getattr__(self, name):
        return getattr(self.clock, name)

    def sleep(self, seconds):
        if seconds not in self.delays:
            self.clock.sleep(seconds)


class ReceiptSurface:
    def __init__(self, test, repo, *, lost=False, home=None):
        self.url = "https://chatgpt.com/c/bound"
        self.record = {"chat_url": self.url, "control_branch": "operator-control"}
        self.target = cdp.Target("target", self.url, "", "ws://127.0.0.1/unused")
        self.receipts = []
        self.messages = []
        self.lost = lost
        self.draft = ""
        self.reply = None
        test.enterContext(patch.dict(os.environ, {"DO_AGAIN_HOME": str(home or repo / "fake-home")}))

        def mock(module, method, **kwargs):
            return test.enterContext(patch.object(module, method, **kwargs))

        self.admission = mock(daemon.admission, "require_active", return_value={
            "goal_revision": "test", "epoch": 1, "unresolved_executions": [],
        })
        self.start = mock(browser, "ensure_browser_running", return_value={"port": 9224})
        mock(daemon, "activate_project")
        self.status = mock(browser, "browser_status", return_value={"running": True, "auth_required": False, "port": 9224})
        mock(browser, "project_record", return_value=self.record)
        self.find = mock(browser, "_find_chatgpt_target", return_value=self.target)
        mock(browser, "wait_for_authenticated", return_value=(self.target, {}))
        self.contains = mock(browser, "_page_contains", return_value=False)
        self.rollover = mock(browser, "_rollover_needed", return_value=False)
        mock(browser, "_context_limit_warning", return_value="")
        test.enterContext(patch.object(browser, "time", _SurfaceClock(browser.time, 0.15, 0.1)))
        test.enterContext(patch.object(receipt_proof, "time", _SurfaceClock(receipt_proof.time, 1.0)))
        self.snapshot = mock(browser, "_assistant_snapshot", side_effect=lambda target: {
            "url": self.url, "count": 4 + len(self.messages), "busy": False,
        })
        self.answers = mock(browser, "_answer_state", side_effect=self.observe)
        self.composer = mock(browser, "_composer_state", side_effect=self.compose)
        mock(cdp, "insert_text", side_effect=self.insert)
        self.enter = mock(cdp, "press_enter", side_effect=self.send)
        self.notify = mock(daemon, "notify_receipts", side_effect=self.dispatch)

    def dispatch(self, repo, receipts, **kwargs):
        self.receipts = receipts
        return browser.notify_receipts(repo, receipts, **kwargs)

    def compose(self, target, text, *, focus=False):
        return {
            "url": self.url, "users": 4 + len(self.messages), "last_user_id": f"question-{4+len(self.messages)}",
            "assistants": 4 + len(self.messages), "last_assistant_id": f"reply-{4+len(self.messages)}",
            "empty": not self.draft, "focused": True, "busy": False, "matches": self.draft == text,
            "surfaces": ["Chat"], "controls": ["GPT-6.2 High"], "matching_users": self.messages.count(text),
            "accepted": self.messages and self.messages[-1] == text,
        }

    def insert(self, target, text):
        self.draft = text

    def send(self, target):
        self.messages.append(self.draft)
        self.draft = ""
        if self.lost:
            raise TimeoutError("lost click response")

    def observe(self, target, prompt, users):
        if not self.messages or self.messages[-1] != prompt or users != 4 + len(self.messages):
            raise browser.BrowserError("no exact user turn")
        if self.reply is False:
            raise browser.BrowserError("reply missing")
        return answer(prompt, self.receipts, self.url, prior=users - 1) | (self.reply or {})


def transition_sender(response, url="https://chatgpt.com/c/new", *, after_reserve=None):
    def send(target, prompt, **options):
        proof = options["evidence"]
        proof.update(chat_url=options["expected_chat_url"], target_id=target.id,
                     prompt_sha256=hashlib.sha256(prompt.encode()).hexdigest(),
                     required_route=options["required_route"], observed_route=PIN.copy(),
                     prior_user_turns=0, prior_assistant_turns=0, prior_matches=0, prior_user_id=None)
        options["before_dispatch"]()
        if after_reserve:
            after_reserve(proof)
        if options["before_press"]() is not True:
            raise AssertionError("lost transition authority")
        proof.update(accepted_chat_url=url, accepted_user_turns=1,
                     reply_sha256=hashlib.sha256(response.encode()).hexdigest())
        return {"dispatch": proof.copy(), "response": response, "chat_url": url}

    return send
