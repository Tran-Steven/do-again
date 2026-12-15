from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from do_again import cli
from do_again.commands import control as commands
from do_again.browser import runtime as browser
from do_again.browser.errors import BrowserError, BrowserSubmissionUncertain
from do_again.cli import (
    list_projects,
    main,
    cancel_request,
    doctor,
    request_history,
    retry_request,
    setup_project,
    show_logs,
    trace_request,
    verify_project,
)
from do_again.core.schema import OperatorError, atomic_json, request_fingerprint
from do_again.service.runtime import runtime_layout


def git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        text=True,
        capture_output=True,
    )


class CliOnboardingTests(unittest.TestCase):
    def make_repo(self, root: Path) -> Path:
        bare = root / "origin.git"
        subprocess.run(
            ["git", "init", "--bare", str(bare)],
            check=True,
            text=True,
            capture_output=True,
        )
        repo = root / "repo with spaces"
        repo.mkdir()
        git(repo, "init", "-b", "main")
        git(repo, "config", "user.name", "Test")
        git(repo, "config", "user.email", "test@example.invalid")
        (repo / "README.md").write_text("# test\n", encoding="utf-8")
        git(repo, "add", "README.md")
        git(repo, "commit", "-m", "initial")
        git(repo, "remote", "add", "origin", str(bare))
        git(repo, "push", "-u", "origin", "main")
        return repo

    def test_full_setup_rejects_unavailable_executor_without_mutations(self) -> None:
        from do_again.core.schema import OperatorError
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.make_repo(Path(tmp))
            errors = io.StringIO()
            output = io.StringIO()
            with patch("do_again.supervisor.admission.reject_legacy_runtime",
                       side_effect=OperatorError("legacy execution disabled")) as admission, \
                 patch("do_again.cli.setup_browser") as browser, \
                 patch("do_again.service.runtime.install_service") as install, \
                 redirect_stderr(errors), redirect_stdout(output):
                result = setup_project(str(repo), install_background=True, browser=True)
            self.assertEqual(result, 1)
            admission.assert_called_once_with(repo.resolve())
            browser.assert_not_called()
            install.assert_not_called()
            self.assertFalse((repo / "do-again.toml").exists())
            self.assertFalse((repo / "do-again-policy.json").exists())
            self.assertIn("legacy execution disabled", errors.getvalue())
            self.assertNotIn("SETUP_CONFIGURED", output.getvalue())

    def test_embedded_project_maintenance_never_materializes_a_legacy_runtime(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"DO_AGAIN_HOME": str(root / "private")}))
        repo = self.make_repo(root)
        config = repo / "do-again.toml"
        original = b"[do_again]\nbrowser=false\nembedded_chat=true\n"
        config.write_bytes(original)
        layout = runtime_layout(repo)
        status = {"installed": False, "running": False, "stopped": True}
        output = io.StringIO()
        with (patch.object(cli, "stop_service", return_value=status) as stop,
              patch.object(cli, "service_status", return_value=status),
              patch.object(cli, "setup_browser") as setup, patch.object(cli, "save_summary") as save,
              patch.object(cli, "_ensure_remote_control_branch") as branch,
              patch.object(commands, "_operator_address") as address, patch.object(commands, "send_message") as send,
              redirect_stdout(output), redirect_stderr(output)):
            self.assertEqual(cli.init_project(str(repo)), 1)
            for browser_enabled in (False, True):
                self.assertEqual(setup_project(str(repo), browser=browser_enabled, install_background=False), 1)
            self.assertEqual(doctor(str(repo), fix=True), 1)
            self.assertEqual(doctor(str(repo)), 0)
            self.assertEqual(cli.status(str(repo)), 0)
            self.assertEqual(verify_project(str(repo)), 1)
            self.assertEqual(retry_request("ordinary-attempt", str(repo)), 1)
            self.assertEqual(cli._service_action("stop", str(repo)), 0)
            stop.assert_called_once_with(repo.resolve())
            for operation in (branch, address, setup, save, send):
                operation.assert_not_called()
        self.assertIn("embedded_admission=not_checked", output.getvalue())
        self.assertNotIn("SETUP_CONFIGURED", output.getvalue())
        self.assertFalse(layout.root.exists())
        self.assertFalse((repo / "do-again-policy.json").exists())
        self.assertEqual(config.read_bytes(), original)

    def test_embedded_role_keeps_isolated_inspection_and_stop_without_another_sender(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        repo = self.make_repo(root)
        (repo / "do-again.toml").write_text("[do_again]\nbrowser=false\nembedded_chat=true\n")
        with (patch("do_again.service.isolated_enrollment.run_enrolled_isolated") as run,
              patch("do_again.service.isolated_launchd.stop_isolated_service", return_value={}) as stop,
              patch("do_again.service.isolated_launchd.isolated_service_status", return_value={}) as status,
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            for command, expected in (("isolated-run-enrolled", 1), ("isolated-stop", 0),
                                      ("isolated-service-status", 0)):
                self.assertEqual(cli.run_isolated(SimpleNamespace(command=command, source=repo)), expected)
            run.assert_not_called()
            stop.assert_called_once_with(repo)
            status.assert_called_once_with(repo)

    def test_setup_no_service_is_one_command_bootstrap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.make_repo(Path(tmp))
            fake_status = {"installed": False, "running": False}
            output = io.StringIO()
            with patch("do_again.cli.service_status", return_value=fake_status), redirect_stdout(output):
                rc = setup_project(str(repo), install_background=False, browser=False)
            self.assertEqual(rc, 0)
            self.assertTrue((repo / "do-again.toml").is_file())
            self.assertTrue((repo / "do-again-policy.json").is_file())
            text = output.getvalue()
            self.assertIn("SETUP_CONFIGURED", text)
            self.assertIn("verification=not_run", text)
            self.assertNotIn("SETUP_OK", text)
            self.assertIn("next=do-again status", text)
            self.assertNotIn("next=do-again run", text)

    def test_background_setup_cannot_fall_through_to_configuration(self):
        repo = self.make_repo(Path(self.enterContext(tempfile.TemporaryDirectory())))
        with (patch.object(cli.admission, "reject_legacy_runtime"), patch.object(cli, "init_project") as init,
              patch.object(cli, "setup_browser") as browser_setup, redirect_stderr(io.StringIO())):
            self.assertEqual(setup_project(str(repo)), 1)
        init.assert_not_called()
        browser_setup.assert_not_called()

    def test_setup_fails_cleanly_without_remote(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            git(repo, "init", "-b", "main")
            git(repo, "config", "user.name", "Test")
            git(repo, "config", "user.email", "test@example.invalid")
            (repo / "README.md").write_text("# test\n", encoding="utf-8")
            git(repo, "add", "README.md")
            git(repo, "commit", "-m", "initial")
            error = io.StringIO()
            with redirect_stderr(error):
                rc = setup_project(str(repo), install_background=False, browser=False)
            self.assertEqual(rc, 1)
            self.assertIn("remote", error.getvalue().lower())

    def test_setup_never_echoes_or_binds_credentials_from_the_git_address(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.make_repo(Path(tmp))
            output = io.StringIO()
            git(repo, "remote", "set-url", "origin", "https://example:synthetic-marker@example.invalid/project")
            with (
                patch("do_again.cli._ensure_remote_control_branch") as transport,
                patch("do_again.cli.ensure_project_chat") as chat,
                redirect_stdout(output), redirect_stderr(output),
            ):
                self.assertEqual(setup_project(str(repo), install_background=False), 1)
            self.assertNotIn("synthetic-marker", output.getvalue())
            self.assertIn("credential helper", output.getvalue())
            transport.assert_not_called()
            chat.assert_not_called()

    def test_login_never_sends_a_test_message_including_legacy_arguments(self):
        for options in ([], ["--skip-test"]):
            with (patch("sys.argv", ["do-again", "browser", "login", *options]),
                  patch.object(cli, "setup_browser", return_value={}) as login, redirect_stdout(io.StringIO())):
                self.assertEqual(main(), 0)
            login.assert_called_once_with(mode="auto", run_iteration_test=False)

    def test_status_rejects_duplicate_evidence_without_inventing_an_empty_queue(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        with patch.dict(os.environ, DO_AGAIN_HOME=str(root / "home")):
            repo = self.make_repo(root)
            (repo / "do-again.toml").write_text("[do_again]\nbrowser = true\n")
            layout = runtime_layout(repo)
            layout.state_dir.mkdir(parents=True)
            (layout.state_dir / "browser_status.json").write_text('{"pending_receipts":8,"pending_receipts":0}')
            (layout.state_dir / "liveness.json").write_text('{"state":"waiting","attempts":0}')
            output = io.StringIO()
            with (patch.object(cli, "browser_status", return_value={"running": False}) as status,
                  patch.object(cli, "service_status", return_value={}), redirect_stdout(output)):
                self.assertEqual(cli.status(str(repo)), 0)
            status.assert_called_once_with(verify_session=True)
            self.assertNotIn("browser_pending_receipts=", output.getvalue())
            self.assertIn("browser_status_evidence=unreadable", output.getvalue())
            self.assertIn("liveness_recovery_attempts=0", output.getvalue())
            self.assertFalse(browser.browser_paths().projects.exists())

    def test_setup_falls_back_when_headless_auth_works_but_messages_fail(self) -> None:
        from do_again.browser import BrowserError

        with tempfile.TemporaryDirectory() as tmp:
            repo = self.make_repo(Path(tmp))
            with patch("do_again.cli.setup_browser", return_value={"running": True, "mode": "headless"}), patch("do_again.cli.ensure_project_chat", side_effect=[BrowserError("headless send failed"), {"chat_url": "https://chatgpt.com/c/project"}]), patch("do_again.cli.use_background_fallback", return_value={"running": True, "mode": "background"}) as fallback, patch("do_again.cli.service_status", return_value={"installed": False}), redirect_stdout(io.StringIO()):
                self.assertEqual(setup_project(str(repo), browser=True, install_background=False), 0)
            fallback.assert_called_once()

    def test_setup_never_retries_uncertain_bootstrap_in_a_second_browser_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.make_repo(Path(tmp))
            with (
                patch.object(cli, "setup_browser", return_value={"mode": "headless"}),
                patch.object(cli, "ensure_project_chat", side_effect=BrowserSubmissionUncertain("uncertain")) as chat,
                patch.object(cli, "use_background_fallback") as fallback,
                redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(setup_project(str(repo), browser=True, install_background=False), 1)
            chat.assert_called_once()
            fallback.assert_not_called()

    def test_closed_start_commands_do_not_launch_browser_or_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.make_repo(Path(tmp))
            with (
                patch.object(cli.admission, "reject_legacy_runtime", side_effect=OperatorError("disabled")),
                patch.object(cli, "ensure_browser_running") as start,
                patch("do_again.service.runtime.install_service") as install,
                patch("do_again.service.runtime.restart_service") as restart,
                redirect_stderr(io.StringIO()),
            ):
                for action in ("install", "start", "restart"):
                    self.assertEqual(cli._service_action(action, str(repo)), 1)
            start.assert_not_called()
            install.assert_not_called()
            restart.assert_not_called()

    def test_stop_survives_broken_configuration_and_preserves_unknown_browser_lease(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.make_repo(Path(tmp))
            (repo / "do-again.toml").write_text("malformed = ")
            with (patch.object(cli, "stop_service", return_value={"running": False, "stopped": True}) as stop,
                  patch.object(cli, "deactivate_project") as release,
                  patch.object(cli, "stop_if_unused") as close,
                  redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
                self.assertEqual(cli._service_action("stop", str(repo)), 0)
                stop.assert_called_once_with(repo.resolve())
                release.assert_not_called()
                close.assert_not_called()

    def test_unconfirmed_stop_or_uninstall_cannot_release_the_browser_lease(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.make_repo(Path(tmp))
            (repo / "do-again.toml").write_text("[do_again]\nbrowser = true\n")
            with (patch.object(cli, "stop_service", return_value={"running": False, "stopped": False}) as stop,
                  patch.object(cli, "browser_lease_pid", return_value=321) as owner,
                  patch.object(cli, "uninstall_service", return_value={"installed": True, "running": False}),
                  patch.object(cli, "deactivate_project") as release,
                  patch.object(cli, "stop_if_unused") as close,
                  redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
                for action in ("stop", "uninstall"):
                    self.assertEqual(cli._service_action(action, str(repo)), 1)
                for status in ({"running": False}, {"running": False, "stopped": True, "pid": 321},
                               {"running": False, "stopped": True}):
                    stop.return_value = status
                    self.assertEqual(cli._service_action("stop", str(repo)), 1)
                owner.assert_called_once()
                release.assert_not_called()
                close.assert_not_called()

    def test_setup_browser_path_is_integrated_without_duplicate_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.make_repo(Path(tmp))
            browser_state = {
                "running": True,
                "authenticated": True,
                "mode": "headless",
            }
            chat_state = {"chat_url": "https://chatgpt.com/c/test-project"}
            fake_status = {"installed": False, "running": False}
            with (
                patch("do_again.cli.setup_browser", return_value=browser_state) as setup_browser_mock,
                patch("do_again.cli.ensure_project_chat", return_value=chat_state) as chat_mock,
                patch("do_again.cli.service_status", return_value=fake_status),
            ):
                output = io.StringIO()
                with redirect_stdout(output):
                    rc = setup_project(str(repo), install_background=False, browser=True)
            self.assertEqual(rc, 0)
            setup_browser_mock.assert_called_once()
            chat_mock.assert_called_once()
            self.assertIn("browser_mode=headless", output.getvalue())
            self.assertIn("automation_chat=https://chatgpt.com/c/test-project", output.getvalue())
            self.assertIn("browser = true", (repo / "do-again.toml").read_text())

    def _verification(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"DO_AGAIN_HOME": str(root / "private")}))
        self.repo = self.make_repo(root)
        (self.repo / "do-again.toml").write_text("[do_again]\nbrowser = true\n")
        self.layout = runtime_layout(self.repo)
        remote = git(self.repo, "remote", "get-url", "origin").stdout.strip()
        git(self.repo, "push", "origin", "main:operator-control")
        self.publisher = root / "publisher"
        git(root, "clone", "-b", "operator-control", remote, str(self.publisher))
        git(self.publisher, "config", "user.name", "Test")
        git(self.publisher, "config", "user.email", "test@example.invalid")
        self.layout.control_worktree.parent.mkdir(parents=True, exist_ok=True)
        git(self.repo, "worktree", "add", "--detach", str(self.layout.control_worktree), "HEAD")
        self.binding = browser.register_project(self.repo, remote_url=remote, control_branch=self.layout.branch,
                                                chat_url="https://chatgpt.com/c/project")
        self.target = SimpleNamespace(id="project", url=self.binding["chat_url"])
        self.service = self.enterContext(patch.object(commands, "service_status", return_value={"running": True}))
        self.admission = self.enterContext(patch.object(commands.admission, "require_active",
                                                        return_value={"epoch": 1, "goal_revision": "first"}))
        self.start = self.enterContext(patch.object(commands, "ensure_browser_running", return_value={"port": 9223}))
        self.existing = self.enterContext(patch.object(commands, "_find_chatgpt_target", return_value=self.target))
        self.create_target = self.enterContext(patch.object(commands.cdp, "create_target"))
        self.ready = self.enterContext(patch.object(commands.cdp, "evaluate", return_value="complete"))
        self.busy = self.enterContext(patch.object(commands, "_assistant_snapshot", return_value={"busy": False}))
        self.send = self.enterContext(patch.object(commands, "send_message", side_effect=self._gesture))
        self.requests = []
        self.pending = self.layout.state_dir / "verification/pending.json"
        self.route = dict(surface="Chat", model="GPT-6.2", effort="High")
        self.uncertain = False

    def _gesture(self, target, prompt, **kwargs):
        request = json.loads(prompt.split("for this verification: ", 1)[1])
        self.assertTrue(kwargs["verify_reservation"])
        self.assertFalse(kwargs["wait_for_response"])
        self.assertEqual(kwargs["expected_chat_url"], self.target.url)
        kwargs["evidence"].update(target_id=target.id, chat_url=target.url, required_route=kwargs["required_route"],
                                  observed_route=self.route, prior_matches=0, prior_user_turns=4,
                                  prior_assistant_turns=4, prior_user_id="prior-user",
                                  prompt_sha256=hashlib.sha256(prompt.encode()).hexdigest())
        kwargs["before_dispatch"]()
        self.assertTrue(self.pending.is_file())
        self.assertIs(kwargs["before_press"](), True)
        self.requests.append(request)
        if self.uncertain:
            raise BrowserSubmissionUncertain("synthetic disconnect after Enter")
        self._publish()
        return {"response": "submitted", "chat_url": self.target.url}

    def _publish(self, *, omit_request=False, change_request=False, conflict=False, ledger=True, state="succeeded",
                 stale=False):
        request = self.requests[-1]
        rid = request["request_id"]
        fingerprint = request_fingerprint(request)
        receipt = dict(request_id=rid, operation="status", state=state,
                       started_at_utc=request["issued_at_utc"],
                       finished_at_utc="2001-01-01T00:00:00Z" if stale else request["issued_at_utc"],
                       request_fingerprint="d" * 64 if conflict else fingerprint,
                       result=dict(operation="status", request_fingerprint=fingerprint, result={"private": "PRIVATE_DATA"}))
        base = self.publisher / "automation/do_again"
        if not omit_request:
            atomic_json(base / "requests" / f"{rid}.json", request | ({"operation": "other"} if change_request else {}))
        atomic_json(base / "receipts" / f"{rid}.json", receipt)
        if ledger:
            atomic_json(self.layout.state_dir / "ledger" / f"{rid}.json",
                        dict(state="terminal", request_fingerprint=fingerprint, receipt=receipt))
        else:
            (self.layout.state_dir / "ledger" / f"{rid}.json").unlink(missing_ok=True)
        git(self.publisher, "add", "automation")
        git(self.publisher, "commit", "--allow-empty", "-m", "synthetic status")
        git(self.publisher, "push", "origin", self.layout.branch)

    def _verify(self, code, timeout=3):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            rc = verify_project(str(self.repo), timeout_seconds=timeout)
        self.assertEqual(rc, code, output.getvalue())
        self.assertNotIn("PRIVATE_DATA", output.getvalue())
        if code:
            self.assertNotIn("SETUP_OK", output.getvalue())
        return output.getvalue()

    def test_verify_reports_setup_ok_only_after_matching_success_receipt(self):
        self._verification()
        control = self.layout.control_worktree
        head = git(control, "rev-parse", "HEAD").stdout
        self.ready.side_effect = [BrowserError("Cannot find default execution context"), "complete"]
        self.busy.side_effect = [{"busy": True}, {"busy": False}]
        safe_sleep = Mock()
        with patch.object(commands, "time", SimpleNamespace(monotonic=commands.time.monotonic, sleep=safe_sleep)):
            output = self._verify(0)
        self.assertEqual(git(control, "rev-parse", "HEAD").stdout, head)
        self.assertEqual(git(control, "status", "--porcelain").stdout, "")
        self.existing.assert_called_once()
        self.create_target.assert_not_called()
        self.assertEqual(self.ready.call_count, 2)
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.busy.call_count, 2)
        self.assertEqual(safe_sleep.call_args_list, [call(0.4), call(1.0)])
        self.assertIn("SETUP_OK", output)
        self.assertIn("verification=end_to_end", output)
        rid = self.requests[0]["request_id"]
        self.assertIn(rid, output)
        record = (self.pending.parent / f"{rid}.json").read_text()
        for secret in ("PRIVATE_DATA", "chatgpt.com", "setup verification", str(self.repo)):
            self.assertNotIn(secret, record)
        self.assertEqual(json.loads(record)["dispatch"]["observed_route"], self.route)

    def test_lost_verify_tab_reply_requires_observation_before_a_new_opening(self):
        self._verification()
        self.existing.return_value = None
        self.create_target.side_effect = commands.cdp.CdpTimeoutError("lost tab reply")
        self.assertIn("lost tab reply", self._verify(1))
        self.assertIn("previous target", self._verify(1))
        self.create_target.assert_called_once()
        self.send.assert_not_called()
        marker, = (self.pending.parent / "target-open").glob("*.json")
        digest = request_fingerprint(json.loads(marker.read_bytes()))
        self.existing.return_value = self.target
        self._verify(0)
        self.assertFalse(marker.exists())
        history = self.pending.parent / (self.requests[0]["request_id"] + ".json")
        self.assertEqual(json.loads(history.read_bytes())["opening_sha256"], digest)
        self.existing.return_value = None
        self.create_target.side_effect = None
        self.create_target.return_value = self.target
        self._verify(0)
        self.assertEqual(self.create_target.call_count, 2)
        self.assertEqual(len({request["request_id"] for request in self.requests}), 2)

    def test_goal_change_during_verify_tab_creation_stops_before_composing(self):
        self._verification()
        self.existing.return_value = None
        self.create_target.return_value = self.target
        initial = self.admission.return_value
        self.admission.side_effect = [initial, initial, initial | {"goal_revision": "new"}]
        self.assertIn("changed before dispatch", self._verify(1))
        self.create_target.assert_called_once()
        self.send.assert_not_called()
        self.assertFalse(self.pending.exists())
        self.assertEqual(len(list((self.pending.parent / "target-open").glob("*.json"))), 1)

    def test_replaced_verify_journal_during_completion_preserves_both_records(self):
        self._verification()
        self.existing.return_value = None
        self.create_target.return_value = self.target
        reserve = commands.reserve_bytes
        originals = []

        def replace(path, data):
            reserve(path, data)
            if path.name.startswith("verify-"):
                originals.append(self.pending.read_bytes())
                self.pending.write_bytes(b'{"state":"changed"}')

        with patch.object(commands, "reserve_bytes", side_effect=replace):
            self.assertIn("conflicts", self._verify(1))
        self.assertEqual(self.pending.read_bytes(), b'{"state":"changed"}')
        marker, = (self.pending.parent / "target-open").glob("*.json")
        self.pending.write_bytes(originals[0])
        self.service.return_value = {"running": False}
        self.admission.side_effect = AssertionError("readback must stay passive")
        self._verify(0)
        self.assertFalse(marker.exists())
        self.send.assert_called_once()
        self.create_target.assert_called_once()

    def test_verify_cannot_press_after_pause_resume_during_reservation(self):
        self._verification()
        status = self.admission.return_value
        self.admission.side_effect = [status, status, status | {"epoch": status["epoch"] + 2}]
        self.assertIn("changed before dispatch", self._verify(1))
        self.assertTrue(self.pending.is_file())
        self.assertEqual(self.requests, [])
        self._verify(1, timeout=.1)
        self.send.assert_called_once()

    def test_verification_refuses_a_split_read_write_destination_before_browser_access(self):
        self._verification()
        git(self.repo, "remote", "set-url", "--push", "origin", str(self.repo.parent / "different.git"))
        self._verify(1)
        self.start.assert_not_called()
        self.send.assert_not_called()
        self.assertFalse(self.pending.exists())

    def test_verify_withholds_success_when_lock_release_fails_after_completion(self):
        self._verification()
        original = browser._file_lock

        @contextmanager
        def fail_release(path, *args, **kwargs):
            with original(path, *args, **kwargs):
                yield
            if path == self.pending.parent / "verify.lock":
                raise BrowserError("synthetic lock release failure")

        with patch.object(browser, "_file_lock", fail_release):
            output = self._verify(1)
        self.assertIn("synthetic lock release failure", output)
        self.assertNotIn("verification=end_to_end", output)
        self.send.assert_called_once()
        history = self.pending.parent / f"{self.requests[0]['request_id']}.json"
        self.assertEqual(json.loads(history.read_bytes())["state"], "succeeded")

    def test_uncertain_verification_polls_only_then_allows_a_new_explicit_check(self):
        self._verification()
        self.uncertain = True
        self.assertIn("uncertain", self._verify(1))
        self._verify(1, timeout=.1)
        self._publish()
        self.service.return_value = {"running": False}
        self.admission.side_effect = AssertionError("read-only reconciliation requires no new authority")
        (self.repo / "do-again.toml").write_text("[do_again]\nbrowser = false\n")
        self._verify(0)
        self.start.assert_called_once()
        self.send.assert_called_once()
        self.assertFalse(self.pending.exists())
        (self.repo / "do-again.toml").write_text("[do_again]\nbrowser = true\n")
        self.admission.side_effect = None
        self.service.return_value = {"running": True}
        self.uncertain = False
        self._verify(0)
        self.assertEqual(len({row["request_id"] for row in self.requests}), 2)

    def test_closed_or_changed_admission_prevents_manual_verification(self):
        self._verification()
        self.admission.side_effect = OperatorError("closed")
        self._verify(1)
        self.start.assert_not_called()
        self.send.assert_not_called()
        self.admission.side_effect = [{"epoch": 1}, {"epoch": 2}]
        self._verify(1)
        self.assertFalse(self.pending.exists())
        self.assertFalse(self.requests)

    def test_concurrent_verify_and_interrupted_cleanup_do_not_send_another_prompt(self):
        from concurrent.futures import ThreadPoolExecutor
        self._verification()
        original = Path.unlink

        def interrupt(path, *args, **kwargs):
            if path == self.pending:
                raise InterruptedError("synthetic interruption")
            return original(path, *args, **kwargs)

        def compete(*args, **kwargs):
            self.assertEqual(self.send.call_count, 1)
            with ThreadPoolExecutor(max_workers=1) as worker:
                second = worker.submit(verify_project, str(self.repo), timeout_seconds=1.0)
                self.assertEqual(second.result(timeout=5), 1)
            return self._gesture(*args, **kwargs)

        self.send.side_effect = compete
        with patch.object(Path, "unlink", interrupt):
            self._verify(1)
        self.assertTrue(self.pending.is_file())
        self.assertTrue((self.pending.parent / f"{self.requests[0]['request_id']}.json").is_file())
        self._verify(0)
        self.start.assert_called_once()
        self.send.assert_called_once()

    def test_verification_requires_exact_request_receipt_and_local_terminal_evidence(self):
        self._verification()
        self.uncertain = True
        self._verify(1)
        for change in (dict(omit_request=True), dict(change_request=True), dict(conflict=True), dict(ledger=False),
                       dict(stale=True)):
            self._publish(**change)
            self._verify(1)
            self.assertTrue(self.pending.is_file())
        self._publish(state="blocked")
        self.assertIn("completed with state blocked", self._verify(1))
        self.assertFalse(self.pending.exists())
        self.send.assert_called_once()

    def test_rejected_route_or_unknown_activity_never_issues_a_request(self):
        self._verification()
        self.busy.return_value = {}
        self._verify(1)
        self.send.assert_not_called()
        self.busy.return_value = {"busy": False}
        self.route["surface"] = "Work"
        self._verify(1)
        self.assertFalse(self.pending.exists())
        self.assertFalse(self.requests)

    def test_rebound_target_or_changed_verification_journal_is_not_a_retry(self):
        self._verification()
        self.uncertain = True
        self._verify(1)
        browser.register_project(self.repo, chat_url="https://chatgpt.com/c/another")
        self._verify(1)
        browser.register_project(self.repo, chat_url=self.target.url)
        self.pending.write_text('{"schema_version":1,"schema_version":2}')
        self._verify(1)
        self.start.assert_called_once()
        self.send.assert_called_once()

    def test_verify_fails_actionably_when_browser_is_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.make_repo(Path(tmp))

            class Layout:
                embedded_chat = False
                browser_enabled = False
                state_dir = Path(tmp) / "state"

            error = io.StringIO()
            with patch("do_again.commands.control.runtime_layout", return_value=Layout()), redirect_stderr(error):
                rc = verify_project(str(repo), timeout_seconds=0.01)
            self.assertEqual(rc, 1)
            self.assertIn("requires browser automation", error.getvalue())
            self.assertNotIn("SETUP_OK", error.getvalue())



    def test_history_reads_request_and_receipt_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.make_repo(Path(tmp))
            layout = runtime_layout(repo)
            requests = layout.control_worktree / "automation/do_again/requests"
            receipts = layout.control_worktree / "automation/do_again/receipts"
            requests.mkdir(parents=True, exist_ok=True)
            receipts.mkdir(parents=True, exist_ok=True)
            (requests / "req-a.json").write_text(
                json.dumps({
                    "request_id": "req-a",
                    "operation": "status",
                    "issued_at_utc": "2026-10-08T00:00:00+00:00",
                }),
                encoding="utf-8",
            )
            (receipts / "req-a.json").write_text(
                json.dumps({
                    "request_id": "req-a",
                    "operation": "status",
                    "state": "succeeded",
                    "finished_at_utc": "2026-10-08T00:01:00+00:00",
                }),
                encoding="utf-8",
            )
            output = io.StringIO()
            with redirect_stdout(output):
                rc = request_history(str(repo), limit=20)
            self.assertEqual(rc, 0)
            value = json.loads(output.getvalue())
            self.assertEqual(value["history"][0]["request_id"], "req-a")
            self.assertEqual(value["history"][0]["state"], "succeeded")

    def test_trace_rejects_path_and_glob_fragments_before_reading_any_record(self):
        with (patch.object(cli, "find_repo") as lookup, redirect_stderr(io.StringIO())):
            for rid in ("", ".", "..", "folder/entry", "req-*", "req?[x]", "a" * 161):
                with self.subTest(rid=rid):
                    self.assertEqual(trace_request(rid), 1)
            lookup.assert_not_called()

    def test_history_and_trace_reject_damaged_or_aliased_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = self.make_repo(root)
            path = runtime_layout(repo).control_worktree / "automation/do_again/requests/req-x.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            original = root / "preserved.json"
            original.write_text('{"request_id":"req-x","summary":"private"}')
            for kind in ("hardlink", "partial", "oversized"):
                with self.subTest(kind=kind), redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                    path.unlink(missing_ok=True)
                    if kind == "hardlink":
                        path.hardlink_to(original)
                    elif kind == "partial":
                        path.write_text('{"request_id":')
                    else:
                        with path.open("wb") as f:
                            f.truncate(1_048_577)
                    self.assertEqual(request_history(str(repo)), 1)
                    self.assertEqual(trace_request("req-x", str(repo)), 1)
                    self.assertEqual(out.getvalue(), "")
            self.assertIn("private", original.read_text())

    def test_trace_combines_durable_request_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.make_repo(Path(tmp))
            layout = runtime_layout(repo)
            base = layout.control_worktree / "automation/do_again"
            for name in ("requests", "claims", "receipts"):
                (base / name).mkdir(parents=True, exist_ok=True)
            layout.state_dir.joinpath("ledger").mkdir(parents=True, exist_ok=True)
            (base / "requests/req-x.json").write_text(
                json.dumps({"request_id": "req-x", "operation": "status"}),
                encoding="utf-8",
            )
            (base / "claims/req-x.json").write_text(
                json.dumps({"request_id": "req-x", "agent_instance_id": "agent"}),
                encoding="utf-8",
            )
            (layout.state_dir / "ledger/req-x.json").write_text(
                json.dumps({"state": "started"}),
                encoding="utf-8",
            )
            output = io.StringIO()
            with redirect_stdout(output):
                rc = trace_request("req-x", str(repo))
            self.assertEqual(rc, 0)
            value = json.loads(output.getvalue())
            self.assertEqual(value["request"]["operation"], "status")
            self.assertEqual(value["ledger"]["state"], "started")

    def test_logs_tail_reads_runtime_logs_without_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.make_repo(Path(tmp))
            layout = runtime_layout(repo)
            layout.stdout_log.parent.mkdir(parents=True, exist_ok=True)
            layout.stdout_log.write_text("one\ntwo\nthree\n", encoding="utf-8")
            layout.stderr_log.write_text("problem\n", encoding="utf-8")
            output = io.StringIO()
            with redirect_stdout(output):
                rc = show_logs(str(repo), lines=2, stream="stdout")
            self.assertEqual(rc, 0)
            rendered = output.getvalue()
            self.assertNotIn("\none\n", rendered)
            self.assertIn("two", rendered)
            self.assertIn("three", rendered)



    def test_doctor_returns_nonzero_for_missing_local_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.make_repo(Path(tmp))
            layout = runtime_layout(repo)
            output = io.StringIO()
            with (
                patch("do_again.cli.runtime_layout", return_value=layout),
                patch("do_again.cli.service_status", return_value={"installed": False, "running": False}),
                redirect_stdout(output),
            ):
                rc = doctor(str(repo), fix=False)
            self.assertEqual(rc, 1)
            self.assertIn("service_installed", output.getvalue())
            self.assertIn("control_worktree", output.getvalue())

    def test_doctor_fix_creates_safe_runtime_dirs_without_service_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.make_repo(Path(tmp))
            layout = runtime_layout(repo)
            output = io.StringIO()
            with (
                patch("do_again.cli.runtime_layout", return_value=layout),
                patch("do_again.cli.service_status", return_value={"installed": True, "running": True}),
                patch("do_again.cli._ensure_remote_control_branch"),
                patch("do_again.cli._ensure_control_worktree") as ensure_control,
                patch("do_again.service.runtime.restart_service") as restart,
                patch("do_again.service.runtime.install_service") as install,
                redirect_stdout(output),
            ):
                rc = doctor(str(repo), fix=True)
            self.assertEqual(rc, 0)
            self.assertTrue(layout.state_dir.is_dir())
            self.assertTrue(layout.stdout_log.parent.is_dir())
            ensure_control.assert_called_once()
            restart.assert_not_called()
            install.assert_not_called()
            self.assertIn("FIXED created missing runtime directories", output.getvalue())

    def test_doctor_fix_does_not_touch_dirty_existing_control_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, DO_AGAIN_HOME=tmp):
            repo = self.make_repo(Path(tmp))
            layout = runtime_layout(repo)
            git(repo, "worktree", "add", "--detach", str(layout.control_worktree), "HEAD")
            dirty = layout.control_worktree / "README.md"
            dirty.write_text("local edits")
            output = io.StringIO()
            with (
                patch.dict(os.environ, GIT_DIR=str(repo / ".git"), GIT_WORK_TREE=str(repo)),
                patch("do_again.cli.runtime_layout", return_value=layout),
                patch("do_again.cli.service_status", return_value={"installed": True, "running": True}),
                patch("do_again.cli._ensure_control_worktree") as ensure_control,
                redirect_stdout(output),
            ):
                rc = doctor(str(repo), fix=True)
            self.assertEqual(rc, 1)
            ensure_control.assert_not_called()
            self.assertEqual(dirty.read_text(), "local edits")
            self.assertIn("ACTION control_worktree: existing control worktree is dirty or unhealthy", output.getvalue())

    def test_doctor_rejects_a_clean_subdirectory_of_the_linked_checkout(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, DO_AGAIN_HOME=tmp):
            repo = self.make_repo(Path(tmp))
            layout = runtime_layout(repo)
            git(repo, "worktree", "add", "--detach", str(layout.root), "HEAD")
            layout.control_worktree.mkdir()
            output = io.StringIO()
            with patch("do_again.cli.service_status", return_value={}), redirect_stdout(output):
                self.assertEqual(doctor(str(repo)), 1)
            self.assertIn("FAIL control_worktree", output.getvalue())
            self.assertFalse(layout.state_dir.exists())

    def test_doctor_reports_browser_auth_as_manual_action(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, DO_AGAIN_HOME=tmp):
            repo = self.make_repo(Path(tmp))
            (repo / "do-again.toml").write_text(
                '[do_again]\ncontrol_branch = "operator-control"\nbrowser = true\n',
                encoding="utf-8",
            )
            layout = runtime_layout(repo)
            git(repo, "worktree", "add", "--detach", str(layout.control_worktree), "HEAD")
            output = io.StringIO()
            with (
                patch("do_again.cli.runtime_layout", return_value=layout),
                patch("do_again.cli.service_status", return_value={"installed": True, "running": True}),
                patch("do_again.cli.discover_browser", return_value=Path("/Applications/Chrome.app")),
                patch("do_again.cli.browser_status", return_value={
                    "running": True, "authenticated": True, "session_ready": False, "auth_required": True,
                }) as live,
                patch("do_again.cli.setup_browser") as setup_browser_mock,
                redirect_stdout(output),
            ):
                rc = doctor(str(repo), fix=True)
            self.assertEqual(rc, 1)
            setup_browser_mock.assert_not_called()
            live.assert_called_once_with(verify_session=True)
            self.assertIn("OK control_worktree", output.getvalue())
            self.assertIn("ACTION browser_auth: run do-again browser login", output.getvalue())

    def _cancel_fixture(self, *, args=None):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"DO_AGAIN_HOME": str(root / "private")}))
        self.repo = self.make_repo(root)
        self.layout = runtime_layout(self.repo)
        self.rid = "req-cancel-1234"
        self.request = commands._verification_request(self.rid, commands.datetime.now(commands.timezone.utc))
        if args is not None:
            self.request["args"] = args
        self.marker_path = Path(f"automation/do_again/cancellations/{self.rid}.json")
        self._control_record("requests", self.request)
        self.layout.control_worktree.parent.mkdir(parents=True, exist_ok=True)
        git(self.repo, "worktree", "add", "--detach", str(self.layout.control_worktree), "HEAD")

    def _control_record(self, kind, payload):
        relative = Path("automation/do_again") / kind / (self.rid + ".json")
        atomic_json(self.repo / relative, payload)
        git(self.repo, "add", relative.as_posix())
        git(self.repo, "commit", "-qm", "synthetic control record")
        git(self.repo, "push", "origin", "HEAD:refs/heads/operator-control")

    def _cancel(self, code, reason="synthetic-private-reason"):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            self.assertEqual(cancel_request(self.rid, str(self.repo), reason=reason), code)
        self.assertNotIn("synthetic-private", output.getvalue())
        return output.getvalue()

    def test_clean_clone_with_matching_tip_is_not_the_linked_control_checkout(self):
        self._cancel_fixture()
        remote = self.repo.parent / "origin.git"
        control = self.layout.control_worktree
        git(self.repo, "worktree", "remove", str(control))
        git(self.repo, "clone", "-b", "operator-control", str(remote), str(control))
        with patch.object(commands, "_verification_records") as lookup:
            self._cancel(1)
            self._retry(1)
            lookup.assert_not_called()

    def test_control_address_change_after_planning_cannot_redirect_the_cancellation(self):
        self._cancel_fixture()
        root = self.repo.parent
        remote, other = root / "origin.git", root / "different.git"
        git(root, "clone", "--bare", str(remote), str(other))
        base = git(remote, "rev-parse", "operator-control").stdout
        commit = commands.single_path_commit

        def redirect(*args, **kwargs):
            result = commit(*args, **kwargs)
            git(self.repo, "remote", "set-url", "origin", str(other))
            return result

        with patch.object(commands, "single_path_commit", side_effect=redirect) as planned:
            self._cancel(1)
            planned.assert_called_once()
        for repo in (remote, other):
            self.assertEqual(git(repo, "rev-parse", "operator-control").stdout, base)

    def test_cancel_refuses_claimed_request(self):
        self._cancel_fixture()
        self._control_record("claims", {"request_id": self.rid})
        self.assertIn("claimed", self._cancel(1))
        self.assertFalse((self.layout.control_worktree / self.marker_path).exists())

    def test_cancel_rejects_unrelated_or_invalid_markers_without_replacing_them(self):
        self._cancel_fixture()
        marker = dict(schema_version=1, request_id=self.rid, request_fingerprint=request_fingerprint(self.request),
                      state="cancelled_before_execution", reason="synthetic-private-reason",
                      cancelled_at_utc=self.request["issued_at_utc"])
        for change in (dict(request_fingerprint="a" * 64), dict(request_id="req-other-1234"),
                       dict(state="other"), dict(extra="synthetic-private-field")):
            self._control_record("cancellations", dict(marker, **change))
            self.assertIn("invalid", self._cancel(1))
            self.assertEqual(git(self.repo, "rev-parse", "origin/operator-control").stdout,
                             git(self.repo, "rev-parse", "HEAD").stdout)

    def test_cancel_confirms_a_lost_push_reply_without_replacing_the_reason(self):
        self._cancel_fixture()
        run = commands._verification_git
        pushes = []

        def lose_reply(layout, *args, **kwargs):
            result = run(layout, *args, **kwargs)
            if args[0] == "push":
                pushes.append(args[-1])
                raise subprocess.TimeoutExpired("git push", timeout=30)
            return result

        with patch.object(commands, "_verification_git", side_effect=lose_reply):
            self.assertIn("oversized", self._cancel(1, "x" * commands.CANCELLATION_BYTES))
            self.assertFalse(json.loads(self._cancel(0))["already_requested"])
            self.assertTrue(json.loads(self._cancel(0, "synthetic-private-replacement"))["already_requested"])
        self.assertEqual(len(pushes), 1)
        self.assertRegex(pushes[0], r"^[0-9a-f]+\^\{commit\}:refs/heads/operator-control$")
        saved = json.loads((self.layout.control_worktree / self.marker_path).read_bytes())
        self.assertEqual(saved["reason"], "synthetic-private-reason")
        self.assertEqual(saved["request_fingerprint"], request_fingerprint(self.request))

    def test_cancel_cannot_restore_a_request_after_the_branch_is_rewound(self):
        self._cancel_fixture()
        remote = self.repo.parent / "origin.git"
        ref = "refs/heads/operator-control"
        base = git(remote, "rev-parse", ref).stdout.strip()
        previous = git(remote, "rev-parse", ref + "^").stdout.strip()
        run = commands._verification_git

        def rewind(layout, *args, **kwargs):
            if args[0] == "push":
                git(remote, "update-ref", ref, previous, base)
            return run(layout, *args, **kwargs)

        with patch.object(commands, "_verification_git", side_effect=rewind) as calls:
            self._cancel(1)
        self.assertEqual(sum(c.args[1] == "push" for c in calls.call_args_list), 1)
        self.assertEqual(git(remote, "rev-parse", ref).stdout.strip(), previous)
        self.assertFalse((self.layout.control_worktree / self.marker_path).exists())

    def test_claim_arriving_during_cancel_leaves_no_local_or_remote_cancellation(self):
        self._cancel_fixture()
        run = commands._verification_git

        def race(layout, *args, **kwargs):
            if args[0] == "push":
                self._control_record("claims", {"request_id": self.rid})
            return run(layout, *args, **kwargs)

        control = self.layout.control_worktree
        original = git(control, "rev-parse", "HEAD").stdout
        with patch.object(commands, "_verification_git", side_effect=race):
            self.assertIn("claimed", self._cancel(1))
        self.assertEqual(git(control, "rev-parse", "HEAD").stdout, original)
        self.assertFalse(git(control, "status", "--porcelain").stdout)
        self.assertFalse(git(control, "ls-tree", "origin/operator-control", "--", self.marker_path.as_posix()).stdout)

    def test_cancel_refuses_local_execution_and_trace_withholds_legacy_reason(self):
        self._cancel_fixture()
        receipt = dict(request_id=self.rid, state="cancelled", error="synthetic-private-reason")
        atomic_json(self.layout.state_dir / "ledger" / (self.rid + ".json"),
                    dict(state="terminal", receipt=receipt))
        self.assertIn("execution", self._cancel(1))
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(trace_request(self.rid, str(self.repo)), 0)
        self.assertNotIn("synthetic-private", output.getvalue())
        self.assertEqual(json.loads(output.getvalue())["ledger"]["receipt"]["state"], "cancelled")

    def _retry_receipt(self, state="failed"):
        return dict(schema_version=1, request_id=self.rid, operation=self.request["operation"],
                    request_fingerprint=request_fingerprint(self.request), state=state,
                    started_at_utc=self.request["issued_at_utc"], finished_at_utc=commands.datetime.now(commands.timezone.utc).isoformat(),
                    error="synthetic-private-failure")

    def _retry(self, code):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            self.assertEqual(retry_request(self.rid, str(self.repo)), code)
        self.assertNotIn("synthetic-private", output.getvalue())
        if code == 0:
            result = json.loads(output.getvalue())
            self.assertEqual(set(result), {"original_request_id", "new_request_id", "previous_state", "already_requested"})
            self.assertEqual(result["original_request_id"], self.rid)
            return result

    def _published_request(self, rid):
        remote = self.repo.parent / "origin.git"
        ref = f"operator-control:automation/do_again/requests/{rid}.json"
        return git(remote, "rev-parse", ref).stdout.strip(), json.loads(git(remote, "show", ref).stdout)

    def test_verification_and_retry_agree_on_wrapped_execution_ledger_size(self):
        self._cancel_fixture()
        receipt = self._retry_receipt()
        path = self.layout.state_dir / "ledger" / (self.rid + ".json")
        atomic_json(path, dict(state="terminal", receipt=receipt, request_fingerprint=request_fingerprint(self.request)))
        with path.open("ab") as stream:
            stream.write(b" " * (commands.LEDGER_RECORD_BYTES - path.stat().st_size))
        records = dict(requests=self.request, receipts=receipt)
        with patch.object(commands, "_verification_records", return_value=("a" * 40, records)):
            self.assertEqual(commands._verification_receipt(self.layout, self.request, 3)[1], receipt)
            commands._retry_guard(self.layout, self.request, receipt)
            with path.open("ab") as stream:
                stream.write(b" ")
            with self.assertRaises(OperatorError):
                commands._verification_receipt(self.layout, self.request, 3)
            with self.assertRaises(OperatorError):
                commands._retry_guard(self.layout, self.request, receipt)

    def test_retry_uses_fresh_id_and_links_original(self):
        self._cancel_fixture(args={"note": "synthetic-private-argument", "options": [1, False]})
        self._control_record("receipts", self._retry_receipt())
        original = self._published_request(self.rid)
        run = commands._verification_git
        pushes = []

        def lose_reply(layout, *args, **kwargs):
            result = run(layout, *args, **kwargs)
            if args[0] == "push":
                pushes.append(args[-1])
                raise subprocess.TimeoutExpired("git push", timeout=30)
            return result

        with patch.object(commands, "_verification_git", side_effect=lose_reply):
            first = self._retry(0)
            child = first["new_request_id"]
            self.assertNotEqual(child, self.rid)
            self.assertEqual(first["previous_state"], "failed")
            self.assertFalse(first["already_requested"])
            oid, clone = self._published_request(child)
            self.assertEqual(self._retry(0), dict(first, already_requested=True))
        self.assertEqual(len(pushes), 1)
        self.assertEqual(self._published_request(child), (oid, clone))
        self.assertEqual(self._published_request(self.rid), original)
        paths = git(self.repo.parent / "origin.git", "ls-tree", "-r", "--name-only", "operator-control",
                    "--", "automation/do_again/requests").stdout.splitlines()
        self.assertCountEqual([Path(p).stem for p in paths], [self.rid, child])
        self.assertEqual(clone["request_id"], child)
        for key in ("operation", "args", "limits", "expected"):
            self.assertEqual(clone[key], self.request[key])
        issued = commands.parse_utc(clone["issued_at_utc"])
        self.assertGreater(issued, commands.parse_utc(self.request["issued_at_utc"]))
        self.assertEqual(commands.parse_utc(clone["expires_at_utc"]) - issued, commands.timedelta(minutes=5))
        self.assertEqual(clone["continuation"]["acknowledged_receipts"], [self.rid])
        self.assertEqual(clone["continuation"]["goal_state"], "in_progress")

    def test_retry_allows_a_new_attempt_for_a_failed_child(self):
        self._cancel_fixture()
        self._control_record("receipts", self._retry_receipt("blocked"))
        parent = self.rid
        result = self._retry(0)
        self.assertEqual(result["previous_state"], "blocked")
        git(self.repo, "fetch", "origin", "refs/heads/operator-control")
        git(self.repo, "merge", "--ff-only", "FETCH_HEAD")
        self.rid = result["new_request_id"]
        _, self.request = self._published_request(self.rid)
        self._control_record("receipts", self._retry_receipt())
        next_id = self._retry(0)["new_request_id"]
        self.assertNotIn(next_id, {parent, self.rid})
        _, body = self._published_request(next_id)
        self.assertIn(self.rid, body["continuation"]["acknowledged_receipts"])

    def test_retry_refuses_ambiguous_replay(self):
        self._cancel_fixture()
        receipt = self._retry_receipt()
        legacy = {k: v for k, v in receipt.items() if k != "request_fingerprint"}
        before = commands.parse_utc(receipt["started_at_utc"]) - commands.timedelta(seconds=1)
        for invalid in (dict(receipt, state="blocked_ambiguous_replay"), dict(receipt, state="cancelled"),
                        dict(receipt, state="succeeded"), dict(receipt, request_id="unrelated-1234"),
                        dict(receipt, request_fingerprint="a" * 64), legacy,
                        dict(receipt, started_at_utc=before.isoformat()),
                        dict(receipt, finished_at_utc=before.isoformat()),
                        dict(receipt, finished_at_utc=commands.parse_utc(receipt["finished_at_utc"]).replace(tzinfo=None).isoformat())):
            with self.subTest(state=invalid["state"]):
                self._control_record("receipts", invalid)
                self._retry(1)
                self.assertEqual(git(self.repo.parent / "origin.git", "rev-parse", "operator-control").stdout,
                                 git(self.repo, "rev-parse", "HEAD").stdout)

    def test_retry_respects_valid_and_unresolved_stop_markers(self):
        self._cancel_fixture()
        self._control_record("receipts", self._retry_receipt())
        marker = dict(schema_version=1, request_id=self.rid, request_fingerprint=request_fingerprint(self.request),
                      state="cancelled_before_execution", reason="synthetic-private-reason",
                      cancelled_at_utc=self.request["issued_at_utc"])
        for row in (marker, dict(marker, request_fingerprint="b" * 64)):
            self._control_record("cancellations", row)
            self._retry(1)
            self.assertEqual(git(self.repo.parent / "origin.git", "rev-parse", "operator-control").stdout,
                             git(self.repo, "rev-parse", "HEAD").stdout)

    def test_retry_cannot_clone_a_one_request_read_fixture(self):
        self._cancel_fixture()
        self.request = commands.read_canary.request(self.rid, self.request["issued_at_utc"])
        self._control_record("requests", self.request)
        self._control_record("receipts", self._retry_receipt())
        self._retry(1)
        self.assertEqual(git(self.repo.parent / "origin.git", "rev-parse", "operator-control").stdout,
                         git(self.repo, "rev-parse", "HEAD").stdout)

    def test_legacy_retry_detected_before_a_second_child_is_published(self):
        self._cancel_fixture()
        self._control_record("receipts", self._retry_receipt())
        original, self.rid = self.rid, "retry-0123456789abcdef"
        previous = dict(self.request, request_id=self.rid, continuation=dict(
            acknowledged_receipts=[original], goal_state="in_progress"))
        self._control_record("requests", previous)
        self.rid = original
        self._retry(1)
        self.assertEqual(git(self.repo.parent / "origin.git", "rev-parse", "operator-control").stdout,
                         git(self.repo, "rev-parse", "HEAD").stdout)

    def test_retry_preserves_objective_and_drops_prior_ci_wait(self):
        self._cancel_fixture()
        self.request["continuation"] = dict(goal_id="goal-test", goal_state="waiting_for_ci",
                                            summary="Check the result", ci=dict(
                                                repository="example/source", head_sha="a" * 40,
                                                run_id=3, run_attempt=1))
        self._control_record("requests", self.request)
        terminal = self._retry_receipt()
        self._control_record("receipts", terminal)
        _, child = self._published_request(self._retry(0)["new_request_id"])
        self.assertEqual(child["retry_of"]["receipt_sha256"], request_fingerprint(terminal))
        self.assertEqual(child["continuation"]["summary"], "Check the result")
        self.assertNotIn("ci", child["continuation"])
        self.assertEqual(commands.validate_request(child, max_ttl_seconds=3600)["request_id"], child["request_id"])

    def test_retry_cannot_revive_a_paused_goal_hidden_by_an_unrelated_request(self):
        self._cancel_fixture()
        self.request["continuation"] = dict(goal_id="goal-original", goal_state="in_progress")
        self._control_record("requests", self.request)
        self._control_record("receipts", self._retry_receipt())
        original = self.rid
        for rid, goal, state in (("pause-old-goal", "goal-original", "paused"),
                                 ("other-request", "goal-other", "in_progress")):
            self.rid = rid
            row = commands._verification_request(rid, commands.datetime.now(commands.timezone.utc))
            row["continuation"] = dict(goal_id=goal, goal_state=state)
            self._control_record("requests", row)
        self.rid = original
        self._retry(1)
        self.assertEqual(git(self.repo.parent / "origin.git", "rev-parse", "operator-control").stdout,
                         git(self.repo, "rev-parse", "HEAD").stdout)

    def test_status_lookup_of_an_existing_retry_survives_a_later_stop_without_publication(self):
        self._cancel_fixture()
        self.request["continuation"] = dict(goal_id="goal-original", goal_state="in_progress")
        self._control_record("requests", self.request)
        self._control_record("receipts", self._retry_receipt())
        child = self._retry(0)["new_request_id"]
        git(self.repo, "fetch", "origin", "refs/heads/operator-control")
        git(self.repo, "merge", "--ff-only", "FETCH_HEAD")
        original, self.rid = self.rid, "new-stop-marker"
        stop = commands._verification_request(self.rid, commands.datetime.now(commands.timezone.utc))
        stop["continuation"] = dict(goal_id="goal-original", goal_state="paused")
        self._control_record("requests", stop)
        self.rid = original
        result = self._retry(0)
        self.assertTrue(result["already_requested"])
        self.assertEqual(result["new_request_id"], child)
        self.assertEqual(git(self.repo.parent / "origin.git", "rev-parse", "operator-control").stdout,
                         git(self.repo, "rev-parse", "HEAD").stdout)

    def test_isolated_cycle_rejects_ambiguous_or_oversized_file_before_worker(self):
        from do_again.core.control import CONTROL_RECORD_BYTES
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "plan.json"
            argv = ["do-again", "isolated-cycle", str(manifest), "--image", "test@sha256:" + "0" * 64,
                    "--output", tmp]
            for raw in (b'{"operation":"private-value","operation":"patch"}', b'{"metric":NaN}',
                        b"{}" + b" " * CONTROL_RECORD_BYTES):
                manifest.write_bytes(raw)
                error = io.StringIO()
                with (self.subTest(size=len(raw)), patch("sys.argv", argv), redirect_stderr(error),
                      patch("do_again.service.isolated_cycle.run_isolated_cycle") as worker):
                    self.assertEqual(main(), 1)
                    worker.assert_not_called()
                    self.assertNotIn("private-value", error.getvalue())

    def test_chats_cleanup_is_dry_run_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.make_repo(Path(tmp))
            payload = {
                "dry_run": True,
                "eligible_chat_ids": ["old"],
                "queued_chat_ids": [],
                "inventory": {"candidates": []},
                "queue": {"items": []},
            }
            output = io.StringIO()
            with patch(
                "do_again.cli.queue_verified_archives", return_value=payload
            ) as cleanup, patch(
                "sys.argv", ["do-again", "chats", "cleanup", str(repo)]
            ), redirect_stdout(output):
                rc = main()
            self.assertEqual(rc, 0)
            cleanup.assert_called_once()
            called_repo = cleanup.call_args.args[0]
            self.assertEqual(called_repo.resolve(), repo.resolve())
            self.assertEqual(cleanup.call_args.kwargs, {"candidate_ids": None, "apply": False})
            self.assertIn('"dry_run": true', output.getvalue())

    def test_chat_run_scopes_effects_and_reports_unresolved_or_absent_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.make_repo(Path(tmp))
            queue = {"items": [{"chat_id": "one", "state": "archived"},
                               {"chat_id": "two", "state": "archive_uncertain"}]}
            for candidate, expected in (("one", 0), ("two", 2), ("missing", 2), (None, 2)):
                argv = ["do-again", "chats", "run", str(repo)]
                if candidate:
                    argv.extend(["--candidate", candidate])
                with (self.subTest(candidate=candidate), patch("sys.argv", argv),
                      patch.object(cli, "process_archive_queue", return_value=queue) as run, redirect_stdout(io.StringIO())):
                    self.assertEqual(main(), expected)
                    self.assertEqual(run.call_args.kwargs["candidate_ids"], [candidate] if candidate else None)



    def test_browser_setting_only_changes_the_intended_table_and_preserves_comments(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        source = root / "do-again.toml"
        original = (b"[unrelated]\r\nbrowser = true\r\n[do_again]  # selected\r\n"
                    b" browser = true  # keep\r\n[extra]\r\nbrowser = true\r\n")
        source.write_bytes(original)
        cli._set_browser_enabled(root, False)
        expected = original.replace(b" browser = true  #", b" browser = false  #")
        self.assertEqual(source.read_bytes(), expected)
        with patch.object(cli, "replace_bytes", side_effect=AssertionError):
            cli._set_browser_enabled(root, False)
        os.link(source, root / "retained")
        with self.assertRaises(cli.ServiceError):
            cli._set_browser_enabled(root, True)
        self.assertEqual(source.read_bytes(), expected)

    def test_setup_no_browser_disables_existing_browser_setting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.make_repo(Path(tmp))
            fake_status = {"installed": False, "running": False}
            with patch("do_again.cli.service_status", return_value=fake_status):
                rc = setup_project(str(repo), install_background=False, browser=False)
            self.assertEqual(rc, 0)
            self.assertIn("browser = false", (repo / "do-again.toml").read_text())


    def test_list_projects_shows_service_and_shared_browser_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            repo = Path(tmp) / "example-project"
            repo.mkdir()
            runtime = home / "projects" / "abc123" / "runtime.json"
            runtime.parent.mkdir(parents=True)
            runtime.write_text(
                __import__("json").dumps(
                    {
                        "repo": str(repo),
                        "browser_enabled": True,
                    }
                ),
                encoding="utf-8",
            )
            output = io.StringIO()
            with (
                patch.dict(__import__("os").environ, {"DO_AGAIN_HOME": str(home)}),
                patch(
                    "do_again.cli.service_status",
                    return_value={"installed": True, "running": True},
                ),
                patch(
                    "do_again.cli.project_record",
                    return_value={"chat_url": "https://chatgpt.com/c/project"},
                ),
                patch(
                    "do_again.cli.browser_status",
                    return_value={"running": True, "mode": "headless", "port": 9223},
                ),
                patch(
                    "do_again.cli._find_chatgpt_target",
                    return_value=object(),
                ),
                redirect_stdout(output),
            ):
                rc = list_projects()
            self.assertEqual(rc, 0)
            text = output.getvalue()
            self.assertIn("example-project", text)
            self.assertIn("running", text)
            self.assertIn("headless", text)

    def test_primary_help_hides_low_level_legacy_commands(self) -> None:
        output = io.StringIO()
        with patch("sys.argv", ["do-again", "--help"]), redirect_stdout(output):
            with self.assertRaises(SystemExit):
                main()
        text = output.getvalue()
        self.assertIn("setup", text)
        self.assertIn("list", text)
        self.assertNotIn("Install or refresh", text)
        self.assertNotIn("Run the agent in the foreground", text)

    def test_bare_command_shows_start_here_hint(self) -> None:
        output = io.StringIO()
        with patch("sys.argv", ["do-again"]), redirect_stdout(output):
            rc = main()
        self.assertEqual(rc, 0)
        self.assertIn("Start here: do-again doctor", output.getvalue())

    def test_help_lists_setup(self) -> None:
        output = io.StringIO()
        with patch("sys.argv", ["do-again", "--help"]), redirect_stdout(output):
            with self.assertRaises(SystemExit) as exit_info:
                main()
        self.assertEqual(exit_info.exception.code, 0)
        text = output.getvalue()
        self.assertIn("setup", text)
        self.assertIn("start", text)
        self.assertIn("browser", text)


if __name__ == "__main__":
    unittest.main()
