from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from do_again.browser import cdp
from do_again.browser import runtime as browser
from do_again.service import daemon
from receipt_fixture import ReceiptSurface, terminal, transition_sender


class BrowserHardeningTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(browser.handoff, "rollover_head", return_value="a"*40))
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.env = patch.dict(os.environ, {"DO_AGAIN_HOME": str(self.root / "home")})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.target = cdp.Target("project", "https://chatgpt.com/c/project", "", "ws://127.0.0.1/project")

    def bind(self):
        return browser.register_project(self.repo, remote_url="https://github.com/example/repo.git", control_branch="operator-control", chat_url=self.target.url)

    def test_passive_probe_never_bootstraps_an_empty_home_or_session(self):
        with (patch.object(browser, "launch_browser") as launch,
              patch.object(browser, "wait_for_authenticated") as authenticate,
              patch.object(cdp, "create_target") as create,
              patch.object(cdp, "targets") as targets):
            self.assertIsNone(browser.running_port())
            self.assertFalse((self.root / "home").exists())
            launch.assert_not_called()
            authenticate.assert_not_called()
            create.assert_not_called()
            targets.assert_not_called()

    def test_missing_bound_tab_never_reuses_other_project(self):
        other = cdp.Target("other", "https://chatgpt.com/c/other", "", "ws://127.0.0.1/other")
        with patch.object(cdp, "targets", return_value=[other]):
            self.assertIsNone(browser._find_chatgpt_target(9223, self.target.url))

    def test_new_target_auth_is_verified_by_id_even_with_same_root_url(self):
        first = cdp.Target("first", browser.CHATGPT_URL, "", "ws://127.0.0.1/first")
        second = cdp.Target("second", browser.CHATGPT_URL, "", "ws://127.0.0.1/second")
        with patch.object(cdp, "targets", return_value=[first, second]), patch.object(browser, "page_status", return_value={"prompt": True, "login": False, "challenge": False, "busy": False, "limited": False, "binding_notice": "", "url": second.url}) as probe:
            target, _ = browser.wait_for_authenticated(9223, target=second)
        self.assertEqual(target.id, "second")
        probe.assert_called_once_with(second)

    def test_guest_composer_is_not_accepted_as_authenticated(self):
        with patch.object(cdp, "targets", return_value=[self.target]), patch.object(browser, "page_status", return_value={"prompt": True, "login": True}), patch.object(browser.time, "sleep"):
            with self.assertRaises(browser.BrowserAuthRequired):
                browser.wait_for_authenticated(9223, target=self.target, timeout=0.001)

    def test_incomplete_page_load_is_retryable_without_latching_auth_failure(self):
        with patch.object(cdp, "targets", return_value=[self.target]), patch.object(browser, "page_status", return_value={"prompt": False, "login": False, "challenge": False}), patch.object(browser.time, "sleep"):
            with self.assertRaises(browser.BrowserError) as error:
                browser.wait_for_authenticated(9223, target=self.target, timeout=0.001)
        self.assertNotIsInstance(error.exception, browser.BrowserAuthRequired)

    def test_occupied_port_is_not_reused_with_stale_state(self):
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            occupied = sock.getsockname()[1]
            browser.save_state({"pid": os.getpid(), "port": occupied})
            self.assertNotEqual(browser._select_port({"port": occupied}), occupied)

    def test_stale_pid_and_unrelated_cdp_are_never_closed(self):
        browser.save_state({"pid": os.getpid(), "port": 9223, "profile_dir": str(browser.browser_paths().profile), "browser_websocket_url": "ws://127.0.0.1:9223/devtools/browser/old"})
        saved = browser.load_state()
        with (patch.object(browser, "_pid_alive", return_value=True), patch.object(cdp, "WebSocket") as connect,
              patch.object(browser.os, "kill") as kill, patch.object(browser.subprocess, "Popen") as spawn):
            with self.assertRaises(browser.BrowserError):
                browser.stop_browser(force=True)
            with self.assertRaises(browser.BrowserError):
                browser.launch_browser("headless")
        self.assertEqual(browser.load_state(), saved)
        connect.assert_not_called()
        spawn.assert_not_called()
        kill.assert_not_called()

    def test_missing_launch_result_blocks_second_spawn(self):
        browser.save_state({"pid": None, "launching": True, "instance": "a" * 32, "port": 9223})
        with patch.object(browser.subprocess, "Popen") as spawn:
            with self.assertRaises(browser.BrowserError):
                browser.ensure_browser_running(verify_auth=False)
        spawn.assert_not_called()
        self.assertTrue(browser.load_state()["launching"])

    def test_browser_startup_failure_terminates_spawned_process(self):
        process = Mock(pid=123, returncode=None)
        process.poll.return_value = None
        binary = self.root / "chrome"
        binary.touch()
        with patch.object(browser, "discover_browser", return_value=binary), patch.object(browser, "_select_port", return_value=9223), patch.object(browser.subprocess, "Popen", return_value=process), patch.object(browser, "_wait_endpoint", side_effect=browser.BrowserError("failed")):
            with self.assertRaises(browser.BrowserError):
                browser.launch_browser("headless")
        process.terminate.assert_called_once()
        process.wait.assert_called_once_with(timeout=5)

    def test_live_long_running_lock_is_not_stolen(self):
        path = self.root / "lock"
        path.mkdir()
        (path / "owner.json").write_text(json.dumps({"pid": os.getpid()}))
        os.utime(path, (0, 0))
        with self.assertRaises(browser.BrowserError):
            with browser._file_lock(path, timeout=0):
                self.fail("stole a live lock")
        self.assertTrue(path.is_dir())

    def test_new_lock_without_owner_has_creation_grace(self):
        path = self.root / "lock"
        path.mkdir()
        with self.assertRaises(browser.BrowserError):
            with browser._file_lock(path, timeout=0):
                self.fail("stole an initializing lock")

    def test_dead_owner_lock_is_recovered(self):
        path = self.root / "lock"
        path.mkdir()
        (path / "owner.json").write_text(json.dumps({"pid": 999999999}))
        with browser._file_lock(path, timeout=0.1):
            self.assertEqual(json.loads((path / "owner.json").read_text())["pid"], os.getpid())
        self.assertFalse(path.exists())

    def test_two_threads_serialize_shared_browser_launch(self):
        running = threading.Event()
        launches = []
        barrier = threading.Barrier(2)
        errors = []

        def status(**kwargs):
            return {"running": running.is_set(), "port": 9223, "mode": "headless"}

        def launch(*args, **kwargs):
            launches.append(1)
            running.set()
            return status()

        def worker():
            try:
                barrier.wait(timeout=5)
                browser.ensure_browser_running(verify_auth=False)
            except Exception as exc:
                errors.append(exc)

        with patch.object(browser, "browser_status", side_effect=status), patch.object(browser, "launch_browser", side_effect=launch):
            threads = [threading.Thread(target=worker) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5)
            self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertEqual(len(launches), 1)

    def test_auth_failure_latches_until_interactive_setup(self):
        config = browser.load_config()
        config.update(authenticated=True, preferred_mode="auto", resolved_mode="headless")
        browser.save_config(config)
        with patch.object(browser, "browser_status", return_value={"running": True, "port": 9223, "mode": "headless"}), patch.object(browser, "wait_for_authenticated", side_effect=browser.BrowserAuthRequired("expired")), patch.object(browser, "stop_browser"), patch.object(browser, "launch_browser", return_value={"port": 9223}):
            with self.assertRaises(browser.BrowserAuthRequired):
                browser.ensure_browser_running()
        self.assertTrue(browser.load_config()["auth_required"])
        with patch.object(browser, "launch_browser") as launch:
            with self.assertRaises(browser.BrowserAuthRequired):
                browser.ensure_browser_running()
        launch.assert_not_called()

    def test_headless_launch_failure_automatically_uses_background(self):
        with patch.object(browser, "browser_status", side_effect=[{"running": False}, {"running": True, "port": 9223, "mode": "background"}]), patch.object(browser, "stop_browser"), patch.object(browser, "launch_browser", side_effect=[browser.BrowserError("headless startup failed"), {"port": 9223}]) as launch:
            status = browser.ensure_browser_running(verify_auth=False)
        self.assertEqual(status["mode"], "background")
        self.assertEqual([call.args[0] for call in launch.call_args_list], ["headless", "background"])
        self.assertEqual(browser.load_config()["resolved_mode"], "background")

    def test_explicit_mode_change_restarts_an_existing_browser(self):
        config = browser.load_config()
        config["preferred_mode"] = "background"
        browser.save_config(config)
        with patch.object(browser, "browser_status", side_effect=[{"running": True, "port": 9223, "mode": "headless"}, {"running": True, "port": 9223, "mode": "background"}]), patch.object(browser, "stop_browser") as stop, patch.object(browser, "launch_browser") as launch:
            self.assertEqual(browser.ensure_browser_running(verify_auth=False)["mode"], "background")
        stop.assert_called_once_with(force=True)
        self.assertEqual(launch.call_args.args[0], "background")

    def test_background_network_failure_does_not_mark_auth_expired(self):
        config = browser.load_config()
        config.update(authenticated=True, resolved_mode="background")
        browser.save_config(config)
        with patch.object(browser, "browser_status", return_value={"running": True, "port": 9223, "mode": "background"}), patch.object(browser, "wait_for_authenticated", side_effect=browser.BrowserError("network unavailable")):
            with self.assertRaises(browser.BrowserError):
                browser.ensure_browser_running()
        self.assertTrue(browser.load_config()["authenticated"])
        self.assertFalse(browser.load_config().get("auth_required", False))

    def test_repeated_setup_uses_authenticated_runtime_without_visible_launch(self):
        config = browser.load_config()
        config["authenticated"] = True
        browser.save_config(config)
        with patch.object(browser, "discover_browser", return_value=self.root / "chrome"), patch.object(browser, "ensure_browser_running", return_value={"mode": "headless"}), patch.object(browser, "launch_browser") as launch:
            self.assertEqual(browser.setup_browser(run_iteration_test=False)["mode"], "headless")
        launch.assert_not_called()

    def test_transient_self_test_error_does_not_reopen_visible_login(self):
        config = browser.load_config()
        config["authenticated"] = True
        browser.save_config(config)
        with patch.object(browser, "discover_browser", return_value=self.root / "chrome"), patch.object(browser, "ensure_browser_running", return_value={"mode": "headless"}), patch.object(browser, "browser_self_test", side_effect=browser.BrowserError("network timeout")), patch.object(browser, "launch_browser") as launch:
            with self.assertRaises(browser.BrowserError):
                browser.setup_browser(run_iteration_test=True)
        launch.assert_not_called()

    def test_assistant_text_strips_chatgpt_presentation_prefix(self):
        self.assertEqual(browser._normalize_assistant_text("ChatGPT said:\n\nDO_AGAIN_BROWSER_OK"),
                         "DO_AGAIN_BROWSER_OK")

    def test_assistant_text_does_not_strip_inline_chatgpt_said_content(self):
        value = "ChatGPT said: this is actual content"
        self.assertEqual(browser._normalize_assistant_text(value), value)

    def test_busy_conversation_keeps_receipt_pending_without_changing_composer(self):
        with patch.object(browser, "_assistant_snapshot", return_value={"busy": True}), patch.object(cdp, "insert_text") as insert:
            with self.assertRaises(browser.BrowserError):
                browser.send_message(self.target, "message")
        insert.assert_not_called()

    def test_lost_open_preserves_one_attempt_across_setup_and_process_exit(self):
        for bound in (False, True):
            for error in (SystemExit, cdp.CdpError):
                repo = self.repo / f"{bound}-{error.__name__}"
                repo.mkdir()
                args = dict(remote_url="example", control_branch="control")
                if bound:
                    browser.register_project(repo, chat_url=self.target.url, **args)
                with (
                    self.subTest(bound=bound, error=error),
                    patch.object(browser, "ensure_browser_running", return_value={"port": 1}),
                    patch.object(browser, "_find_chatgpt_target", return_value=None) as find,
                    patch.object(cdp, "create_target", side_effect=error("lost")) as create,
                    patch.object(browser, "wait_for_authenticated", return_value=(self.target, {})),
                    patch.object(browser, "send_message") as send,
                ):
                    with self.assertRaises(SystemExit if error is SystemExit else browser.BrowserSubmissionUncertain):
                        browser.ensure_project_chat(repo, **args)
                    for _ in range(2):
                        with self.assertRaises(browser.BrowserSubmissionUncertain):
                            browser.ensure_project_chat(repo, **args)
                    if bound:
                        find.return_value = self.target
                        self.assertEqual(browser.ensure_project_chat(repo, **args)["chat_url"], self.target.url)
                    create.assert_called_once()
                    send.assert_not_called()

    def test_verified_bound_open_can_be_repeated_after_a_later_browser_shutdown(self):
        record = self.bind()
        with (
            patch.object(browser, "ensure_browser_running", return_value={"port": 1}),
            patch.object(browser, "_find_chatgpt_target", return_value=None),
            patch.object(cdp, "create_target", return_value=self.target) as create,
            patch.object(browser, "wait_for_authenticated", return_value=(self.target, {})),
            patch.object(browser, "send_message") as send,
        ):
            for _ in range(2):
                browser.ensure_project_chat(self.repo, remote_url=record["remote_url"], control_branch=record["control_branch"])
            self.assertEqual(create.call_count, 2)
            send.assert_not_called()

    def test_unconfirmed_close_after_failed_probe_blocks_another_open(self):
        with (
            patch.object(browser, "ensure_browser_running", return_value={"port": 1}),
            patch.object(cdp, "create_target", return_value=self.target) as create,
            patch.object(browser, "wait_for_authenticated", side_effect=browser.BrowserError("probe")),
            patch.object(cdp, "close_target", return_value=False),
        ):
            for _ in range(2):
                with self.assertRaises(browser.BrowserSubmissionUncertain):
                    browser.ensure_project_chat(self.repo, remote_url="example", control_branch="control")
            create.assert_called_once()

    def test_ambiguous_or_rejected_bootstrap_never_creates_another_chat(self):
        new = cdp.Target("fresh", browser.CHATGPT_URL, "", "offline")
        for index, reply in enumerate((None, "quoted DO_AGAIN_PROJECT_READY")):
            repo = self.repo / str(index)
            repo.mkdir()

            def check_journal(proof):
                journal = browser._read_json(browser._bootstrap_transaction_path(repo))
                self.assertEqual(journal["state"], "dispatching")
                self.assertEqual(journal["successor_target_id"], new.id)
                if reply is None:
                    raise browser.BrowserSubmissionUncertain("lost")

            send = transition_sender(reply, "https://chatgpt.com/c/unknown", after_reserve=check_journal)
            with (
                patch.object(browser, "ensure_browser_running", return_value={"port": 1}),
                patch.object(browser, "wait_for_authenticated", return_value=(new, {})),
                patch.object(cdp, "create_target", return_value=new) as create,
                patch.object(browser, "send_message", side_effect=send) as sent,
                patch.object(cdp, "close_target"),
            ):
                for _ in range(3):
                    with self.assertRaises(browser.BrowserError):
                        browser.ensure_project_chat(repo, remote_url="example", control_branch="control")
                self.assertFalse(browser.project_record(repo).get("chat_url"))
                self.assertEqual((create.call_count, sent.call_count), (1, 1))

    def test_bootstrap_reopens_bound_transaction_without_sending_or_prompt_storage(self):
        new = cdp.Target("fresh", browser.CHATGPT_URL, "", "offline")
        url = "https://chatgpt.com/c/continuation"
        path = browser._bootstrap_transaction_path(self.repo)
        write = browser._atomic_json

        def crash(filename, value):
            if filename == path and value.get("state") == "bound":
                raise SystemExit("power loss")
            write(filename, value)

        send = transition_sender("DO_AGAIN_PROJECT_READY", url)

        def setup():
            return browser.ensure_project_chat(self.repo, remote_url="example", control_branch="control")

        live = cdp.Target("fresh", url, "", "offline")
        with (
            patch.object(browser, "ensure_browser_running", return_value={"port": 1}),
            patch.object(browser, "wait_for_authenticated", side_effect=[(new, {}), (live, {})]),
            patch.object(browser, "_find_chatgpt_target", return_value=live),
            patch.object(cdp, "create_target", return_value=new) as create,
            patch.object(browser, "send_message", side_effect=send) as sent,
        ):
            with patch.object(browser, "_atomic_json", side_effect=crash), self.assertRaises(SystemExit):
                setup()
            original = browser._read_json(path)
            self.assertEqual(original["state"], "acknowledged")
            self.assertNotIn("workspace bootstrap", path.read_text())
            write(path, dict(original, reply_sha256="f" * 64))
            with self.assertRaises(browser.BrowserSubmissionUncertain):
                setup()
            write(path, original)
            self.assertEqual(setup()["chat_url"], url)
            self.assertTrue(browser._read_json(path)["recovered_binding"])
            self.assertEqual((create.call_count, sent.call_count), (1, 1))
            browser._project_record_path(self.repo).unlink()
            with self.assertRaises(browser.BrowserSubmissionUncertain):
                setup()
            create.assert_called_once()

    def test_transition_requires_a_matching_durable_reservation_and_final_dispatch(self):
        new = cdp.Target("fresh", browser.CHATGPT_URL, "", "offline")
        for rollover in (False, True):
            for fault in ("no_callback", "lost_reservation", "different_route", "other_chat", "no_dispatch"):
                repo = self.repo / f"{rollover}-{fault}"
                repo.mkdir()
                record = browser.register_project(repo, remote_url="example", control_branch="control",
                                                  chat_url=self.target.url if rollover else None)
                path = (browser._rollover_transaction_path if rollover else browser._bootstrap_transaction_path)(repo)
                marker = "DO_AGAIN_HANDOFF_READY token" if rollover else "DO_AGAIN_PROJECT_READY"

                def send(target, message, **options):
                    if fault == "no_callback":
                        return dict(response=marker, chat_url="https://chatgpt.com/c/new")
                    reply = transition_sender(marker)(target, message, **options)
                    if fault == "lost_reservation":
                        path.unlink()
                    elif fault == "different_route":
                        options["evidence"]["observed_route"]["effort"] = "Low"
                    elif fault == "other_chat":
                        reply["chat_url"] = "https://chatgpt.com/c/unrelated"
                    else:
                        del reply["dispatch"]
                    return reply

                with (
                    self.subTest(rollover=rollover, fault=fault),
                    patch.object(browser, "ensure_browser_running", return_value={"port": 1}),
                    patch.object(browser, "wait_for_authenticated", return_value=(new, {})),
                    patch.object(browser.secrets, "token_hex", return_value="token"),
                    patch.object(cdp, "create_target", return_value=new) as create,
                    patch.object(browser, "send_message", side_effect=send) as sent,
                    patch.object(cdp, "close_target"),
                ):
                    for _ in range(2):
                        with self.assertRaises(browser.BrowserSubmissionUncertain):
                            if rollover:
                                browser._rollover_project_chat(repo, record, port=1, old_target=self.target)
                            else:
                                browser.ensure_project_chat(repo, remote_url="example", control_branch="control")
                        path.unlink(missing_ok=True)
                    self.assertEqual(browser.project_record(repo).get("chat_url"), record.get("chat_url"))
                    self.assertEqual((create.call_count, sent.call_count), (1, 1))

    def test_bootstrap_records_real_send_proof_and_blocks_changed_or_missing_binding(self):
        home = cdp.Target("fresh", browser.CHATGPT_URL, "", "offline")
        url = "https://chatgpt.com/c/continued"
        pin = dict(surface="Chat", model="GPT-6.2", effort="High")
        (self.repo / "do-again-chat-route.json").write_text(json.dumps(pin))
        before = dict(url=home.url, users=0, empty=True, focused=True, busy=False, submit_blocked=False,
                      matching_users=0, surfaces=["Chat"], controls=["GPT-6.2 High"])
        ready = dict(before, empty=False, matches=True)
        accepted = dict(before, users=1, accepted=True, url=url, matching_users=1, last_user_id="user-1")
        reply = dict(accepted, following=1, count=1, latest="DO_AGAIN_PROJECT_READY",
                     user_id="user-1", assistant_id="response-1")
        tx_path = browser._bootstrap_transaction_path(self.repo)
        record_path = browser._project_record_path(self.repo)

        def at_enter(target):
            tx = browser._read_json(tx_path)
            self.assertEqual(tx["state"], "dispatching")
            self.assertEqual(tx["handoff_token"], browser.project_record(self.repo)["pending_handoff_token"])
            self.assertEqual(tx["dispatch"]["observed_route"], pin)

        def setup():
            return browser.ensure_project_chat(self.repo, remote_url="example", control_branch="control")

        with (
            patch.object(browser, "ensure_browser_running", return_value={"port": 1}) as start,
            patch.object(browser, "wait_for_authenticated", return_value=(home, {})),
            patch.object(browser, "_assistant_snapshot", return_value={"busy": False, "count": 0}),
            patch.object(browser, "_context_limit_warning", return_value=""),
            patch.object(browser.time, "sleep"),
            patch.object(cdp, "create_target", return_value=home) as create,
            patch.object(cdp, "evaluate", side_effect=[before, ready, ready, ready, accepted, reply, reply]),
            patch.object(cdp, "insert_text"),
            patch.object(cdp, "press_enter", side_effect=at_enter) as enter,
        ):
            record = setup()
            tx = browser._read_json(tx_path)
            self.assertEqual(browser.project_route(self.repo), pin)
            self.assertEqual(tx["dispatch"]["accepted_chat_url"], url)
            for path, damaged in (
                (record_path, dict(record, chat_url="https://chatgpt.com/c/other", required_chat_route=None)),
                (tx_path, dict(tx, dispatch=dict(tx["dispatch"], observed_route=None))),
                (tx_path, dict(tx, reply_sha256="a" * 64)),
                (tx_path, None),
                (browser._owned_chat_registry_path(self.repo), None),
            ):
                previous = path.read_bytes()
                if damaged is None:
                    path.unlink()
                else:
                    browser._atomic_json(path, damaged)
                with self.assertRaises(browser.BrowserSubmissionUncertain):
                    setup()
                path.write_bytes(previous)
            self.assertEqual((start.call_count, create.call_count, enter.call_count), (1, 1, 1))
            record_path.unlink()
            tx_path.unlink()
            with self.assertRaises(browser.BrowserSubmissionUncertain):
                setup()
            create.assert_called_once()

    def test_later_rollover_checks_current_successor_and_keeps_previous_proof_until_reservation(self):
        home = cdp.Target("fresh", browser.CHATGPT_URL, "", "offline")
        with (
            patch.object(browser, "ensure_browser_running", return_value={"port": 1}),
            patch.object(cdp, "create_target", return_value=home) as create,
            patch.object(browser, "wait_for_authenticated", return_value=(home, {})),
            patch.object(browser, "queue_verified_archives"),
            patch.object(browser, "process_archive_queue", return_value={"items": []}),
            patch.object(cdp, "close_target", return_value=True),
            patch.object(browser, "send_message", side_effect=transition_sender("DO_AGAIN_PROJECT_READY")) as send,
        ):
            record = browser.ensure_project_chat(self.repo, remote_url="example", control_branch="control")
            for token in ("second", "third"):
                url = f"https://chatgpt.com/c/{token}"
                send.side_effect = transition_sender("DO_AGAIN_HANDOFF_READY " + token, url)
                with patch.object(browser.secrets, "token_hex", return_value=token):
                    _, record = browser._rollover_project_chat(self.repo, record, port=1)
                browser.check_project_target(self.repo, url, None)
                self.assertEqual(set(record["transition_proofs"]), {"bootstrap", "rollover"})
            path = browser._rollover_transaction_path(self.repo)
            before = path.read_bytes()
            send.side_effect = browser.BrowserError("idle check failed")
            with self.assertRaisesRegex(browser.BrowserError, "idle check"):
                browser._rollover_project_chat(self.repo, record, port=1)
            self.assertEqual(path.read_bytes(), before)
            browser.check_project_target(self.repo, url, None)
            Path(record["last_checkpoint_path"]).write_bytes(b"changed")
            with self.assertRaises(browser.BrowserSubmissionUncertain):
                browser.ensure_project_chat(self.repo, remote_url="example", control_branch="control")
            self.assertEqual((create.call_count, send.call_count), (4, 4))

    def test_bootstrap_exposes_only_the_safe_github_repository_identity(self):
        for remote in ("https://user:fake_password@github.com/Example/repo.git?fake_query#fake_fragment",
                       "git@github.com:Example/repo.git?fake_query#fake_fragment",
                       "ssh://user:fake_password@github.com/Example/repo.git?fake_query#fake_fragment"):
            prompt = browser._bootstrap_prompt(self.repo, remote, "control")
            self.assertIn("Repository: https://github.com/Example/repo.git\n", prompt)
            self.assertNotIn("fake_", prompt)
        for remote in ("https://fake_token@example.invalid/repo", "https://github.com/unsafe/path/fake_token"):
            self.assertNotIn("fake_", browser._bootstrap_prompt(self.repo, remote, "control"))

    def test_pinned_chat_cannot_silently_lose_its_route_or_change_control(self):
        route = self.repo / "do-again-chat-route.json"
        selected = dict(surface="Chat", model="GPT-6.2", effort="High")
        route.write_text(json.dumps(selected))
        record = self.bind()
        self.assertEqual(record["required_chat_route"], selected)
        route.unlink()
        with self.assertRaises(browser.BrowserError):
            browser.project_route(self.repo)
        route.write_text(json.dumps(dict(selected, effort="Low")))
        with self.assertRaises(browser.BrowserError):
            self.bind()
        route.write_text(json.dumps(selected))
        with patch.object(browser, "ensure_browser_running") as start, self.assertRaises(browser.BrowserError):
            browser.ensure_project_chat(self.repo, remote_url=record["remote_url"], control_branch="other")
        start.assert_not_called()

    def test_rejected_rollover_cannot_be_replayed_or_bypassed_when_pressure_drops(self):
        record = self.bind()
        new = cdp.Target("fresh", browser.CHATGPT_URL, "", "offline")

        reject = transition_sender("unverified", "https://chatgpt.com/c/rejected")

        with (
            patch.object(cdp, "create_target", return_value=new) as create,
            patch.object(browser, "wait_for_authenticated", return_value=(new, {})),
            patch.object(browser, "send_message", side_effect=reject) as send,
            patch.object(cdp, "close_target"),
        ):
            for _ in range(3):
                with self.assertRaises(browser.BrowserError):
                    browser._rollover_project_chat(self.repo, record, port=1, old_target=self.target)
            with self.assertRaises(browser.BrowserSubmissionUncertain):
                browser.notify_receipts(self.repo, [{"request_id": "test"}])
            self.assertEqual((create.call_count, send.call_count), (1, 1))
            self.assertEqual(browser.project_record(self.repo)["chat_url"], self.target.url)

    def test_failed_rollover_preserves_old_chat_binding(self):
        record = self.bind()
        new = cdp.Target("new", browser.CHATGPT_URL, "", "ws://127.0.0.1/new")
        with patch.object(cdp, "evaluate", return_value=[]), patch.object(cdp, "create_target", return_value=new), patch.object(browser, "wait_for_authenticated", return_value=(new, {})), patch.object(browser, "send_message", side_effect=transition_sender("unready")), patch.object(cdp, "close_target") as close:
            with self.assertRaises(browser.BrowserError):
                browser._rollover_project_chat(self.repo, record, port=9223, old_target=self.target)
        self.assertEqual(browser.project_record(self.repo)["chat_url"], self.target.url)
        close.assert_called_once_with(9223, "new")

    def test_rollover_transport_failure_closes_unbound_target(self):
        record = self.bind()
        new = cdp.Target("new", browser.CHATGPT_URL, "", "ws://127.0.0.1/new")
        with patch.object(cdp, "evaluate", return_value=[]), patch.object(cdp, "create_target", return_value=new), patch.object(browser, "wait_for_authenticated", return_value=(new, {})), patch.object(browser, "send_message", side_effect=browser.BrowserError("connection lost")), patch.object(cdp, "close_target") as close:
            with self.assertRaises(browser.BrowserError):
                browser._rollover_project_chat(self.repo, record, port=9223, old_target=self.target)
        self.assertEqual(browser.project_record(self.repo)["chat_url"], self.target.url)
        close.assert_called_once_with(9223, "new")

    def test_missing_chat_does_not_drop_durable_receipt(self):
        state = self.root / "state"
        path = daemon._queue_receipt(state, terminal("req-missing", state))
        with patch.object(browser, "ensure_browser_running", side_effect=AssertionError), patch.object(daemon.admission, "require_active", return_value={"goal_revision": "test", "epoch": 1}):
            with self.assertRaises(browser.BrowserError):
                daemon._drain_browser_outbox(self.repo, state)
        self.assertTrue(path.exists())

    def test_receipt_filename_cannot_escape_outbox(self):
        for request_id in ["../outside", "..", "/absolute", "a/b", "a\\b"]:
            with self.subTest(request_id=request_id), self.assertRaises(browser.BrowserError):
                daemon._queue_receipt(self.root, {"request_id": request_id})

    def test_lease_updates_preserve_rollover_binding(self):
        self.bind()
        browser.activate_project(self.repo)
        browser.register_project(self.repo, chat_url="https://chatgpt.com/c/rolled")
        browser.deactivate_project(self.repo)
        self.assertEqual(browser.project_record(self.repo)["chat_url"], "https://chatgpt.com/c/rolled")
        self.assertEqual(browser.active_projects(), [])

    def test_two_delivery_workers_send_each_receipt_once(self):
        self._concurrent_drain(set())

    def test_two_delivery_workers_recover_transient_release_failures(self):
        self._concurrent_drain({"browser_delivery.lock", "browser_outbox.lock"})

    def _concurrent_drain(self, deny_once):
        state = self.root / "state"
        daemon._queue_receipt(state, terminal("req-concurrent", state))
        surface = ReceiptSurface(self, self.repo)
        barrier = threading.Barrier(2)
        errors = []
        rename = Path.rename

        def deny_release(path, target):
            if path.name in deny_once and surface.enter.called and path.parent == state:
                deny_once.remove(path.name)
                raise PermissionError("temporary sharing conflict")
            return rename(path, target)

        def worker():
            try:
                barrier.wait(timeout=5)
                daemon._drain_browser_outbox(self.repo, state)
            except browser.BrowserSubmissionUncertain:
                pass
            except Exception as exc:
                errors.append(exc)

        with patch.object(Path, "rename", new=deny_release):
            threads = [threading.Thread(target=worker) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5)
            self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertFalse(deny_once)
        surface.notify.assert_called_once()
        surface.enter.assert_called_once()
        self.assertGreaterEqual(surface.answers.call_count, 2)
        self.assertEqual(daemon._pending_outbox(state), [])

    def test_context_limit_before_dispatch_rolls_over_once(self):
        self.bind()
        new = cdp.Target("new", "https://chatgpt.com/c/new", "", "offline")
        with (
            patch.object(browser, "ensure_browser_running", return_value={"port": 9223}),
            patch.object(browser, "_find_chatgpt_target", return_value=self.target),
            patch.object(browser, "wait_for_authenticated", return_value=(self.target, {})),
            patch.object(browser, "_page_contains", return_value=False),
            patch.object(browser, "_composer_state", return_value=dict(url=self.target.url, busy=False, empty=True)),
            patch.object(browser, "_context_limit_warning", side_effect=["", "maximum length"]),
            patch.object(browser, "_rollover_project_chat", return_value=(new, {"chat_url": new.url})) as rollover,
            patch.object(browser, "send_message", side_effect=[browser.BrowserError("limit"), {"response": "continued"}]) as send,
        ):
            self.assertEqual(browser.notify_receipt(self.repo, {"request_id": "req-after"})["response"], "continued")
        rollover.assert_called_once()
        self.assertEqual(send.call_count, 2)
        self.assertEqual(send.call_args.args[0], new)

    def test_rollover_preserves_draft_and_refuses_unknown_busy_or_changed_destination(self):
        self.bind()
        with (
            patch.object(browser, "ensure_browser_running", return_value={"port": 9223}),
            patch.object(browser, "_find_chatgpt_target", return_value=self.target),
            patch.object(browser, "_context_limit_warning", return_value="maximum length"),
            patch.object(browser, "_composer_state") as observe,
            patch.object(browser, "_rollover_project_chat") as rollover,
            patch.object(browser, "send_message") as send,
        ):
            for delta in (dict(busy=None), dict(busy=True), dict(empty=False), dict(url=self.target.url + "-other")):
                observe.return_value = dict(url=self.target.url, busy=False, empty=True) | delta
                with self.subTest(delta=delta), self.assertRaises(browser.BrowserError):
                    browser.notify_receipt(self.repo, {"request_id": "waiting"})
        send.assert_not_called()
        rollover.assert_not_called()

    def test_rollover_failed_ack_preserves_binding_and_persists_failed_transaction(self):
        record = self.bind()
        new = cdp.Target("new", browser.CHATGPT_URL, "", "ws://127.0.0.1/new")
        with patch.object(browser, "_build_rollover_checkpoint", return_value={
            "handoff_token": "fixedtoken", "project": "repo", "completed_request_ids": [],
            "pending_request_ids": [], "receipts": {}, "next_action": "continue"
        }), patch.object(browser.secrets, "token_hex", return_value="fixedtoken"), patch.object(
            cdp, "create_target", return_value=new
        ), patch.object(
            browser, "wait_for_authenticated", return_value=(new, {})
        ), patch.object(
            browser, "send_message",
            side_effect=transition_sender("wrong marker")
        ), patch.object(cdp, "close_target") as close:
            with self.assertRaisesRegex(browser.BrowserError, "handoff token"):
                browser._rollover_project_chat(self.repo, record, port=9223, old_target=self.target)
        self.assertEqual(browser.project_record(self.repo)["chat_url"], self.target.url)
        tx = browser._read_json(browser._rollover_transaction_path(self.repo))
        self.assertEqual(tx["state"], "failed")
        self.assertEqual(tx["predecessor_chat_url"], self.target.url)
        close.assert_called_once_with(9223, "new")

    def test_successful_rollover_records_owned_successor_before_binding(self):
        record = self.bind()
        browser._record_owned_chat(self.repo, self.target.url, created_reason="bootstrap")
        new = cdp.Target("new", browser.CHATGPT_URL, "", "ws://127.0.0.1/new")
        helper = cdp.Target("helper", self.target.url, "", "offline")
        idle = dict(url=self.target.url, busy=False, empty=True, users=3, last_user_id="prior-user")
        checkpoint = {
            "handoff_token": "fixedtoken", "project": "repo", "completed_request_ids": [],
            "pending_request_ids": [], "receipts": {}, "next_action": "continue"
        }
        with patch.object(browser, "_build_rollover_checkpoint", return_value=checkpoint), patch.object(
            browser.secrets, "token_hex", return_value="fixedtoken"
        ), patch.object(cdp, "create_target", side_effect=[new, helper]), patch.object(
            browser, "wait_for_authenticated", side_effect=[(new, {}), (helper, {})]
        ), patch.object(
            browser, "send_message",
            side_effect=transition_sender("DO_AGAIN_HANDOFF_READY fixedtoken")
        ), patch.object(
            browser, "_composer_state", return_value=idle
        ), patch.object(
            browser, "ensure_browser_running", return_value={"port": 9223}
        ), patch.object(cdp, "targets", return_value=[self.target, helper]), patch.object(
            cdp, "evaluate", side_effect=["opened_menu", "archive_confirmed"]
        ) as actions, patch.object(browser.archive, "time"), patch.object(cdp, "close_target") as close:
            _, updated = browser._rollover_project_chat(
                self.repo, record, port=9223, old_target=self.target
            )
        self.assertEqual(updated["chat_url"], "https://chatgpt.com/c/new")
        tx = browser._read_json(browser._rollover_transaction_path(self.repo))
        self.assertEqual(tx["state"], "bound")
        self.assertEqual(tx["archive_state"], "archived")
        self.assertEqual([call.args[0] for call in actions.call_args_list], [helper, helper])
        item, = browser.archive_queue_status(self.repo)["items"]
        self.assertRegex(item["predecessor_sha256"], r"^[0-9a-f]{64}$")
        self.assertNotIn("prior-user", json.dumps(item))
        self.assertEqual([call.args for call in close.call_args_list], [(9223, "helper"), (9223, "project")])
        registry = browser._read_json(browser._owned_chat_registry_path(self.repo))
        successor = next(row for row in registry["chats"] if row["chat_id"] == "new")
        self.assertEqual(successor["handoff_token"], "fixedtoken")

    def test_rollover_pressure_uses_configured_character_threshold(self):
        with patch.object(browser, "_context_limit_warning", return_value=""), patch.object(
            browser, "load_config", return_value={"rollover_char_threshold": 50000}
        ), patch.object(browser, "_conversation_pressure_chars", return_value=50000):
            self.assertTrue(browser._rollover_needed(self.target))
        with patch.object(browser, "_context_limit_warning", return_value=""), patch.object(
            browser, "load_config", return_value={"rollover_char_threshold": 50000}
        ), patch.object(browser, "_conversation_pressure_chars", return_value=49999):
            self.assertFalse(browser._rollover_needed(self.target))

    def test_checkpoint_is_grounded_in_control_requests_and_receipt_hashes(self):
        home = self.root / "home"
        with patch.dict(os.environ, {"DO_AGAIN_HOME": str(home)}):
            control = home / "projects" / browser._project_key(self.repo) / "control"
            requests = control / "automation/do_again/requests"
            receipts = control / "automation/do_again/receipts"
            requests.mkdir(parents=True)
            receipts.mkdir(parents=True)
            (requests / "request-one.json").write_text("{}")
            (requests / "request-two.json").write_text("{}")
            (receipts / "request-one.json").write_text(
                json.dumps({"request_id": "request-one", "state": "succeeded"})
            )
            record = browser.register_project(
                self.repo,
                remote_url="https://github.com/example/repo.git",
                control_branch="operator-control",
                chat_url=self.target.url,
            )
            cp = browser._build_rollover_checkpoint(
                self.repo, record, token="checkpoint-token"
            )
        self.assertEqual(cp["completed_request_ids"], ["request-one"])
        self.assertEqual(cp["pending_request_ids"], ["request-two"])
        self.assertEqual(cp["receipts"]["request-one"]["state"], "succeeded")
        self.assertEqual(len(cp["receipts"]["request-one"]["sha256"]), 64)




    def test_rollover_requires_exact_handoff_response_not_containment(self):
        record = self.bind()
        new = cdp.Target("new", browser.CHATGPT_URL, "", "ws://127.0.0.1/new")
        checkpoint = {
            "handoff_token": "fixedtoken", "project": "repo", "completed_request_ids": [],
            "pending_request_ids": [], "receipts": {}, "next_action": "continue"
        }
        with patch.object(browser, "_build_rollover_checkpoint", return_value=checkpoint), patch.object(
            browser.secrets, "token_hex", return_value="fixedtoken"
        ), patch.object(cdp, "create_target", return_value=new), patch.object(
            browser, "wait_for_authenticated", return_value=(new, {})
        ), patch.object(
            browser, "send_message",
            side_effect=transition_sender("prefix DO_AGAIN_HANDOFF_READY fixedtoken suffix")
        ), patch.object(cdp, "close_target"):
            with self.assertRaisesRegex(browser.BrowserError, "handoff token"):
                browser._rollover_project_chat(self.repo, record, port=9223, old_target=self.target)

    def test_rollover_prompt_has_only_handoff_readiness_instruction(self):
        record = self.bind()
        new = cdp.Target("new", browser.CHATGPT_URL, "", "ws://127.0.0.1/new")
        checkpoint = {
            "handoff_token": "fixedtoken", "project": "repo", "completed_request_ids": [],
            "pending_request_ids": [], "receipts": {}, "next_action": "continue"
        }
        captured = {}
        def send(target, prompt, **kwargs):
            captured["prompt"] = prompt
            return transition_sender("DO_AGAIN_HANDOFF_READY fixedtoken")(target, prompt, **kwargs)
        with patch.object(browser, "_build_rollover_checkpoint", return_value=checkpoint), patch.object(
            browser.secrets, "token_hex", return_value="fixedtoken"
        ), patch.object(cdp, "create_target", return_value=new), patch.object(
            browser, "wait_for_authenticated", return_value=(new, {})
        ), patch.object(browser, "send_message", side_effect=send), patch.object(
            browser, "process_archive_queue", return_value={"items": []}
        ), patch.object(cdp, "close_target"):
            successor, _ = browser._rollover_project_chat(self.repo, record, port=9223, old_target=self.target)
        self.assertEqual(successor.url, "https://chatgpt.com/c/new")
        self.assertNotIn("Reply exactly: DO_AGAIN_PROJECT_READY", captured["prompt"])
        self.assertIn("reply exactly: DO_AGAIN_HANDOFF_READY fixedtoken", captured["prompt"])

    def test_checkpoint_transfer_is_bounded_but_durable_checkpoint_retains_full_history(self):
        checkpoint = {
            "schema_version": 1,
            "handoff_token": "t",
            "project": "repo",
            "completed_request_ids": [f"done-{i}" for i in range(100)],
            "pending_request_ids": [f"pending-{i}" for i in range(75)],
            "receipts": {f"done-{i}": {"state": "succeeded", "sha256": str(i)} for i in range(100)},
            "unresolved_issues": [{"request_id": f"bad-{i}", "state": "failed"} for i in range(30)],
            "durable_checkpoint_path": "/tmp/full.json",
        }
        view = browser._checkpoint_transfer_view(checkpoint)
        self.assertEqual(len(view["completed_request_ids"]), 40)
        self.assertEqual(view["completed_request_count"], 100)
        self.assertEqual(len(view["pending_request_ids"]), 40)
        self.assertEqual(view["pending_request_count"], 75)
        self.assertEqual(len(view["unresolved_issues"]), 20)
        self.assertEqual(view["durable_checkpoint_path"], "/tmp/full.json")

    def test_rollover_archive_failure_does_not_undo_successful_binding(self):
        record = self.bind()
        browser._record_owned_chat(self.repo, self.target.url, created_reason="bootstrap")
        new = cdp.Target("new", browser.CHATGPT_URL, "", "ws://127.0.0.1/new")
        checkpoint = {
            "handoff_token": "fixedtoken", "project": "repo", "completed_request_ids": [],
            "pending_request_ids": [], "receipts": {}, "next_action": "continue"
        }
        with patch.object(browser, "_build_rollover_checkpoint", return_value=checkpoint), patch.object(
            browser.secrets, "token_hex", return_value="fixedtoken"
        ), patch.object(cdp, "create_target", return_value=new), patch.object(
            browser, "wait_for_authenticated", return_value=(new, {})
        ), patch.object(
            browser, "send_message",
            side_effect=transition_sender("DO_AGAIN_HANDOFF_READY fixedtoken")
        ), patch.object(
            browser, "_composer_state", return_value=dict(
                url=self.target.url, busy=False, empty=True, users=3, last_user_id="prior-user"
            )
        ), patch.object(browser, "queue_verified_archives"), patch.object(
            browser, "process_archive_queue", side_effect=browser.BrowserError("archive ui changed")
        ), patch.object(cdp, "close_target"):
            _, updated = browser._rollover_project_chat(self.repo, record, port=9223, old_target=self.target)
        self.assertEqual(updated["chat_url"], "https://chatgpt.com/c/new")
        tx = browser._read_json(browser._rollover_transaction_path(self.repo))
        self.assertEqual(tx["state"], "bound")
        self.assertEqual(tx["archive_state"], "retry")
        self.assertIn("archive ui changed", tx["archive_error"])

    def test_historical_verification_provenance_is_persisted(self):
        chat_id = "historical-owned"
        with patch.object(browser, "_all_bound_chat_ids", return_value=set()), patch.object(
            browser, "_candidate_receipt_evidence", return_value=[{"receipt": "x"}]
        ), patch.object(browser, "ensure_browser_running", return_value={"port": 9223}), patch.object(
            browser, "_verify_historical_chat_ownership", return_value={"owned": True}
        ):
            result = browser.verify_candidate_chat(self.repo, chat_id)
        self.assertTrue(result["verified"])
        registry = browser._read_json(browser._owned_chat_registry_path(self.repo))
        row = next(row for row in registry["chats"] if row["chat_id"] == chat_id)
        self.assertEqual(row["verified_from"], "bootstrap_markers_and_receipts")
        self.assertTrue(row["verified_utc"])

    def test_historical_ownership_requires_one_paired_project_header_and_reply(self):
        record = self.bind()
        header = (f"Do Again automation workspace bootstrap.\n\nProject: {self.repo.name}\n"
                  f"Repository: {record['remote_url']}\nControl branch: operator-control")
        args = dict(repo=self.repo, remote_url=record["remote_url"], control_branch="operator-control")
        with patch.object(browser, "_bootstrap_acknowledged", side_effect=[True, False]) as proof:
            self.assertTrue(browser._chat_has_bootstrap_markers(self.target, **args))
            proof.assert_called_once_with(self.target, header)
            self.assertFalse(browser._chat_has_bootstrap_markers(self.target, **args))

    def test_dedicated_browser_history_candidates_require_live_content_verification(self):
        self.bind()
        history = browser.browser_paths().profile / "Default" / "History"
        history.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(history)) as connection:
            connection.execute("CREATE TABLE urls (url TEXT, last_visit_time INTEGER)")
            connection.executemany(
                "INSERT INTO urls VALUES (?, ?)",
                [
                    ("https://chatgpt.com/c/project", 3),
                    ("https://chatgpt.com/c/unbound", 2),
                    ("https://example.com/c/unrelated", 1),
                ],
            )
            connection.commit()
        with patch.object(browser, "_candidate_receipt_evidence", return_value=[]):
            inventory = browser.chat_cleanup_inventory(self.repo)
            dry_run = browser.queue_verified_archives(self.repo, apply=True)
        candidates = {row["chat_id"]: row for row in inventory["candidates"]}
        self.assertEqual(set(candidates), {"project", "unbound"})
        self.assertTrue(candidates["project"]["active_bound"])
        self.assertFalse(candidates["project"]["eligible"])
        self.assertFalse(candidates["unbound"]["eligible"])
        self.assertEqual(candidates["unbound"]["historical_evidence"], ["dedicated_browser_history"])
        self.assertEqual(dry_run["queued_chat_ids"], [])
        with patch.object(browser, "_candidate_receipt_evidence", return_value=[]), patch.object(
            browser, "ensure_browser_running", return_value={"port": 9223}
        ), patch.object(
            browser, "_verify_historical_chat_ownership", return_value={"owned": True}
        ):
            verified = browser.verify_candidate_chat(self.repo, "unbound")
        self.assertTrue(verified["verified"])
        self.assertEqual(verified["reason"], "bootstrap_markers_and_history")
        queued = browser.queue_verified_archives(self.repo, apply=True)
        self.assertEqual(queued["queued_chat_ids"], ["unbound"])

    def test_invalid_browser_history_fails_closed_without_blocking_inventory(self):
        self.bind()
        history = browser.browser_paths().profile / "Default" / "History"
        history.parent.mkdir(parents=True, exist_ok=True)
        history.write_bytes(b"not-sqlite")
        with patch.object(browser, "_candidate_receipt_evidence", return_value=[]):
            inventory = browser.chat_cleanup_inventory(self.repo)
        self.assertEqual(inventory["candidates"], [])

    def test_historical_chat_candidates_are_discovered_but_not_automatically_archived(self):
        record = self.bind()
        record["previous_chat_url"] = "https://chatgpt.com/c/previous"
        browser._atomic_json(browser._project_record_path(self.repo), record)
        browser._atomic_json(
            browser._rollover_transaction_path(self.repo),
            {"predecessor_chat_url": "https://chatgpt.com/c/rollover"},
        )
        browser._atomic_json(
            browser._checkpoint_path(self.repo, "old"),
            {"repo": str(self.repo.resolve()), "active_chat_url": "https://chatgpt.com/c/checkpoint"},
        )
        browser._atomic_json(
            browser._checkpoint_path(self.repo, "unrelated"),
            {"repo": "/other/repo", "active_chat_url": "https://chatgpt.com/c/stranger"},
        )
        with patch.object(browser, "_candidate_receipt_evidence", return_value=[]):
            inventory = browser.chat_cleanup_inventory(self.repo)
            cleanup = browser.queue_verified_archives(self.repo, apply=True)
        candidates = {row["chat_id"]: row for row in inventory["candidates"]}
        self.assertEqual(set(candidates), {"previous", "rollover", "checkpoint"})
        self.assertTrue(all(not row["eligible"] for row in candidates.values()))
        self.assertTrue(all(row["reason"] == "needs_content_verification" for row in candidates.values()))
        self.assertEqual(cleanup["queued_chat_ids"], [])
        self.assertEqual(cleanup["queue"]["items"], [])

    def test_invalid_historical_checkpoint_does_not_block_cleanup_inventory(self):
        record = self.bind()
        record["previous_chat_url"] = "https://chatgpt.com/c/prior"
        browser._atomic_json(browser._project_record_path(self.repo), record)
        damaged = browser._checkpoint_path(self.repo, "damaged")
        damaged.parent.mkdir(parents=True, exist_ok=True)
        damaged.write_text("invalid-json", encoding="utf-8")
        with patch.object(browser, "_candidate_receipt_evidence", return_value=[]):
            inventory = browser.chat_cleanup_inventory(self.repo)
        self.assertEqual([row["chat_id"] for row in inventory["candidates"]], ["prior"])

    def test_historical_checkpoint_can_be_verified_without_receipt_ids(self):
        self.bind()
        browser._atomic_json(
            browser._checkpoint_path(self.repo, "verified"),
            {"repo": str(self.repo.resolve()), "active_chat_url": "https://chatgpt.com/c/historical"},
        )
        with patch.object(browser, "_candidate_receipt_evidence", return_value=[]), patch.object(
            browser, "ensure_browser_running", return_value={"port": 9223}
        ), patch.object(
            browser, "_verify_historical_chat_ownership", return_value={"owned": True}
        ):
            result = browser.verify_candidate_chat(self.repo, "historical")
        self.assertTrue(result["verified"])
        self.assertEqual(result["reason"], "bootstrap_markers_and_history")
        self.assertEqual(result["historical_evidence"], ["checkpoint:verified.json"])
        registry = browser._read_json(browser._owned_chat_registry_path(self.repo))
        self.assertEqual(registry["chats"][0]["verified_from"], "bootstrap_markers_and_history")

    def test_historical_reference_is_not_enough_without_bootstrap_markers(self):
        self.bind()
        browser._atomic_json(
            browser._rollover_transaction_path(self.repo),
            {"predecessor_chat_url": "https://chatgpt.com/c/unverified"},
        )
        with patch.object(browser, "_candidate_receipt_evidence", return_value=[]), patch.object(
            browser, "ensure_browser_running", return_value={"port": 9223}
        ), patch.object(
            browser, "_verify_historical_chat_ownership", return_value={"owned": False}
        ):
            result = browser.verify_candidate_chat(self.repo, "unverified")
        self.assertFalse(result["verified"])
        self.assertEqual(result["reason"], "bootstrap_markers_missing")
        self.assertEqual(browser._read_json(browser._owned_chat_registry_path(self.repo)), {})

    def test_cleanup_inventory_excludes_active_bound_and_unverified_candidates(self):
        self.bind()
        browser._record_owned_chat(
            self.repo, self.target.url, created_reason="bootstrap"
        )
        other = "11111111-2222-3333-4444-555555555555"
        directory = browser._control_worktree_for_repo(self.repo) / "automation/do_again/receipts"
        directory.mkdir(parents=True)
        (directory / "x.json").write_text(json.dumps({"chat_url": f"https://chatgpt.com/c/{other}"}))
        inventory = browser.chat_cleanup_inventory(self.repo, candidate_ids=[other])
        owned = next(row for row in inventory["candidates"] if row["chat_id"] == "project")
        candidate = next(row for row in inventory["candidates"] if row["chat_id"] == other)
        self.assertTrue(owned["ownership_verified"])
        self.assertTrue(owned["active_bound"])
        self.assertFalse(owned["eligible"])
        self.assertFalse(candidate["ownership_verified"])
        self.assertEqual([row["receipt"] for row in candidate["evidence"]], ["x.json"])
        self.assertFalse(candidate["eligible"])
        self.assertEqual(candidate["reason"], "needs_content_verification")

    def test_inspecting_an_empty_project_creates_no_browser_state(self):
        self.assertEqual(browser.chat_cleanup_inventory(self.repo)["candidates"], [])
        self.assertEqual(browser.archive_queue_status(self.repo)["items"], [])
        self.assertFalse(browser.browser_paths().root.exists())

    def test_lost_archive_tab_opening_cannot_repeat_on_queue_reentry(self):
        self.bind()
        for expected, failure in (("opening", SystemExit("crash")), ("opening_uncertain", cdp.CdpError("lost"))):
            tab = self.archive_tab(expected)
            scope = dict(candidate_ids=[tab.id])
            browser.queue_verified_archives(self.repo, apply=True, **scope)
            with (
                patch.object(browser, "ensure_browser_running", return_value={"port": 1}),
                patch.object(cdp, "create_target", side_effect=failure) as create,
                patch.object(browser, "_archive_chat_via_ui") as archive,
            ):
                if isinstance(failure, SystemExit):
                    with self.assertRaises(SystemExit):
                        browser.process_archive_queue(self.repo, **scope)
                for _ in range(2):
                    browser.queue_verified_archives(self.repo, apply=True, **scope)
                    item = browser.process_archive_queue(self.repo, **scope)["items"][-1]
                    self.assertEqual((item["state"], item["attempts"]), (expected, 1))
                create.assert_called_once()
                archive.assert_not_called()

    def test_cleanup_dry_run_never_writes_queue(self):
        self.bind()
        old = "https://chatgpt.com/c/old-owned"
        browser._record_owned_chat(self.repo, old, created_reason="rollover")
        result = browser.queue_verified_archives(self.repo, apply=False)
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["eligible_chat_ids"], ["old-owned"])
        self.assertEqual(result["queued_chat_ids"], [])
        self.assertFalse(browser._archive_queue_path(self.repo).exists())

    def test_cleanup_apply_is_idempotent_for_verified_owned_inactive_chat(self):
        self.bind()
        old = "https://chatgpt.com/c/old-owned"
        browser._record_owned_chat(self.repo, old, created_reason="rollover")
        first = browser.queue_verified_archives(self.repo, apply=True)
        second = browser.queue_verified_archives(self.repo, apply=True)
        self.assertEqual(first["queued_chat_ids"], ["old-owned"])
        self.assertEqual(second["queued_chat_ids"], [])
        queue = browser.archive_queue_status(self.repo)
        self.assertEqual(len(queue["items"]), 1)
        self.assertEqual(queue["items"][0]["state"], "pending")



    def test_verify_candidate_rejects_active_chat_before_browser_open(self):
        self.bind()
        with patch.object(browser, "ensure_browser_running") as ensure:
            result = browser.verify_candidate_chat(self.repo, "project")
        self.assertFalse(result["verified"])
        self.assertEqual(result["reason"], "currently_bound")
        ensure.assert_not_called()

    def test_verify_candidate_requires_receipt_corroboration(self):
        with patch.object(browser, "_candidate_receipt_evidence", return_value=[]), patch.object(
            browser, "ensure_browser_running"
        ) as ensure:
            result = browser.verify_candidate_chat(self.repo, "historical")
        self.assertFalse(result["verified"])
        self.assertEqual(result["reason"], "no_corroborating_receipts_or_history")
        ensure.assert_not_called()

    def test_archive_queue_blocks_unowned_and_active_without_ui_mutation(self):
        self.bind()
        queue_path = browser._archive_queue_path(self.repo)
        browser._atomic_json(queue_path, {
            "schema_version": 1,
            "items": [
                {"chat_id": "project", "chat_url": self.target.url, "state": "pending", "attempts": 0},
                {"chat_id": "stranger", "chat_url": "https://chatgpt.com/c/stranger", "state": "pending", "attempts": 0},
            ],
        })
        browser._record_owned_chat(self.repo, self.target.url, created_reason="bootstrap")
        with patch.object(browser, "ensure_browser_running", return_value={"port": 9223}), patch.object(
            cdp, "create_target"
        ) as create:
            result = browser.process_archive_queue(self.repo)
        states = {row["chat_id"]: row["state"] for row in result["items"]}
        self.assertEqual(states["project"], "blocked_active")
        self.assertEqual(states["stranger"], "blocked_unowned")
        create.assert_not_called()

    def archive_tab(self, identity="old"):
        url = "https://chatgpt.com/c/" + identity
        browser._record_owned_chat(self.repo, url, created_reason="rollover")
        return cdp.Target(identity, url, "", "offline")

    def test_queued_rollover_rechecks_predecessor_at_click_and_holds_drift_across_retry(self):
        self.bind()
        for change in ("draft", "busy", "turn", "missing", "replacement", "duplicate"):
            old = self.archive_tab(change)
            helper = cdp.Target("helper", old.url, "", "offline")
            extra = cdp.Target("other", old.url, "", "offline")
            tabs = [old, helper]
            idle = dict(url=old.url, busy=False, empty=True, users=3, last_user_id="prior-user")

            def after_menu_opens(delay):
                if change == "missing":
                    tabs.remove(old)
                elif change == "replacement":
                    tabs[0] = extra
                elif change == "duplicate":
                    tabs.append(extra)
                else:
                    idle.update({"draft": {"empty": False}, "busy": {"busy": True},
                                 "turn": {"last_user_id": "different-user"}}[change])

            with (
                self.subTest(change=change),
                patch.object(browser, "_composer_state", return_value=idle),
                patch.object(browser, "ensure_browser_running", return_value={"port": 9223}),
                patch.object(cdp, "create_target", return_value=helper),
                patch.object(browser, "wait_for_authenticated", return_value=(helper, {})),
                patch.object(cdp, "targets", return_value=tabs),
                patch.object(browser.archive, "time") as clock,
                patch.object(cdp, "evaluate", side_effect=["opened_menu", "archive_confirmed"]) as actions,
                patch.object(cdp, "close_target") as close,
            ):
                clock.sleep.side_effect = after_menu_opens
                scope = {"candidate_ids": [old.id]}
                browser.queue_verified_archives(self.repo, apply=True, **scope)
                browser.queue_verified_archives(
                    self.repo, apply=True, predecessor_sha256=browser._predecessor_fingerprint(old, old.url), **scope
                )
                for _ in range(2):
                    browser.queue_verified_archives(self.repo, apply=True, **scope)
                    item = browser.process_archive_queue(self.repo, **scope)["items"][-1]
                    self.assertEqual(item["state"], "blocked_changed")
                actions.assert_called_once()
                self.assertIn(browser.archive._OPEN, actions.call_args.args[1])
                close.assert_called_once_with(9223, helper.id)

    def test_scoped_archive_skips_all_other_chats_and_holds_a_lost_click(self):
        self.bind()
        first, second = self.archive_tab(), self.archive_tab("earlier")
        with patch.object(browser, "_historical_chat_evidence") as scan:
            for candidate in (second, first):
                result = browser.queue_verified_archives(self.repo, candidate_ids=[candidate.id], apply=True)
                self.assertEqual(result["eligible_chat_ids"], [candidate.id])
                self.assertEqual(result["queued_chat_ids"], [candidate.id])
        scan.assert_not_called()

        def interrupt(target, *, recheck):
            recheck()
            self.assertEqual(browser.archive_queue_status(self.repo)["items"][1]["state"], "dispatching")
            raise browser.BrowserSubmissionUncertain("lost click response")

        with (
            patch.object(browser, "ensure_browser_running", return_value={"port": 9223}),
            patch.object(cdp, "create_target", return_value=first) as create,
            patch.object(browser, "wait_for_authenticated", return_value=(first, {})),
            patch.object(browser, "_archive_chat_via_ui", side_effect=interrupt) as archive,
            patch.object(cdp, "close_target"),
        ):
            for attempt in range(2):
                queue = browser.process_archive_queue(self.repo, candidate_ids=[first.id])
                self.assertEqual([item["state"] for item in queue["items"]], ["pending", "archive_uncertain"])
                self.assertEqual(browser.queue_verified_archives(
                    self.repo, candidate_ids=[first.id], apply=True)["queued_chat_ids"], [])
        archive.assert_called_once()
        create.assert_called_once_with(9223, first.url, background=True)

    def test_archive_crash_cannot_repeat_an_interrupted_click(self):
        tab = self.archive_tab()
        browser.queue_verified_archives(self.repo, apply=True)
        with (
            patch.object(browser, "ensure_browser_running", return_value={"port": 1}),
            patch.object(cdp, "create_target", return_value=tab),
            patch.object(browser, "wait_for_authenticated", return_value=(tab, {})),
            patch.object(browser, "_archive_chat_via_ui", side_effect=SystemExit("crash")) as archive,
            patch.object(cdp, "close_target"),
        ):
            with self.assertRaises(SystemExit):
                browser.process_archive_queue(self.repo)
            browser.queue_verified_archives(self.repo, apply=True)
            self.assertEqual(browser.process_archive_queue(self.repo)["items"][0]["state"], "dispatching")
        archive.assert_called_once()

    def test_archive_refuses_changed_queue_url_and_redirected_live_tab(self):
        self.bind()
        first, second = self.archive_tab(), self.archive_tab("earlier")
        queue = browser.queue_verified_archives(self.repo, apply=True)["queue"]
        queue["items"][0]["chat_url"] = self.target.url
        browser._atomic_json(browser._archive_queue_path(self.repo), queue)
        with (
            patch.object(browser, "ensure_browser_running", return_value={"port": 1}),
            patch.object(cdp, "create_target", return_value=second) as create,
            patch.object(browser, "wait_for_authenticated", return_value=(self.target, {})),
            patch.object(browser, "_archive_chat_via_ui") as archive,
            patch.object(cdp, "close_target") as close,
        ):
            queue = browser.process_archive_queue(self.repo)
        self.assertEqual({row["chat_id"]: row["state"] for row in queue["items"]},
                         {first.id: "blocked_changed", second.id: "opening_uncertain"})
        create.assert_called_once_with(1, second.url, background=True)
        close.assert_not_called()
        archive.assert_not_called()

    def test_corrupt_other_project_binding_cannot_be_treated_as_inactive(self):
        self.bind()
        self.archive_tab()
        browser.queue_verified_archives(self.repo, apply=True)
        (browser.browser_paths().projects / "other.json").write_text("not json")
        with patch.object(browser, "ensure_browser_running") as start, self.assertRaises(browser.BrowserError):
            browser.process_archive_queue(self.repo)
        start.assert_not_called()
        self.assertEqual(browser.archive_queue_status(self.repo)["items"][0]["state"], "pending")

    def test_discovery_reads_each_receipt_once_and_excludes_id_substrings(self):
        directory = browser._control_worktree_for_repo(self.repo) / "automation/do_again/receipts"
        directory.mkdir(parents=True)
        raw = b'{"chat_url":"https://chatgpt.com/c/old-one","previous":"old-two"}'
        path = directory / "first.json"
        path.write_bytes(raw)
        read = Path.open
        with patch.object(Path, "open", autospec=True, side_effect=read) as opened:
            rows = browser.chat_cleanup_inventory(self.repo, candidate_ids=["old-one", "old-two", "old"])["candidates"]
        self.assertEqual(sum(args[0] == path for args, kwargs in opened.call_args_list), 1)
        self.assertEqual([len(row["evidence"]) for row in rows], [1, 1, 0])
        self.assertEqual(rows[0]["evidence"][0]["sha256"], hashlib.sha256(raw).hexdigest())
        self.assertTrue(all(not row["eligible"] for row in rows))

    def test_empty_selection_does_not_expand_or_let_oversize_evidence_authorize_a_candidate(self):
        self.archive_tab()
        with patch.object(browser, "_historical_chat_evidence") as scan:
            report = browser.queue_verified_archives(self.repo, candidate_ids=[], apply=True)
        self.assertEqual(report["queued_chat_ids"], [])
        scan.assert_not_called()
        directory = browser._control_worktree_for_repo(self.repo) / "automation/do_again/receipts"
        directory.mkdir(parents=True)
        from do_again.core.control import CONTROL_RECORD_BYTES
        (directory / "oversize.json").write_bytes(b'{"previous":"missing"}' + b' ' * CONTROL_RECORD_BYTES)
        self.assertEqual(browser._candidate_receipt_evidence(self.repo, "missing"), [])

    def test_archive_failure_is_retryable_and_duplicate_archived_is_idempotent(self):
        self.bind()
        old_url = "https://chatgpt.com/c/old-owned"
        browser._record_owned_chat(self.repo, old_url, created_reason="rollover")
        browser.queue_verified_archives(self.repo, apply=True)
        target = cdp.Target("old", old_url, "", "ws://127.0.0.1/old")
        with patch.object(browser, "ensure_browser_running", return_value={"port": 9223}), patch.object(
            cdp, "create_target", return_value=target
        ), patch.object(browser, "wait_for_authenticated", return_value=(target, {})), patch.object(
            browser, "_archive_chat_via_ui", side_effect=browser.BrowserError("ui changed")
        ), patch.object(cdp, "close_target", return_value=True):
            failed = browser.process_archive_queue(self.repo)
        self.assertEqual(failed["items"][0]["state"], "retry")
        self.assertEqual(failed["items"][0]["attempts"], 1)
        self.assertEqual(browser.queue_verified_archives(self.repo, apply=True)["queue"], failed)

        with patch.object(browser, "ensure_browser_running", return_value={"port": 9223}), patch.object(
            cdp, "create_target", return_value=target
        ), patch.object(browser, "wait_for_authenticated", return_value=(target, {})), patch.object(
            browser, "_archive_chat_via_ui", return_value="archive_confirmed"
        ) as archive, patch.object(cdp, "close_target"):
            succeeded = browser.process_archive_queue(self.repo)
        self.assertEqual(succeeded["items"][0]["state"], "archived")
        self.assertEqual(succeeded["items"][0]["attempts"], 2)
        self.assertEqual(archive.call_count, 1)

        with patch.object(browser, "ensure_browser_running", return_value={"port": 9223}), patch.object(
            cdp, "create_target"
        ) as create:
            again = browser.process_archive_queue(self.repo)
        self.assertEqual(again["items"][0]["state"], "archived")
        create.assert_not_called()



