import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from receipt_fixture import isolated_sender, offline_pass

from do_again.browser import runtime
from do_again.browser.errors import BrowserSubmissionUncertain
from do_again.core.schema import OperatorError
from do_again.service import isolated_flow
from do_again.service.isolated_flow import run_isolated_once


class IsolatedFullCycleTests(unittest.TestCase):
    def fixture(self, name):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        repo = root / name
        repo.mkdir()
        def git(*args):
            return subprocess.run(
                ["git", "-C", str(repo), *args],
                check=True, capture_output=True, text=True, timeout=30
            ).stdout.strip()
        git("init", "-b", "main")
        git("config", "user.name", "Fixture")
        git("config", "user.email", "fixture@example.invalid")
        git("config", "core.autocrlf", "false")
        (repo / "app.py").write_text("def value():\n    return 1\n")
        git("add", "app.py")
        git("commit", "-m", "baseline")
        head = git("rev-parse", "HEAD")
        old = hashlib.sha256((repo / "app.py").read_bytes()).hexdigest()
        remote = root / "origin.git"
        subprocess.run(["git", "init", "--bare", str(remote)], check=True,
                       capture_output=True, timeout=30)
        git("remote", "add", "origin", str(remote))
        git("push", "origin", "main")
        git("checkout", "-b", "isolated-control")
        git("push", "origin", "isolated-control")
        git("checkout", "main")
        git("fetch", "origin", "isolated-control")
        control = root / "control"
        git("worktree", "add", "--detach", str(control), "FETCH_HEAD")
        state = root / "state"
        state.mkdir(mode=0o700)
        chat = "https://chatgpt.com/c/01234567-89ab-4cde-8012-0123456789ab"
        task = {
            "repo": repo, "control_worktree": control,
            "state_dir": state, "branch": "isolated-control",
            "image": "python@sha256:" + "a" * 64,
            "goal": "Update " + name + " synthetic fixture",
            "files": ["app.py"],
            "test_command": ["python", "-m", "unittest", "discover", "-s", "tests"],
        }
        return task, git, head, old, chat

    def browser(self, chat, callback):
        from contextlib import ExitStack
        stack = ExitStack()
        self.addCleanup(stack.close)
        target = SimpleNamespace(id="synthetic-tab", url=chat)
        stack.enter_context(patch(
            "do_again.browser.runtime.project_record",
            return_value={"chat_url": chat}))
        stack.enter_context(patch(
            "do_again.browser.runtime.ensure_browser_running",
            return_value={"port": 9224}))
        stack.enter_context(patch(
            "do_again.browser.runtime._find_chatgpt_target",
            return_value=target))
        stack.enter_context(patch(
            "do_again.browser.runtime.wait_for_authenticated",
            return_value=(target, {})))
        sent = stack.enter_context(patch(
            "do_again.browser.runtime.send_message", side_effect=isolated_sender(callback)))
        tested = stack.enter_context(patch(
            "do_again.service.isolated_cycle._docker_test", side_effect=offline_pass))
        return sent, tested

    def reply(self, task, head, before_sha, chat, *, failure=None):
        def answer(target, message, *, before_dispatch, **kwargs):
            body = json.loads(message)
            before_dispatch()
            if "goal" in body:
                if failure == "plan":
                    raise BrowserSubmissionUncertain("planning send uncertain")
                return {
                    "chat_url": chat,
                    "response": json.dumps({
                        "call_id": body["call_id"],
                        "manifest": {
                            "expected_head": head,
                            "changes": [{
                                "path": "app.py",
                                "before_sha256": before_sha,
                                "content": "def value():\n    return 2\n",
                            }],
                            "test_command": task["test_command"],
                        },
                    }),
                }
            if failure == "report":
                raise BrowserSubmissionUncertain("report send uncertain")
            self.assertEqual(body["receipt_state"], "succeeded")
            self.assertTrue(body["tested_offline"])
            return {
                "chat_url": chat,
                "response": json.dumps({
                    "request_id": body["request_id"],
                    "receipt_sha256": body["receipt_sha256"], "acknowledged": True,
                }),
            }
        return answer

    def test_remote_receipt_replacement_before_reporting_blocks_the_initial_attempt_and_restart(self):
        task, git, head, before, chat = self.fixture("ReceiptRace")
        sent, tested = self.browser(chat, self.reply(task, head, before, chat))
        checked = isolated_flow._load_verified_receipt
        publisher = task["state_dir"].parent / "publisher"

        def replace_control_receipt(agent, rid, *, refresh=True):
            receipt = checked(agent, rid, refresh=refresh)
            if not refresh and not publisher.exists():
                self.assertEqual(receipt["state"], "succeeded")
                local = git("-C", str(agent.control_worktree), "rev-parse", "HEAD")
                git("worktree", "add", "--detach", str(publisher), local)
                path = publisher / agent.receipt_relative(rid)
                path.write_text(json.dumps(dict(receipt, state="failed", result=None)))
                git("-C", str(publisher), "commit", "-qam", "contradict the first result")
                git("-C", str(publisher), "push", "origin", "HEAD:refs/heads/" + task["branch"])
            return receipt

        with patch.object(isolated_flow, "_load_verified_receipt", side_effect=replace_control_receipt):
            with self.assertRaisesRegex(OperatorError, "local execution ledger"):
                run_isolated_once(**task)
        with self.assertRaisesRegex(OperatorError, "local execution ledger"):
            run_isolated_once(**task)
        self.assertFalse((task["state_dir"] / "receipt-reports").exists())
        sent.assert_called_once()
        tested.assert_called_once()

    def test_report_lock_rechecks_the_original_plan_and_typed_worker_policy(self):
        checked = isolated_flow._load_verified_receipt
        for mutate in ("plan", "policy"):
            with self.subTest(mutate=mutate):
                task, _, head, before, chat = self.fixture("DispatchDrift")
                sent, tested = self.browser(chat, self.reply(task, head, before, chat))

                def drift(agent, rid, *, refresh=True):
                    receipt = checked(agent, rid, refresh=refresh)
                    if not refresh:
                        if mutate == "policy":
                            path, change = agent.policy_path, {"schema_version": True}
                        else:
                            path = agent.state_dir / "planning-intents" / (rid + ".json")
                            change = {"task_sha256": "f" * 64}
                        path.write_text(json.dumps(json.loads(path.read_bytes()) | change))
                    return receipt

                with patch.object(isolated_flow, "_load_verified_receipt", side_effect=drift):
                    with self.assertRaisesRegex(OperatorError, "verified plan or receipt changed|policy differs"):
                        run_isolated_once(**task)
                sent.assert_called_once()
                tested.assert_called_once()

    def test_busy_before_receipt_gesture_reuses_execution_and_cannot_skip_to_new_goal(self):
        from do_again.browser.errors import BrowserError
        task, _, head, before, chat = self.fixture("Busy")
        respond = self.reply(task, head, before, chat)
        accepted = []

        def refuse_once(target, message, **kwargs):
            if "receipt_state" in json.loads(message) and sent.call_count == 2:
                raise BrowserError("composer busy before dispatch")
            accepted.append(json.loads(message))
            return respond(target, message, **kwargs)

        sent, tested = self.browser(chat, refuse_once)
        with self.assertRaises(BrowserError):
            run_isolated_once(**task)
        tested.assert_called_once()
        with self.assertRaises(OperatorError):
            run_isolated_once(**dict(task, goal="Another goal"))
        self.assertEqual(sent.call_count, 2)
        result = run_isolated_once(**task)
        self.assertTrue(result["planning_reused"])
        self.assertTrue(result["chatgpt_acknowledged"])
        with patch("do_again.core.agent.Agent.run", side_effect=AssertionError("repeated worker")):
            self.assertEqual(run_isolated_once(**task)["state"], "completed")
        self.assertEqual([x.get("receipt_state") for x in accepted], [None, "succeeded"])
        self.assertEqual(sent.call_count, 3)
        tested.assert_called_once()

    def test_confirm_remote_publication_after_crash_without_replanning(self):
        from do_again.core.schema import atomic_json
        task, git, head, before, chat = self.fixture("Restart")
        sent, tested = self.browser(chat, self.reply(task, head, before, chat))

        def die_after_push(path, data):
            if data.get("state") == "published":
                raise InterruptedError("lost local publication update")
            atomic_json(path, data)

        with patch("do_again.service.isolated_planner.atomic_json", side_effect=die_after_push):
            with self.assertRaises(InterruptedError):
                run_isolated_once(**task)
        sent.assert_called_once()
        tested.assert_not_called()
        with self.assertRaises(OperatorError):
            run_isolated_once(**dict(task, image="python@sha256:" + "b" * 64))
        result = run_isolated_once(**task)
        self.assertTrue(result["planning_reused"])
        self.assertTrue(result["chatgpt_acknowledged"])
        tested.assert_called_once()
        self.assertEqual(sent.call_count, 2)
        journal = task["state_dir"] / "planning-intents" / (result["request_id"] + ".json")
        self.assertEqual(len(json.loads(journal.read_text())["recovered_publication_head"]), 40)

    def test_failed_push_cannot_turn_into_a_second_send_or_automatic_publish(self):
        task, git, head, before, chat = self.fixture("NoPush")
        sent, tested = self.browser(chat, self.reply(task, head, before, chat))
        with patch("do_again.core.agent.Agent.publish_json", side_effect=InterruptedError("lost publication")):
            with self.assertRaises(InterruptedError):
                run_isolated_once(**task)
        with self.assertRaises(OperatorError):
            run_isolated_once(**task)
        sent.assert_called_once()
        tested.assert_not_called()
        git("fetch", "origin", "isolated-control")
        self.assertEqual(git("rev-parse", "FETCH_HEAD"), head)

    def test_completed_flow_requires_receipt_and_planning_destination_match(self):
        task, _, head, before, chat = self.fixture("Bind")
        sent, tested = self.browser(chat, self.reply(task, head, before, chat))
        result = run_isolated_once(**task)
        journal = task["state_dir"] / "receipt-reports" / (result["request_id"] + ".json")
        actual = json.loads(journal.read_text())
        for field, value in (("receipt_sha256", "0"*64), ("conversation_id", "different"),
                             ("request_fingerprint", "1"*64), ("execution_context_sha256", "2"*64),
                             ("required_chat_route", {"surface": "Work"}), ("response_sha256", "a" * 64),
                             ("dispatch", {}), ("dispatch", dict(actual["dispatch"], accepted_user_turns=7)),
                             ("dispatch", dict(actual["dispatch"], prompt_sha256="e" * 64)),
                             ("dispatched_at_utc", "wrong"), ("dispatched_at_utc", None)):
            journal.write_text(json.dumps({**actual, field: value}))
            with self.assertRaisesRegex(OperatorError, "uncertain"):
                run_isolated_once(**task)
        # The same inconsistent journal must not permit a new goal to skip recovery.
        with self.assertRaisesRegex(OperatorError, "unacknowledged"):
            run_isolated_once(**dict(task, goal="another task"))
        tested.assert_called_once()
        self.assertEqual(sent.call_count, 2)

    def test_single_plan_never_executes_another_queued_request(self):
        from do_again.core.agent import Agent
        task, _, head, before, chat = self.fixture("Scoped")
        sent, tested = self.browser(chat, self.reply(task, head, before, chat))
        publish = Agent.publish_json
        other = "isolated-" + "b"*24

        def append_unrelated(agent, path, value, message):
            publish(agent, path, value, message)
            if path.parent.name == "requests":
                publish(agent, path.with_name(other + ".json"), dict(value, request_id=other), "other")

        with patch.object(Agent, "publish_json", append_unrelated):
            self.assertEqual(run_isolated_once(**task)["state"], "completed")
        tested.assert_called_once()
        self.assertEqual(sent.call_count, 2)
        receipts = task["control_worktree"] / "automation/do_again/receipts"
        self.assertFalse((receipts / (other + ".json")).exists())

    def test_two_project_fixtures_complete_independent_cycles(self):
        for name in ("Sonary", "jobpipe"):
            with self.subTest(project=name):
                task, git, head, before, chat = self.fixture(name)
                sent, tested = self.browser(
                    chat, self.reply(task, head, before, chat))
                result = run_isolated_once(**task)
                self.assertEqual(result["state"], "completed")
                self.assertTrue(result["chatgpt_acknowledged"])
                self.assertFalse(result["planning_reused"])
                self.assertFalse(result["production_deployed"])
                self.assertFalse(result["automatic_merge"])
                self.assertEqual(git("rev-parse", "HEAD"), head)
                self.assertEqual(
                    (task["repo"] / "app.py").read_text(),
                    "def value():\n    return 1\n")
                receipt_path = (
                    "automation/do_again/receipts/" + result["request_id"] + ".json")
                git("fetch", "origin", "isolated-control")
                receipt = json.loads(git("show", "FETCH_HEAD:" + receipt_path))
                self.assertEqual(receipt["state"], "succeeded")
                self.assertEqual(
                    receipt["result"]["result"]["isolated_patch"]["state"],
                    "verified_isolated_patch")
                self.assertEqual(sent.call_count, 2)
                tested.assert_called_once()
                resumed = run_isolated_once(**task)
                self.assertEqual(resumed["state"], "completed")
                self.assertTrue(resumed["planning_reused"])
                self.assertEqual(sent.call_count, 2)
                tested.assert_called_once()

    def test_uncertain_plan_cannot_restart(self):
        task, git, head, before, chat = self.fixture("Sonary")
        sent, tested = self.browser(
            chat, self.reply(task, head, before, chat, failure="plan"))
        with self.assertRaises(BrowserSubmissionUncertain):
            run_isolated_once(**task)
        with self.assertRaisesRegex(OperatorError, "incomplete or uncertain"):
            run_isolated_once(**task)
        sent.assert_called_once()
        tested.assert_not_called()

    def test_uncertain_receipt_cannot_resend(self):
        task, git, head, before, chat = self.fixture("jobpipe")
        sent, tested = self.browser(
            chat, self.reply(task, head, before, chat, failure="report"))
        with self.assertRaises(BrowserSubmissionUncertain):
            run_isolated_once(**task)
        with self.assertRaisesRegex(OperatorError, "receipt delivery outcome is uncertain"):
            run_isolated_once(**task)
        self.assertEqual(sent.call_count, 2)
        tested.assert_called_once()


if __name__ == "__main__":
    unittest.main()
