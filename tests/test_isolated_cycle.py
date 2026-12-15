"""Offline acceptance tests for the opt-in, non-autonomous coding-cycle primitive."""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from receipt_fixture import offline_pass

from do_again.core.schema import OperatorError
from do_again.service.isolated_cycle import (
    FIXED_TEST_SUITES, _docker_test, _limited_output, _stop_process, run_isolated_cycle,
)


class IsolatedCycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "source"
        self.repo.mkdir()
        self.output = self.root / "receipts"
        def git(*args):
            return subprocess.run(["git", "-C", str(self.repo), *args],
                                  check=True, capture_output=True, text=True).stdout.strip()
        self.git = git
        git("init", "-b", "main")
        git("config", "user.email", "test@example.invalid")
        git("config", "user.name", "Do Again Test")
        git("config", "core.autocrlf", "false")
        (self.repo / "app.py").write_text("def answer():\n    return 1\n")
        git("add", "app.py")
        git("commit", "-m", "baseline")
        self.head = git("rev-parse", "HEAD")
        self.manifest = {
            "expected_head": self.head,
            "changes": [{
                "path": "app.py",
                "before_sha256": hashlib.sha256(
                    (self.repo / "app.py").read_bytes()).hexdigest(),
                "content": "def answer():\n    return 2\n",
            }],
            "test_command": ["python", "-m", "unittest", "discover"],
        }
        self.image = "python@sha256:" + "a" * 64

    def test_patch_commit_receipt_is_isolated_from_live_repo(self):
        with patch("do_again.service.isolated_cycle._docker_test", side_effect=offline_pass) as test:
            result = run_isolated_cycle(
                self.repo, self.manifest, image=self.image, output_dir=self.output)
        test.assert_called_once()
        self.assertEqual(result["state"], "verified_isolated_patch")
        self.assertEqual(result["test_report"]["passed"], 1)
        self.assertEqual(result["image_sha256"], "a" * 64)
        self.assertFalse(result["production_deployed"])
        self.assertFalse(result["automatic_merge"])
        self.assertFalse(result["chatgpt_planning_verified"])
        self.assertEqual(result["files"], ["app.py"])
        self.assertEqual(self.git("rev-parse", "HEAD"), self.head)
        self.assertEqual((self.repo / "app.py").read_text(),
                         "def answer():\n    return 1\n")
        patch_bytes = (self.output / result["patch_file"]).read_bytes()
        self.assertIn(b"return 2", patch_bytes)
        self.assertEqual(hashlib.sha256(patch_bytes).hexdigest(),
                         result["patch_sha256"])
        receipt = json.loads(next(self.output.glob("*.receipt.json")).read_text())
        self.assertEqual(receipt, result)

    def test_wrong_base_hash_fails_before_tests(self):
        self.manifest["expected_head"] = "b" * 40
        with patch("do_again.service.isolated_cycle._docker_test") as test:
            with self.assertRaisesRegex(OperatorError, "HEAD changed"):
                run_isolated_cycle(
                    self.repo, self.manifest, image=self.image, output_dir=self.output)
        test.assert_not_called()

    def test_traversal_and_untracked_paths_are_denied(self):
        for path in ("../secrets.py", "/tmp/other.py", ".git/config.py", "new.py"):
            with self.subTest(path=path):
                self.manifest["changes"][0]["path"] = path
                with patch("do_again.service.isolated_cycle._docker_test") as test:
                    with self.assertRaises(OperatorError):
                        run_isolated_cycle(
                            self.repo, self.manifest, image=self.image, output_dir=self.output)
                test.assert_not_called()

    def test_failed_offline_test_cannot_produce_a_verified_receipt(self):
        with patch("do_again.service.isolated_cycle._docker_test", return_value=False):
            with self.assertRaisesRegex(OperatorError, "test failed"):
                run_isolated_cycle(
                    self.repo, self.manifest, image=self.image, output_dir=self.output)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.git("rev-parse", "HEAD"), self.head)

    def test_user_output_cannot_modify_source_repo(self):
        with patch("do_again.service.isolated_cycle._docker_test") as test:
            with self.assertRaisesRegex(OperatorError, "outside source"):
                run_isolated_cycle(self.repo, self.manifest, image=self.image,
                                   output_dir=self.repo / "output")
        test.assert_not_called()

    def _offline(self, suite, report, code=0):
        command = list(FIXED_TEST_SUITES[suite])
        run = subprocess.CompletedProcess([], code, report, b"")
        with patch("do_again.service.isolated_cycle.subprocess.run",
                   return_value=subprocess.CompletedProcess([], 0)), \
             patch("do_again.service.isolated_cycle._limited_output", return_value=run) as execute:
            observed = _docker_test(self.repo, self.image, command)
        args = execute.call_args
        self.assertEqual(args.kwargs, {"limit": 1_048_576, "timeout": 240})
        runner = args.args[0]
        for flag in ("--network=none", "--read-only", "--pull=never", "--log-driver=none",
                     "--cap-drop=ALL", "--security-opt=no-new-privileges", "--user=65534:65534"):
            self.assertIn(flag, runner)
        self.assertTrue(any("readonly" in part for part in runner))
        self.assertIn(self.image, runner)
        self.assertEqual(runner[-len(command):], command)
        return observed

    def test_positive_reports_retain_counts_without_transcript(self):
        examples = (
            ("python", b"Ran 4 tests in 0.010s\n\nOK (skipped=1, expected failures=1)\n", 2, 1, 1),
            ("pytest", b"2 passed, 1 skipped in 0.03s", 2, 1, 0),
            ("bun", b" 3 pass\n 0 fail\n", 3, 0, 0),
            ("bun", b" 3 pass\n 1 skip\n 0 fail\nRan 4 tests across 2 files. [0.3s]", 3, 1, 0),
            ("npm", b"Tests: 1 skipped, 5 passed, 6 total", 5, 1, 0),
            ("npm", b"Test Suites: 2 passed, 2 total\nTests: 5 passed, 5 total", 5, 0, 0),
            ("npm", b"Test Files  2 passed (2)\nTests  4 passed | 1 skipped (5)", 4, 1, 0),
            ("npm", b"\x1b[32mTests  2 passed | 1 skipped (3)\x1b[0m", 2, 1, 0),
        )
        for suite, output, passed, skipped, expected in examples:
            with self.subTest(suite=suite, passed=passed):
                content = b"synthetic private detail\n" + output
                proof = self._offline(suite, content)
                self.assertEqual(proof["suite"], suite)
                self.assertEqual((proof["passed"], proof["skipped"], proof["expected_failures"]),
                                 (passed, skipped, expected))
                self.assertEqual(proof["output_sha256"], hashlib.sha256(content).hexdigest())
                self.assertEqual(proof["output_bytes"], len(content))
                self.assertNotIn("private detail", json.dumps(proof))
                self.assertIsNone(self._offline(suite, content, code=1))

    def test_ambiguous_empty_and_all_skipped_reports_fail_closed(self):
        for suite, report in (
            ("python", b"Ran 1 test in 0.0s\n\nOK (skipped=1)"),
            ("python", b"Ran 1 test in 0.0s\n\nOK (expected failures=1)"),
            ("python", b"Ran 5 tests in 0.0s\nOK\nRan 0 tests in 0.0s\nOK"),
            ("python", b"Ran 1 test in 0.0s"),
            ("python", b"Ran 2 tests in ...s\nOK"),
            ("pytest", b"1 failed, 3 passed in 2.0s"),
            ("pytest", b"no tests ran in 0.03s"),
            ("pytest", b"0 passed in 0.03s"),
            ("pytest", b"2 passed in 0.03s\n1 skipped in 0.01s"),
            ("pytest", b"2 passed in 1.2s\nERROR collecting test.py"),
            ("pytest", b"2 passed in 1.3s\nRan 0 tests in 0.1s\nOK"),
            ("bun", b" 3 pass\n 1 fail\n"),
            ("bun", b" 0 pass\n 0 fail\n"),
            ("bun", b"No tests found!"),
            ("bun", b"3 pass\n0 fail\nRan 0 tests across 0 files."),
            ("bun", b"3 pass\n0 fail\nRan 2 tests across 1 file."),
            ("npm", b"Test Suites: 0 passed, 0 total\nTests: 3 passed, 3 total"),
            ("npm", b"Test Files 2 passed (1)\nTests 3 passed (3)"),
            ("npm", b"Tests: 3 passed, 3 total\nERROR: Fatal setup error"),
            ("npm", b""),
            ("npm", b"No tests found"),
            ("npm", b"Tests 1 passed (2)"),
            ("npm", b"Tests 2 failed | 3 passed (5)"),
        ):
            with self.subTest(suite=suite, report=report):
                self.assertIsNone(self._offline(suite, report))

    @unittest.skipUnless(os.name == "posix", "POSIX process groups")
    def test_cleanup_confirms_child_exit_when_group_signal_is_denied(self):
        for state in (0, None):
            child = Mock(pid=1234)
            child.poll.return_value = state
            with self.subTest(state=state), patch.object(os, "getsid", return_value=child.pid), \
                    patch.object(os, "getpgid", return_value=child.pid), \
                    patch.object(os, "killpg", side_effect=PermissionError):
                _stop_process(child)
                self.assertEqual(child.kill.call_count, int(state is None))
                child.wait.assert_called_once_with(timeout=2)
                if state is None:
                    child.kill.side_effect = PermissionError
                    with self.assertRaisesRegex(OperatorError, "could not stop"):
                        _stop_process(child)

    def test_command_limit_rejects_oversize_instead_of_scoring_a_prefix(self):
        command = [sys.executable, "-IB", "-c", "print('a' * 4096)"]
        with self.assertRaisesRegex(OperatorError, "output limit"):
            _limited_output(command, limit=4096, timeout=10)
        self.assertEqual(len(_limited_output(command, limit=4100, timeout=10).stdout.strip()), 4096)

    def test_bounded_git_input_closes_at_eof_even_with_a_full_output_pipe(self):
        data = (b"a" * 64 + b"\n") * 5
        script = ("import sys; sys.stdout.buffer.write(b'x' * 131072); sys.stdout.buffer.flush(); "
                  "sys.stdout.buffer.write(sys.stdin.buffer.read())")
        command = [sys.executable, "-ISB", "-c", script]
        expected = b"x" * 131072 + data
        result = _limited_output(command, stdin=data, limit=len(expected), timeout=10)
        self.assertEqual(result.stdout, expected)
        with self.assertRaisesRegex(OperatorError, "output limit"):
            _limited_output(command, stdin=data, limit=len(expected) - 1, timeout=10)
        with patch("subprocess.Popen") as launch, self.assertRaisesRegex(OperatorError, "input limit"):
            _limited_output(command, stdin=data + b"x", limit=len(expected), timeout=10)
        launch.assert_not_called()

    def test_timeout_is_bounded_even_when_a_descendant_holds_the_output_pipe(self):
        script = ("import subprocess,sys,time; "
                  "subprocess.Popen([sys.executable, '-ISB', '-c', 'import time; time.sleep(3)']); "
                  "time.sleep(3)")
        start = time.monotonic()
        with self.assertRaisesRegex(OperatorError, "time limit"):
            _limited_output([sys.executable, "-ISB", "-c", script], limit=4096, timeout=.25)
        self.assertLess(time.monotonic() - start, 2.5)

    def test_unapproved_test_runner_variants_never_start_containers(self):
        for command in (
            ["pytest", "-q"],
            ["python", "-m", "pytest", "-q"],
            ["bun", "test", "some-other-file.test.ts"],
            ["bun", "run", "deploy"],
            ["npm", "run", "deploy"],
        ):
            with self.subTest(command=command):
                with patch("do_again.service.isolated_cycle.subprocess.run") as execute:
                    with self.assertRaisesRegex(OperatorError, "not an admitted"):
                        _docker_test(self.repo, self.image, command)
                    execute.assert_not_called()

    def test_unpinned_image_and_unapproved_command_fail_before_docker(self):
        with patch("do_again.service.isolated_cycle.subprocess.run") as execute:
            with self.assertRaisesRegex(OperatorError, "pinned"):
                _docker_test(self.repo, "python:latest", ["python", "-m", "unittest", "discover"])
            with self.assertRaisesRegex(OperatorError, "not an admitted"):
                _docker_test(self.repo, self.image, ["bash", "-c", "curl example.com"])
        execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()