class BrowserOwnershipTests(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory(prefix="browser with spaces "))
        self.enterContext(patch.dict(os.environ, DO_AGAIN_HOME=home))
        self.enterContext(patch.dict(browser._browser_children, clear=True))
        self.alive = self.enterContext(patch.object(browser, "_pid_alive", return_value=True))
        self.free = self.enterContext(patch.object(browser, "_port_free", return_value=True))
        self.spawn = self.enterContext(patch.object(browser.subprocess, "Popen"))
        self.endpoint = "ws://127.0.0.1:9223/devtools/browser/test"
        self.discover = self.enterContext(patch.object(cdp, "browser_websocket_url", return_value=self.endpoint))
        self.ws = Mock(deadline=float("inf"))
        self.connect = self.enterContext(patch.object(cdp, "WebSocket", return_value=self.ws))
        self.state = dict(pid=123, port=9223, instance="a" * 32, browser_websocket_url=self.endpoint,
                          profile_dir=str(browser.browser_paths().profile))
        self.args = ["--user-data-dir=" + self.state["profile_dir"], "--remote-debugging-port=9223",
                     "--remote-debugging-address=127.0.0.1", "--do-again-instance=" + self.state["instance"]]
        self.rows = [{"type": "browser", "id": 123}]
        self.methods = []
        self.ws.recv_text.side_effect = self.respond

    def respond(self):
        request = json.loads(self.ws.send_text.call_args.args[0])
        method = request["method"]
        self.methods.append(method)
        if method == "Browser.close":
            self.assertTrue(browser.load_state()["stopping_utc"])
            self.alive.return_value = False
        result = {"SystemInfo.getProcessInfo": {"processInfo": self.rows},
                  "Browser.getBrowserCommandLine": {"arguments": self.args}, "Browser.close": {}}[method]
        return json.dumps({"id": request["id"], "result": result})

    def dedicated(self):
        base = Path(os.environ["DO_AGAIN_HOME"]).resolve()
        binary = base / "test browser.exe"
        binary.touch(mode=0o700)
        self.enterContext(patch.object(browser, "browser_paths", side_effect=AssertionError("generic runtime")))
        self.enterContext(patch.object(browser, "_select_port", side_effect=AssertionError("port fallback")))
        self.enterContext(patch.object(browser, "_wait_endpoint"))

        def spawn(argv, **kwargs):
            self.args = argv
            child = Mock(pid=123)
            child.poll.return_value = None
            return child

        self.spawn.side_effect = spawn
        return dict(root=base / "proof", profile=base / "dedicated profile", binary=binary, port=9223)

    def test_dedicated_observation_never_initializes_and_setup_never_redirects(self):
        options = self.dedicated()
        root, profile = options["root"], options["profile"]
        url = "https://chatgpt.com/c/fixture"
        for invalid in (None, "", browser.CHATGPT_URL, url + "?x", url + "#x", url + "/",
                        url.replace("/c/", "/g/test/c/"), url.replace("fixture", "local-test")):
            with self.assertRaises(browser.BrowserError):
                browser.dedicated_browser(**options, initial_url=invalid)
        self.free.return_value = False
        with self.assertRaises(browser.BrowserError):
            browser.dedicated_browser(**options, initial_url=url)
        self.spawn.assert_not_called()
        self.connect.assert_not_called()
        self.assertFalse(root.exists())
        self.assertFalse(profile.exists())
        self.free.return_value = True
        self.assertEqual(browser.dedicated_browser(**options, initial_url=url), 123)
        self.assertIn("--user-data-dir=" + str(profile), self.args)
        self.assertEqual(self.args[-1], url)
        self.assertEqual(self.args[0], str(options["binary"]))
        self.assertNotIn("fixture", (root / "state.json").read_text())
        self.free.return_value = False
        with (patch.object(browser, "_file_lock", side_effect=AssertionError("lock during probe")),
              patch.object(browser, "_atomic_json", side_effect=AssertionError("unexpected publication"))):
            self.assertEqual(browser.dedicated_browser(**options), 123)
            self.assertEqual(browser.dedicated_browser(**options, initial_url=url + "-second"), 123)
        self.spawn.assert_called_once()
        self.assertNotIn("Browser.close", self.methods)
        self.assertFalse((root / "config.json").exists())
        self.assertFalse((root.parent / "browser").exists())

    def test_dedicated_probe_rejects_changed_binary_root_and_unsettled_state_without_restart(self):
        options = self.dedicated()
        root, profile = options["root"], options["profile"]
        url = "https://chatgpt.com/c/fixture"
        profile.mkdir(mode=0o700)
        marker = profile / "SingletonLock"
        marker.touch()
        with self.assertRaises(browser.BrowserError):
            browser.dedicated_browser(**options, initial_url=url)
        self.spawn.assert_not_called()
        marker.unlink()
        self.assertEqual(browser.dedicated_browser(**options, initial_url=url), 123)
        state = browser._read_json(root / "state.json")
        self.args[0] += "-other"
        with self.assertRaises(browser.BrowserError):
            browser.dedicated_browser(**options)
        self.args[0] = str(options["binary"])
        for field in ("stopping_utc", "launching"):
            held = {**state, field: True}
            browser._atomic_json(root / "state.json", held)
            with self.assertRaises(browser.BrowserError):
                browser.dedicated_browser(**options, initial_url=url)
            self.assertEqual(browser._read_json(root / "state.json"), held)
        root.rename(root.with_name("former"))
        root.mkdir(mode=0o700)
        browser._atomic_json(root / "state.json", state)
        for initial in (None, url):
            with self.assertRaises(browser.BrowserError) as error:
                browser.dedicated_browser(**options, initial_url=initial)
            self.assertNotIn(str(profile), str(error.exception))
            self.assertNotIn(url, str(error.exception))
        self.spawn.assert_called_once()
        self.assertNotIn("Browser.close", self.methods)

    def test_exact_pid_profile_port_address_and_instance_are_all_required(self):
        browser.save_state(self.state)
        valid = self.args
        for index, suffix in enumerate(["-copy", "0", "0", "b"]):
            with self.subTest(index=index):
                self.args = valid.copy()
                self.args[index] += suffix
                with self.assertRaises(browser.BrowserError):
                    browser.stop_browser(force=True)
        self.args = [*valid, "--remote-debugging-port=9000"]
        self.assertFalse(browser._owns_endpoint(self.state))
        self.args = valid
        self.rows.append({"type": "browser", "id": 124})
        self.assertFalse(browser._owns_endpoint(self.state))
        self.rows.pop(0)
        self.assertFalse(browser._owns_endpoint(self.state))
        self.assertNotIn("Browser.close", self.methods)
        self.assertEqual(browser.load_state(), self.state)

    def test_endpoint_change_during_proof_preserves_state_without_closing(self):
        browser.save_state(self.state)
        self.discover.side_effect = [self.endpoint, self.endpoint + "-new"]
        with self.assertRaises(browser.BrowserError):
            browser.stop_browser(force=True)
        self.assertEqual(self.methods, ["SystemInfo.getProcessInfo", "Browser.getBrowserCommandLine"])
        self.assertEqual(browser.load_state(), self.state)
        self.ws.close.assert_called_once()

    def test_launch_records_claim_then_reuses_and_stops_on_one_verified_connection(self):
        child = Mock(pid=123)
        child.poll.return_value = None
        child.wait.side_effect = [browser.subprocess.TimeoutExpired("browser", 0), 0]

        def spawn(argv, **kwargs):
            self.args = argv
            claim = browser.load_state()
            self.assertTrue(claim["launching"])
            self.assertIsNone(claim["pid"])
            self.assertIn("--enable-automation", argv)
            self.assertIn("--do-again-instance=" + claim["instance"], argv)
            return child

        self.spawn.side_effect = spawn
        with (patch.object(browser, "discover_browser", return_value=Path("browser")),
              patch.object(browser, "_wait_endpoint")):
            state = browser.launch_browser("headless")
            self.assertEqual(browser.launch_browser("headless"), state)
        self.spawn.assert_called_once()
        self.connect.reset_mock()
        self.methods.clear()
        browser.stop_browser(force=True)
        self.connect.assert_called_once_with(self.endpoint, timeout=5.0)
        self.assertEqual(self.methods, ["SystemInfo.getProcessInfo", "Browser.getBrowserCommandLine", "Browser.close"])
        self.assertIsNone(browser.load_state()["pid"])
        self.assertFalse(browser._browser_children)

    def test_unconfirmed_exit_holds_until_both_process_and_listener_are_gone(self):
        browser.save_state(self.state)
        self.free.return_value = False
        with (patch.object(browser, "time") as clock,
              patch.object(socket, "create_connection", side_effect=TimeoutError)):
            clock.monotonic.side_effect = [0, 14]
            with self.assertRaises(browser.BrowserError):
                browser.stop_browser(force=True)
            pending = browser.load_state()
            self.assertEqual(pending["pid"], self.state["pid"])
            self.assertEqual(pending["browser_websocket_url"], self.endpoint)
            self.assertNotIn("stopped_utc", pending)
            with self.assertRaises(browser.BrowserError):
                browser.stop_browser(force=True)
            with self.assertRaises(browser.BrowserError):
                browser.launch_browser("headless")
        self.spawn.assert_not_called()
        self.free.return_value = True
        browser.stop_browser()
        self.assertEqual(self.methods.count("Browser.close"), 1)
        self.assertTrue(browser.load_state()["stopped_utc"])


if __name__ == "__main__":
    unittest.main()
