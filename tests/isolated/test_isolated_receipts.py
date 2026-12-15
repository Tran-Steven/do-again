import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from do_again.browser import runtime
from do_again.browser.errors import BrowserSubmissionUncertain
from receipt_fixture import isolated_sender, offline_pass, planning_turn
from do_again.core.schema import OperatorError, atomic_json, request_fingerprint
from do_again.service.isolated_planner import _execution_context
from do_again.service.isolated_flow import report_isolated_receipt


class ReceiptDeliveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "Sonary"
        self.repo.mkdir()
        self.control = self.root / "control"
        self.control.mkdir()
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.requests = self.control / "automation" / "do_again" / "requests"
        self.requests.mkdir(parents=True)
        self.rid = "isolated-" + "a" * 24
        self.head = "b" * 40
        self.chat = "https://chatgpt.com/c/01234567-89ab-4cde-8012-0123456789ab"
        self.target = SimpleNamespace(id="synthetic-tab", url=self.chat)
        self.patch_bytes = b"synthetic validated patch"
        patchdir = self.state / "isolated-patches"
        patchdir.mkdir()
        patch_name = hashlib.sha256(self.patch_bytes).hexdigest()[:24] + ".patch"
        (patchdir / patch_name).write_bytes(self.patch_bytes)
        command = ["python", "-m", "unittest", "discover"]
        self.request = {
            "schema_version": 1,
            "request_id": self.rid,
            "operation": "isolated_patch",
            "args": {"manifest": {"expected_head": self.head, "test_command": command,
                                  "changes": [{"path": "app.py", "before_sha256": "9" * 64, "content": "x = 2"}]}},
            "expected": {},
            "limits": {"timeout_seconds": 300},
        }
        (self.requests / (self.rid + ".json")).write_text(json.dumps(self.request))
        self.receipt = {
            "request_id": self.rid,
            "request_fingerprint": request_fingerprint(self.request),
            "operation": "isolated_patch",
            "state": "succeeded",
            "result": {
                "operation": "isolated_patch", "request_fingerprint": request_fingerprint(self.request),
                "result": {
                    "returncode": 0,
                    "isolated_patch": {
                        "state": "verified_isolated_patch",
                        "manifest_sha256": request_fingerprint(self.request["args"]["manifest"]),
                        "source_head": self.head,
                        "patch_file": patch_name, "test_report": offline_pass(None, None, command), "image_sha256": "d" * 64,
                        "patch_sha256": hashlib.sha256(self.patch_bytes).hexdigest(),
                        "files": ["app.py"],
                        "tested_offline": True,
                        "automatic_merge": False,
                        "production_deployed": False,
                    },
                },
            },
        }
        (patchdir / patch_name).with_suffix(".receipt.json").write_text(
            json.dumps(self.receipt["result"]["result"]["isolated_patch"]))
        intents = self.state / "planning-intents"
        intents.mkdir()
        (intents / (self.rid + ".json")).write_text(json.dumps({
            **planning_turn(self.chat), "state": "published", "published_at_utc": "2026-01-01T00:00:02Z",
            "execution_context_sha256": _execution_context(
                self.control, "isolated-control", "python@sha256:" + "d" * 64, self.repo),
            "request_fingerprint": request_fingerprint(self.request),
            "request_id": self.rid,
            "conversation_id": runtime._chat_id(self.chat),
            "source_head": self.head,
        }))
        self.agent = Mock()
        self.agent._isolated_record.side_effect = lambda path: json.loads(path.read_text())
        self.agent.executor.image = "python@sha256:" + "d" * 64
        self.agent.state_dir = self.state
        self.agent.requests_dir = self.requests
        self.agent.receipt_payload.return_value = self.receipt
        self.task = {
            "repo": self.repo,
            "control_worktree": self.control,
            "state_dir": self.state,
            "branch": "isolated-control",
            "image": "python@sha256:" + "d" * 64,
            "request_id": self.rid,
        }

    def mocks(self, sender):
        from contextlib import ExitStack
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch(
            "do_again.service.isolated_flow.create_isolated_worker",
            return_value=self.agent))
        stack.enter_context(patch(
            "do_again.browser.runtime.project_record",
            return_value={"chat_url": self.chat}))
        stack.enter_context(patch(
            "do_again.browser.runtime.ensure_browser_running",
            return_value={"port": 9224}))
        tab = stack.enter_context(patch(
            "do_again.browser.runtime.cdp.create_target", return_value=self.target))
        stack.enter_context(patch(
            "do_again.browser.runtime._find_chatgpt_target",
            side_effect=lambda *args: self.target if tab.called else None))
        stack.enter_context(patch(
            "do_again.browser.runtime.wait_for_authenticated",
            return_value=(self.target, {})))
        send = stack.enter_context(patch(
            "do_again.browser.runtime.send_message", side_effect=isolated_sender(sender)))
        return send, tab

    def test_sends_exact_success_receipt_once_and_saves_ack(self):
        def answer(target, message, *, before_dispatch, **kwargs):
            self.assertIs(target, self.target)
            payload = json.loads(message)
            self.assertEqual(payload["request_id"], self.rid)
            self.assertEqual(payload["patch_sha256"], self.receipt[
                "result"]["result"]["isolated_patch"]["patch_sha256"])
            self.assertTrue(payload["tested_offline"])
            self.assertEqual(payload["test_report"]["passed"], 1)
            self.assertFalse(payload["automatic_merge"])
            before_dispatch()
            return {
                "chat_url": self.chat,
                "response": json.dumps({
                    "request_id": self.rid, "receipt_sha256": payload["receipt_sha256"], "acknowledged": True,
                }),
            }
        send, tab = self.mocks(answer)
        result = report_isolated_receipt(**self.task)
        self.assertEqual(result["state"], "acknowledged")
        self.assertEqual(result["receipt_state"], "succeeded")
        journal = json.loads((self.state / "receipt-reports" /
                              (self.rid + ".json")).read_text())
        self.assertEqual(journal["state"], "acknowledged")
        self.assertEqual(len(journal["receipt_sha256"]), 64)
        tab.assert_called_once_with(9224, self.chat, background=True)
        with self.assertRaisesRegex(OperatorError, "already delivered"):
            report_isolated_receipt(**self.task)
        send.assert_called_once()

    def test_waits_for_receipt_without_opening_browser(self):
        self.agent.receipt_payload.return_value = None
        send, _ = self.mocks(Mock())
        result = report_isolated_receipt(**self.task)
        self.assertEqual(result["state"], "awaiting_receipt")
        self.assertFalse((self.state / "receipt-reports").exists())
        send.assert_not_called()

    def test_tampered_receipt_is_rejected_before_model_send(self):
        self.receipt["request_fingerprint"] = "f" * 64
        send, _ = self.mocks(Mock())
        with self.assertRaisesRegex(OperatorError, "does not match"):
            report_isolated_receipt(**self.task)
        send.assert_not_called()

    def test_missing_verified_patch_is_rejected(self):
        self.receipt["result"]["result"]["isolated_patch"]["patch_sha256"] = "0" * 64
        send, _ = self.mocks(Mock())
        with self.assertRaisesRegex(OperatorError, "digest mismatch"):
            report_isolated_receipt(**self.task)
        send.assert_not_called()

    def test_changed_receipt_after_reservation_stops_before_press_without_refetch(self):
        def changed(path, value):
            atomic_json(path, value)
            if value["state"] == "dispatch_started":
                self.receipt["extra"] = "changed after reservation"

        def send(target, message, *, before_dispatch, **kwargs):
            before_dispatch()
            self.fail("stale receipt was authorized")

        sender, _ = self.mocks(send)
        with patch("do_again.service.isolated_planner.atomic_json", side_effect=changed):
            with self.assertRaisesRegex(OperatorError, "receipt or planning evidence changed"):
                report_isolated_receipt(**self.task)
        self.agent.sync.assert_called_once()
        with self.assertRaises(OperatorError):
            report_isolated_receipt(**self.task)
        sender.assert_called_once()

    def test_completion_requires_the_unchanged_receipt_and_saved_acknowledgment(self):
        def answer(target, message, *, before_dispatch, **kwargs):
            before_dispatch()
            ack = dict(request_id=self.rid, receipt_sha256=json.loads(message)["receipt_sha256"], acknowledged=True)
            return {"chat_url": self.chat, "response": json.dumps(ack)}

        def replace(path, journal):
            atomic_json(path, dict(journal, receipt_sha256="f" * 64))

        send, _ = self.mocks(answer)
        with patch("do_again.service.isolated_flow.atomic_json", side_effect=replace):
            with self.assertRaisesRegex(OperatorError, "acknowledgment binding is uncertain"):
                report_isolated_receipt(**self.task)
        with self.assertRaises(OperatorError):
            report_isolated_receipt(**self.task)
        send.assert_called_once()

    def test_confirmed_pre_dispatch_limit_and_unchanged_receipt_required(self):
        from do_again.browser.errors import BrowserError
        send, _ = self.mocks(BrowserError("not ready"))
        with self.assertRaises(BrowserError):
            report_isolated_receipt(**self.task)
        self.receipt["extra"] = "different"
        with self.assertRaisesRegex(OperatorError, "changed"):
            report_isolated_receipt(**self.task)
        send.assert_called_once()
        del self.receipt["extra"]
        for _ in range(2):
            with self.assertRaises(BrowserError):
                report_isolated_receipt(**self.task)
        with self.assertRaisesRegex(OperatorError, "exhausted"):
            report_isolated_receipt(**self.task)
        self.assertEqual(send.call_count, 3)

    def test_legacy_plan_or_changed_execution_context_cannot_send(self):
        send, tab = self.mocks(Mock())
        with self.assertRaisesRegex(OperatorError, "execution binding"):
            report_isolated_receipt(**dict(self.task, image="python@sha256:" + "e" * 64))
        intent = self.state / "planning-intents" / (self.rid + ".json")
        planned = json.loads(intent.read_text())
        del planned["request_fingerprint"]
        intent.write_text(json.dumps(planned))
        with self.assertRaisesRegex(OperatorError, "execution binding"):
            report_isolated_receipt(**self.task)
        send.assert_not_called()
        tab.assert_not_called()

    def test_missing_hook_uncertainty_stays_blocked(self):
        send, _ = self.mocks(BrowserSubmissionUncertain("lost browser"))
        with self.assertRaises(BrowserSubmissionUncertain):
            report_isolated_receipt(**self.task)
        with self.assertRaisesRegex(OperatorError, "uncertain"):
            report_isolated_receipt(**self.task)
        send.assert_called_once()

    def test_uncertain_send_cannot_be_replayed(self):
        def uncertain(target, message, *, before_dispatch, **kwargs):
            before_dispatch()
            raise BrowserSubmissionUncertain("unknown delivery")
        send, _ = self.mocks(uncertain)
        with self.assertRaises(BrowserSubmissionUncertain):
            report_isolated_receipt(**self.task)
        journal = json.loads((self.state / "receipt-reports" /
                              (self.rid + ".json")).read_text())
        self.assertEqual(journal["state"], "dispatch_started")
        with self.assertRaisesRegex(OperatorError, "uncertain"):
            report_isolated_receipt(**self.task)
        send.assert_called_once()

    def test_changed_chat_binding_is_rejected(self):
        self.chat = "https://chatgpt.com/c/aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        send, _ = self.mocks(Mock())
        with self.assertRaisesRegex(OperatorError, "conversation changed"):
            report_isolated_receipt(**self.task)
        send.assert_not_called()

    def test_success_requires_local_image_file_and_positive_report_evidence(self):
        send, tab = self.mocks(Mock())
        result = self.receipt["result"]["result"]["isolated_patch"]
        report = result["test_report"]
        for key, value in (("test_report", dict(report, passed=0)), ("test_report", dict(report, passed=True)),
                           ("test_report", dict(report, passed=4)), ("test_report", dict(report, extra="raw")),
                           ("test_report", dict(report, suite="bun")), ("image_sha256", "a"*64),
                           ("files", ["private.md"])):
            with self.subTest(key=key, value=value), patch.dict(result, {key: value}):
                with self.assertRaises(OperatorError):
                    report_isolated_receipt(**self.task)
        send.assert_not_called()
        tab.assert_not_called()

    def test_a_different_replacement_cannot_borrow_the_same_files_local_result(self):
        from do_again.service.isolated_worker import _load_verified_receipt
        self.request["args"]["manifest"]["changes"][0]["content"] = "x = 3"
        (self.requests / (self.rid + ".json")).write_text(json.dumps(self.request))
        fingerprint = request_fingerprint(self.request)
        self.receipt["request_fingerprint"] = fingerprint
        self.receipt["result"]["request_fingerprint"] = fingerprint
        with self.assertRaisesRegex(OperatorError, "attestation"):
            _load_verified_receipt(self.agent, self.rid)

    def test_ambiguous_receipt_ack_cannot_clear_reserved_turn(self):
        def ambiguous(target, message, *, before_dispatch, **kwargs):
            before_dispatch()
            prompt = json.loads(message)
            ack = json.dumps({"request_id": self.rid, "receipt_sha256": prompt["receipt_sha256"]})
            return {"chat_url": self.chat, "response": ack[:-1] + ',"acknowledged":false,"acknowledged":true}'}

        send, _ = self.mocks(ambiguous)
        with self.assertRaisesRegex(OperatorError, "JSON"):
            report_isolated_receipt(**self.task)
        with self.assertRaisesRegex(OperatorError, "uncertain"):
            report_isolated_receipt(**self.task)
        send.assert_called_once()

    def test_non_success_receipt_is_reported_as_failure(self):
        self.receipt["state"] = "blocked"
        self.receipt["error"] = "source changed"
        def answer(target, message, *, before_dispatch, **kwargs):
            payload = json.loads(message)
            self.assertEqual(payload["receipt_state"], "blocked")
            self.assertFalse(payload["tested_offline"])
            self.assertNotIn(self.receipt["error"], message)
            self.assertNotIn("error", payload)
            before_dispatch()
            return {
                "chat_url": self.chat,
                "response": json.dumps({
                    "request_id": self.rid, "receipt_sha256": payload["receipt_sha256"], "acknowledged": True,
                }),
            }
        self.mocks(answer)
        result = report_isolated_receipt(**self.task)
        self.assertEqual(result["receipt_state"], "blocked")
        self.assertEqual(result["state"], "acknowledged")


if __name__ == "__main__":
    unittest.main()
