from __future__ import annotations

import json
import os
import plistlib
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from do_again.core import agent as worker, control
from do_again.core.agent import Agent
from do_again.core.schema import OperatorError, request_fingerprint
from receipt_fixture import ReceiptSurface, terminal
from do_again.platforms import PlatformInfo
from do_again.service import daemon, liveness, runtime
from do_again.service.runtime import (
    ServiceError,
    _default_policy,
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

    def _poller_setup(self):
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
        return agent, git

    def _wake_setup(self):
        agent, git = self._poller_setup()
        layout = runtime_layout(agent.repo)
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

    def _queued_batch(self):
        agent, _ = self._poller_setup()
        surface = ReceiptSurface(self, agent.repo, home=os.environ["DO_AGAIN_HOME"])
        rid = "ordinary-callback"
        request = dict(request_id=rid, operation="status")
        receipt = dict(request, state="succeeded", request_fingerprint=request_fingerprint(request))
        agent.write_ledger(rid, dict(state="terminal", request_fingerprint=receipt["request_fingerprint"], receipt=receipt))
        daemon._queue_receipt(agent.state_dir, receipt)
        return agent, surface, request, receipt

    def test_receipt_uses_the_pollers_verified_commit_without_an_extra_sync(self):
        agent, surface, request, receipt = self._queued_batch()
        args = agent.repo, agent.state_dir
        self.assertEqual(daemon._drain_browser_outbox(*args, agent=agent), 0)
        self.assertFalse((agent.state_dir / "browser_delivery_retry.json").exists())
        agent.publish_json(Path("automation/do_again/requests/ordinary-callback.json"), request, "request")
        with self.assertRaisesRegex(daemon.BrowserError, "missing from the synchronized"):
            daemon._drain_browser_outbox_locked(*args, agent=agent)
        surface.notify.assert_not_called()
        agent.publish_receipt(receipt)
        with self.assertRaises(daemon.BrowserSubmissionUncertain):
            daemon._drain_browser_outbox_locked(*args, agent=agent)
        self.assertEqual(daemon._drain_browser_outbox_locked(*args, agent=agent), 1)
        surface.enter.assert_called_once()

    def test_disabling_browser_after_receipt_reservation_stops_the_final_press(self):
        agent, surface, request, receipt = self._queued_batch()
        agent.publish_json(Path("automation/do_again/requests/ordinary-callback.json"), request, "request")
        agent.publish_receipt(receipt)
        journal = daemon._uncertain_delivery_path(agent.state_dir)
        reserve = daemon.reserve_bytes

        def disable(path, content):
            reserve(path, content)
            if path == journal:
                (agent.repo / "do-again.toml").write_text("[do_again]\nbrowser=false\n")

        with patch.object(daemon, "reserve_bytes", side_effect=disable), self.assertRaises(daemon.BrowserError):
            daemon._drain_browser_outbox_locked(agent.repo, agent.state_dir, agent=agent)
        self.assertTrue(journal.exists())
        surface.enter.assert_not_called()
        self.assertTrue(daemon._pending_outbox(agent.state_dir))

    def test_legacy_or_indeterminate_browser_lease_blocks_another_one_shot_owner(self):
        agent, _ = self._poller_setup()
        layout = runtime_layout(agent.repo)
        args = [*runtime._agent_argv(layout)[3:], "--once"]
        with (patch.object(daemon.admission, "require_active"), patch.object(daemon, "Agent") as create,
              patch.object(runtime, "pid_alive", return_value=True) as live):
            for folder in ("leases", "projects"):
                path = layout.root.parents[1] / "browser" / folder / (layout.key + ".json")
                for pid in (321, True, None, "321"):
                    row = dict(repo=str(layout.repo), active=True, daemon_pid=pid)
                    daemon.atomic_json(path, row)
                    with self.subTest(folder=folder, pid=pid), self.assertRaises(OperatorError):
                        daemon.main(args)
                    self.assertEqual(json.loads(path.read_text()), row)
                daemon.atomic_json(path, dict(row, daemon_pid=321))
                live.return_value = None
                with self.assertRaises(OperatorError):
                    daemon.main(args)
                live.return_value = False
                self.assertIsNone(runtime.browser_lease_pid(layout))
                self.assertIs(json.loads(path.read_text())["active"], True)
                path.unlink()
                live.return_value = True
            create.assert_not_called()

    def test_browser_lease_precedence_and_changes_during_legacy_observation(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"DO_AGAIN_HOME": tmp}))
        layout = runtime._service_identity(Path(tmp) / "project")
        root = layout.root.parents[1] / "browser"
        legacy = root / "projects" / (layout.key + ".json")
        lease = root / "leases" / legacy.name
        row = dict(repo=str(layout.repo))
        daemon.atomic_json(legacy, row)
        self.assertIsNone(runtime.browser_lease_pid(layout))
        daemon.atomic_json(legacy, dict(row, active=True, daemon_pid=321))

        def acquire(pid):
            self.assertEqual(pid, 321)
            daemon.atomic_json(lease, dict(row, active=True, daemon_pid=654))
            return False

        with patch.object(runtime, "pid_alive", side_effect=acquire), self.assertRaises(OperatorError):
            runtime.browser_lease_pid(layout)
        with patch.object(runtime, "pid_alive", return_value=True):
            self.assertEqual(runtime.browser_lease_pid(layout), 654)
            daemon.atomic_json(lease, dict(row, active=False, daemon_pid=None))
            self.assertIsNone(runtime.browser_lease_pid(layout))
            for invalid in (dict(row, active=False, daemon_pid=321), dict(row, key="other", active=False), row):
                daemon.atomic_json(lease, invalid)
                with self.subTest(invalid=invalid), self.assertRaises(OperatorError):
                    runtime.browser_lease_pid(layout)
        self.assertEqual(json.loads(legacy.read_text())["daemon_pid"], 321)

    def test_once_preserves_the_live_monitor_and_reports_delivery_separately(self):
        agent, _ = self._poller_setup()
        layout = runtime_layout(agent.repo)
        args = [*runtime._agent_argv(layout)[3:], "--once"]
        with (patch.object(daemon.admission, "require_active"), patch.object(daemon, "Agent") as create,
              patch.object(daemon.signal, "signal") as handlers, patch.object(daemon, "activate_project") as activate,
              patch.object(runtime, "pid_alive", return_value=True),
              patch.object(daemon, "deactivate_project") as release, patch.object(daemon, "stop_if_unused") as stop,
              patch.object(daemon.browser_runtime, "ensure_browser_running") as start, patch.object(daemon, "check_liveness") as wake):
            with daemon.exclusive_guard(layout.state_dir / "browser_monitor.lock", 0) as held:
                self.assertTrue(held)
                with self.assertRaisesRegex(OperatorError, "already owns"):
                    daemon.main(args)
                create.assert_not_called()
            create.return_value.run.return_value = 0
            self.assertEqual(daemon.main(args), 0)
            activate.assert_not_called()
            start.assert_not_called()
            stop.assert_not_called()
            daemon._queue_receipt(layout.state_dir, terminal("offline", layout.state_dir))

            def interrupt(*, once):
                handlers.call_args.args[1](0, None)
                return 0

            create.return_value.run.side_effect = interrupt
            self.assertEqual(daemon.main(args), 0)
            activate.assert_not_called()
            self.assertTrue(daemon._pending_outbox(layout.state_dir))
            create.return_value.run.side_effect = None
            lease = layout.root.parents[1] / "browser" / "leases" / (layout.key + ".json")
            activate.side_effect = lambda repo: daemon.atomic_json(
                lease, dict(repo=str(repo), active=True, daemon_pid=os.getpid()))
            with patch.object(daemon, "_drain_browser_outbox", side_effect=daemon.BrowserAuthRequired("expired")):
                self.assertEqual(daemon.main(args), 0)
            self.assertEqual(json.loads((layout.state_dir / "browser_status.json").read_text())["state"],
                             "auth_required")
            activate.assert_called_once()
            release.assert_called_once()
            stop.assert_called_once()
            wake.assert_not_called()
            self.assertEqual(create.return_value.run.call_count, 3)

            def replace_owner(*args, **kwargs):
                daemon.atomic_json(lease, dict(repo=str(layout.repo), active=True, daemon_pid=os.getpid() + 1))
                return 0

            lease.unlink()
            with patch.object(daemon, "_drain_browser_outbox", side_effect=replace_owner):
                self.assertEqual(daemon.main(args), 0)
            self.assertEqual(json.loads(lease.read_text())["daemon_pid"], os.getpid() + 1)
            release.assert_called_once()
            stop.assert_called_once()

    def test_worker_module_uses_daemon_admission_and_never_inherits_browser_or_canary_privileges(self):
        layout, _ = self._control_setup()
        args = runtime._agent_argv(layout)[3:]
        args[args.index("--branch") + 1] = "worker-control"
        args[args.index("--remote") + 1] = "worker-remote"
        with (patch.object(daemon.admission, "require_active") as gate, patch.object(daemon, "Agent") as create,
              patch.object(daemon.signal, "signal"), patch.object(daemon, "activate_project") as activate):
            gate.side_effect = OperatorError("paused")
            with self.assertRaisesRegex(OperatorError, "paused"):
                worker.main(args)
            create.assert_not_called()
            gate.side_effect = None
            create.return_value.run.return_value = 7
            for suffix in ([], ["--once"]):
                self.assertEqual(worker.main(args + suffix), 7)
                create.return_value.run.assert_called_with(once=bool(suffix))
                create.assert_called_with(repo=layout.repo, control_worktree=layout.control_worktree,
                                          branch="worker-control", remote="worker-remote",
                                          policy_path=layout.policy_path, state_dir=layout.state_dir,
                                          receipt_callback=None)
            create.reset_mock()
            with patch("sys.stderr"), self.assertRaises(SystemExit) as unknown:
                worker.main(args + ["--reviewed-read-canary", "fixture", "a"*64])
            self.assertEqual(unknown.exception.code, 2)
            config = layout.repo / "do-again.toml"
            for role in ("browser=true", "browser=false\nembedded_chat=true"):
                config.write_text("[do_again]\n" + role + "\n")
                with self.assertRaises(OperatorError):
                    worker.main(args)
            config.write_text("[do_again]\nbrowser=false\n")
            (layout.state_dir / "read-canary").mkdir(parents=True)
            self.assertEqual(worker.main(args), 2)
            activate.assert_not_called()
            create.assert_not_called()

    def test_embedded_role_cannot_start_a_headless_ordinary_worker_or_create_control_state(self):
        layout, _ = self._control_setup()
        (layout.repo / "do-again.toml").write_text("[do_again]\nbrowser=false\nembedded_chat=true\n")
        layout = runtime_layout(layout.repo)
        args = runtime._agent_argv(layout)[3:]
        with (patch.object(daemon.admission, "require_active"), patch.object(daemon, "Agent") as create,
              patch.object(runtime, "_control_address") as remote):
            for suffix in ([], ["--once"]):
                with self.assertRaisesRegex(OperatorError, "ordinary daemon"):
                    daemon.main(args + suffix)
            with self.assertRaises(ServiceError):
                runtime._ensure_remote_control_branch(layout)
            with self.assertRaises(ServiceError):
                runtime._ensure_control_worktree(layout, head="a" * 40)
            create.assert_not_called()
            remote.assert_not_called()
            self.assertFalse(layout.root.exists())

    def test_browser_monitor_rejects_alternate_control_and_state_before_starting(self):
        layout, _ = self._control_setup()
        (layout.repo / "do-again.toml").write_text("[do_again]\nbrowser=true\ncontinuous=true\n")
        command = runtime._agent_argv(layout)[3:]
        with patch.object(daemon.admission, "require_active"), patch.object(daemon, "Agent") as create:
            for option in ("--control-worktree", "--state-dir", "--branch", "--remote", "--policy"):
                args = command.copy()
                args[args.index(option) + 1] = "alternate"
                for suffix in ([], ["--once"]):
                    with self.subTest(option=option, suffix=suffix), self.assertRaisesRegex(OperatorError, "configured control"):
                        daemon.main(args + suffix)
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
        self.assertEqual(set(policy["allowed_operations"]),
                         {"status", "run_tests", "repo_script", "scratch_script", "extended_exec"})
        self.assertTrue(policy["agent_launchd_label"].startswith("io.github.tran-steven.do-again"))
        self.assertFalse({"bash", "sh", "zsh"}.intersection(policy["extended_exec_binaries"]))
        self.assertFalse({"fetch", "pull", "checkout", "switch"}.intersection(policy["git_allowed_subcommands"]))

    def _service_fixture(self, platform):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        repo = root / "project folder"
        repo.mkdir()
        self.enterContext(patch.dict(os.environ, {"DO_AGAIN_HOME": str(root / "home")}))
        self.enterContext(patch.object(runtime, "find_repo", return_value=repo))
        self.enterContext(patch.object(runtime, "detect_platform", return_value=PlatformInfo(
            name=platform, service_manager=platform, supported=True)))
        self.enterContext(patch.object(runtime, "_domain", return_value="gui/501"))
        layout = runtime._service_identity(repo, branch="project-control", remote="relay")
        definition = root / "registered"
        self.enterContext(patch.object(runtime, "macos_service_definition_path", return_value=definition))
        self.enterContext(patch.object(runtime, "linux_service_definition_path", return_value=definition))
        if platform == "macos":
            env = dict(PYTHONPATH=str(layout.runtime_source), DO_AGAIN_HOME=str(layout.root.parent.parent))
            definition.write_bytes(plistlib.dumps(dict(Label=layout.label, WorkingDirectory=str(repo),
                                                       EnvironmentVariables=env, ProgramArguments=runtime._agent_argv(layout))))
        if platform == "linux":
            definition.write_bytes(runtime._systemd_unit(layout).encode())
        self.evidence = (layout.state_dir / "ledger/started.json", layout.control_worktree / "unsaved",
                         layout.state_dir / "browser_submission_uncertain.json", layout.policy_path,
                         layout.root / "runtime_upgrade.json")
        for path in self.evidence:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"keep")
        manager = self.enterContext(patch.object(runtime, "_run", side_effect=AssertionError("unexpected command")))
        return layout, definition, manager

    def _assert_retained(self, result):
        self.assertIs(result["stopped"], True)
        self.assertIs(result["installed"], False)
        self.assertIs(result["running"], False)
        self.assertIs(result["runtime_retained"], True)
        for path in self.evidence:
            self.assertEqual(path.read_bytes(), b"keep")

    @staticmethod
    def _reply(stdout="", *, code=0, error=""):
        return subprocess.CompletedProcess([], code, stdout, error)

    def test_loaded_launch_agent_is_not_running_or_stopped_and_uninstall_preserves_evidence(self):
        layout, definition, manager = self._service_fixture("macos")
        waiting = self._reply("state = waiting\n")
        running = self._reply("state = running\n pid = 4321\n")
        removed = self._reply(code=113, error=f'Could not find service "{layout.label}" in domain')
        manager.side_effect = [waiting, running, waiting, self._reply(), removed, removed]
        status = service_status(layout.repo)
        self.assertFalse(status["running"])
        self.assertFalse(status["stopped"])
        self.assertEqual(service_status(layout.repo)["pid"], 4321)
        self._assert_retained(runtime.uninstall_service(layout.repo))
        self.assertFalse(definition.exists())
        self.assertEqual([call.args[0][1] for call in manager.call_args_list].count("bootout"), 1)

    def test_foreign_or_aliased_registration_cannot_be_removed(self):
        layout, definition, manager = self._service_fixture("macos")
        saved = definition.read_bytes()
        definition.write_bytes(plistlib.dumps(dict(Label=layout.label, WorkingDirectory=str(layout.repo),
                                                  ProgramArguments=["other"])))
        with self.assertRaises(ServiceError):
            runtime.uninstall_service(layout.repo)
        definition.write_bytes(saved)
        alias = definition.with_suffix(".alias")
        alias.hardlink_to(definition)
        with self.assertRaises(ServiceError):
            runtime.uninstall_service(layout.repo)
        manager.assert_not_called()
        self.assertEqual(definition.read_bytes(), saved)
        self.assertEqual(alias.read_bytes(), saved)

    def test_unknown_manager_result_cannot_claim_a_successful_stop(self):
        layout, definition, manager = self._service_fixture("macos")
        manager.side_effect = [self._reply(code=1, error="permission denied")]
        with self.assertRaisesRegex(ServiceError, "could not verify"):
            runtime.uninstall_service(layout.repo)
        self.assertTrue(definition.exists())
        manager.assert_called_once()

    def test_changed_registration_survives_stop_even_if_configuration_is_unreadable(self):
        layout, definition, manager = self._service_fixture("macos")
        (layout.repo / "do-again.toml").write_bytes(b"invalid configuration")

        def change(argv, **kwargs):
            if argv[1] == "bootout":
                definition.write_bytes(b"interrupted replacement")
                return self._reply()
            if definition.read_bytes() == b"interrupted replacement":
                return self._reply(code=113, error=f'Could not find service "{layout.label}" in domain')
            return self._reply("state = running\npid = 4321")

        manager.side_effect = change
        with self.assertRaises(ServiceError):
            runtime.uninstall_service(layout.repo)
        self.assertEqual(definition.read_bytes(), b"interrupted replacement")

    def test_systemd_uses_one_status_snapshot_and_preserves_runtime_after_confirmed_removal(self):
        layout, definition, manager = self._service_fixture("linux")
        active = self._reply("ActiveState=active\nMainPID=4321\nLoadState=loaded")
        idle = self._reply("ActiveState=inactive\nMainPID=0\nLoadState=loaded")
        removed = self._reply("ActiveState=inactive\nMainPID=0\nLoadState=not-found", code=4)
        manager.side_effect = [active, active, self._reply(), idle, self._reply(), self._reply(), removed]
        self.assertEqual(service_status(layout.repo)["pid"], 4321)
        manager.assert_called_once()
        self._assert_retained(runtime.uninstall_service(layout.repo))
        self.assertEqual([call.args[0][2] for call in manager.call_args_list],
                         ["show", "show", "stop", "show", "disable", "daemon-reload", "show"])
        self.assertFalse(definition.exists())

    def test_failed_disable_keeps_unit_and_runtime(self):
        layout, definition, manager = self._service_fixture("linux")
        idle = self._reply("ActiveState=inactive\nMainPID=0\nLoadState=loaded")
        manager.side_effect = [idle, ServiceError("disable refused")]
        with self.assertRaisesRegex(ServiceError, "disable refused"):
            runtime.uninstall_service(layout.repo)
        self.assertEqual(definition.read_text(), runtime._systemd_unit(layout))
        self.assertTrue(all(path.is_file() for path in self.evidence))

    def test_task_scheduler_requires_exact_launcher_and_confirmed_stop(self):
        layout, _, manager = self._service_fixture("windows")
        xml = ('<Task xmlns="urn:synthetic"><Actions><Exec><Command>"'
               + str(layout.root / "run-agent.cmd") + '"</Command></Exec></Actions></Task>')
        found = self._reply()
        manager.side_effect = [found, self._reply(xml), found, self._reply("Status: Running"),
                               found, found, self._reply("Status: Ready"), found, self._reply(xml), found,
                               self._reply(code=1, error="The system cannot find the file specified.")]
        with patch.object(runtime.shutil, "which", return_value=None):
            self._assert_retained(runtime.uninstall_service(layout.repo))
        commands = [call.args[0][1] for call in manager.call_args_list]
        self.assertLess(commands.index("/End"), commands.index("/Delete"))
        manager.side_effect = [found, self._reply(xml.replace("run-agent.cmd", "different.cmd"))]
        with self.assertRaisesRegex(ServiceError, "does not match"):
            runtime.uninstall_service(layout.repo)

    def test_manager_timeout_is_bounded_and_cannot_be_misread_as_absence(self):
        with patch.object(runtime.subprocess, "run", side_effect=subprocess.TimeoutExpired("manager", 15)) as call:
            with self.assertRaisesRegex(ServiceError, "service manager timed out"):
                runtime._run(["systemctl", "--user", "show"], check=False)
        self.assertEqual(call.call_args.kwargs["timeout"], 15)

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
