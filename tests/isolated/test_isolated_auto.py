import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from receipt_fixture import isolated_sender, offline_pass

from do_again.browser.errors import BrowserSubmissionUncertain
from do_again.core.schema import OperatorError, atomic_json
from do_again.service.isolated_auto import run_isolated_auto


class BoundedAutoTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.source = root / "Sonary"
        self.source.mkdir()
        self.state = root / "private-state"
        self.state.mkdir(mode=0o700)
        def git(cwd, *args):
            return subprocess.run(
                ["git", "-C", str(cwd), *args],
                check=True, capture_output=True, text=True, timeout=30
            ).stdout.strip()
        self.git = git
        git(self.source, "init", "-b", "main")
        git(self.source, "config", "user.name", "Fixture")
        git(self.source, "config", "user.email", "fixture@example.invalid")
        git(self.source, "config", "core.autocrlf", "false")
        (self.source / "app.py").write_text("def value():\n    return 1\n")
        git(self.source, "add", "app.py")
        git(self.source, "commit", "-m", "baseline")
        self.original_head = git(self.source, "rev-parse", "HEAD")
        remote = root / "origin.git"
        subprocess.run(
            ["git", "init", "--bare", str(remote)],
            check=True, capture_output=True, timeout=30)
        git(self.source, "remote", "add", "origin", str(remote))
        git(self.source, "push", "origin", "main")
        git(self.source, "checkout", "-b", "isolated-control")
        git(self.source, "push", "origin", "isolated-control")
        git(self.source, "checkout", "main")
        git(self.source, "fetch", "origin", "isolated-control")
        self.control = root / "control"
        git(self.source, "worktree", "add", "--detach",
            str(self.control), "FETCH_HEAD")
        self.chat = "https://chatgpt.com/c/01234567-89ab-4cde-8012-0123456789ab"
        self.target = SimpleNamespace(id="synthetic-tab", url=self.chat)
        self.task = {
            "source_repo": self.source,
            "control_worktree": self.control,
            "state_dir": self.state,
            "branch": "isolated-control",
            "image": "python@sha256:" + "a" * 64,
            "goal": "Increment the validated synthetic value",
            "files": ["app.py"],
            "test_command": ["python", "-m", "unittest", "discover", "-s", "tests"],
            "cycles": 2,
        }

    def sender(self, *, uncertain_second_report=False):
        received_reports = 0
        def answer(target, message, *, before_dispatch, **kwargs):
            nonlocal received_reports
            self.assertIs(target, self.target)
            body = json.loads(message)
            before_dispatch()
            if "goal" in body:
                self.assertEqual(body["goal"], self.task["goal"])
                source = body["files"][0]
                current = int(source["content"].split("return ", 1)[1].strip())
                return {
                    "chat_url": self.chat,
                    "response": json.dumps({
                        "call_id": body["call_id"],
                        "manifest": {
                            "expected_head": body["source_head"],
                            "changes": [{
                                "path": "app.py",
                                "before_sha256": source["before_sha256"],
                                "content": "def value():\n    return " + str(current + 1) + "\n",
                            }],
                            "test_command": self.task["test_command"],
                        },
                    }),
                }
            received_reports += 1
            self.assertEqual(body["receipt_state"], "succeeded")
            self.assertTrue(body["tested_offline"])
            if uncertain_second_report and received_reports == 2:
                raise BrowserSubmissionUncertain("receipt dispatch outcome uncertain")
            return {
                "chat_url": self.chat,
                "response": json.dumps({
                    "request_id": body["request_id"], "receipt_sha256": body["receipt_sha256"], "acknowledged": True,
                }),
            }
        return answer

    def browser(self, sender):
        from contextlib import ExitStack
        stack = ExitStack()
        self.addCleanup(stack.close)
        def lookup(repo):
            self.assertEqual(Path(repo).resolve(), self.source.resolve())
            return {"chat_url": self.chat}
        stack.enter_context(patch(
            "do_again.browser.runtime.project_record", side_effect=lookup))
        stack.enter_context(patch(
            "do_again.browser.runtime.ensure_browser_running",
            return_value={"port": 9224}))
        stack.enter_context(patch(
            "do_again.browser.runtime._find_chatgpt_target",
            return_value=self.target))
        stack.enter_context(patch(
            "do_again.browser.runtime.wait_for_authenticated",
            return_value=(self.target, {})))
        sent = stack.enter_context(patch(
            "do_again.browser.runtime.send_message", side_effect=isolated_sender(sender)))
        tested = stack.enter_context(patch(
            "do_again.service.isolated_cycle._docker_test",
            side_effect=offline_pass))
        return sent, tested

    def test_cycle_change_after_dispatch_reservation_cannot_press_or_start_the_worker(self):
        sent, tested = self.browser(self.sender())
        ledger = self.state / "isolated-auto.json"

        def replace_cycle(path, value):
            atomic_json(path, value)
            if value["state"] == "dispatch_started":
                current = json.loads(ledger.read_text())
                current["completed_cycles"] = False
                atomic_json(ledger, current)

        with patch("do_again.service.isolated_planner.atomic_json", side_effect=replace_cycle):
            with self.assertRaisesRegex(OperatorError, "ledger changed"):
                run_isolated_auto(**self.task)
        self.assertIs(json.loads(ledger.read_text())["completed_cycles"], False)
        intent, = (self.state / "planning-intents").glob("*.json")
        self.assertEqual(json.loads(intent.read_text())["state"], "dispatch_started")
        sent.assert_called_once()
        tested.assert_not_called()

    def test_crash_before_ref_update_recovers_exact_index_without_new_dispatch(self):
        from do_again.service.isolated_sandbox import _git
        sent, tested = self.browser(self.sender())
        task = dict(self.task, cycles=1)

        def stop_before_ref(repo, *args, **kwargs):
            if args[0] == "update-ref":
                raise InterruptedError("crash after preparing the private commit")
            return _git(repo, *args, **kwargs)

        with patch("do_again.service.isolated_sandbox._git", side_effect=stop_before_ref):
            with self.assertRaises(InterruptedError):
                run_isolated_auto(**task)
        progress = next((self.state / "isolated-advances").glob("*.json"))
        prepared = json.loads(progress.read_text())
        self.assertEqual(prepared["state"], "commit_prepared")
        path = self.state / "isolated-source" / "app.py"
        contents = path.read_bytes()
        path.write_bytes(b"unexpected\n")
        with self.assertRaisesRegex(OperatorError, "tree changed"):
            run_isolated_auto(**task)
        self.assertEqual(path.read_bytes(), b"unexpected\n")
        path.write_bytes(contents)
        finished = run_isolated_auto(**task)
        self.assertEqual(finished["sandbox_head"], prepared["sandbox_commit"])
        self.assertTrue(json.loads(progress.read_text())["recovered_before_ref_update"])
        self.assertEqual(sent.call_count, 2)
        tested.assert_called_once()

    def test_unproven_existing_progress_cannot_claim_completion_or_retry(self):
        sent, tested = self.browser(self.sender())
        task = dict(self.task, cycles=1)
        run_isolated_auto(**task)
        path = self.state / "isolated-auto.json"
        ledger = json.loads(path.read_text())
        for mutation in ({"completed_cycles": True}, {"state": "model_declared_complete"},
                         {"requests": ["isolated-" + "f" * 24]}, {"identity": dict(ledger["identity"], cycles=True)}):
            path.write_text(json.dumps(dict(ledger, **mutation)))
            with self.subTest(mutation=mutation), self.assertRaises(OperatorError):
                run_isolated_auto(**task)
        path.write_text(json.dumps(ledger))
        with self.assertRaisesRegex(OperatorError, "configuration"):
            run_isolated_auto(**dict(task, control_worktree=self.state / "unrelated"))
        ack = next((self.state / "receipt-reports").glob("*.json"))
        ack.write_text(json.dumps(dict(json.loads(ack.read_text()), dispatch={})))
        with self.assertRaisesRegex(OperatorError, "attest"):
            run_isolated_auto(**task)
        self.assertEqual(sent.call_count, 2)
        tested.assert_called_once()

    def test_interrupted_advance_recovers_the_exact_commit_then_continues(self):
        from do_again.core.schema import atomic_json
        sent, tested = self.browser(self.sender())

        def lose_completed(path, data):
            if data.get("state") == "completed":
                raise InterruptedError("committed before local journal")
            atomic_json(path, data)

        with patch("do_again.service.isolated_sandbox.atomic_json", side_effect=lose_completed):
            with self.assertRaises(InterruptedError):
                run_isolated_auto(**self.task)
        workspace = self.state / "isolated-source"
        committed = self.git(workspace, "rev-parse", "HEAD")
        self.assertEqual(sent.call_count, 2)
        tested.assert_called_once()
        result = run_isolated_auto(**self.task)
        self.assertEqual(result["state"], "completed_bounded_cycles")
        self.assertEqual(result["commits"][0], committed)
        self.assertEqual(self.git(workspace, "rev-parse", "HEAD^"), committed)
        self.assertEqual(self.git(self.source, "rev-parse", "HEAD"), self.original_head)
        self.assertEqual(tested.call_count, 2)
        self.assertEqual(sent.call_count, 4)

    def test_two_consecutive_cycles_advance_only_private_source_and_resume_idempotently(self):
        sent, tested = self.browser(self.sender())
        result = run_isolated_auto(**self.task)
        self.assertEqual(result["state"], "completed_bounded_cycles")
        self.assertEqual(result["completed_cycles"], 2)
        self.assertEqual(len(result["commits"]), 2)
        original, first_feedback, next_prompt, _ = (json.loads(item.args[1]) for item in sent.call_args_list)
        self.assertNotIn("verified_predecessor", original)
        prior = next_prompt["verified_predecessor"]
        self.assertEqual(prior["request_id"], first_feedback["request_id"])
        self.assertEqual(prior["receipt_sha256"], first_feedback["receipt_sha256"])
        self.assertEqual(prior["applied_head"], result["commits"][0])
        self.assertEqual(prior["test_report"]["passed"], 1)
        self.assertEqual(prior["scope"], "offline_patch_only")
        self.assertNotIn("content", json.dumps(prior))
        self.assertEqual(sent.call_count, 4)
        self.assertEqual(tested.call_count, 2)
        self.assertEqual(
            (self.state / "isolated-source" / "app.py").read_text(),
            "def value():\n    return 3\n")
        self.assertEqual(
            (self.source / "app.py").read_text(),
            "def value():\n    return 1\n")
        self.assertEqual(self.git(self.source, "rev-parse", "HEAD"), self.original_head)
        ledger = json.loads((self.state / "isolated-auto.json").read_text())
        self.assertEqual(ledger["state"], "completed")
        self.assertEqual(ledger["completed_cycles"], 2)
        repeat = run_isolated_auto(**self.task)
        self.assertEqual(repeat["completed_cycles"], 2)
        self.assertEqual(sent.call_count, 4)
        self.assertEqual(tested.call_count, 2)

    def test_uncertain_second_receipt_blocks_resume_without_any_new_send(self):
        sent, tested = self.browser(self.sender(uncertain_second_report=True))
        with self.assertRaises(BrowserSubmissionUncertain):
            run_isolated_auto(**self.task)
        self.assertEqual(sent.call_count, 4)
        self.assertEqual(tested.call_count, 2)
        self.assertEqual(
            (self.state / "isolated-source" / "app.py").read_text(),
            "def value():\n    return 2\n")
        with self.assertRaisesRegex(OperatorError, "previous receipt delivery outcome is uncertain"):
            run_isolated_auto(**self.task)
        self.assertEqual(sent.call_count, 4)
        self.assertEqual(tested.call_count, 2)
        self.assertEqual(
            (self.source / "app.py").read_text(),
            "def value():\n    return 1\n")

    def test_goal_complete_stops_without_unnecessary_second_patch(self):
        ordinary = self.sender()
        def complete_after_first_change(target, message, *, before_dispatch, **kwargs):
            body = json.loads(message)
            if "goal" in body and "return 2" in body["files"][0]["content"]:
                before_dispatch()
                return {
                    "chat_url": self.chat,
                    "response": json.dumps({
                        "call_id": body["call_id"],
                        "status": "goal_complete",
                    }),
                }
            return ordinary(target, message, before_dispatch=before_dispatch, **kwargs)

        sent, tested = self.browser(complete_after_first_change)
        result = run_isolated_auto(**self.task)
        self.assertEqual(result["state"], "model_declared_complete")
        self.assertEqual(result["completed_cycles"], 1)
        self.assertEqual(sent.call_count, 3)
        tested.assert_called_once()
        self.assertEqual(
            (self.state / "isolated-source" / "app.py").read_text(),
            "def value():\n    return 2\n")
        self.assertEqual(
            (self.source / "app.py").read_text(),
            "def value():\n    return 1\n")
        ledger = json.loads((self.state / "isolated-auto.json").read_text())
        self.assertEqual(ledger["state"], "model_declared_complete")
        repeat = run_isolated_auto(**self.task)
        self.assertEqual(repeat["state"], "model_declared_complete")
        terminal = self.state / "planning-intents" / (repeat["request_id"] + ".json")
        terminal.write_text(json.dumps(dict(json.loads(terminal.read_text()), response_sha256="c"*64)))
        with self.assertRaisesRegex(OperatorError, "unverified"):
            run_isolated_auto(**self.task)
        self.assertEqual(sent.call_count, 3)
        tested.assert_called_once()

    def test_invalid_cycle_budget_rejected_before_source_changes(self):
        for count in (0, 11, True):
            with self.subTest(cycles=count):
                with self.assertRaisesRegex(OperatorError, "1 to 10"):
                    run_isolated_auto(**dict(self.task, cycles=count))
        self.assertFalse((self.state / "isolated-source").exists())


if __name__ == "__main__":
    unittest.main()
