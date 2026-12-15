import hashlib
import json
import os
import subprocess
import tempfile
from contextlib import ExitStack
from pathlib import Path
import unittest
from unittest.mock import patch

from do_again.browser import cdp, runtime
from do_again.browser.dispatch import chat_id, project_route
from do_again.browser.errors import BrowserError, BrowserSubmissionUncertain


class DispatchEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.url = "https://chatgpt.com/c/alpha"
        self.tab = cdp.Target("tab", self.url, "", "offline")
        self.pin = dict(surface="Chat", model="GPT-6.2", effort="High")
        self.before = dict(url=self.url, surfaces=["Chat"], controls=["6.2 High"],
                           focused=True, users=4, empty=True, submit_blocked=False)
        self.ready = dict(self.before, empty=False, matches=True)
        self.post = dict(self.before, accepted=True, users=5)
        self.proof = {}
        mocks = ExitStack()
        self.addCleanup(mocks.close)
        mocks.enter_context(patch.object(runtime, "_assistant_snapshot", return_value={"count": 3, "busy": False}))
        mocks.enter_context(patch.object(runtime, "_context_limit_warning", return_value=""))
        mocks.enter_context(patch.object(runtime.time, "sleep"))
        self.evaluate = mocks.enter_context(patch.object(cdp, "evaluate"))
        self.insert = mocks.enter_context(patch.object(cdp, "insert_text"))
        self.enter = mocks.enter_context(patch.object(cdp, "press_enter"))

    def send(self, *states, **kwargs):
        self.evaluate.side_effect = states
        return runtime.send_message(self.tab, "test", wait_for_response=False,
                                    expected_chat_url=self.url, required_route=self.pin,
                                    evidence=self.proof, **kwargs)

    def test_missing_or_mistyped_submit_evidence_blocks_enter(self):
        missing = dict(self.ready)
        missing.pop("submit_blocked")
        for ready in (missing, dict(self.ready, submit_blocked=0), dict(self.ready, submit_blocked=None)):
            with self.subTest(ready=ready), self.assertRaisesRegex(BrowserError, "observation unavailable"):
                self.send(self.before, ready)
        self.enter.assert_not_called()

    def test_find_never_selects_a_prefix_query_or_another_project(self):
        for url in (self.url+"-other", "https://chatgpt.com/?next=/c/alpha",
                    "https://chatgpt.com/g/example/c/alpha", "https://other.invalid/c/alpha"):
            with patch.object(cdp, "targets", return_value=[cdp.Target("x", url, "", "")]):
                self.assertIsNone(runtime._find_chatgpt_target(1, self.url))
        self.assertEqual(chat_id("https://other.invalid/c/alpha"), "")
        self.assertEqual(chat_id("https://chatgpt.com/c/local-abc"), "")
        with patch.object(cdp, "targets", return_value=[self.tab]):
            self.assertEqual(runtime._find_chatgpt_target(1, self.url+"?foo=1"), self.tab)

    def test_duplicate_bound_tabs_and_project_redirects_are_ambiguous(self):
        other = cdp.Target("second-tab", self.url + "?x=1", "", "offline")
        with patch.object(cdp, "targets", return_value=[self.tab, other]), self.assertRaises(BrowserError):
            runtime._find_chatgpt_target(1, self.url)
        for redirected in ("https://chatgpt.com/g/example/c/new", "https://chatgpt.com/g/../c/new",
                           "https://chatgpt.com/c/a\nb", "https://[invalid"):
            with self.subTest(redirected=redirected), self.assertRaises(BrowserError):
                runtime.check_destination(runtime.CHATGPT_URL, redirected, after=True)
        runtime.check_destination(runtime.CHATGPT_URL, "https://chatgpt.com/c/new", after=True)

    def test_no_typed_prompt_on_redirect_draft_or_unverified_route(self):
        for delta in [
            dict(url=self.url+"-other"), dict(empty=False), dict(surfaces=[]),
            dict(surfaces=["Work"]), dict(surfaces=["Chat", "Work"]),
            dict(controls=["GPT-6.2 Medium"]), dict(controls=["Latest High"]),
            dict(controls=["6.2 High", "6.3 High"]), dict(controls=["GPT-6.2 Pro"]),
            dict(controls=["GPT-6.2"]), dict(controls=["High"]),
        ]:
            with self.subTest(delta=delta), self.assertRaises(BrowserError):
                self.send(dict(self.before, **delta))
        self.insert.assert_not_called()
        self.enter.assert_not_called()

    def test_last_moment_drift_prevents_enter(self):
        for delta in (dict(url=self.url+"-other"), dict(users=5), dict(matches=False),
                      dict(focused=False), dict(controls=["6.2 Medium"])):
            with self.subTest(delta=delta), self.assertRaises(BrowserError):
                self.send(self.before, dict(self.ready, **delta))
        self.enter.assert_not_called()
        self.assertEqual(self.proof, {})

    def test_new_exact_user_turn_and_durable_dispatch_hook(self):
        captured = []
        result = self.send(self.before, self.ready, self.post,
                           before_dispatch=lambda: captured.append(self.proof.copy()))
        self.assertEqual(result["dispatch"], captured[0])
        self.assertEqual(captured[0]["observed_route"], self.pin)
        self.assertEqual(captured[0]["prompt_sha256"], hashlib.sha256(b"test").hexdigest())
        self.assertEqual(captured[0]["chat_url"], self.url)
        self.enter.assert_called_once_with(self.tab)

    def test_empty_composer_without_a_new_matching_user_turn_is_uncertain(self):
        for delta in (dict(accepted=False), dict(users=4), dict(url=self.url+"-other"), dict(controls=["6.2 Medium"])):
            self.enter.reset_mock()
            with self.subTest(delta=delta), self.assertRaises(BrowserSubmissionUncertain):
                self.send(self.before, self.ready, *([dict(self.post, **delta)]*20))
            self.enter.assert_called_once()

    def _wait_for_answer(self, **delta):
        # The original URL and assistant count alone look valid after a concurrent send.
        answer = dict(self.post, count=4, following=1, latest="bound reply", busy=False)
        self.evaluate.side_effect = [self.before, self.ready, self.post, answer, {**answer, **delta}]
        with patch.object(runtime, "_assistant_snapshot",
                          side_effect=[{"count": 3, "busy": False}, answer, answer]):
            return runtime.send_message(self.tab, "test", expected_chat_url=self.url,
                                        required_route=self.pin, evidence=self.proof)

    def test_turn_or_route_drift_while_waiting_makes_acceptance_uncertain(self):
        for delta in (dict(users=6), dict(accepted=False), dict(controls=["6.2 Medium"]),
                      dict(surfaces=["Work"]), dict(following=2), dict(count=5)):
            self.enter.reset_mock()
            with self.subTest(delta=delta), self.assertRaises(BrowserSubmissionUncertain):
                self._wait_for_answer(**delta)
            self.enter.assert_called_once()
            self.assertNotIn("reply_sha256", self.proof)

    def test_stable_answer_is_bound_to_the_same_posted_user_turn(self):
        result = self._wait_for_answer()
        self.assertEqual(result["response"], "bound reply")
        self.assertEqual(self.proof["reply_sha256"], hashlib.sha256(b"bound reply").hexdigest())
        self.assertEqual(result["dispatch"]["accepted_user_turns"], 5)
        self.assertNotIn("bound reply", str(self.proof))
        self.enter.assert_called_once()

    def test_malformed_pin_cannot_silently_fall_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self.assertIsNone(project_route(repo))
            path = repo / "do-again-chat-route.json"
            path.write_text(json.dumps(self.pin))
            self.assertEqual(project_route(repo), self.pin)
            for invalid in (dict(self.pin, surface="Work"), dict(self.pin, effort="Auto"),
                            dict(self.pin, activate=True), dict(self.pin, model="Latest")):
                path.write_text(json.dumps(invalid))
                with self.assertRaises(BrowserError):
                    project_route(repo)
            path.write_text('{"surface":"Work","surface":"Chat","model":"GPT-6.2","effort":"High"}')
            with self.assertRaises(BrowserError):
                project_route(repo)

    def test_missing_busy_state_is_not_an_idle_tab(self):
        for snapshot in ({}, {"busy": None}, {"busy": 0}):
            with patch.object(runtime, "_assistant_snapshot", return_value=snapshot), self.assertRaises(BrowserError):
                self.send(self.before, self.ready, self.post)
        self.insert.assert_not_called()
        self.enter.assert_not_called()

    def test_ambiguous_model_control_is_not_ignored_beside_a_valid_control(self):
        with self.assertRaises(BrowserError):
            self.send(dict(self.before, controls=["6.2 High", "GPT-6.1 (selected)"]))
        self.insert.assert_not_called()

    def test_replaced_past_turn_does_not_establish_acceptance(self):
        with self.assertRaises(BrowserSubmissionUncertain):
            self.send(dict(self.before, matching_users=1), dict(self.ready, matching_users=1),
                      dict(self.post, matching_users=1))
        self.enter.assert_called_once()

    def test_guarded_unpinned_send_requires_unambiguous_controls_and_raw_idle_evidence(self):
        before = dict(self.before, busy=False, matching_users=0, last_user_id="prior")
        ready = dict(before, empty=False, matches=True)
        callbacks = []

        def run(*samples):
            self.evaluate.side_effect = samples
            return runtime.send_message(self.tab, "test", wait_for_response=False, evidence={},
                                        before_dispatch=lambda: callbacks.append(1), verify_reservation=True)

        for delta in (dict(controls=[], surfaces=[]), dict(busy=0), dict(matching_users=1), dict(last_user_id=None),
                      dict(matching_users=False), dict(controls=["GPT-6.2 High", "Auto"]),
                      dict(controls=["GPT-6.2 High", "Latest"]),
                      dict(controls=["GPT-6.2 High", "Model: GPT-6.3 Enterprise"])):
            with self.subTest(delta=delta), self.assertRaises(BrowserError):
                run(dict(before, **delta))
        self.insert.assert_not_called()
        self.assertEqual(callbacks, [])
        with self.assertRaises(BrowserError):
            run(before, ready, dict(ready, busy=0))
        self.assertEqual(callbacks, [1])
        self.enter.assert_not_called()

    def test_guarded_reply_requires_same_predecessor_user_and_assistant_across_samples(self):
        before = dict(self.before, busy=False, matching_users=0, last_user_id="prior")
        ready = dict(before, empty=False, matches=True)
        accepted = dict(self.post, matching_users=1, last_user_id="user")
        answer = dict(accepted, count=4, following=1, busy=False, latest="unchanged response",
                      user_id="user", assistant_id="assistant", previous_user_id="prior")

        def submit(**delta):
            self.proof.clear()
            self.enter.reset_mock()
            self.evaluate.side_effect = [before, ready, ready, accepted, answer, dict(answer, **delta)]
            return runtime.send_message(self.tab, "test", expected_chat_url=self.url, required_route=self.pin,
                                        evidence=self.proof, before_dispatch=lambda: None, verify_reservation=True)

        for delta in (dict(user_id="swapped"), dict(assistant_id="swapped"), dict(previous_user_id="other"),
                      dict(assistant_id="user"), dict(user_id="prior"), dict(matching_users=2),
                      dict(matching_users=True), dict(assistant_id=None)):
            with self.subTest(delta=delta), self.assertRaises(BrowserSubmissionUncertain):
                submit(**delta)
            self.enter.assert_called_once()
            self.assertNotIn("reply_sha256", self.proof)
        self.assertEqual(submit()["response"], "unchanged response")
        self.enter.assert_called_once()
        self.assertIn("reply_sha256", self.proof)

    def test_first_activation_checks_route_bytes_against_head_without_a_prior_record(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"DO_AGAIN_HOME": tmp}):
            repo = Path(tmp) / "project"
            repo.mkdir()

            def git(*args):
                subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                "-c", "commit.gpgSign=false", *args], cwd=repo, check=True, capture_output=True)

            git("init", "-q")
            self.assertIsNone(project_route(repo))
            path = repo / "do-again-chat-route.json"
            original = json.dumps(self.pin)
            path.write_text(original)
            git("add", path.name)
            git("commit", "-qm", "Register synthetic Chat route")
            path.unlink()
            for change in (None, json.dumps(dict(self.pin, effort="Low")), original + "\n"):
                if change is not None:
                    path.write_text(change)
                with self.subTest(change=change), self.assertRaisesRegex(BrowserError, "committed"):
                    runtime.activate_project(repo)
                self.assertFalse(runtime.project_record(repo))
            path.write_text(original)
            self.assertEqual(runtime.register_project(repo)["required_chat_route"], self.pin)
