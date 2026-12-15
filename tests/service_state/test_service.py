from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from do_again.core import control
from do_again.core.agent import Agent
from do_again.core.schema import OperatorError
from do_again.platforms.base import PlatformInfo
from do_again.service import daemon, liveness, runtime
from do_again.service.runtime import (
    ServiceError,
    _default_policy,
    _launchd_plist,
    _posix_launcher_text,
    _systemd_quote,
    _systemd_unit,
    _windows_launcher_text,
    runtime_layout,
    service_status,
)


class ServiceRuntimeTests(unittest.TestCase):
    def _control_setup(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        repo = root / "project"
        repo.mkdir()
        self.enterContext(patch.dict(os.environ, {"DO_AGAIN_HOME": str(root / "home")}))

        def git(*args):
            return subprocess.run(["git", "-C", str(repo), *args], check=True,
                                  text=True, capture_output=True).stdout.strip()

        git("init", "-b", "main")
        git("config", "user.name", "Fixture")
        git("config", "user.email", "fixture@example.invalid")
        git("commit", "--allow-empty", "-qm", "baseline")
        git("init", "--bare", str(root / "remote.git"))
        git("remote", "add", "origin", str(root / "remote.git"))
        git("push", "origin", "main")
        git("commit", "--allow-empty", "-qm", "intended starting commit")
        return runtime_layout(repo), git

    def _wake_setup(self):
        layout, git = self._control_setup()
        (layout.repo / "do-again.toml").write_text("[do_again]\nbrowser=true\ncontinuous=true\n")
        layout = runtime_layout(layout.repo)
        head = runtime._ensure_remote_control_branch(layout)
        runtime._ensure_control_worktree(layout, head=head)
        layout.state_dir.mkdir()
        layout.policy_path.write_text("{}")
        (layout.state_dir / "liveness.json").write_text('{"progress_at": 1}')
        agent = Agent(repo=layout.repo, control_worktree=layout.control_worktree, branch=layout.branch,
                      state_dir=layout.state_dir, policy_path=layout.policy_path, executor=Mock())
        self.enterContext(patch.object(liveness.wakes, "authority", return_value={
            "project": str(layout.repo), "goal_revision": "fixture", "branch": layout.branch,
            "chat_url": "https://chatgpt.com/c/fixture", "route": None,
        }))
        self.enterContext(patch.object(liveness, "_ready_target", return_value=Mock()))
        send = self.enterContext(patch.object(liveness.browser, "send_message"))
        return agent, git, send

    def test_idle_monitor_requires_a_live_poll_and_the_same_project_worktree(self):
        agent, git, send = self._wake_setup()
        paths = agent.repo, agent.control_worktree, agent.state_dir
        with self.assertRaises(daemon.BrowserError):
            liveness.check_liveness(*paths)
        with self.assertRaises(daemon.BrowserError):
            liveness.check_liveness(*paths, agent=agent)
        agent._pinned_head()
        with patch.object(agent, "_remote_tip", side_effect=OperatorError("offline")), self.assertRaises(OperatorError):
            agent._pinned_head()
        with self.assertRaises(daemon.BrowserError):
            liveness.check_liveness(*paths, agent=agent)
        agent._pinned_head()
        moved = agent.control_worktree.rename(agent.control_worktree.with_name("moved"))
        with self.assertRaises(daemon.BrowserError):
            liveness.check_liveness(*paths, agent=agent)
        git("init", str(agent.control_worktree))
        with self.assertRaisesRegex(daemon.BrowserError, "unrelated"):
            liveness.check_liveness(*paths, agent=agent)
        send.assert_not_called()
        self.assertFalse((agent.state_dir / "wake-history").exists())
        agent.control_worktree.rename(agent.control_worktree.with_name("other"))
        moved.rename(agent.control_worktree)
        self.assertEqual(liveness.check_liveness(*paths, agent=agent), "recovering")
        send.assert_called_once()

    def test_idle_monitor_rechecks_git_even_when_queue_files_did_not_change(self):
        agent, git, send = self._wake_setup()
        agent._pinned_head()
        args = agent.repo, agent.control_worktree, agent.state_dir
        with patch.object(liveness, "_ready_target", side_effect=lambda *_: agent._pinned_head()):
            def drift(*args, **kwargs):
                git("-C", str(agent.control_worktree), "switch", "-c", "wrong")
                kwargs["before_dispatch"]()

            send.side_effect = drift
            with self.assertRaisesRegex(daemon.BrowserError, "control checkout changed"):
                liveness.check_liveness(*args, agent=agent)
        send.assert_called_once()
        with self.assertRaisesRegex(daemon.BrowserError, "control checkout changed"):
            liveness.check_liveness(*args, agent=agent)
        send.assert_called_once()

    def test_continuous_browser_monitor_rejects_alternate_control_and_state_before_starting(self):
        layout, _ = self._control_setup()
        (layout.repo / "do-again.toml").write_text("[do_again]\nbrowser=true\ncontinuous=true\n")
        command = runtime._agent_argv(layout)[3:]
        with patch.object(daemon.admission, "require_active"), patch.object(daemon, "Agent") as create:
            for option in ("--control-worktree", "--state-dir", "--branch", "--remote"):
                args = command.copy()
                args[args.index(option) + 1] = "alternate"
                with self.subTest(option=option), self.assertRaisesRegex(OperatorError, "configured control"):
                    daemon.main(args)
            create.assert_not_called()

    def test_control_creation_never_advances_an_intervening_branch(self):
        layout, git = self._control_setup()
        ref = "refs/heads/" + layout.branch
        previous = git("rev-parse", "HEAD^")
        run = runtime._run

        def race(argv, **kwargs):
            if argv[3] == "push":
                git("push", "origin", previous + ":" + ref)
            return run(argv, **kwargs)

        with patch.object(runtime, "_run", side_effect=race), self.assertRaises(ServiceError):
            runtime._ensure_remote_control_branch(layout)
        self.assertEqual(git("ls-remote", "origin", ref), previous + "\t" + ref)

    def test_setup_preserves_unrelated_and_nested_control_roots(self):
        layout, git = self._control_setup()
        control = layout.control_worktree
        control.parent.mkdir(parents=True, exist_ok=True)
        git("clone", str(layout.repo), str(control))
        with self.assertRaisesRegex(ServiceError, "unrelated"):
            runtime._ensure_control_worktree(layout)
        self.assertEqual(git("-C", str(control), "rev-parse", "HEAD"), git("rev-parse", "HEAD"))
        from dataclasses import replace
        folder = layout.repo / "nested"
        folder.mkdir()
        with self.assertRaisesRegex(ServiceError, "worktree root"):
            runtime._ensure_control_worktree(replace(layout, control_worktree=folder))

    def test_setup_rejects_another_push_destination_before_network_activity(self):
        layout, git = self._control_setup()
        git("config", "remote.origin.pushurl", str(layout.repo.parent / "another.git"))
        with patch.object(runtime, "_run") as transport, self.assertRaisesRegex(ServiceError, "single matching"):
            runtime._ensure_remote_control_branch(layout)
        transport.assert_not_called()

    def test_control_lookup_error_cannot_authorize_creation(self):
        layout, git = self._control_setup()
        run = runtime._run

        def fail_lookup(argv, **kwargs):
            if argv[3] == "ls-remote":
                return subprocess.CompletedProcess(argv, 128, "", "unavailable")
            return run(argv, **kwargs)

        with patch.object(runtime, "_run", side_effect=fail_lookup) as calls, self.assertRaises(ServiceError):
            runtime._ensure_remote_control_branch(layout)
        self.assertFalse(any(c.args[0][3] == "push" for c in calls.call_args_list))
        self.assertEqual(git("ls-remote", "origin", "refs/heads/" + layout.branch), "")

    def test_control_creation_uses_one_commit_despite_head_and_fetch_head_changes(self):
        layout, git = self._control_setup()
        ref = "refs/heads/" + layout.branch
        intended = git("rev-parse", "HEAD")
        git("config", "push.followTags", "true")
        git("tag", "-a", "private-tag", "-m", "local tag")
        run = runtime._run

        def race(argv, **kwargs):
            if argv[3] == "push":
                git("commit", "--allow-empty", "-qm", "unrelated later work")
            if argv[3] == "worktree":
                git("fetch", "origin", "refs/heads/main")
            return run(argv, **kwargs)

        with patch.object(runtime, "_run", side_effect=race):
            head = runtime._ensure_remote_control_branch(layout)
            runtime._ensure_control_worktree(layout, head=head)
        self.assertEqual(git("ls-remote", "origin", ref), intended + "\t" + ref)
        self.assertEqual(git("ls-remote", "--tags", "origin"), "")
        self.assertEqual(git("-C", str(layout.control_worktree), "rev-parse", "HEAD"), intended)

    def test_control_branch_rejects_main(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(
                ["git", "init", "-b", "main"],
                cwd=repo,
                check=True,
                capture_output=True,
            )
            (repo / "do-again.toml").write_text(
                '[do_again]\ncontrol_branch = "main"\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ServiceError, "unsafe control branch"):
                runtime_layout(repo)

    def test_browser_flag_is_explicit_and_boolean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            (repo / "do-again.toml").write_text(
                '[do_again]\nbrowser = true\n', encoding="utf-8"
            )
            self.assertTrue(runtime_layout(repo).browser_enabled)
            (repo / "do-again.toml").write_text(
                '[do_again]\nbrowser = "yes"\n', encoding="utf-8"
            )
            with self.assertRaisesRegex(ServiceError, "browser must be true or false"):
                runtime_layout(repo)

    def test_custom_remote_is_read_from_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            (repo / "do-again.toml").write_text(
                '[do_again]\n'
                'control_branch = "operator-control"\n'
                'remote = "automation"\n',
                encoding="utf-8",
            )
            self.assertEqual(runtime_layout(repo).remote, "automation")

    def test_project_layout_cannot_mix_two_edits_and_wakes_read_the_next_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve()
            path = repo / "do-again.toml"
            path.write_text('[do_again]\ncontrol_branch="first"\nremote="alpha"\nbrowser=false\n')
            read = control.read_record_bytes

            def change(file):
                raw = read(file)
                path.write_text('[do_again]\ncontrol_branch="second"\nremote="beta"\nbrowser=true\n')
                return raw

            with patch.object(control, "read_record_bytes", side_effect=change) as reads:
                layout = runtime_layout(repo)
            reads.assert_called_once_with(path)
            self.assertEqual((layout.branch, layout.remote, layout.browser_enabled), ("first", "alpha", False))
            current = liveness._settings(repo)
            self.assertEqual((current["control_branch"], current["remote"], current["browser"]), ("second", "beta", True))

    def test_indirect_or_invalid_settings_never_default_to_another_control_destination(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            path = repo / "do-again.toml"
            for raw in ('[do_again]\nremote=1', '[do_again]\ncontrol_branch=false', '[do_again]\nbrowser=1'):
                path.write_text(raw)
                with self.subTest(raw=raw), self.assertRaises(ServiceError):
                    runtime_layout(repo)
                with self.assertRaises(OperatorError):
                    liveness._settings(repo)
            path.unlink()
            path.mkdir()
            with self.assertRaises(ServiceError):
                runtime_layout(repo)

    def test_invalid_remote_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            (repo / "do-again.toml").write_text(
                '[do_again]\n'
                'control_branch = "operator-control"\n'
                'remote = "../bad"\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ServiceError, "invalid Git remote"):
                runtime_layout(repo)

    def test_custom_policy_source_is_project_scoped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            policy = repo / "policy.json"
            policy.write_text('{"schema_version": 1}\n', encoding="utf-8")
            (repo / "do-again.toml").write_text(
                '[do_again]\n'
                'control_branch = "operator-control"\n'
                'policy = "policy.json"\n',
                encoding="utf-8",
            )
            self.assertEqual(runtime_layout(repo).policy_source, policy.resolve())

    def test_custom_policy_cannot_escape_repository(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            outside = root / "outside.json"
            outside.write_text('{"schema_version": 1}\n', encoding="utf-8")
            (repo / "do-again.toml").write_text(
                '[do_again]\n'
                'control_branch = "operator-control"\n'
                'policy = "../outside.json"\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ServiceError, "inside the repository"):
                runtime_layout(repo)

    def test_runtime_layout_is_stable_and_project_scoped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            with patch.dict(os.environ, {"DO_AGAIN_HOME": str(root / "home")}):
                first = runtime_layout(repo)
                second = runtime_layout(repo)
            self.assertEqual(first.key, second.key)
            self.assertEqual(first.label, second.label)
            self.assertTrue(first.label.startswith("io.github.tran-steven.do-again."))
            self.assertEqual(first.root.parent, (root / "home" / "projects").resolve())

    def test_default_policy_is_packaged(self) -> None:
        policy = _default_policy()
        self.assertEqual(policy["schema_version"], 1)
        self.assertIn("scratch_script", policy["allowed_operations"])
        self.assertTrue(policy["agent_launchd_label"].startswith("io.github.tran-steven.do-again"))

        self.assertNotIn("control_plane_launcher", policy["allowed_operations"])
        self.assertNotIn("deploy_cp1_bundle_at_stop", policy["allowed_operations"])
        self.assertNotIn("launchctl_action", policy["allowed_operations"])
        self.assertNotIn("capture_screenshot", policy["allowed_operations"])

    def test_launchd_plist_uses_copied_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            with patch.dict(os.environ, {"DO_AGAIN_HOME": str(root / "home")}):
                layout = runtime_layout(repo)
            value = _launchd_plist(layout)
            self.assertEqual(value["Label"], layout.label)
            self.assertEqual(value["WorkingDirectory"], str(repo.resolve()))
            self.assertEqual(value["EnvironmentVariables"]["PYTHONPATH"], str(layout.runtime_source))
            self.assertEqual(value["EnvironmentVariables"]["DO_AGAIN_HOME"], str(layout.root.parent.parent))
            self.assertIn("do_again.service.daemon", value["ProgramArguments"])
            self.assertTrue(value["KeepAlive"])

    def test_systemd_unit_uses_user_scoped_copied_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo with spaces"
            repo.mkdir()
            with patch.dict(os.environ, {"DO_AGAIN_HOME": str(root / "home")}):
                layout = runtime_layout(repo)
            launcher = _posix_launcher_text(layout)
            unit = _systemd_unit(layout)
            self.assertIn("PYTHONPATH=", launcher)
            self.assertIn(str(layout.runtime_source), launcher)
            self.assertIn("DO_AGAIN_HOME=", launcher)
            self.assertIn(str(layout.root.parent.parent), launcher)
            self.assertIn("do_again.service.daemon", launcher)
            self.assertIn("Restart=always", unit)
            self.assertIn(_systemd_quote(str(layout.root / "run-agent.sh")), unit)
            self.assertIn(_systemd_quote(str(repo.resolve())), unit)

    def test_windows_launcher_uses_copied_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            with patch.dict(os.environ, {"DO_AGAIN_HOME": str(root / "home")}):
                layout = runtime_layout(repo)
            launcher = _windows_launcher_text(layout)
            self.assertIn("PYTHONPATH=", launcher)
            self.assertIn(str(layout.runtime_source), launcher)
            self.assertIn("DO_AGAIN_HOME=", launcher)
            self.assertIn(str(layout.root.parent.parent), launcher)
            self.assertIn("do_again.service.daemon", launcher)
            self.assertIn("PYTHONDONTWRITEBYTECODE", launcher)

    @patch("do_again.service.runtime._linux_pid", return_value=4321)
    @patch("do_again.service.runtime._linux_running", return_value=True)
    @patch("do_again.service.runtime.linux_service_definition_path")
    @patch("do_again.service.runtime.detect_platform")
    @patch("do_again.service.runtime.find_repo")
    def test_linux_status_reports_installed_running(
        self, find_repo_mock, detect, unit_path, running, pid
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            find_repo_mock.return_value = repo.resolve()
            detect.return_value = PlatformInfo(name="linux", service_manager="systemd", supported=True)
            unit = root / "do-again.service"
            unit.write_text("[Service]\n")
            unit_path.return_value = unit
            with patch.dict(os.environ, {"DO_AGAIN_HOME": str(root / "home")}):
                value = service_status(repo)
            self.assertTrue(value["installed"])
            self.assertTrue(value["running"])
            self.assertEqual(value["pid"], 4321)

    @patch("do_again.service.runtime._windows_running", return_value=True)
    @patch("do_again.service.runtime._windows_task_exists", return_value=True)
    @patch("do_again.service.runtime.detect_platform")
    @patch("do_again.service.runtime.find_repo")
    def test_windows_status_reports_task_state(
        self, find_repo_mock, detect, exists, running
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            find_repo_mock.return_value = repo.resolve()
            detect.return_value = PlatformInfo(name="windows", service_manager="task-scheduler", supported=True)
            with patch.dict(os.environ, {"DO_AGAIN_HOME": str(root / "home")}):
                value = service_status(repo)
            self.assertTrue(value["installed"])
            self.assertTrue(value["running"])
            self.assertIsNone(value["pid"])

    @patch("do_again.service.runtime.detect_platform")
    def test_background_lifecycle_rejects_unknown_platform(self, detect) -> None:
        detect.return_value = PlatformInfo(name="plan9", service_manager="unknown", supported=False)
        from do_again.service.runtime import _require_supported_background_platform

        with self.assertRaises(ServiceError):
            _require_supported_background_platform()

    def test_run_error_wraps_missing_binary(self) -> None:
        from do_again.service.runtime import _run

        with patch("do_again.service.runtime.subprocess.run", side_effect=FileNotFoundError("missing")):
            proc = _run(["missing"], check=False)
            self.assertEqual(proc.returncode, 127)
            with self.assertRaises(ServiceError):
                _run(["missing"])


if __name__ == "__main__":
    unittest.main()
