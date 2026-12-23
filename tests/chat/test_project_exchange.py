from __future__ import annotations

from contextlib import contextmanager
import hashlib
from dataclasses import replace
from datetime import timedelta
import json
import time
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from do_again.browser import exchange, observations, runtime
from do_again.core.schema import OperatorError
from do_again.browser.errors import BrowserError, BrowserSubmissionUncertain
from receipt_fixture import PIN, ReceiptSurface


class ProjectExchangeTests(unittest.TestCase):
    def setUp(self):
        parent = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = parent / "turns"
        self.pressure = runtime._rollover_needed
        self.ui = ReceiptSurface(self, parent)
        self.prompt = "Inspect the two observations.\nIdentifier #8"
        self.guard = Mock(return_value=True)
        self.options = dict(key="run.1:observation-8", route=PIN, destination=self.ui.url, guard=self.guard)
        self.enterContext(patch.object(exchange.time, "sleep"))
        self.response = dict(url=self.ui.url, users=5, accepted=True, following=1, count=5, matching_users=1,
                             user_id="question-5", assistant_id="reply-5", previous_user_id="question-4",
                             busy=False, surfaces=["Chat"], controls=["GPT-6.2 High"], latest="check case B")
        self.ui.answers.side_effect = None
        self.ui.answers.return_value = self.response
        self.visible = {}
        self.observed = self.enterContext(patch.object(exchange, "review_tail", side_effect=self.matches))

    def matches(self, target, turns):
        live = self.ui.answers.return_value
        def sha(text):
            return hashlib.sha256(text.encode()).hexdigest()
        index = live["users"] - self.response["users"]
        self.visible[index] = (live["user_id"], live["assistant_id"], sha(self.ui.messages[index]), sha(live["latest"]))
        return turns == list(self.visible.values())

    def deliver(self, **changes):
        return exchange.deliver(self.root, self.ui.target, self.prompt, **(self.options | changes))

    def receive(self):
        return exchange.receive(self.root, self.ui.target, self.prompt, **self.options)

    def test_lost_dispatch_blocks_every_other_key_until_exact_reply_after_restart(self):
        self.ui.lost = True
        with self.assertRaises(BrowserSubmissionUncertain):
            self.deliver()
        for changes in (dict(busy=True), dict(previous_user_id="other"), dict(matching_users=2),
                        dict(controls=["GPT-6.2 Low"]), dict(assistant_id=None), dict(url=self.ui.url + "9")):
            self.ui.answers.return_value = self.response | changes
            with self.assertRaises(BrowserSubmissionUncertain):
                self.deliver()
        with self.assertRaises(BrowserSubmissionUncertain):
            self.deliver(key="new-attempt")
        self.ui.answers.return_value = self.response
        self.assertEqual(self.receive().text, "check case B")
        self.assertEqual(self.deliver()["user_id"], "question-5")
        self.ui.enter.assert_called_once()
        self.assertFalse((self.root / "pending.json").exists())
        journal = b"".join(p.read_bytes() for p in self.root.iterdir() if p.is_file())
        self.assertNotIn(b"Inspect the two observations", journal)
        self.assertNotIn(b"check case B", journal)

    def test_reuse_rejects_changed_prompt_route_target_and_changed_reply(self):
        accepted = self.deliver()
        self.assertEqual(self.deliver(), accepted)
        with self.assertRaises(BrowserSubmissionUncertain):
            self.deliver(route=dict(PIN, effort="Low"))
        with self.assertRaises(BrowserSubmissionUncertain):
            self.deliver(destination=self.ui.url + "-other")
        with self.assertRaises(BrowserSubmissionUncertain):
            exchange.deliver(self.root, self.ui.target, self.prompt + ".", **self.options)
        self.ui.answers.side_effect = [self.response, self.response | dict(latest="changed")]
        self.assertIsNone(self.receive())
        self.ui.answers.side_effect = None
        self.assertEqual(self.receive().assistant_id, "reply-5")
        self.ui.answers.return_value = self.response | dict(latest="revised")
        with self.assertRaises(BrowserSubmissionUncertain):
            self.receive()
        self.ui.enter.assert_called_once()

    def test_reopened_conversation_uses_the_original_destination_and_message(self):
        options = {k:v for k,v in self.options.items() if k != "destination"}
        self.deliver()
        read = exchange.recover_reply
        recovered = read(self.root, self.ui.target, self.prompt, **options)
        self.assertEqual(recovered.user_id, "question-5")
        self.assertEqual(recovered.assistant_id, "reply-5")
        identity = dict(key=self.options["key"], destination=self.ui.url, route=PIN,
                        prompt_sha256=hashlib.sha256(self.prompt.encode()).hexdigest())
        exchange.verify_handoff(self.root, **identity, acknowledgment=recovered.text)
        with self.assertRaises(BrowserSubmissionUncertain):
            exchange.verify_handoff(self.root, **identity, acknowledgment=recovered.text + " changed")
        with self.assertRaises(BrowserSubmissionUncertain):
            read(self.root, self.ui.target, self.prompt + " edited", **options)
        with self.assertRaises(BrowserError):
            read(self.root, replace(self.ui.target, url=self.ui.url+"-other"), self.prompt, **options)
        self.ui.enter.assert_called_once()

    def test_generic_registration_cannot_create_state_for_an_embedded_project(self):
        repo = self.root.parent / "application"
        repo.mkdir()
        config = repo / "do-again.toml"
        for body in ("embedded_chat = 1", "embedded_chat = true", "embedded_chat = true\nbrowser = true"):
            config.write_text("[do_again]\n" + body + "\n")
            with self.assertRaises(OperatorError):
                runtime.project_settings(repo)
        config.write_text("[do_again]\nbrowser = false\nembedded_chat = true\n")
        with patch.object(runtime, "browser_paths", side_effect=AssertionError("unexpected generic setup")):
            with self.assertRaisesRegex(BrowserError, "embedded"):
                runtime.register_project(repo, chat_url=self.ui.url)

    def test_recovery_never_closes_an_existing_tab_or_reloads_a_draft(self):
        def refresh():
            return exchange.reopen(self.root, 9223, self.ui.url, project="test", revision="round-2",
                                   guard=self.guard, failed_target_id=self.ui.target.id)
        with patch.object(runtime.cdp, "targets", return_value=[self.ui.target]), patch.object(
                runtime.cdp, "target_call") as reload, patch.object(runtime.cdp, "close_target") as close:
            with patch.object(runtime, "_composer_state", return_value=dict(url=self.ui.url, empty=False, busy=False)):
                with self.assertRaisesRegex(BrowserError, "draft"):
                    refresh()
            reload.assert_not_called()
            with patch.object(runtime, "_composer_state", return_value=dict(url=self.ui.url, empty=True, busy=False)):
                self.assertIs(refresh(), self.ui.target)
            reload.assert_called_once_with(self.ui.target, "Page.reload", {"ignoreCache":False}, timeout=10)
            close.assert_not_called()

    def test_unconfirmed_tab_open_cannot_create_a_second_tab(self):
        def recover():
            return exchange.reopen(self.root, 9223, self.ui.url, project="test", revision="round-1",
                                   guard=self.guard)
        self.ui.find.return_value = None
        with patch.object(runtime.cdp, "create_target", side_effect=TimeoutError("lost")) as create:
            with self.assertRaises(TimeoutError):
                recover()
            with self.assertRaisesRegex(BrowserError, "previous target"):
                recover()
            self.ui.find.return_value = self.ui.target
            self.assertIs(recover(), self.ui.target)
            create.assert_called_once_with(9223, self.ui.url, background=True)

    def test_reconciliation_alone_never_creates_a_dispatch(self):
        with self.assertRaises(BrowserSubmissionUncertain):
            self.receive()
        self.assertFalse(self.root.exists())
        self.ui.enter.assert_not_called()
        self.ui.composer.assert_not_called()

    def test_hold_survives_partial_record_and_rejects_forged_completion(self):
        self.deliver()
        path, = self.root.glob("*.json")
        for content in (b"{", b"{}", b'{"request":1,"request":1}', b" " * 16385):
            path.write_bytes(content)
            with self.assertRaises(BrowserSubmissionUncertain):
                self.deliver()
            self.assertEqual(path.read_bytes(), content)
        self.ui.enter.assert_called_once()

    def test_crash_after_acceptance_recovers_original_and_cannot_reserve_twice(self):
        with patch.object(Path, "unlink", autospec=True, side_effect=self.unlink_except_pending):
            with self.assertRaises(OSError):
                self.deliver()
        self.assertTrue((self.root / "pending.json").exists())
        self.assertEqual(self.deliver()["user_id"], "question-5")
        self.ui.enter.assert_called_once()
        self.assertFalse((self.root / "pending.json").exists())

    @staticmethod
    def unlink_except_pending(path, **kwargs):
        if path.name == "pending.json":
            raise OSError("interrupted")
        import os
        os.unlink(path)

    def test_disabled_submit_gets_bounded_observations_without_an_extra_gesture(self):
        observations = iter([True, True, False, False])
        self.ui.composer.side_effect = lambda *args, **kw: dict(
            self.ui.compose(*args, **kw), submit_blocked=next(observations, False))
        self.deliver()
        self.ui.enter.assert_called_once()
        self.ui.composer.side_effect = lambda *args, **kw: dict(self.ui.compose(*args, **kw), submit_blocked=True)
        with self.assertRaisesRegex(BrowserError, "disabled"):
            exchange.deliver(self.root, self.ui.target, "new investigation", **dict(self.options, key="next"))
        self.ui.enter.assert_called_once()
        self.assertFalse((self.root / "pending.json").exists())

    def test_only_an_unchanged_unreserved_fresh_handoff_can_navigate_back(self):
        home = exchange.CHATGPT_URL
        target = replace(self.ui.target, url=home)
        self.ui.snapshot.side_effect = lambda _: {"url": home, "count": 0, "busy": False}
        options = dict(self.options, destination=home, return_to=self.ui.url)
        def composer(target, text, **kwargs):
            return dict(self.ui.compose(target, text, **kwargs), url=home, users=0, assistants=0,
                        last_user_id=None, last_assistant_id=None, submit_blocked=not next(enabled, False))

        self.ui.composer.side_effect = composer
        for phase in ("changed", "blocked", "reserved"):
            enabled = iter([False, phase == "reserved"])
            self.ui.draft = ""
            def guard():
                if phase == "changed" and self.ui.draft:
                    self.ui.draft = "a different draft"
                return True
            error = exchange.UnsubmittedHandoff if phase == "blocked" else BrowserSubmissionUncertain
            with (self.subTest(phase=phase), patch.object(runtime.cdp, "target_call",
                                                        return_value={"frameId": "first"}) as navigate):
                with self.assertRaises(error):
                    exchange.deliver(self.root, target, self.prompt, **dict(options, guard=guard))
                if phase == "blocked":
                    navigate.assert_called_once_with(target, "Page.navigate", {"url": self.ui.url}, timeout=10)
                else:
                    navigate.assert_not_called()
                self.assertEqual((self.root / "pending.json").exists(), phase == "reserved")
        self.ui.enter.assert_not_called()

    def review(self, **options):
        return replace(exchange.Review("trial-01", "a"*64, self.ui.url, PIN, int(time.time())+600, 2, 4096),
                       **options)

    def render(self, prior):
        return self.prompt + " " + str(len(prior))

    def step(self, review, action="continue", **options):
        return review.advance(
            self.root, self.ui.target, guard=self.guard,
            render=self.render,
            interpret=lambda answer, prior: dict(action=action, seen=len(prior)+1), **options)

    def test_first_completed_poll_cannot_outlive_its_response_allowance(self):
        review = self.review(response_seconds=45)
        self.assertEqual(self.step(review)["state"], "submitted")
        receipt = exchange._record(next(self.root.glob("*.claim")).with_suffix(".json"))
        end = exchange.parse_utc(receipt["reserved_at"]) + timedelta(seconds=45)
        with patch.object(exchange.time, "time", return_value=end.timestamp()), \
                patch.object(exchange, "utc_now", return_value=end.isoformat()):
            result = self.step(replace(review), "propose")
        self.assertEqual(result["state"], "hold")
        self.assertTrue(result["unresolved"])
        self.assertEqual(self.step(review), result)
        self.assertFalse(list(self.root.glob("*.decision")))
        self.ui.enter.assert_called_once()

    def test_recovered_acceptance_cannot_switch_words_before_interpretation(self):
        self.recover_then_change(dict(latest="check case A"))

    def test_recovered_acceptance_cannot_switch_message_before_interpretation(self):
        self.recover_then_change(dict(assistant_id="new-answer"))

    def recover_then_change(self, change):
        review = self.review()
        self.ui.lost = True
        self.assertEqual(self.step(review)["state"], "waiting")
        self.ui.answers.return_value = self.response | {"busy": True, "latest": "unfinished"}
        self.assertEqual(self.step(review)["state"], "waiting")
        self.ui.answers.return_value = self.response
        self.assertEqual(self.step(replace(review))["state"], "submitted")
        self.ui.answers.return_value = self.response | change
        interpreter = Mock(return_value=dict(action="propose"))
        with self.assertRaises(BrowserSubmissionUncertain):
            replace(review).advance(self.root, self.ui.target, guard=self.guard, render=self.render,
                                    interpret=interpreter)
        interpreter.assert_not_called()
        self.assertFalse(list(self.root.glob("*.decision")))
        with self.assertRaises(BrowserSubmissionUncertain):
            review.verify_completed(self.root, render=self.render)
        self.ui.answers.return_value = self.response
        result = self.step(replace(review), "stop")
        self.assertEqual(result["state"], "stop")
        self.assertEqual(review.verify_completed(self.root, render=self.render), result)
        self.assertNotIn(b"check case", b"".join(p.read_bytes() for p in self.root.iterdir() if p.is_file()))
        self.ui.enter.assert_called_once()

    def test_recovered_reply_and_usage_must_still_match_the_acceptance(self):
        self.ui.lost = True
        review = self.review()
        for state in ("waiting", "submitted", "stop"):
            self.assertEqual(self.step(review, "stop")["state"], state)
        proof = next(self.root.glob("*.reply"))
        altered = dict(exchange._record(proof), assistant_id="different")
        proof.unlink()
        exchange._reserve(proof, altered)
        for usage in (True, False):
            with self.assertRaises(BrowserSubmissionUncertain):
                review.verify_completed(self.root, render=self.render, usage_only=usage)
        self.ui.enter.assert_called_once()

    def test_last_answer_identity_also_binds_a_normal_review_decision(self):
        review = self.review()
        self.step(review)
        stopped = self.step(review, "stop")
        self.assertEqual(review.verify_completed(self.root, render=self.render), stopped)
        proof = next(self.root.glob("*.reply"))
        altered = dict(exchange._record(proof), assistant_id="unrelated")
        proof.unlink()
        exchange._reserve(proof, altered)
        with self.assertRaises(BrowserSubmissionUncertain):
            review.verify_completed(self.root, render=self.render)
        self.ui.enter.assert_called_once()

    def test_crash_after_proof_does_not_expose_an_edited_reply_to_the_interpreter(self):
        original = exchange._reserve
        def interrupted(path, value):
            if path.suffix == ".decision":
                raise OSError("interrupted publication")
            original(path, value)
        review = self.review()
        self.step(review)
        with patch.object(exchange, "_reserve", side_effect=interrupted), self.assertRaises(OSError):
            self.step(review, "stop")
        self.ui.answers.return_value = self.response | dict(latest="revised")
        interpreter = Mock(return_value=dict(action="propose"))
        with self.assertRaises(BrowserSubmissionUncertain):
            review.advance(self.root, self.ui.target, guard=self.guard, render=self.render, interpret=interpreter)
        interpreter.assert_not_called()
        self.ui.answers.return_value = self.response
        self.assertEqual(self.step(replace(review), "stop")["state"], "stop")
        self.ui.enter.assert_called_once()

    def test_two_distinct_answers_with_identical_words_cannot_share_one_saved_identifier(self):
        review = self.review()
        for state in ("submitted", "ready", "submitted"):
            self.assertEqual(self.step(review)["state"], state)
        self.ui.answers.return_value = self.response | dict(users=6, count=6, user_id="question-6",
                                                           previous_user_id="question-5", assistant_id="reply-6")
        self.assertEqual(self.step(review, "stop")["state"], "stop")
        self.assertEqual(review.verify_completed(self.root, render=self.render)["turns"], 2)
        # An old terminal decision has no assistant ID field. Check the whole
        # history for aliases even when a later decision cannot corroborate it.
        terminal = next(self.root.glob("*.2.decision"))
        legacy = exchange._record(terminal)
        legacy.pop("assistant_id", None)
        terminal.unlink()
        exchange._reserve(terminal, legacy)
        self.assertEqual(review.verify_completed(self.root, render=self.render)["turns"], 2)
        proof = next(p for p in self.root.glob("*.reply") if exchange._record(p)["assistant_id"] == "reply-6")
        altered = dict(exchange._record(proof), assistant_id="reply-5")
        proof.unlink()
        exchange._reserve(proof, altered)
        with self.assertRaises(BrowserSubmissionUncertain):
            review.verify_completed(self.root, render=self.render)
        self.assertEqual(self.ui.enter.call_count, 2)

    def test_recovery_evidence_continues_to_bind_a_nonreview_acknowledgment(self):
        self.ui.lost = True
        with self.assertRaises(BrowserSubmissionUncertain):
            self.deliver()
        self.assertEqual(self.receive().text, "check case B")
        identity = dict(key=self.options["key"], destination=self.ui.url, route=PIN,
                        prompt_sha256=hashlib.sha256(self.prompt.encode()).hexdigest())
        exchange.verify_handoff(self.root, **identity, acknowledgment="check case B")
        proof = next(self.root.glob("*.reply"))
        altered = dict(exchange._record(proof), assistant_id="different")
        proof.unlink()
        exchange._reserve(proof, altered)
        with self.assertRaises(BrowserSubmissionUncertain):
            exchange.verify_handoff(self.root, **identity, acknowledgment="check case B")
        self.ui.enter.assert_called_once()

    def test_revoked_during_stability_check_cannot_interpret_or_publish_proof(self):
        review = self.review()
        self.step(review)
        interpret = Mock(return_value=dict(action="propose"))
        def cancel(_):
            self.guard.return_value = False
        with patch.object(exchange.time, "sleep", side_effect=cancel), self.assertRaises(BrowserError):
            review.advance(self.root, self.ui.target, guard=self.guard, render=self.render, interpret=interpret)
        interpret.assert_not_called()
        self.assertFalse(list(self.root.glob("*.reply")))
        self.assertFalse(list(self.root.glob("*.decision")))
        self.guard.return_value = True
        self.assertEqual(self.step(replace(review), "stop")["state"], "stop")
        self.ui.enter.assert_called_once()

    def test_revoked_by_interpreter_preserves_receipt_without_publishing_reply(self):
        review = self.review()
        self.step(review)
        def cancel(answer, history):
            self.guard.return_value = False
            return dict(action="propose")
        with self.assertRaises(BrowserError):
            review.advance(self.root, self.ui.target, guard=self.guard, render=self.render, interpret=cancel)
        self.assertFalse(list(self.root.glob("*.reply")))
        self.assertFalse(list(self.root.glob("*.decision")))
        self.guard.return_value = True
        self.assertEqual(self.step(replace(review), "stop")["state"], "stop")
        self.ui.enter.assert_called_once()

    def test_crossing_the_limit_during_readback_cannot_release_a_decision(self):
        review = self.review(response_seconds=45)
        self.step(review)
        receipt = exchange._record(next(self.root.glob("*.claim")).with_suffix(".json"))
        now = exchange.parse_utc(receipt["reserved_at"]) + timedelta(seconds=44)
        def delay(_):
            nonlocal now
            now += timedelta(seconds=2)
        interpret = Mock(return_value={"action": "propose"})
        with patch.object(exchange.time, "time", side_effect=lambda: now.timestamp()), \
                patch.object(exchange, "utc_now", side_effect=lambda: now.isoformat()), \
                patch.object(exchange.time, "sleep", side_effect=delay):
            held = review.advance(self.root, self.ui.target, guard=self.guard, render=self.render, interpret=interpret)
        self.assertEqual(held["state"], "hold")
        interpret.assert_not_called()
        self.assertEqual(self.step(replace(review)), held)
        self.ui.enter.assert_called_once()

    def test_reconciling_a_late_lost_ack_does_not_restart_the_response_window(self):
        review = self.review(response_seconds=45)
        self.ui.lost = True
        self.assertEqual(self.step(review)["state"], "waiting")
        pending = exchange._record(self.root / "pending.json")
        now = exchange.parse_utc(pending["reserved_at"]) + timedelta(seconds=46)
        with patch.object(exchange.time, "time", return_value=now.timestamp()), \
                patch.object(exchange, "utc_now", return_value=now.isoformat()):
            held = self.step(replace(review), "propose")
        self.assertEqual(held["state"], "hold")
        self.assertTrue(held["unresolved"])
        self.assertEqual(self.step(review), held)
        self.ui.enter.assert_called_once()

    def test_early_reply_passes_but_late_reexport_does_not(self):
        review = self.review(response_seconds=45)
        self.step(review)
        receipt = exchange._record(next(self.root.glob("*.claim")).with_suffix(".json"))
        at = exchange.parse_utc(receipt["reserved_at"]) + timedelta(seconds=44)
        with patch.object(exchange.time, "time", return_value=at.timestamp()), \
                patch.object(exchange, "utc_now", return_value=at.isoformat()):
            stopped = self.step(review, "stop")
        self.assertEqual(stopped["state"], "stop")
        self.assertEqual(review.verify_completed(self.root, render=self.render), stopped)
        event = next(self.root.glob("*.decision"))
        changed = dict(exchange._record(event), observed_at=(at+timedelta(seconds=1)).isoformat())
        event.unlink()
        exchange._reserve(event, changed)
        with self.assertRaises(BrowserSubmissionUncertain):
            review.verify_completed(self.root, render=self.render)
        self.ui.enter.assert_called_once()

    def test_usage_rejects_changed_byte_count_and_withholds_uncorroborated_legacy_totals(self):
        self.ui.answers.return_value = self.response | {"latest": "café 👀"}
        review = self.review()
        self.step(review)
        stopped = self.step(review, action="stop")
        def usage():
            return review.verify_completed(self.root, render=self.render, usage_only=True)
        self.assertEqual(usage()["reply_bytes"], len("café 👀".encode()))
        event = next(self.root.glob("*.decision"))
        row = exchange._record(event)
        event.unlink()
        exchange._reserve(event, dict(row, reply_bytes=len("café 👀")))
        with self.assertRaises(BrowserSubmissionUncertain):
            usage()
        event.unlink()
        exchange._reserve(event, row)
        proof = next(self.root.glob("*.reply"))
        legacy = exchange._record(proof)
        del legacy["reply_bytes"]
        proof.unlink()
        exchange._reserve(proof, legacy)
        self.assertEqual(review.verify_completed(self.root, render=self.render), stopped)
        with self.assertRaises(BrowserSubmissionUncertain):
            usage()
        self.ui.enter.assert_called_once()

    def test_clock_before_the_last_observation_cannot_reserve_a_followup(self):
        review = self.review()
        self.assertEqual(self.step(review)["state"], "submitted")
        self.assertEqual(self.step(review)["state"], "ready")
        with patch.object(exchange.time, "time", return_value=time.time()-3600):
            with self.assertRaises(BrowserError):
                self.step(review)
        self.ui.enter.assert_called_once()
        self.assertFalse((self.root / "pending.json").exists())

    def test_stopped_review_can_report_observed_usage_without_releasing_its_reply(self):
        review = self.review()
        self.step(review)
        final = self.step(review, action="stop")
        with patch.object(runtime, "_answer_state", side_effect=AssertionError):
            usage = review.verify_completed(self.root, render=self.render, usage_only=True)
        seconds = usage.pop("accepted_to_observed_seconds")
        self.assertGreaterEqual(seconds, 0)
        self.assertEqual(usage, dict(turns=1, prompt_bytes=len(self.render(()).encode()), state="stop",
                                     reply_bytes=len(self.response["latest"].encode()),
                                     checkpoint_sha256=final["checkpoint_sha256"]))
        # Recompute the file checksum as a faulty exporter might. A timestamp
        # outside the review window must invalidate even a matching receipt.
        path = next(self.root.glob("*.decision"))
        record = exchange._record(path)
        record["observed_at"] = "2099-01-01T00:00:00+00:00"
        path.unlink()
        exchange._reserve(path, record)
        with self.assertRaises(BrowserSubmissionUncertain):
            review.verify_completed(self.root, render=self.render, usage_only=True)
        self.ui.enter.assert_called_once()

    def test_turn_budget_and_full_reply_proof_survive_restart(self):
        review = self.review()
        self.assertEqual(self.step(review)["state"], "submitted")
        self.ui.answers.return_value = self.response | {"busy": True}
        self.assertEqual(self.step(review)["state"], "waiting")
        self.ui.answers.return_value = self.response
        self.assertEqual(self.step(review)["state"], "ready")
        self.assertEqual(self.step(review)["state"], "submitted")
        self.ui.answers.return_value = self.response | dict(users=6, count=6, user_id="question-6",
                                                           previous_user_id="question-5", assistant_id="reply-6")
        final = self.step(review)
        self.assertEqual(final["state"], "turn_limit")
        self.assertEqual(final["prompt_bytes"], sum(len(x.encode()) for x in self.ui.messages))
        self.assertEqual(self.step(replace(review)), final)
        def files():
            return {p.name: p.read_bytes() for p in self.root.iterdir() if p.is_file()}
        before = files()
        with patch.object(runtime, "_answer_state", side_effect=AssertionError("verification reopened browser")):
            checked = []
            def accept(decision, history):
                checked.append((decision["seen"], len(history)))
                return True
            self.assertEqual(review.verify_completed(self.root, render=self.render, validate=accept), final)
            self.assertEqual(checked, [(1, 0), (2, 1)])
            with self.assertRaisesRegex(BrowserSubmissionUncertain, "project policy"):
                review.verify_completed(self.root, render=self.render, validate=lambda row, prior: not prior)
            with self.assertRaises(BrowserSubmissionUncertain):
                review.verify_completed(self.root, render=lambda history: self.render(history).replace("#8", "#9"))
        self.assertEqual(files(), before)
        self.assertEqual(self.ui.enter.call_count, 2)
        for change in (dict(turns=3), dict(plan_sha256="b"*64), dict(deadline=review.deadline+1)):
            with self.assertRaises(BrowserSubmissionUncertain):
                self.step(replace(review, **change))
        next(self.root.glob("*.reply")).unlink()
        with self.assertRaises(BrowserSubmissionUncertain):
            self.step(review)
        self.assertEqual(self.ui.enter.call_count, 2)

    def test_review_will_not_continue_on_a_revised_answer_or_interleaved_turn(self):
        review = self.review()
        self.assertEqual(self.step(review)["state"], "submitted")
        self.assertEqual(self.step(review)["state"], "ready")
        for changes in (dict(latest="edited"), dict(user_id="other"), dict(assistant_id="regenerated")):
            self.ui.answers.return_value = self.response | changes
            with self.assertRaisesRegex(BrowserSubmissionUncertain, "no longer current"):
                self.step(review)
        self.ui.answers.return_value = self.response
        for fields in (dict(last_user_id="intervening"), dict(last_assistant_id="regenerated"),
                       dict(users=6), dict(assistants=6)):
            before = self.ui.compose(self.ui.target, "")
            with patch.object(runtime, "_composer_state", return_value=before | fields):
                with self.assertRaisesRegex(BrowserSubmissionUncertain, "intervened"):
                    self.step(review)
        self.ui.enter.assert_called_once()
        self.assertFalse(self.ui.draft)

    def test_third_inspection_rechecks_both_prior_pairs_and_rejects_a_truncated_thread(self):
        review = self.review(turns=3)
        for state in ("submitted", "ready", "submitted"):
            self.assertEqual(self.step(review)["state"], state)
        self.ui.answers.return_value = self.response | dict(users=6, count=6, user_id="question-6",
                                                           previous_user_id="question-5", assistant_id="reply-6")
        self.assertEqual(self.step(review)["state"], "ready")
        del self.visible[0]
        with self.assertRaisesRegex(BrowserSubmissionUncertain, "no longer current"):
            self.step(review)
        turns = self.observed.call_args.args[-1]
        self.assertEqual([row[:2] for row in turns], [("question-5", "reply-5"), ("question-6", "reply-6")])
        self.assertEqual(self.ui.enter.call_count, 2)
        self.assertEqual(self.ui.draft, "")

    def test_same_id_edit_after_reservation_blocks_the_followup_gesture(self):
        review = self.review()
        self.step(review)
        self.step(review)
        self.observed.side_effect = [True, False]
        with self.assertRaisesRegex(BrowserError, "authorization changed"):
            self.step(review)
        self.ui.enter.assert_called_once()
        self.assertTrue((self.root / "pending.json").is_file())

    def test_same_id_edit_during_native_reservation_blocks_the_followup_gesture(self):
        review = self.review()
        window = Mock(return_value=True)

        @contextmanager
        def fence(request, proof):
            if self.ui.messages:
                self.ui.answers.return_value = self.response | dict(latest="edited during admission")
            admitted = self.guard.call_count
            try:
                yield window
            finally:
                self.assertEqual(self.guard.call_count, admitted, "re-entered broker")

        self.ui.enter.side_effect = lambda target, *, permit: self.ui.send(target)
        self.assertEqual(self.step(review, fence=fence)["state"], "submitted")
        self.ui.enter.assert_called_once_with(self.ui.target, permit=window)
        self.assertEqual(self.step(review)["state"], "ready")
        with self.assertRaises(BrowserError):
            self.step(review, fence=fence)
        self.ui.enter.assert_called_once()
        self.assertTrue((self.root / "pending.json").is_file())
        self.assertEqual(len(list(self.root.glob("*.decision"))), 1)
        self.assertEqual(self.step(replace(review))["state"], "waiting")
        self.ui.enter.assert_called_once()

    def test_lost_claim_during_native_reservation_cannot_press_or_retry(self):
        @contextmanager
        def fence(request, proof):
            next(self.root.glob("*.claim")).unlink()
            yield lambda: True

        self.ui.enter.side_effect = lambda target, *, permit: self.ui.send(target)
        with self.assertRaises(BrowserError):
            self.deliver(fence=fence)
        self.ui.enter.assert_not_called()
        self.assertTrue((self.root / "pending.json").is_file())
        with self.assertRaises(BrowserSubmissionUncertain):
            self.deliver()
        self.ui.enter.assert_not_called()

    def test_resume_after_lost_second_acceptance_rechecks_the_first_answer_before_interpreting(self):
        review = self.review()
        self.step(review)
        self.step(review)
        self.ui.lost = True
        self.assertEqual(self.step(review)["state"], "waiting")
        self.visible[0] = (*self.visible[0][:3], "a" * 64)
        self.ui.answers.return_value = self.response | dict(users=6, count=6, user_id="question-6",
                                                           previous_user_id="question-5", assistant_id="reply-6")
        self.assertEqual(self.step(replace(review))["state"], "submitted")
        interpret = Mock()
        with self.assertRaisesRegex(BrowserSubmissionUncertain, "no longer current"):
            review.advance(self.root, self.ui.target, guard=self.guard, render=self.render, interpret=interpret)
        interpret.assert_not_called()
        self.assertEqual(len(list(self.root.glob("*.decision"))), 1)
        self.assertTrue((self.root / "review.owner").exists())
        self.assertEqual(self.ui.enter.call_count, 2)

    def test_loss_of_acceptance_or_active_file_cannot_open_another_submission(self):
        self.deliver()
        next(self.root.glob("*.json")).unlink()
        with self.assertRaises(BrowserSubmissionUncertain):
            self.deliver()
        self.ui.enter.assert_called_once()

    def test_rollover_is_possible_only_before_the_first_turn_and_with_no_existing_draft(self):
        review = self.review()
        self.ui.rollover.return_value = True
        self.ui.draft = "user text"
        with self.assertRaises(BrowserError):
            self.step(review)
        self.assertEqual(self.ui.draft, "user text")
        self.ui.draft = ""
        self.assertEqual(self.step(review), dict(state="rollover", turns=0, prompt_bytes=0))
        self.ui.enter.assert_not_called()
        self.ui.rollover.return_value = False
        self.assertEqual(self.step(review)["state"], "submitted")
        self.ui.rollover.return_value = True
        with self.assertRaises(BrowserSubmissionUncertain):
            exchange.check_predecessor(self.root, self.ui.target, self.ui.url)
        self.assertEqual(self.step(review, "stop")["state"], "stop")
        self.ui.enter.assert_called_once()

    def test_fresh_followups_use_actual_prompt_and_current_threshold_once(self):
        review = self.review(total_bytes=262144)
        config = {"rollover_char_threshold": 180000}
        self.ui.rollover.side_effect = self.pressure
        with (patch.object(runtime, "load_config", return_value=config),
              patch.object(runtime.cdp, "evaluate", return_value=100000) as measure):
            self.assertEqual(self.step(review)["state"], "submitted")
            config["rollover_char_threshold"] = 50000
            self.assertEqual(self.step(review)["state"], "ready")
            measure.assert_called_once()
            stopped = self.step(replace(review))
            self.assertEqual((stopped["state"], stopped["turns"]), ("context_limit", 1))
            self.assertEqual(self.step(review), stopped)
            self.assertEqual(review.verify_completed(self.root, render=self.render), stopped)
            self.assertEqual(measure.call_count, 2)
        self.ui.enter.assert_called_once()

    def test_oversized_first_prompt_cannot_trigger_repeated_rollover(self):
        review = self.review(total_bytes=32768)
        self.prompt = "x" * 20000
        self.ui.rollover.side_effect = self.pressure
        with (patch.object(runtime, "load_config", return_value={"rollover_char_threshold": 20000}),
              patch.object(runtime.cdp, "evaluate", return_value=0)):
            self.assertEqual(self.step(review)["state"], "context_limit")
            self.assertEqual(self.step(review)["state"], "context_limit")
        self.ui.rollover.assert_called_once()
        self.ui.enter.assert_not_called()

    def test_bad_pressure_probe_holds_until_a_verified_warning_between_turns(self):
        review = self.review()
        self.step(review)
        self.step(review)
        self.ui.rollover.side_effect = self.pressure
        with patch.object(runtime, "_context_limit_warning", observations._context_limit_warning):
            for responses in ([None], ["", False], ["", TimeoutError()]):
                with (patch.object(runtime.cdp, "evaluate", side_effect=responses),
                      self.assertRaises(BrowserError)):
                    self.step(review)
                self.assertTrue((self.root / "review.owner").exists())
                self.assertFalse(list(self.root.glob("*.limit")))
            with patch.object(runtime.cdp, "evaluate", return_value="conversation is too long"):
                self.assertEqual(self.step(review)["state"], "context_limit")
        self.ui.enter.assert_called_once()

    def test_pressure_cannot_skip_pending_reconciliation_or_final_observation(self):
        review = self.review()
        self.ui.lost = True
        self.assertEqual(self.step(review)["state"], "waiting")
        self.ui.rollover.side_effect = AssertionError("pressure probe while reconciling")
        self.assertEqual(self.step(replace(review))["state"], "submitted")
        self.assertEqual(self.step(review, "stop")["state"], "stop")
        self.ui.enter.assert_called_once()

    def test_lost_acceptance_polls_without_resend_and_times_out_across_restart(self):
        review = self.review(response_seconds=45)
        self.ui.lost = True
        self.assertEqual(self.step(review)["state"], "waiting")
        self.ui.answers.return_value = self.response | {"busy": True}
        self.assertEqual(self.step(replace(review))["state"], "waiting")
        for attempt in (lambda: self.step(replace(review, key="different")), self.deliver):
            with self.assertRaises(BrowserSubmissionUncertain):
                attempt()
        with patch.object(exchange.time, "time", return_value=time.time()+46):
            held = self.step(review)
            self.assertEqual(held["state"], "hold")
            self.assertTrue(held["unresolved"])
        self.ui.answers.return_value = self.response
        self.assertEqual(self.step(replace(review)), held)
        self.assertTrue((self.root / "pending.json").exists())
        self.ui.enter.assert_called_once()

    def test_reply_proof_rejects_rewritten_decision_even_with_a_fresh_file_checksum(self):
        review = self.review()
        self.step(review)
        with self.assertRaises(BrowserSubmissionUncertain):
            review.verify_completed(self.root, render=self.render)
        self.assertEqual(self.step(review, "stop")["state"], "stop")
        path = next(self.root.glob("*.decision"))
        row = exchange._record(path)
        row["decision"]["action"] = "propose"
        path.unlink()
        exchange._reserve(path, row)
        with self.assertRaises(BrowserSubmissionUncertain):
            self.step(review)
        self.ui.enter.assert_called_once()

    def test_earlier_unrelated_delivery_survives_review_attempt(self):
        self.ui.lost = True
        with self.assertRaises(BrowserSubmissionUncertain):
            self.deliver()
        with self.assertRaises(BrowserSubmissionUncertain):
            self.step(self.review())
        self.assertFalse((self.root / "review.owner").exists())
        self.assertEqual(self.receive().assistant_id, "reply-5")
        self.ui.enter.assert_called_once()

    def test_expiry_or_reduced_byte_budget_cannot_start_a_review_turn(self):
        with self.assertRaises(BrowserError):
            self.step(self.review(deadline=1))
        limited = self.review(total_bytes=8)
        self.assertEqual(self.step(limited)["state"], "byte_limit")
        with self.assertRaises(BrowserSubmissionUncertain):
            self.step(replace(limited, total_bytes=1024))
        self.ui.enter.assert_not_called()

    def test_project_can_end_at_first_finding_without_spending_remaining_turns(self):
        review = self.review(turns=12)
        self.assertEqual(self.step(review)["state"], "submitted")
        last = self.step(review, "stop")
        self.assertEqual(last["state"], "stop")
        self.assertEqual(self.step(review), last)
        self.assertEqual(review.verify_completed(self.root, render=self.render), last)
        self.ui.enter.assert_called_once()

    def test_early_proposal_cannot_hide_a_later_turn_during_recovery(self):
        review = self.review(turns=5)
        self.step(review)
        self.assertEqual(self.step(review, "propose")["state"], "propose")
        run = review._identity()["run"]
        first = exchange._receipt(self.root, f"review:{run}:1")
        later = exchange._receipt(self.root, f"review:{run}:4")
        for src, dest in [(first, later), (first.with_suffix(".claim"), later.with_suffix(".claim")),
                          (first.with_suffix(".reply"), later.with_suffix(".reply")),
                          (self.root / f"{run}.1.decision", self.root / f"{run}.4.decision")]:
            exchange._reserve(dest, exchange._record(src))
            with self.subTest(file=dest.suffix), self.assertRaises(BrowserSubmissionUncertain):
                review.verify_completed(self.root, render=self.render)
            with self.subTest(resume=dest.suffix), self.assertRaises(BrowserSubmissionUncertain):
                self.step(replace(review))
            self.assertEqual(src.read_bytes(), dest.read_bytes())
            dest.unlink()
        self.ui.enter.assert_called_once()

    def test_missing_middle_turn_with_a_later_reservation_cannot_dispatch(self):
        review = self.review(turns=5)
        self.step(review)
        self.assertEqual(self.step(review)["state"], "ready")
        run = review._identity()["run"]
        later = exchange._receipt(self.root, f"review:{run}:3").with_suffix(".claim")
        exchange._reserve(later, {"reservation_sha256": "1"*64})
        with self.assertRaises(BrowserSubmissionUncertain):
            self.step(replace(review))
        self.assertTrue((self.root / "review.owner").exists() and later.exists())
        self.ui.enter.assert_called_once()

    def test_clean_partial_byte_limit_is_a_verifiable_stop_without_a_new_decision(self):
        review = self.review(total_bytes=len(self.render(()).encode()))
        self.step(review)
        self.step(review)
        result = self.step(review)
        self.assertEqual((result["state"], result["turns"]), ("byte_limit", 1))
        self.assertNotIn("decision", result)
        self.assertEqual(self.step(replace(review)), result)
        self.assertEqual(review.verify_completed(self.root, render=self.render), result)
        with self.assertRaises(BrowserSubmissionUncertain):
            review.verify_completed(self.root, render=self.render, validate=lambda row, prior: False)
        with self.assertRaises(BrowserSubmissionUncertain):
            review.verify_completed(self.root, render=lambda prior: "changed" if prior else self.render(prior))
        self.ui.enter.assert_called_once()

    def test_expiry_closes_only_a_clean_boundary_between_turns(self):
        review = self.review()
        self.step(review)
        with patch.object(exchange.time, "time", return_value=review.deadline):
            with self.assertRaises(BrowserSubmissionUncertain):
                self.step(review)
        self.assertTrue((self.root / "review.owner").exists())
        self.assertEqual(self.step(review)["state"], "ready")
        with patch.object(exchange.time, "time", return_value=review.deadline):
            result = self.step(review)
        self.assertEqual((result["state"], result["turns"]), ("deadline", 1))
        self.assertEqual(review.verify_completed(self.root, render=self.render), result)
        self.ui.enter.assert_called_once()

    def test_exhaustion_before_or_between_turns_releases_only_an_uncharged_slot(self):
        from do_again.supervisor import admission
        fence = admission.DeliveryFence(self.root.parent, "7"*64)
        status = dict(operator_intent="active", enforcement_verified=True, production_ready=True,
                      chat_assignment=fence.assignment, chat_remaining=0)
        self.enterContext(patch.object(admission, "broker_request", return_value=status))
        empty = self.review()
        first = self.step(empty, fence=fence)
        self.assertEqual((first["state"], first["turns"]), ("delivery_limit", 0))
        self.assertEqual(empty.verify_completed(self.root, render=self.render), first)
        self.ui.enter.assert_not_called()
        review = self.review(key="another")
        self.step(review)
        self.step(review)
        status["chat_remaining"] = False
        with self.assertRaises(OperatorError):
            self.step(review, fence=fence)
        self.assertTrue((self.root / "review.owner").exists())
        status["chat_remaining"] = 0
        result = self.step(review, fence=fence)
        self.assertEqual((result["state"], result["turns"]), ("delivery_limit", 1))
        self.assertEqual(self.step(replace(review)), result)
        self.assertEqual(review.verify_completed(self.root, render=self.render), result)
        self.ui.enter.assert_called_once()

    def test_revocation_at_reservation_and_budget_rejection_never_send(self):
        with self.assertRaises(BrowserError):
            exchange.deliver(self.root, self.ui.target, "界" * 12000, **self.options)
        with self.assertRaises(BrowserError):
            self.deliver(route=None)
        self.ui.composer.assert_not_called()
        self.guard.side_effect = [True, False]
        with self.assertRaises(BrowserError):
            self.deliver()
        self.ui.enter.assert_not_called()

    def test_exhausted_delivery_limit_does_not_leave_a_composer_draft(self):
        from do_again.supervisor import admission
        fence = admission.DeliveryFence(self.root.parent, "7"*64)
        status = dict(operator_intent="active", enforcement_verified=True, production_ready=True,
                      chat_assignment=fence.assignment, chat_remaining=0)
        with patch.object(admission, "broker_request", return_value=status), self.assertRaises(OperatorError):
            self.deliver(fence=fence)
        self.ui.enter.assert_not_called()
        self.ui.composer.assert_not_called()
        self.assertEqual(self.ui.draft, "")
        self.assertFalse((self.root / "pending.json").exists())

    def test_shorter_review_deadline_expires_during_native_reservation(self):
        from do_again.supervisor import admission
        review = self.review()
        fence = admission.DeliveryFence(self.root.parent, "7"*64, review.deadline + 300)
        status = dict(operator_intent="active", enforcement_verified=True, production_ready=True,
                      chat_assignment=fence.assignment, chat_remaining=1)
        clock = self.enterContext(patch.object(admission, "time"))
        clock.monotonic.return_value = 100
        clock.time.return_value = review.deadline - 1
        self.enterContext(patch.object(admission, "broker_request", return_value=status))

        @contextmanager
        def channel(repo, packet, *, timeout, watch):
            self.assertEqual(timeout, 1)
            clock.time.return_value = review.deadline
            yield (dict(permit=exchange.request_fingerprint(packet), expires=fence.deadline), lambda: True)

        with patch.object(admission, "project_channel", channel), self.assertRaisesRegex(OperatorError, "expired"):
            review.advance(self.root, self.ui.target, guard=self.guard, render=self.render, interpret=Mock(), fence=fence)
        self.assertTrue((self.root / "pending.json").is_file())
        self.ui.enter.assert_not_called()

    def test_expired_native_fence_cannot_initiate_a_send_or_replay_after_restart(self):
        @contextmanager
        def fence(request, proof):
            self.assertTrue((self.root / "pending.json").is_file())
            self.assertEqual(request["prompt_sha256"], proof["prompt_sha256"])
            yield lambda: False
        with self.assertRaisesRegex(BrowserError, "expired"):
            self.deliver(fence=fence)
        self.ui.answers.return_value = self.response | dict(accepted=False)
        retried = Mock()
        with self.assertRaises(BrowserSubmissionUncertain):
            self.deliver(fence=retried)
        retried.assert_not_called()
        self.ui.enter.assert_not_called()

    def test_revocation_after_durable_reservation_cannot_press_or_resend(self):
        self.guard.side_effect = [True, True, False]
        with self.assertRaises(BrowserError):
            self.deliver()
        self.assertTrue((self.root / "pending.json").is_file())
        self.guard.side_effect = None
        self.ui.answers.return_value = self.response | dict(accepted=False)
        with self.assertRaises(BrowserSubmissionUncertain):
            self.deliver()
        self.ui.enter.assert_not_called()

    def test_no_unreserved_dispatch_after_a_pending_owner_loses_power(self):
        with patch.object(runtime.cdp, "press_enter", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.deliver()
        self.ui.answers.return_value = self.response | dict(accepted=False)
        with self.assertRaises(BrowserSubmissionUncertain):
            self.deliver()
        self.assertEqual(json.loads((self.root / "pending.json").read_text())["request"]["key"],
                         self.options["key"])
        self.ui.enter.assert_not_called()
