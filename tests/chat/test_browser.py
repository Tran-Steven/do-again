from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from receipt_fixture import transition_sender
from do_again import cli
from do_again.browser import cdp, runtime
from do_again.browser.runtime import (
    BrowserAuthRequired,
    BrowserError,
    _browser_command,
    _rollover_project_chat,
    activate_project,
    active_projects,
    browser_paths,
    browser_status,
    deactivate_project,
    ensure_browser_running,
    ensure_project_chat,
    load_config,
    notify_receipt,
    notify_receipts,
    project_record,
    register_project,
    save_config,
    setup_browser,
    stop_if_unused,
    wait_for_authenticated,
)


class BrowserRuntimeTests(unittest.TestCase):
    def test_headless_command_uses_dedicated_profile_and_cdp(self) -> None:
        binary = Path("browser-bin")
        profile = Path("profile-dir")
        argv = _browser_command(
            binary,
            profile,
            9333,
            "headless",
        )
        self.assertIn("--headless=new", argv)
        self.assertIn("--remote-debugging-port=9333", argv)
        self.assertIn("--remote-debugging-address=127.0.0.1", argv)
        self.assertIn(f"--user-data-dir={profile}", argv)
        self.assertIn("--remote-allow-origins=http://127.0.0.1:9333", argv)
        self.assertNotIn("--no-startup-window", argv)

    def test_background_command_does_not_force_true_headless(self) -> None:
        argv = _browser_command(
            Path("browser-bin"),
            Path("profile-dir"),
            9223,
            "background",
        )
        self.assertIn("--no-startup-window", argv)
        self.assertIn("--start-minimized", argv)
        self.assertNotIn("--headless=new", argv)

    def test_browser_paths_are_isolated_from_normal_browser_profiles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"DO_AGAIN_HOME": tmp}):
                paths = browser_paths()
                self.assertEqual(paths.profile, Path(tmp).resolve() / "browser/profile")
                self.assertNotIn("Application Support/Google/Chrome", str(paths.profile))

    def test_setup_auto_prefers_verified_headless(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_binary = Path(tmp) / "chrome"
            fake_binary.write_text("", encoding="utf-8")
            fake_target = cdp.Target("target", "https://chatgpt.com/", "", "ws://127.0.0.1/x")
            launches: list[str] = []

            def fake_launch(mode, **kwargs):
                launches.append(mode)
                return {"pid": 100 + len(launches), "port": 9223, "mode": mode}

            with (
                patch.dict(os.environ, {"DO_AGAIN_HOME": tmp}),
                patch("do_again.browser.runtime.discover_browser", return_value=fake_binary),
                patch("do_again.browser.runtime.stop_browser"),
                patch("do_again.browser.runtime.launch_browser", side_effect=fake_launch),
                patch(
                    "do_again.browser.runtime.wait_for_authenticated",
                    return_value=(fake_target, {"prompt": True, "url": "https://chatgpt.com/"}),
                ),
                patch(
                    "do_again.browser.runtime.browser_status",
                    return_value={
                        "running": True,
                        "pid": 102, "port": 9223,
                        "authenticated": True,
                        "mode": "headless",
                        "session_ready": True,
                    },
                ),
            ):
                value = setup_browser(mode="auto", run_iteration_test=False)

            self.assertEqual(launches, ["visible", "headless"])
            self.assertEqual(value["resolved_mode"], "headless")
            with patch.dict(os.environ, {"DO_AGAIN_HOME": tmp}):
                saved = load_config()
            self.assertEqual(saved["resolved_mode"], "headless")
            self.assertTrue(saved["authenticated"])

    def test_setup_auto_falls_back_to_background_when_headless_auth_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_binary = Path(tmp) / "chrome"
            fake_binary.write_text("", encoding="utf-8")
            fake_target = cdp.Target("target", "https://chatgpt.com/", "", "ws://127.0.0.1/x")
            launches: list[str] = []
            auth_calls = 0

            def fake_launch(mode, **kwargs):
                launches.append(mode)
                return {"pid": 100 + len(launches), "port": 9223, "mode": mode}

            def fake_auth(*args, **kwargs):
                nonlocal auth_calls
                auth_calls += 1
                if auth_calls == 2:
                    raise BrowserAuthRequired("headless session rejected")
                return fake_target, {"prompt": True, "url": "https://chatgpt.com/"}

            with (
                patch.dict(os.environ, {"DO_AGAIN_HOME": tmp}),
                patch("do_again.browser.runtime.discover_browser", return_value=fake_binary),
                patch("do_again.browser.runtime.stop_browser"),
                patch("do_again.browser.runtime.launch_browser", side_effect=fake_launch),
                patch("do_again.browser.runtime.wait_for_authenticated", side_effect=fake_auth),
                patch(
                    "do_again.browser.runtime.browser_status",
                    return_value={
                        "running": True,
                        "pid": 103, "port": 9223,
                        "authenticated": True,
                        "mode": "background",
                        "session_ready": True,
                    },
                ),
            ):
                value = setup_browser(mode="auto", run_iteration_test=False)

            self.assertEqual(launches, ["visible", "headless", "background"])
            self.assertEqual(value["resolved_mode"], "background")
            with patch.dict(os.environ, {"DO_AGAIN_HOME": tmp}):
                saved = load_config()
            self.assertEqual(saved["resolved_mode"], "background")

    def test_existing_project_chat_is_reused_without_new_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            fake_target = cdp.Target(
                "target",
                "https://chatgpt.com/c/existing",
                "",
                "ws://127.0.0.1/x",
            )
            with patch.dict(os.environ, {"DO_AGAIN_HOME": str(Path(tmp) / "home")}):
                register_project(
                    repo,
                    remote_url="https://github.com/example/repo.git",
                    control_branch="operator-control",
                    chat_url="https://chatgpt.com/c/existing",
                )
                with (
                    patch(
                        "do_again.browser.runtime.ensure_browser_running",
                        return_value={"port": 9223},
                    ),
                    patch(
                        "do_again.browser.runtime._find_chatgpt_target",
                        return_value=fake_target,
                    ),
                    patch(
                        "do_again.browser.runtime.wait_for_authenticated",
                        return_value=(fake_target, {"prompt": True}),
                    ),
                    patch("do_again.browser.runtime.send_message") as send_mock,
                ):
                    value = ensure_project_chat(
                        repo,
                        remote_url="https://github.com/example/repo.git",
                        control_branch="operator-control",
                    )

            self.assertEqual(value["chat_url"], "https://chatgpt.com/c/existing")
            send_mock.assert_not_called()

    def test_project_bootstrap_creates_one_bound_chat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            fake_target = cdp.Target(
                "target",
                "https://chatgpt.com/",
                "",
                "ws://127.0.0.1/x",
            )
            with (
                patch.dict(os.environ, {"DO_AGAIN_HOME": str(Path(tmp) / "home")}),
                patch(
                    "do_again.browser.runtime.ensure_browser_running",
                    return_value={"port": 9223},
                ),
                patch("do_again.browser.runtime._find_chatgpt_target", return_value=None),
                patch("do_again.browser.runtime.cdp.create_target", return_value=fake_target),
                patch(
                    "do_again.browser.runtime.wait_for_authenticated",
                    return_value=(fake_target, {"prompt": True}),
                ),
                patch(
                    "do_again.browser.runtime.send_message",
                    side_effect=transition_sender("DO_AGAIN_PROJECT_READY", "https://chatgpt.com/c/new-project"),
                ) as send_mock,
            ):
                value = ensure_project_chat(
                    repo,
                    remote_url="https://github.com/example/repo.git",
                    control_branch="operator-control",
                )
                saved = project_record(repo)

            self.assertEqual(value["chat_url"], "https://chatgpt.com/c/new-project")
            self.assertEqual(saved["chat_url"], "https://chatgpt.com/c/new-project")
            send_mock.assert_called_once()

    def test_notify_receipt_reuses_bound_chat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            fake_target = cdp.Target(
                "target",
                "https://chatgpt.com/c/project",
                "",
                "ws://127.0.0.1/x",
            )
            with patch.dict(os.environ, {"DO_AGAIN_HOME": str(Path(tmp) / "home")}):
                register_project(
                    repo,
                    control_branch="operator-control",
                    chat_url="https://chatgpt.com/c/project",
                )
                with (
                    patch(
                        "do_again.browser.runtime.ensure_browser_running",
                        return_value={"port": 9223},
                    ),
                    patch(
                        "do_again.browser.runtime._find_chatgpt_target",
                        return_value=fake_target,
                    ),
                    patch(
                        "do_again.browser.runtime.wait_for_authenticated",
                        return_value=(fake_target, {"prompt": True}),
                    ),
                    patch("do_again.browser.runtime._page_contains", return_value=False),
                    patch("do_again.browser.runtime._assistant_snapshot", return_value={"busy": False}),
                    patch("do_again.browser.runtime._context_limit_warning", return_value=""),
                    patch(
                        "do_again.browser.runtime.send_message",
                        return_value={
                            "response": "continuing",
                            "chat_url": "https://chatgpt.com/c/project",
                        },
                    ) as send_mock,
                ):
                    notify_receipt(
                        repo,
                        {"request_id": "req-1", "state": "succeeded"},
                    )

            sent = send_mock.call_args.args[1]
            self.assertIn("DO_AGAIN_RECEIPT_READY", sent)
            self.assertIn("req-1", sent)



    def test_first_setup_auto_waits_for_login_then_switches_headless(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_binary = Path(tmp) / "chrome"
            fake_binary.write_text("", encoding="utf-8")
            fake_target = cdp.Target(
                "target", "https://chatgpt.com/", "", "ws://127.0.0.1/x"
            )
            launches: list[str] = []

            def fake_launch(mode, **kwargs):
                launches.append(mode)
                return {"pid": 100 + len(launches), "port": 9223, "mode": mode}

            def fake_auth(*args, **kwargs):
                self.assertTrue(load_config()["auth_required"])
                self.assertFalse(load_config()["authenticated"])
                if launches == ["visible"]:
                    self.assertFalse(kwargs["create"])
                    self.assertEqual(kwargs["timeout"], 600)
                return fake_target, {"prompt": True, "url": fake_target.url}

            with (
                patch.dict(os.environ, {"DO_AGAIN_HOME": tmp}),
                patch("do_again.browser.runtime.discover_browser", return_value=fake_binary),
                patch("do_again.browser.runtime.stop_browser"),
                patch("do_again.browser.runtime.launch_browser", side_effect=fake_launch),
                patch("do_again.browser.runtime.wait_for_authenticated", side_effect=fake_auth),
                patch(
                    "do_again.browser.runtime.browser_status",
                    return_value={
                        "running": True,
                        "pid": 102, "port": 9223,
                        "authenticated": True,
                        "mode": "headless",
                        "session_ready": True,
                    },
                ),
            ):
                value = setup_browser(
                    mode="auto",
                    run_iteration_test=False,
                )

            self.assertEqual(launches, ["visible", "headless"])
            self.assertEqual(value["resolved_mode"], "headless")


    def test_closed_login_browser_fails_immediately(self) -> None:
        target = cdp.Target(
            "target",
            "https://chatgpt.com/",
            "",
            "ws://127.0.0.1/x",
        )
        with (
            patch(
                "do_again.browser.runtime._ensure_chatgpt_target",
                return_value=target,
            ),
            patch(
                "do_again.browser.runtime.cdp.targets",
                side_effect=cdp.CdpError("closed"),
            ),
            patch(
                "do_again.browser.runtime.cdp.endpoint_ready",
                return_value=False,
            ),
        ):
            with self.assertRaises(BrowserError) as error:
                wait_for_authenticated(9223, timeout=30.0)
        self.assertIn("closed before ChatGPT authentication completed", str(error.exception))

    def test_authentication_requires_current_socket_and_the_listed_and_observed_chat(self):
        tab = cdp.Target("bound", "https://chatgpt.com/c/bound", "", "ws://127.0.0.1/bound")
        foreign = cdp.Target(tab.id, "https://example.invalid/login", "", tab.websocket_url)
        other = cdp.Target(tab.id, tab.url + "-other", "", tab.websocket_url)
        replaced = cdp.Target(tab.id, tab.url, "", tab.websocket_url + "-new")
        for listed, observed in (([], tab.url), ([replaced], tab.url), ([foreign], foreign.url),
                                 ([other], other.url), ([tab], other.url), ([tab], None)):
            with (self.subTest(listed=listed, observed=observed), patch.object(runtime, "time") as clock,
                  patch.object(cdp, "targets", return_value=listed),
                  patch.object(runtime, "page_status", return_value={
                      "prompt": True, "login": False, "challenge": False, "busy": False, "limited": False, "binding_notice": "", "url": observed,
                  }) as probe, self.assertRaises(BrowserError)):
                clock.monotonic.side_effect = [0, 0, 2]
                wait_for_authenticated(9223, chat_url=tab.url, timeout=1, target=tab)
            if listed != [tab] and listed != [other]:
                probe.assert_not_called()
        with (patch.object(cdp, "targets", side_effect=[[foreign], [tab]]),
              patch.object(runtime.time, "sleep"), patch.object(runtime, "page_status", return_value={
                  "prompt": True, "login": False, "challenge": False, "busy": False, "limited": False, "binding_notice": "", "url": tab.url,
              }) as probe):
            self.assertEqual(wait_for_authenticated(9223, target=tab)[0], tab)
        probe.assert_called_once_with(tab)

    def test_a_rate_limit_with_a_visible_editor_cannot_trigger_login_or_mode_changes(self):
        tab = cdp.Target("bound", "https://chatgpt.com/c/bound", "", "ws://127.0.0.1/bound")
        state = dict(prompt=True, limited=True, login=False, challenge=False, url=tab.url, binding_notice="")
        with (patch.object(cdp, "targets", return_value=[tab]), patch.object(runtime, "page_status", return_value=state),
              self.assertRaisesRegex(BrowserError, "temporarily limited") as problem):
            wait_for_authenticated(9223, target=tab)
        self.assertNotIsInstance(problem.exception, runtime.BrowserAuthRequired)

    def test_unresolved_owner_is_not_a_successful_stopped_or_authenticated_status(self):
        with (tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, DO_AGAIN_HOME=tmp),
              patch.object(cdp, "targets", side_effect=AssertionError),
              patch.object(runtime, "launch_browser", side_effect=AssertionError)):
            save_config(dict(load_config(), authenticated=True))
            claim = {"pid": None, "instance": "a" * 32, "launching": True, "port": 9223}
            runtime.save_state(claim)
            with patch("builtins.print") as output:
                self.assertEqual(cli._browser_action("status"), 2)
            output.assert_any_call("ownership_hold=True")
            output.assert_any_call("authenticated=False")
            self.assertEqual(runtime.load_state(), claim)
            self.assertTrue(load_config()["authenticated"])
            runtime.save_state({"pid": None, "stopped_utc": "2026-01-01T00:00:00Z"})
            with patch("builtins.print"):
                self.assertEqual(cli._browser_action("status"), 0)

    def test_observation_never_creates_tabs_or_reveals_another_project(self):
        tab = cdp.Target("abc", "https://chatgpt.com/c/example", "", "ws://127.0.0.1:9223/devtools/page/abc")
        with (patch.object(runtime, "load_state", return_value={"pid":1234, "port":9223}),
              patch.object(runtime, "load_config", return_value={"authenticated": True}),
              patch.object(runtime, "_owns_endpoint", return_value=True),
              patch.object(cdp, "create_target", side_effect=AssertionError),
              patch.object(cdp, "targets", side_effect=[[], [tab], [tab]]),
              patch.object(runtime, "page_status", return_value={"prompt":True, "login":False, "challenge":False, "busy": False, "limited": False, "binding_notice": "", "url": tab.url})):
            empty = browser_status(verify_session=True)
            self.assertIsNone(empty["session_ready"])
            self.assertFalse(empty["authenticated"])
            self.assertFalse(empty["auth_required"])
            present = browser_status(verify_session=True)
            self.assertTrue(present["session_ready"])
            self.assertTrue(present["authenticated"])
            self.assertNotIn(tab.url, json.dumps(present))

    def test_browser_test_rejects_a_misleading_acknowledgment(self):
        tab = cdp.Target("abc", runtime.CHATGPT_URL, "", "ws://127.0.0.1:9223/devtools/page/abc")
        with (tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, DO_AGAIN_HOME=tmp),
              patch.object(runtime, "ensure_browser_running", return_value={"port":9223}),
              patch.object(runtime, "send_message", return_value={"response":"error DO_AGAIN_BROWSER_OK"}) as send):
            with self.assertRaises(BrowserError):
                runtime.browser_self_test(target=tab)
            send.assert_called_once()
            self.assertEqual(send.call_args.kwargs["expected_chat_url"], runtime.CHATGPT_URL)

    def test_auth_expiry_is_reported_in_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"DO_AGAIN_HOME": tmp}):
                config = load_config()
                config["authenticated"] = True
                save_config(config)
                from do_again.browser.runtime import save_state
                save_state({"pid": 1234, "port": 9223, "mode": "headless"})
                with (
                    patch("do_again.browser.runtime._pid_alive", return_value=True),
                    patch("do_again.browser.runtime.cdp.endpoint_ready", return_value=True),
                    patch("do_again.browser.runtime._owns_endpoint", return_value=True),
                    patch.object(runtime, "_find_chatgpt_target", return_value=object()),
                    patch(
                        "do_again.browser.runtime.wait_for_authenticated",
                        side_effect=BrowserAuthRequired("sign in again"),
                    ),
                ):
                    value = browser_status(verify_session=True)
            self.assertTrue(value["running"])
            self.assertFalse(value["session_ready"])
            self.assertTrue(value["auth_required"])
            self.assertFalse(value["authenticated"])
            self.assertIn("sign in again", value["error"])

    def test_multiple_projects_share_browser_until_last_project_stops(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_a = Path(tmp) / "a"
            repo_b = Path(tmp) / "b"
            repo_a.mkdir()
            repo_b.mkdir()
            with (
                patch.dict(os.environ, {"DO_AGAIN_HOME": str(Path(tmp) / "home")}),
                patch("do_again.browser.runtime.stop_browser") as stop_mock,
            ):
                activate_project(repo_a, daemon_pid=os.getpid())
                activate_project(repo_b, daemon_pid=os.getpid())
                self.assertEqual(len(active_projects()), 2)
                deactivate_project(repo_a)
                self.assertFalse(stop_if_unused())
                stop_mock.assert_not_called()
                deactivate_project(repo_b)
                self.assertTrue(stop_if_unused())
                stop_mock.assert_called_once_with(force=True)

    def test_rollover_persists_new_chat_and_preserves_unowned_old_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            old_target = cdp.Target(
                "old", "https://chatgpt.com/c/old", "", "ws://127.0.0.1/old"
            )
            new_target = cdp.Target(
                "new", "https://chatgpt.com/", "", "ws://127.0.0.1/new"
            )
            with patch.dict(os.environ, {"DO_AGAIN_HOME": str(Path(tmp) / "home")}):
                record = register_project(
                    repo,
                    remote_url="https://github.com/example/repo.git",
                    control_branch="operator-control",
                    chat_url="https://chatgpt.com/c/old",
                )
                with (
                    patch("do_again.browser.handoff.rollover_head", return_value="a"*40),
                    patch("do_again.browser.runtime.cdp.create_target", return_value=new_target),
                    patch("do_again.browser.runtime.secrets.token_hex", return_value="fixedtoken"),
                    patch("do_again.browser.runtime.cdp.evaluate", return_value=[]),
                    patch(
                        "do_again.browser.runtime.wait_for_authenticated",
                        return_value=(new_target, {"prompt": True}),
                    ),
                    patch(
                        "do_again.browser.runtime.send_message",
                        side_effect=transition_sender("DO_AGAIN_HANDOFF_READY fixedtoken", "https://chatgpt.com/c/new"),
                    ),
                    patch("do_again.browser.runtime.cdp.close_target") as close_mock,
                ):
                    target, updated = _rollover_project_chat(
                        repo, record, port=9223, old_target=old_target
                    )
                saved = project_record(repo)

            self.assertEqual(target.id, new_target.id)
            self.assertEqual(target.websocket_url, new_target.websocket_url)
            self.assertEqual(target.url, updated["chat_url"])
            self.assertEqual(updated["chat_url"], "https://chatgpt.com/c/new")
            self.assertEqual(saved["previous_chat_url"], "https://chatgpt.com/c/old")
            self.assertEqual(saved["rollover_count"], 1)
            close_mock.assert_not_called()

    def test_start_does_not_probe_an_endpoint_after_losing_ownership(self):
        rows = [dict(running=True, port=9223, mode="headless"), dict(running=False, port=9223)]
        with (tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, DO_AGAIN_HOME=tmp),
              patch.object(runtime, "browser_status", side_effect=rows),
              patch.object(runtime, "wait_for_authenticated") as probe, self.assertRaises(BrowserError)):
            ensure_browser_running()
        probe.assert_not_called()

    def test_automatic_recovery_preserves_network_errors_leases_and_replacement_owners(self):
        status = dict(running=True, pid=22, port=9223, mode="headless")
        for failure, leases, changed in ((BrowserError("offline"), [], False),
                                          (BrowserAuthRequired("login"), [{}], False),
                                          (BrowserAuthRequired("login"), [], True)):
            with (self.subTest(failure=failure, leases=leases, changed=changed),
                  tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, DO_AGAIN_HOME=tmp),
                  patch.object(runtime, "browser_status", return_value=status.copy()),
                  patch.object(runtime, "active_projects", return_value=leases),
                  patch.object(runtime, "wait_for_authenticated", side_effect=failure),
                  patch.object(runtime, "load_state", side_effect=[status, dict(status, pid=99) if changed else status]),
                  patch.object(runtime, "stop_browser") as stop, patch.object(runtime, "launch_browser") as launch):
                save_config(dict(load_config(), authenticated=True))
                with self.assertRaises(BrowserError):
                    ensure_browser_running()
                self.assertEqual(bool(load_config().get("auth_required")), bool(leases))
                if leases:
                    save_config(dict(load_config(), preferred_mode="background"))
                    with self.assertRaises(BrowserError):
                        ensure_browser_running(verify_auth=False)
                stop.assert_not_called()
                launch.assert_not_called()

    def test_failed_final_setup_probe_never_clears_auth_hold_or_launches_again(self):
        with (tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, DO_AGAIN_HOME=tmp),
              patch.object(runtime, "discover_browser", return_value=Path("browser")),
              patch.object(runtime, "stop_browser"),
              patch.object(runtime, "launch_browser", return_value={"port": 9223}) as launch,
              patch.object(runtime, "wait_for_authenticated", side_effect=[None, BrowserError("offline")])):
            with self.assertRaisesRegex(BrowserError, "offline"):
                setup_browser()
            self.assertEqual([call.args[0] for call in launch.call_args_list], ["visible", "headless"])
            self.assertTrue(load_config()["auth_required"])
            self.assertFalse(load_config()["authenticated"])

    def test_runtime_headless_failure_falls_back_to_background(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_target = cdp.Target(
                "target", "https://chatgpt.com/", "", "ws://127.0.0.1/x"
            )
            with patch.dict(os.environ, {"DO_AGAIN_HOME": tmp}):
                config = load_config()
                config["preferred_mode"] = "auto"
                config["resolved_mode"] = "headless"
                config["authenticated"] = True
                save_config(config)
                statuses = [
                    {"running": True, "port": 9223, "mode": "headless"},
                    {"running": True, "port": 9223, "mode": "headless"},
                    {"running": True, "pid": 22, "port": 9223, "mode": "background"},
                ]
                with (
                    patch("do_again.browser.runtime.browser_status", side_effect=statuses),
                    patch("do_again.browser.runtime.stop_browser") as stop_mock,
                    patch(
                        "do_again.browser.runtime.launch_browser",
                        return_value={"pid": 22, "port": 9223, "mode": "background"},
                    ) as launch_mock,
                    patch(
                        "do_again.browser.runtime.wait_for_authenticated",
                        side_effect=[
                            BrowserAuthRequired("headless rejected"),
                            (fake_target, {"url": "https://chatgpt.com/"}),
                        ],
                    ),
                ):
                    value = ensure_browser_running(verify_auth=True)

                self.assertEqual(value["mode"], "background")
                self.assertTrue(value["authenticated"])
                self.assertEqual(load_config()["resolved_mode"], "background")
                stop_mock.assert_called_once_with(force=True)
                launch_mock.assert_called_once()

    def test_page_contains_falls_back_to_current_conversation_user_label(self) -> None:
        target = cdp.Target(
            "target",
            "https://chatgpt.com/c/project",
            "",
            "ws://127.0.0.1/x",
        )
        captured = {}

        def evaluate(_target, expression, **kwargs):
            captured["expression"] = expression
            return True

        with patch("do_again.browser.runtime.cdp.evaluate", side_effect=evaluate):
            self.assertTrue(
                __import__("do_again.browser.runtime", fromlist=["_page_contains"])._page_contains(
                    target,
                    "DO_AGAIN_RECEIPT_READY request_id=req-dup state=",
                )
            )
        self.assertIn("You said:", captured["expression"])
        self.assertIn('aria-label="Conversation"', captured["expression"])

    def test_notify_receipt_does_not_wait_for_assistant_response(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            target = cdp.Target(
                "target",
                "https://chatgpt.com/c/project",
                "",
                "ws://127.0.0.1/x",
            )
            with patch.dict(os.environ, {"DO_AGAIN_HOME": str(Path(tmp) / "home")}):
                register_project(
                    repo,
                    remote_url="https://github.com/example/repo.git",
                    control_branch="operator-control",
                    chat_url="https://chatgpt.com/c/project",
                )
                with (
                    patch("do_again.browser.runtime.ensure_browser_running", return_value={"port": 9223}),
                    patch("do_again.browser.runtime._find_chatgpt_target", return_value=target),
                    patch("do_again.browser.runtime.wait_for_authenticated", return_value=(target, {"prompt": True})),
                    patch("do_again.browser.runtime._assistant_snapshot", return_value={"busy": False}),
                    patch("do_again.browser.runtime._context_limit_warning", return_value=""),
                    patch("do_again.browser.runtime._page_contains", return_value=False),
                    patch(
                        "do_again.browser.runtime.send_message",
                        return_value={"response": "submitted", "chat_url": target.url},
                    ) as send_mock,
                ):
                    value = notify_receipt(repo, {"request_id": "req-fast", "state": "succeeded"})
            self.assertEqual(value["response"], "submitted")
            self.assertEqual(send_mock.call_count, 1)
            self.assertFalse(send_mock.call_args.kwargs["wait_for_response"])

    def test_notify_receipts_batches_multiple_receipts_in_one_submission(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            target = cdp.Target(
                "target",
                "https://chatgpt.com/c/project",
                "",
                "ws://127.0.0.1/x",
            )
            with patch.dict(os.environ, {"DO_AGAIN_HOME": str(Path(tmp) / "home")}):
                register_project(
                    repo,
                    remote_url="https://github.com/example/repo.git",
                    control_branch="operator-control",
                    chat_url="https://chatgpt.com/c/project",
                )
                with (
                    patch("do_again.browser.runtime.ensure_browser_running", return_value={"port": 9223}),
                    patch("do_again.browser.runtime._find_chatgpt_target", return_value=target),
                    patch("do_again.browser.runtime.wait_for_authenticated", return_value=(target, {"prompt": True})),
                    patch("do_again.browser.runtime._assistant_snapshot", return_value={"busy": False}),
                    patch("do_again.browser.runtime._context_limit_warning", return_value=""),
                    patch("do_again.browser.runtime._page_contains", return_value=False),
                    patch(
                        "do_again.browser.runtime.send_message",
                        return_value={"response": "submitted", "chat_url": target.url},
                    ) as send_mock,
                ):
                    value = notify_receipts(
                        repo,
                        [
                            {"request_id": "req-a", "state": "succeeded"},
                            {"request_id": "req-b", "state": "failed"},
                        ],
                    )
            sent = send_mock.call_args.args[1]
            self.assertIn("DO_AGAIN_RECEIPTS_READY request_ids=req-a,req-b", sent)
            self.assertIn("req-a state=succeeded", sent)
            self.assertIn("req-b state=failed", sent)
            self.assertFalse(send_mock.call_args.kwargs["wait_for_response"])
            self.assertEqual(value["response"], "submitted")

    def test_duplicate_receipt_marker_is_not_sent_twice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            target = cdp.Target(
                "target",
                "https://chatgpt.com/c/project",
                "",
                "ws://127.0.0.1/x",
            )
            with patch.dict(os.environ, {"DO_AGAIN_HOME": str(Path(tmp) / "home")}):
                register_project(
                    repo,
                    remote_url="https://github.com/example/repo.git",
                    control_branch="operator-control",
                    chat_url="https://chatgpt.com/c/project",
                )
                with (
                    patch("do_again.browser.runtime.ensure_browser_running", return_value={"port": 9223}),
                    patch("do_again.browser.runtime._find_chatgpt_target", return_value=target),
                    patch("do_again.browser.runtime.wait_for_authenticated", return_value=(target, {"prompt": True})),
                    patch("do_again.browser.runtime._page_contains", return_value=True),
                    patch("do_again.browser.runtime._assistant_snapshot", return_value={"busy": False}),
                    patch("do_again.browser.runtime._context_limit_warning", return_value=""),
                    patch("do_again.browser.runtime.send_message") as send_mock,
                ):
                    value = notify_receipt(repo, {"request_id": "req-dup", "state": "succeeded"})
            self.assertEqual(value["response"], "marker_visible")
            send_mock.assert_not_called()

    def test_context_limit_rolls_project_to_new_chat_before_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            old_target = cdp.Target(
                "old",
                "https://chatgpt.com/c/old",
                "",
                "ws://127.0.0.1/old",
            )
            new_target = cdp.Target(
                "new",
                "https://chatgpt.com/c/new",
                "",
                "ws://127.0.0.1/new",
            )
            with patch.dict(os.environ, {"DO_AGAIN_HOME": str(Path(tmp) / "home")}):
                record = register_project(
                    repo,
                    remote_url="https://github.com/example/repo.git",
                    control_branch="operator-control",
                    chat_url="https://chatgpt.com/c/old",
                )
                new_record = dict(record, chat_url="https://chatgpt.com/c/new")
                with (
                    patch("do_again.browser.runtime.ensure_browser_running", return_value={"port": 9223}),
                    patch("do_again.browser.runtime._find_chatgpt_target", return_value=old_target),
                    patch("do_again.browser.runtime.wait_for_authenticated", side_effect=lambda *args, **kwargs: (kwargs["target"], {"prompt": True})),
                    patch("do_again.browser.runtime._page_contains", return_value=False),
                    patch("do_again.browser.runtime._assistant_snapshot", return_value={"busy": False}),
                    patch("do_again.browser.runtime._context_limit_warning", return_value="maximum length"),
                    patch("do_again.browser.runtime._composer_state",
                          return_value={"url": old_target.url, "busy": False, "empty": True}),
                    patch(
                        "do_again.browser.runtime._rollover_project_chat",
                        return_value=(new_target, new_record),
                    ) as rollover_mock,
                    patch(
                        "do_again.browser.runtime.send_message",
                        return_value={
                            "response": "continuing",
                            "chat_url": "https://chatgpt.com/c/new",
                        },
                    ) as send_mock,
                ):
                    value = notify_receipt(repo, {"request_id": "req-roll", "state": "succeeded"})
            rollover_mock.assert_called_once()
            self.assertEqual(send_mock.call_args.args[0], new_target)
            self.assertEqual(value["chat_url"], "https://chatgpt.com/c/new")

    def test_stale_project_lease_is_observed_without_rewriting_the_binding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            with patch.dict(os.environ, {"DO_AGAIN_HOME": str(Path(tmp) / "home")}):
                value = register_project(repo)
                path = browser_paths().projects / f"{value['key']}.json"
                value["active"] = True
                value["daemon_pid"] = 999999999
                path.write_text(json.dumps(value), encoding="utf-8")
                prior = path.read_bytes()
                with patch("do_again.browser.runtime._pid_alive", return_value=False):
                    self.assertEqual(active_projects(), [])
                    self.assertEqual(deactivate_project(repo), {})
                    self.assertEqual(path.read_bytes(), prior)
                    replacement = activate_project(repo)
                self.assertEqual(active_projects(), [replacement])
                deactivate_project(repo)
                self.assertEqual(active_projects(), [])
                self.assertEqual(project_record(repo)["daemon_pid"], value["daemon_pid"])

    def test_live_or_uncertain_dedicated_lease_protects_browser_without_projects(self):
        with (tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"DO_AGAIN_HOME": tmp}),
              patch.object(runtime, "stop_browser") as stop):
            repo = Path(tmp)
            row = activate_project(repo)
            paths = browser_paths()
            name = row["key"] + ".json"
            (paths.projects / name).unlink()
            paths.projects.rmdir()
            self.assertEqual(active_projects(), [row])
            self.assertFalse(stop_if_unused())
            lease = paths.root / "leases" / name
            for invalid in (dict(row, active=1), dict(row, daemon_pid=True), dict(row, repo=str(repo / "other")), {}):
                runtime._atomic_json(lease, invalid)
                prior = lease.read_bytes()
                for action in (stop_if_unused, lambda: deactivate_project(repo), lambda: activate_project(repo)):
                    with self.subTest(row=invalid, action=action), self.assertRaises(BrowserError):
                        action()
                self.assertEqual(lease.read_bytes(), prior)
                self.assertFalse(paths.projects.exists())
            lease.unlink()
            lease.parent.rmdir()
            lease.parent.write_text("unreadable lease directory")
            with self.assertRaises(BrowserError):
                stop_if_unused()
            stop.assert_not_called()

    def test_replacement_during_browser_owner_probe_survives_cleanup_and_reacquisition(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"DO_AGAIN_HOME": tmp}):
            repo = Path(tmp)
            row = activate_project(repo)
            lease = browser_paths().root / "leases" / (row["key"] + ".json")
            replacement = dict(row, daemon_pid=os.getpid() + 1)

            def replace(pid):
                self.assertEqual(pid, os.getpid())
                runtime._atomic_json(lease, replacement)
                return True

            with patch.object(runtime, "_pid_alive", side_effect=replace), self.assertRaises(BrowserError):
                deactivate_project(repo)
            with patch.object(runtime, "_pid_alive", return_value=True):
                with self.assertRaises(BrowserError):
                    deactivate_project(repo)
                with self.assertRaises(BrowserError):
                    activate_project(repo)
                self.assertEqual(active_projects(), [replacement])
            self.assertEqual(json.loads(lease.read_text()), replacement)


if __name__ == "__main__":
    unittest.main()
