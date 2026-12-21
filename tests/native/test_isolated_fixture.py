"""Private disposable checkouts and simulated peers. Never enroll a service or open a browser."""
from __future__ import annotations

import io
import json
import os
import shlex
import shutil
import subprocess
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from do_again.browser import runtime as browser
from do_again.core import read_canary as c
from do_again.core.schema import OperatorError, request_fingerprint, utc_now
from do_again.service import canary_agent, daemon
from do_again.supervisor import admission, fixture, macos_execution as native
from do_again.supervisor.authority import AuthorityRegistry
from do_again.supervisor.macos_server import worktree_authority
from receipt_fixture import ReceiptSurface

SOURCE = Path(__file__).resolve().parents[2]


@unittest.skipUnless(os.name == "posix", "POSIX fixture packaging")
class IsolatedFixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(sys, "path", [str(SOURCE / "tools"), *sys.path]))
        import prepare_read_fixture as prep
        self.prep = prep
        self.enterContext(patch.dict(os.environ, {"GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "file",
                                               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}))
        self.enterContext(patch.object(Path, "home", return_value=self.root))
        for m in (fixture, native):
            self.enterContext(patch.object(m, "EXECUTION_ROOT", self.root / "dedicated"))
        self.remote = self.root / "only.git"
        self.enterContext(patch.object(c, "ORIGIN", str(self.remote)))
        self.config = fixture.configuration(self.root, 501, 20, 489, prep.build.git(SOURCE, "rev-parse", "HEAD"),
                                            parent="a"*64)
        self.project = fixture.validate_config(self.config)

    def test_source_batch_rejects_corrupt_payload_without_writing(self):
        build = self.prep.build
        original = build.subprocess.check_output
        target = self.root / "only"
        target.mkdir()

        def corrupted(command, **kwargs):
            data = original(command, **kwargs)
            if "cat-file" in command:
                return data[:-2] + bytes([data[-2] ^ 1]) + data[-1:]
            return data

        with patch.object(build.subprocess, "check_output", side_effect=corrupted), self.assertRaises(ValueError):
            build.stage_package(SOURCE, self.config["source_sha"], target)
        self.assertEqual(list(target.iterdir()), [])
        build.stage_package(SOURCE, self.config["source_sha"], target)
        self.assertEqual((target / "bootstrap.py").read_bytes(),
                         (SOURCE / "tools/macos_supervisor_bootstrap.py").read_bytes())
        self.assertNotIn("fixture.py", os.listdir(target))

    def test_incomplete_or_substituted_stage_cannot_reach_client_creation(self):
        stage = self.root / "stage"
        payload = stage / "payload"
        payload.mkdir(parents=True, mode=0o700)
        stage.chmod(0o700)
        config = payload / "config.json"
        config.write_text(json.dumps(self.config))
        example = stage / "expired-example.json"
        example.touch()
        with self.assertRaises(RuntimeError):
            self.prep.verify_prepared(SOURCE, stage, "a"*64)
        with patch.object(sys, "platform", "darwin"), patch.object(os, "geteuid", return_value=501), \
                patch.object(self.prep, "prepare_client") as client, \
                patch.object(self.prep.build, "git", return_value=""), redirect_stderr(io.StringIO()), \
                patch.object(sys, "argv", ["synthetic", "--client-only", "--output", str(stage)]), \
                self.assertRaises(SystemExit):
            self.prep.main()
        client.assert_not_called()

    def test_distribution_stage_uses_tracked_source_and_an_expired_example(self):
        def facade(rel, executable):
            def write(payload):
                path = payload / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(f'#!/bin/sh\nexec {shlex.quote(executable)} "$@"\n')
                path.chmod(0o700)
            return write

        framework = (sys.platform == "darwin" and
                     (Path(sys.base_prefix) / "Resources/Python.app/Contents/MacOS/Python").is_file())
        if not framework:
            self.enterContext(patch.object(self.prep.build, "seal_runtime",
                                           facade("runtimes/python/bin/python3", sys.executable)))
        if sys.platform != "darwin":
            self.enterContext(patch.object(self.prep.build, "seal_git",
                                           facade("runtimes/git/bin/git", shutil.which("git"))))
            self.enterContext(patch.object(self.prep, "seal_https",
                                           facade("runtimes/git/bin/git-remote-https", "/usr/bin/false")))
        output = self.root / "stage with spaces"
        report = self.prep.stage(SOURCE, output, self.config)
        self.assertFalse(report["production_ready"])
        self.assertEqual(report["expired_example"], "c6537fb81adc9951ef960495ab6b1a7526a140972f9fd7dec113c89c706c0780")
        self.assertEqual(report["policy_sha256"], "de32f34a59fc42b7b6849368eb10241dd6db7183f5cefff9ebc6e3cb7db689b1")
        self.assertEqual(c.HEAD, "2891af79aeac3867d03b7158852164bd99605be2")
        with self.assertRaises(OperatorError):
            c.validate(json.loads((output / "expired-example.json").read_bytes()),
                       "fixture-expired-0001", report["expired_example"])
        payload = output / "payload"
        self.assertEqual(worktree_authority(payload / "assigned"), fixture.MAIN)
        self.assertFalse((payload / "bootstrap.py").exists())
        self.assertEqual(self.prep.file_hash(payload / "fixture.py"),
                         self.prep.file_hash(SOURCE / "tools/read_fixture_install.py"))
        self.assertFalse(Path(self.config["client_home"]).exists())
        pins = json.loads((payload / "manifest.json").read_bytes())["files"]
        self.assertEqual({key: self.prep.file_hash(payload / key) for key in pins}, pins)
        self.assertEqual(pins["package/do_again/supervisor/fixture.py"],
                         self.prep.file_hash(SOURCE / "src/do_again/supervisor/fixture.py"))
        self.assertEqual(report["git_https_sha256"], pins["runtimes/git/bin/git-remote-https"])
        if framework:
            self.assertIn("runtimes/python/Python", pins)
        pin = report["checksums_sha256"]
        verify = self.prep.verify_prepared
        self.assertEqual(verify(SOURCE, output, pin), self.config)
        with self.assertRaises(RuntimeError):
            verify(SOURCE, output, "0"*64)
        extra = payload / "empty"
        extra.mkdir()
        with self.assertRaises(RuntimeError):
            verify(SOURCE, output, pin)
        extra.rmdir()
        helper = payload / "runtimes/git/bin/git-remote-https"
        alias = self.root / "other-name"
        os.link(helper, alias)
        with self.assertRaises(RuntimeError):
            verify(SOURCE, output, pin)
        alias.unlink()
        member = payload / "package/do_again/__init__.py"
        original = member.read_bytes()
        member.write_bytes(original + b"changed")
        with self.assertRaises(OperatorError):
            verify(SOURCE, output, pin)
        member.write_bytes(original)
        self.assertEqual(verify(SOURCE, output, pin), self.config)
        payload = payload.rename(self.root / "moved fixture")
        self.prep.check_client_package(payload)
        self.assertEqual({key: self.prep.file_hash(payload / key) for key in pins}, pins)
        git = payload / "runtimes/git/bin/git"
        with patch.dict(os.environ, dict(PATH=str(git.parent), GIT_EXEC_PATH=str(git.parent),
                                         GIT_ALLOW_PROTOCOL="https", GIT_TERMINAL_PROMPT="0")):
            fixture.verify_git_path(git)
            for values in (dict(GIT_EXEC_PATH=str(self.root)), dict(GIT_ALLOW_PROTOCOL="file"),
                           dict(GIT_TERMINAL_PROMPT="1"), dict(PATH=str(self.root))):
                with patch.dict(os.environ, values), self.assertRaises(OperatorError):
                    fixture.verify_git_path(git)
            git.with_name("git-remote-https").chmod(0o600)
            with self.assertRaises(OperatorError):
                fixture.verify_git_path(git)
        with self.assertRaises(OperatorError):
            self.prep.stage(SOURCE, output, self.config)

    def test_https_helper_requires_same_toolchain_and_verified_copy(self):
        git = self.root / "toolchain/bin/git"
        source = self.root / "toolchain/libexec/git-core/git-remote-http"
        installed = self.root / "payload/runtimes/git/bin/git"
        for file in (git, source, installed):
            file.parent.mkdir(parents=True)
            file.write_bytes(b"test")
        source.with_name("git-remote-https").symlink_to(source.name)
        helper = installed.with_name("git-remote-https")
        with patch.object(self.prep.build, "apple_git", return_value=git), \
                patch.object(self.prep.subprocess, "run", side_effect=ValueError("signature rejected")) as verify:
            with self.assertRaisesRegex(ValueError, "signature"):
                self.prep.seal_https(self.root / "payload")
            self.assertFalse(helper.exists())
            verify.assert_called_once()
            installed.write_bytes(b"different")
            with self.assertRaises(OperatorError):
                self.prep.seal_https(self.root / "payload")
            self.assertFalse(helper.exists())

    def test_profile_rejects_expanded_authority_and_other_projects(self):
        for patch_value in ({"production_ready": True}, {"gestures": True}, {"branch": "main"},
                            {"client_home": str(self.root)}, {"socket": "/tmp/operator.sock"},
                            {"projects": [dict(self.config["projects"][0], account="_doagain_da")]},
                            {"projects": self.config["projects"] * 2}):
            with self.assertRaises((OperatorError, ValueError)):
                fixture.validate_config({**self.config, **patch_value})
        old = self.root / ".do-again-read-fixture"
        old.mkdir()
        (old / "uncertain").write_text("retain")
        with self.assertRaises(OperatorError):
            self.prep.prepare_client(self.config)
        self.assertEqual((old / "uncertain").read_text(), "retain")

    def prepare(self):
        self.prep._git(self.root, "init", "--bare", "--template=", str(self.remote))
        self.control = self.prep.prepare_client(self.config)
        self.repo = self.project.repo
        self.prep._git(self.repo, "push", "origin", "main")
        self.request = c.request("read-fixture-test-0001", utc_now().isoformat())
        evidence = self.prep.stage_request(self.control, self.request)
        self.scope = (evidence["request_id"], evidence["request_fingerprint"])
        self.prep._git(self.control, "push", "origin", c.CONTROL)
        self.tip = evidence["control_tip"]
        self.project.worktree.parent.mkdir(parents=True)
        self.prep.checkout(self.project.worktree)
        self.state = self.root / "registry"
        self.state.mkdir()
        self.registry = AuthorityRegistry(self.state / "authority.sqlite")
        self.registry.initialize()
        self.registry.set_intent(self.repo, "maintenance", goal_revision="a" * 64)
        actual = admission.require_active
        self.ui = ReceiptSurface(self, self.repo, home=self.config["client_home"])
        self.ui.admission.side_effect = actual
        self.real_client_check = fixture.verify_client_install
        self.enterContext(patch.object(fixture, "verify_client_install"))
        self.ui.record.update(control_branch=c.CONTROL, remote_url=c.ORIGIN, repo=str(self.repo))
        self.binding = fixture.grant(
            self.config, self.request, manifest_sha256="a"*64, native_proof_sha256="b"*64,
            destination_sha256=fixture.sha(self.ui.url.encode()), control_tip=self.tip)
        self.revision = request_fingerprint(self.binding)
        self.restart()
        self.enterContext(patch.object(admission, "sys", SimpleNamespace(platform="darwin")))
        for module in (admission, canary_agent):
            self.enterContext(patch.object(module, "broker_request", side_effect=self.transport))
        self.enterContext(patch.object(browser, "browser_status", return_value={
            "running": True, "authenticated": True, "auth_required": False, "port": 9224,
        }))
        self.ui.answers.side_effect = self.observe
        self.layout = daemon.runtime_layout(self.repo)
        self.assertEqual(self.layout.control_worktree, self.control)

    def restart(self):
        self.broker = fixture.FixtureBroker(self.config, self.registry, native.ExecutionLedger(
            self.state / "reads.sqlite"), self.state, lambda: self.binding)

    def transport(self, repo, packet, **kw):
        self.assertEqual(repo, self.repo)
        return self.broker.dispatch(packet, 501)

    def open_synthetic(self):
        self.registry.set_intent(self.repo, "active", goal_revision=self.revision)

    def observe(self, *args):
        key = "automation/do_again/receipts/" + self.scope[0] + ".json"
        self.ui.receipts = [json.loads(self.prep._git(self.remote, "show", c.CONTROL + ":" + key))]
        return self.ui.observe(*args)

    def invoke(self):
        args = ["--repo", str(self.repo), "--control-worktree", str(self.control), "--branch", c.CONTROL,
                "--state-dir", str(self.layout.state_dir), "--policy", str(self.layout.policy_path),
                "--once", "--reviewed-read-canary", *self.scope]
        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            return daemon.main(args)

    def test_wrong_operator_wrong_grant_and_ordinary_daemon_denied(self):
        self.prepare()
        self.assertEqual(self.invoke(), 2)
        self.open_synthetic()
        self.assertIs(admission.require_active(self.repo, canary=self.scope)["production_ready"], False)
        with self.assertRaises(OperatorError):
            admission.require_active(self.repo)
        with self.assertRaises(OperatorError):
            admission.require_active(self.repo, canary=(self.scope[0], "9"*64))
        with self.assertRaises(OperatorError):
            self.broker.dispatch({"operation": "status"}, 502)
        for op in ("run_command", "probe", "dependency_install", "set_intent", "publish", "canary_read"):
            with self.assertRaises(OperatorError):
                self.broker.dispatch({"operation": op}, 501)
        self.ui.record.update(chat_url="https://chatgpt.com/c/other")
        self.assertEqual(self.invoke(), 2)
        self.ui.record.update(chat_url=self.ui.url)
        self.layout.policy_path.write_bytes(c.POLICY + b" ")
        self.assertEqual(self.invoke(), 2)
        self.assertEqual(self.tip, self.prep._git(self.remote, "rev-parse", c.CONTROL))
        self.assertEqual(self.ui.messages, [])

    def test_actual_client_reopens_after_lost_response_with_one_lifetime_gesture(self):
        self.prepare()
        self.open_synthetic()
        self.ui.lost = True
        self.assertEqual(self.invoke(), 2)
        self.assertTrue((self.state / "gesture.json").exists())
        tip = self.prep._git(self.remote, "rev-parse", c.CONTROL)
        self.assertEqual(self.prep._git(self.remote, "rev-list", "--count", self.tip + ".." + tip), "2")
        self.assertEqual(self.broker.ledger.pending(self.project.key), [])
        self.restart()
        self.assertEqual(self.invoke(), 0)
        gesture = json.loads((self.state / "gesture.json").read_bytes())
        with self.assertRaises(OperatorError):
            self.broker.dispatch(gesture, 501)
        with self.assertRaises(OperatorError):
            self.broker.dispatch(dict(gesture, reservation_sha256="e"*64), 501)
        self.assertEqual(self.invoke(), 0)
        self.assertEqual(len(self.ui.messages), 1)
        self.assertEqual(self.prep._git(self.remote, "rev-parse", c.CONTROL), tip)
        self.assertTrue((self.layout.state_dir / "read-canary/confirmed.json").exists())
        self.registry.set_intent(self.repo, "maintenance", goal_revision=self.revision)
        self.assertEqual(self.invoke(), 2)
        self.open_synthetic()
        self.assertEqual(self.invoke(), 2)
        self.ui.enter.assert_called_once()

    def test_pending_read_blocks_restart_and_notice_requires_terminal(self):
        self.prepare()
        self.open_synthetic()
        notice = dict(operation="reserve_canary_notice", request_fingerprint=self.scope[1],
                      goal_revision=self.revision, reservation_sha256="d"*64)
        with self.assertRaises(OperatorError):
            self.broker.dispatch(notice, 501)
        request = dict(operation="canary_read", request=self.request, request_fingerprint=self.scope[1],
                       expected_epoch=2, goal_revision=self.revision)
        with self.assertRaises(OperatorError):
            self.broker.dispatch(dict(request, expected_epoch=2.0), 501)
        self.broker.ledger.reserve(self.project.key, self.scope[0], request_fingerprint(request))
        self.restart()
        self.assertEqual(self.invoke(), 2)
        with self.assertRaisesRegex(OperatorError, "ambiguous"):
            self.broker.dispatch(request, 501)
        self.assertFalse((self.state / "gesture.json").exists())
        self.assertEqual(self.tip, self.prep._git(self.remote, "rev-parse", c.CONTROL))

    def test_existing_third_project_and_changed_parent_seal_are_checked(self):
        rows = []
        for n in range(3):
            repo = self.root / ("other-" + str(n))
            key = fixture.project_identity(repo)
            rows.append(dict(key=key, account="other-" + str(n), uid=411+n, gid=411+n, repo=str(repo),
                             worktree=str(native.EXECUTION_ROOT / key / "worktree")))
        parent = dict(installation="older", projects=rows, operator_home=str(self.root), operator_uid=501,
                      authority_path=str(native.INSTALL_ROOT / "state/supervisor.sqlite"),
                      source_sha="0"*40, production_ready=False)
        encoded = json.dumps(parent).encode()
        manifest = json.dumps(dict(files={"config.json": fixture.sha(encoded)}, source_sha="0"*40)).encode()
        pin, covered = fixture.parent_identity(self.root, 501, 489, encoded, manifest)
        self.assertEqual(pin, fixture.sha(manifest))
        self.assertEqual(len(covered["projects"]), 3)
        with self.assertRaises(OperatorError):
            fixture.parent_identity(self.root, 501, 413, encoded, manifest)
        with self.assertRaises(OperatorError):
            fixture.parent_identity(self.root, 501, 489, encoded + b" ", manifest)
        with patch.object(fixture, "existing_installation", return_value=(pin, parent)), self.assertRaises(OperatorError):
            fixture.require_parent_maintenance(self.config)

    def test_unsealed_client_and_unrelated_socket_rejected(self):
        self.prepare()
        self.open_synthetic()
        status = self.broker.dispatch({"operation": "status"}, 501)
        with patch.object(native, "private_root_file", side_effect=OperatorError("unsealed")):
            with self.assertRaises(OperatorError):
                self.real_client_check(self.repo, status)
        with patch.object(admission, "broker_request", side_effect=AssertionError("other socket")):
            with self.assertRaises(OperatorError):
                admission.require_active(self.root / "other", canary=self.scope)
        self.prep._git(self.remote, "update-ref", "refs/heads/main", self.tip)
        self.assertEqual(self.invoke(), 2)
        self.assertEqual(self.ui.messages, [])
        self.assertEqual(self.prep._git(self.remote, "rev-parse", c.CONTROL), self.tip)

    def test_approval_is_bound_to_verified_install_and_unchanged_maintenance(self):
        import read_fixture_install as install
        self.prepare()
        current = self.root / "sealed"
        current.mkdir()
        (current / "manifest.json").write_bytes(b"synthetic")
        manifest = install.file_pin(current / "manifest.json")
        proof = dict(manifest_sha256=manifest, scope="isolated-read-boundary-v1", verified=True,
                     config_sha256=request_fingerprint(self.config), maintenance_sha256="e"*64,
                     control_tip=self.tip, destination_sha256=self.binding["destination_sha256"],
                     checks=["dedicated_uid", "root_peer", "wrong_peer_denied", "other_projects_denied",
                             "immutable_files", "commands_denied", "maintenance_denied", "private_remote",
                             "account_destination", "ordinary_chat_route"])
        path = self.state / "native-proof.json"
        path.write_text(json.dumps(proof))
        binding = fixture.grant(self.config, self.request, manifest_sha256=manifest, control_tip=self.tip,
                                native_proof_sha256=install.file_pin(path),
                                destination_sha256=self.binding["destination_sha256"])
        (self.state / "approval.json").write_text(json.dumps(binding))
        pin = request_fingerprint(binding)
        with patch.object(install, "STATE", self.state), patch.object(install, "CURRENT", current), \
             patch.object(native, "private_root_file"), patch.object(
                 fixture, "require_parent_maintenance", return_value="e"*64) as maintenance:
            self.assertEqual(install.read_approval(self.config, pin), binding)
            maintenance.return_value = "f"*64
            with self.assertRaises(RuntimeError):
                install.read_approval(self.config, pin)
            maintenance.return_value = "e"*64
            path.write_text(json.dumps({**proof, "verified": False}))
            with self.assertRaises(RuntimeError):
                install.read_approval(self.config, pin)
        self.assertEqual(self.registry.status(self.repo)["intent"], "maintenance")

    def test_closed_probe_cannot_admit_even_if_registry_changes(self):
        import read_fixture_install as install
        from do_again.supervisor import macos_server
        self.prepare()

        def denied(config, project, broker, *, deadline):
            self.assertTrue(time.monotonic() < deadline <= time.monotonic()+30)
            with self.assertRaises(OperatorError):
                broker.dispatch({"operation": "status"}, 501)
            self.open_synthetic()
            with self.assertRaisesRegex(RuntimeError, "closed boundary"):
                broker.dispatch({"operation": "status"}, 501)

        with patch.object(install, "STATE", self.state), patch.object(install.signal, "setitimer") as timer, \
             patch.object(native, "load_configuration", return_value=self.config), \
             patch.object(native, "private_root_file"), patch.object(fixture, "require_parent_maintenance"), \
             patch("do_again.supervisor.authority.AuthorityRegistry", return_value=self.registry), \
             patch.object(macos_server, "serve_project", side_effect=denied):
            install.probe_closed(self.config, self.project)
            self.assertEqual(timer.call_count, 2)
            self.assertTrue(29 <= timer.call_args_list[0].args[1] <= 30)
            timer.assert_called_with(install.signal.ITIMER_REAL, 0)
        self.assertFalse((self.state / "gesture.json").exists())

    def test_foreground_timer_handles_inherited_signal_masks_and_ignored_alarm(self):
        # Change dispositions in a child only. No administrator rights or real socket.
        script = """
import os, signal, time
from read_fixture_install import foreground_window
signal.signal(signal.SIGALRM, signal.SIG_IGN)
blocked = {signal.SIGALRM, signal.SIGTERM}
signal.pthread_sigmask(signal.SIG_BLOCK, blocked)
with foreground_window(0.15):
    time.sleep(5)
    raise AssertionError("alarm ignored")
assert blocked <= signal.pthread_sigmask(signal.SIG_BLOCK, set())
assert signal.getsignal(signal.SIGALRM) == signal.SIG_IGN
try:
    with foreground_window(2):
        os.kill(os.getpid(), signal.SIGTERM)
        raise AssertionError("termination ignored")
except SystemExit:
    pass
assert not signal.getitimer(signal.ITIMER_REAL)[0]
"""
        subprocess.run([sys.executable, "-B", "-c", script], check=True, cwd=SOURCE/"tools", timeout=4)

    def test_listener_deadline_is_independent_of_the_process_timer(self):
        from do_again.supervisor import macos_server
        import socket
        endpoint = self.root/"probe.sock"
        cfg = dict(operator_uid=os.getuid(), operator_gid=os.getgid())
        # A dead accept loop would hang the runner. Use a second independent bound.
        import read_fixture_install as install
        ended = False
        with install.foreground_window(3):
            macos_server._serve(cfg, endpoint, broker=object(), deadline=time.monotonic()+0.12)
            ended = True
        self.assertTrue(ended)
        with socket.socket(socket.AF_UNIX) as client, self.assertRaises(ConnectionRefusedError):
            client.connect(str(endpoint))

    def test_expired_window_recloses_only_the_admitted_epoch(self):
        import read_fixture_install as install
        from do_again.supervisor import macos_server
        self.prepare()
        self.open_synthetic()
        original = install.foreground_window

        def block(*args, **kwargs):
            self.assertEqual(self.registry.status(self.repo)["epoch"], 2)
            time.sleep(2)
            self.fail("timer did not interrupt the fixture")

        with (patch.object(install, "STATE", self.state),
              patch.object(install, "foreground_window", lambda seconds: original(0.15)),
              patch.object(install.sys, "executable", self.config["python"]),
              patch.object(install, "read_approval", return_value=self.binding),
              patch.object(native, "load_configuration", return_value=self.config),
              patch.object(native, "private_root_file"),
              patch("do_again.supervisor.authority.AuthorityRegistry", return_value=self.registry),
              patch.object(macos_server, "serve_project", side_effect=block) as called):
            install.attended(self.config, self.project, self.revision)
            called.assert_called_once()
        status = self.registry.status(self.repo)
        self.assertEqual((status["epoch"], status["intent"]), (3, "maintenance"))
        self.assertFalse((self.state/"gesture.json").exists())
