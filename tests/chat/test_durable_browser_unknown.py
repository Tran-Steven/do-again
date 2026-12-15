from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from do_again.browser.errors import BrowserAuthRequired, BrowserError, BrowserSubmissionUncertain
from do_again.service import daemon
from receipt_fixture import PIN, ReceiptSurface, answer, terminal


class DurableBrowserUncertaintyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name) / "project"
        self.repo.mkdir()
        self.state = Path(self.temp.name) / "state"
        self.state.mkdir()
        self.route = self.repo / "do-again-chat-route.json"
        self.route.write_text(json.dumps(PIN))
        self.surface = ReceiptSurface(self, self.repo, lost=True)
        self.clock = self.enterContext(patch.object(daemon.time, "time", return_value=1000))

    def enqueue(self, rid):
        return daemon._queue_receipt(self.state, terminal(rid, self.state))

    def scheduled(self):
        agent = SimpleNamespace(stop_requested=False, branch="operator-control", control_worktree=self.repo,
                                synced_control_head=lambda: "a" * 40)
        with patch.object(daemon.wakes, "checkout_guard", return_value=lambda: True):
            return daemon._drain_browser_outbox(self.repo, self.state, agent=agent)

    def test_restarts_and_new_callbacks_cannot_spend_extra_launches_on_a_failed_head(self):
        first = self.enqueue("blocked-0001")
        retry = self.state / "browser_delivery_retry.json"
        with (patch.object(daemon.browser_runtime, "ensure_browser_running", side_effect=BrowserError("offline")) as start,
              patch.object(daemon.browser_runtime, "browser_status", return_value={"running": False}) as status):
            with self.assertRaisesRegex(BrowserError, "offline"):
                self.scheduled()
            second = self.enqueue("another-0002")
            self.clock.return_value = 1010
            self.assertEqual(self.scheduled(), 0)
            start.assert_called_once()
            self.clock.return_value = 1015
            with self.assertRaisesRegex(BrowserError, "offline"):
                self.scheduled()
            self.clock.return_value = 1045
            with self.assertRaisesRegex(BrowserError, "owned browser"):
                self.scheduled()
            status.assert_called_once_with(verify_session=False)
            self.assertEqual(start.call_count, 2)
            self.assertEqual(json.loads(retry.read_text())["anchor"], first.stem)
            self.surface.enter.assert_not_called()
            status.return_value = {"running": True, "auth_required": False, "port": 9224}
            self.clock.return_value = 1105
            with self.assertRaises(BrowserSubmissionUncertain):
                self.scheduled()
            self.clock.return_value = 1225
            self.assertEqual(self.scheduled(), 2)
            self.assertEqual(start.call_count, 2)
            self.surface.start.assert_not_called()
            self.surface.enter.assert_called_once()
        self.assertFalse(first.exists() or second.exists() or retry.exists())

    def test_auth_failure_and_damaged_retry_window_cannot_trigger_new_launches(self):
        path = self.enqueue("auth-0001")
        with (patch.object(daemon.browser_runtime, "ensure_browser_running", side_effect=BrowserAuthRequired("expired")) as start,
              patch.object(daemon.browser_runtime, "browser_status", return_value={"running": True, "auth_required": True})):
            with self.assertRaises(BrowserAuthRequired):
                self.scheduled()
            self.clock.return_value = 1040
            self.assertEqual(self.scheduled(), 0)
            self.clock.return_value = 1060
            with self.assertRaisesRegex(BrowserError, "owned browser"):
                self.scheduled()
            retry = self.state / "browser_delivery_retry.json"
            value = json.loads(retry.read_text())
            value["browser_retry"]["delay"] = False
            daemon.atomic_json(retry, value)
            self.clock.return_value = 1400
            with self.assertRaisesRegex(BrowserError, "retry window"):
                self.scheduled()
            start.assert_called_once()
        self.assertTrue(path.exists())
        self.surface.enter.assert_not_called()

    def test_first_uncertain_retry_observes_only_and_replaced_tab_cannot_send_probe(self):
        path = self.enqueue("lost-result")
        with self.assertRaises(BrowserSubmissionUncertain):
            self.scheduled()
        pending = self.pending()
        self.surface.find.reset_mock()
        self.surface.status.return_value = {"running": False}
        with patch.object(daemon.cdp, "create_target", side_effect=AssertionError):
            self.clock.return_value = 1015
            with self.assertRaises(BrowserSubmissionUncertain):
                self.scheduled()
            self.surface.find.assert_not_called()
            self.assertEqual(self.pending(), pending)
            self.surface.status.return_value = {"running": True, "auth_required": False, "port": 9224}
            self.surface.find.return_value = daemon.cdp.Target("replacement", self.surface.url, "", "offline")
            self.surface.reply = False
            self.clock.return_value = 1400
            with self.assertRaises(BrowserSubmissionUncertain):
                self.scheduled()
            self.assertEqual(self.pending(), pending)
            self.surface.find.return_value = self.surface.target
            self.surface.reply = None
            self.clock.return_value = 1700
            self.assertEqual(self.scheduled(), 1)
        self.surface.start.assert_called_once()
        self.surface.enter.assert_called_once()
        self.assertFalse(path.exists())

    def test_failed_tab_open_is_shared_with_wakes_and_never_repeated(self):
        self.enqueue("missing-0001")
        self.surface.find.return_value = None
        with patch.object(daemon.cdp, "create_target", side_effect=BrowserError("lost reply")) as create:
            with self.assertRaisesRegex(BrowserError, "lost reply"):
                self.drain()
            with self.assertRaisesRegex(BrowserError, "previous target"):
                daemon.wakes.reserve_target(self.state, str(self.repo.resolve()), "test", self.surface.url)
            with self.assertRaisesRegex(BrowserError, "previous target"):
                self.drain()
            self.surface.find.return_value = self.surface.target
            self.uncertain()
            create.assert_called_once()
        self.surface.enter.assert_called_once()

    def test_epoch_change_after_reservation_prevents_enter_and_later_probe(self):
        path = self.enqueue("paused-0001")
        def observe(*args, **kwargs):
            if self.pending():
                self.surface.admission.return_value["epoch"] = 3
            return self.surface.compose(*args, **kwargs)

        self.surface.composer.side_effect = observe
        with self.assertRaisesRegex(BrowserError, "authority changed"):
            self.drain()
        self.assertTrue(self.pending())
        self.clock.return_value = 1400
        self.uncertain()
        self.surface.enter.assert_not_called()
        self.assertTrue(path.exists())
        self.assertNotIn("ack_probe_token", self.pending())

    def test_goal_change_during_read_only_probe_prevents_its_enter(self):
        self.enqueue("stale-probe")
        self.uncertain()
        self.clock.return_value = 1400
        self.surface.reply = False
        def observe(*args, **kwargs):
            if self.pending().get("ack_probe"):
                self.surface.admission.return_value["goal_revision"] = "replacement"
            return self.surface.compose(*args, **kwargs)

        self.surface.composer.side_effect = observe
        self.uncertain()
        self.assertIn("ack_probe", self.pending())
        self.uncertain()
        self.surface.enter.assert_called_once()

    def test_interrupted_probe_preparation_stays_local(self):
        self.enqueue("partial-probe")
        self.uncertain()
        self.clock.return_value = 1400
        interrupted = self.pending() | {"ack_probe_token": "b" * 32, "ack_probe_phase": "uncertain"}
        daemon.atomic_json(daemon._uncertain_delivery_path(self.state), interrupted)
        self.surface.start.reset_mock()
        self.surface.find.reset_mock()
        self.uncertain()
        self.assertEqual(self.pending(), interrupted)
        self.surface.start.assert_not_called()
        self.surface.find.assert_not_called()
        self.surface.enter.assert_called_once()

    def test_changed_local_ledger_prevents_gesture_or_acceptance(self):
        path = self.enqueue("bound-ledger")
        ledger = self.state / "ledger" / path.name
        saved = json.loads(ledger.read_bytes())
        daemon.atomic_json(ledger, saved | {"request_fingerprint": "e"*64})
        self.uncertain()
        self.surface.enter.assert_not_called()
        daemon.atomic_json(ledger, saved)
        self.uncertain()
        daemon.atomic_json(ledger, saved | {"state": "started"})
        self.uncertain()
        self.assertTrue(path.exists())
        self.surface.answers.assert_not_called()

    def pending(self):
        return daemon._read_uncertain_delivery(self.state)

    def drain(self):
        return daemon._drain_browser_outbox_locked(self.repo, self.state)

    def uncertain(self):
        with self.assertRaises(BrowserSubmissionUncertain):
            self.drain()

    def confirmation(self):
        return json.loads((self.state / "browser_deliveries.json").read_text())["last_confirmation"]

    def test_lost_reply_restarts_and_only_a_stable_answer_settles_the_reserved_batch(self):
        a = self.enqueue("req-a")
        b = self.enqueue("req-b")
        self.uncertain()
        saved = self.pending()
        self.assertEqual(saved["request_ids"], ["req-a", "req-b"])
        self.assertEqual(saved["batch_marker"], "DO_AGAIN_RECEIPTS_READY request_ids=req-a,req-b")
        self.assertEqual(saved["chat_url"], self.surface.url)
        self.assertFalse(any(r["request_fingerprint"] in self.surface.messages[0] for r in self.surface.receipts))
        c = self.enqueue("req-c")
        self.surface.reply = False
        self.surface.contains.return_value = True
        for _ in range(3):
            self.uncertain()
        self.assertTrue(a.exists() and b.exists() and c.exists())
        self.surface.reply = None
        self.assertEqual(self.drain(), 2)
        self.assertFalse(a.exists() or b.exists())
        self.assertTrue(c.exists())
        self.assertFalse(daemon._uncertain_delivery_path(self.state).exists())
        self.surface.notify.assert_called_once()
        self.surface.enter.assert_called_once()
        self.assertEqual(json.loads((self.state / "browser_status.json").read_text())["state"], "queued")
        confirmed = self.confirmation()
        self.assertTrue(confirmed["receipt_fields_matched"])
        self.assertFalse(confirmed["receipt_fetch_observed"] or confirmed["goal_transition_observed"])

    def test_marker_already_visible_without_reservation_is_a_hold_even_if_it_disappears(self):
        queued = self.enqueue("existing")
        self.surface.contains.return_value = True
        self.uncertain()
        self.surface.contains.return_value = False
        self.uncertain()
        self.assertTrue(queued.exists())
        self.surface.enter.assert_not_called()
        self.surface.notify.assert_called_once()

    def test_submitted_click_and_altered_or_virtualized_turn_never_clear(self):
        self.surface.lost = False
        queued = self.enqueue("bound-turn")
        self.uncertain()
        original = self.surface.messages[-1]
        self.surface.contains.return_value = True
        for changed in (original + " appended", "manual " + original, "", original.split(".")[0]):
            self.surface.messages[-1] = changed
            self.uncertain()
        self.surface.messages[-1] = original
        exact = answer(original, self.surface.receipts, self.surface.url)
        deltas = [
            {"accepted": False}, {"users": 4}, {"count": 6}, {"busy": True}, {"matching_users": 2},
            {"following": 0}, {"following": 2}, {"previous_user_id": "other"}, {"assistant_id": "new-answer"},
            {"user_id": "different-message"}, {"user_id": None}, {"url": self.surface.url + "-wrong"},
            {"controls": ["GPT-6.2 Low"]}, {"controls": ["GPT-6.3 High"]}, {"surfaces": ["Codex"]},
            {"latest": exact["latest"] + "x"}, {"latest": exact["latest"].splitlines()[0]},
        ]
        for delta in deltas:
            with self.subTest(delta=delta):
                self.surface.answers.side_effect = [exact, exact | delta]
                self.uncertain()
                self.assertTrue(queued.exists())
        self.surface.answers.side_effect = [exact, exact]
        self.assertEqual(self.drain(), 1)
        self.surface.enter.assert_called_once()
        self.assertEqual(self.confirmation()["kind"], "bound_receipt_reply")

    def test_changed_binding_cannot_redirect_a_probe_or_relabel_a_receipt(self):
        path = self.enqueue("bound-only")
        self.uncertain()
        self.clock.return_value = 1400
        self.surface.contains.return_value = True
        saved = self.pending()
        journal = daemon._uncertain_delivery_path(self.state)
        for delta in ({"chat_url": self.surface.url + "-other"}, {"control_branch": "other"}):
            with patch.dict(self.surface.record, delta):
                self.uncertain()
        for delta in ({"batch_marker": ""}, {"request_ids": ["../outside"]}, {"dispatch": {}},
                      {"dispatch": saved["dispatch"] | {"prompt_sha256": "0"*64}},
                      {"dispatch": saved["dispatch"] | {"prior_user_turns": 2}},
                      {"request_fingerprints": {"bound-only": "0"*64}}, {"reservation_id": "e"*32},
                      {"first_seen_epoch": 1}):
            daemon.atomic_json(journal, saved | delta)
            self.uncertain()
        daemon.atomic_json(journal, saved)
        self.route.write_text(json.dumps(PIN | {"effort": "Low"}))
        self.uncertain()
        self.route.write_text(json.dumps(PIN))
        daemon.atomic_json(path, terminal("bound-only") | {"state": "failed"})
        self.uncertain()
        self.assertTrue(path.exists())
        self.surface.enter.assert_called_once()
        self.surface.answers.assert_not_called()

    def test_old_prepared_journal_remains_readable_and_neither_probes_nor_replays(self):
        queued = self.enqueue("req-crashed")
        state = {
            "schema_version": 1, "request_ids": ["req-crashed"],
            "batch_marker": "DO_AGAIN_RECEIPTS_READY request_ids=req-crashed",
            "chat_url": self.surface.url, "first_seen_epoch": 1, "state": "preparing",
            "receipt_fingerprints": {"req-crashed": daemon._receipt_fingerprint(terminal("req-crashed"))},
        }
        daemon.atomic_json(daemon._uncertain_delivery_path(self.state), state)
        self.surface.contains.return_value = True
        self.uncertain()
        self.assertEqual(self.pending(), state)
        self.assertTrue(queued.exists())
        self.surface.enter.assert_not_called()
        self.surface.notify.assert_not_called()

    def test_probe_has_its_own_unique_reserved_turn_and_never_replays_the_notification(self):
        queued = self.enqueue("probe-ready")
        self.uncertain()
        self.clock.return_value = 1400
        self.surface.reply = False
        self.uncertain()
        self.assertEqual(len(self.surface.messages), 2)
        original, probe = self.surface.messages
        self.assertIn("READ-ONLY DELIVERY RECONCILIATION", probe)
        self.assertIn("Do not repeat any", probe)
        state = self.pending()
        self.assertNotEqual(state["reservation_id"], state["ack_probe_token"])
        self.assertIn(state["ack_probe_token"], probe)
        self.uncertain()
        exact = answer(probe, self.surface.receipts, self.surface.url, prior=5)
        for delta in ({"busy": True}, {"url": self.surface.url + "-wrong"}, {"controls": ["GPT-6.2 Low"]},
                      {"latest": exact["latest"] + "x"}, {"latest": original}, {"user_id": "other"}):
            self.surface.answers.side_effect = [exact, exact | delta]
            self.uncertain()
            self.assertTrue(queued.exists())
        self.surface.answers.side_effect = [exact, exact]
        self.assertEqual(self.drain(), 1)
        self.assertFalse(queued.exists())
        self.surface.notify.assert_called_once()
        self.assertEqual(self.surface.enter.call_count, 2)
        self.assertEqual(self.surface.answers.call_args.args[1:], (probe, 6))
        confirmation = self.confirmation()
        self.assertEqual(confirmation["kind"], "bound_read_only_probe")
        self.assertEqual(confirmation["reply_sha256"], hashlib.sha256(exact["latest"].encode()).hexdigest())

    def test_ambiguous_probe_gets_one_incident_across_restart(self):
        self.enqueue("probe-timeout")
        self.uncertain()
        self.clock.return_value = 1400
        self.surface.reply = False
        self.uncertain()
        self.uncertain()
        incident = self.state / "incidents/browser-submission-unacknowledged.json"
        before = incident.stat().st_mtime_ns
        self.clock.return_value = 2100
        self.uncertain()
        self.assertEqual(incident.stat().st_mtime_ns, before)
        self.assertEqual(json.loads(incident.read_text())["request_ids"], ["probe-timeout"])
        self.assertEqual(self.surface.enter.call_count, 2)
        self.assertTrue(self.pending()["ack_probe_token"])

    def test_busy_target_or_missing_tab_does_not_authorize_probe(self):
        path = self.enqueue("req-blocked")
        self.uncertain()
        self.clock.return_value = 1400
        self.surface.reply = False
        self.surface.snapshot.side_effect = None
        self.surface.snapshot.return_value = dict(url=self.surface.url, busy=True)
        self.uncertain()
        self.surface.find.return_value = None
        self.uncertain()
        self.surface.enter.assert_called_once()
        self.assertTrue(path.exists())


if __name__ == "__main__":
    unittest.main()
