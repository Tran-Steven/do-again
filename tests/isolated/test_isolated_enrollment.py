import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from do_again.browser.dispatch import _committed_inputs
from do_again.core.control import origin_address, single_path_commit
from do_again.core.schema import OperatorError
from do_again.service import isolated_planner as planner
from do_again.service.isolated_enrollment import (
    _config_digest, _private_layout, _read_committed_source, _remote_git, enroll_isolated_project,
    enrolled_config, run_enrolled_isolated,
)
from do_again.service.runtime import find_repo


class IsolatedEnrollmentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "Sonary"
        self.repo.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        self.environment = patch.dict("os.environ", {"DO_AGAIN_HOME": str(self.home)})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        def git(*args):
            return subprocess.run(
                ["git", "-C", str(self.repo), *args],
                check=True, capture_output=True, text=True, timeout=30
            ).stdout.strip()
        self.git = git
        git("init", "-b", "main")
        git("config", "user.name", "Fixture")
        git("config", "user.email", "fixture@example.invalid")
        git("config", "core.autocrlf", "false")
        (self.repo / "app.py").write_text("def value():\n    return 1\n")
        git("add", "app.py")
        git("commit", "-m", "baseline")
        self.head = git("rev-parse", "HEAD")
        remote = self.root / "origin.git"
        subprocess.run(
            ["git", "init", "--bare", str(remote)],
            check=True, capture_output=True, timeout=30)
        git("remote", "add", "origin", str(remote))
        git("push", "origin", "main")
        self.chat = "https://chatgpt.com/c/01234567-89ab-4cde-8012-0123456789ab"
        self.args = {
            "source_repo": self.repo,
            "image": "python@sha256:" + "a" * 64,
            "goal": "Fix the synthetic test implementation",
            "files": ["app.py"],
            "test_suite": "python",
            "cycles": 3,
        }

    def enroll(self, **overrides):
        with patch(
            "do_again.service.isolated_enrollment._check_image"
        ) as check, patch(
            "do_again.service.isolated_enrollment.runtime.project_record",
            return_value={"chat_url": self.chat}
        ):
            result = enroll_isolated_project(**dict(self.args, **overrides))
        check.assert_called_once()
        return result

    def test_remote_git_retains_user_credentials_without_interactive_prompts(self):
        result = subprocess.CompletedProcess([], 0, b"", b"")
        with patch.dict(
            "os.environ", {"GIT_CONFIG_GLOBAL": "/custom/gitconfig",
                           "GIT_AUTHOR_NAME": "Fixture", "GIT_ALLOW_PROTOCOL": "file"},
            clear=False
        ), patch(
            "do_again.service.isolated_enrollment.subprocess.run",
            return_value=result
        ) as command:
            _remote_git(self.repo, "ls-remote", "origin", "HEAD")
        options = command.call_args.kwargs
        self.assertEqual(options["env"]["GIT_CONFIG_GLOBAL"], "/custom/gitconfig")
        self.assertEqual(options["env"]["GIT_AUTHOR_NAME"], "Fixture")
        self.assertEqual(options["env"]["GIT_ALLOW_PROTOCOL"], "file")
        self.assertEqual(options["env"]["GIT_TERMINAL_PROMPT"], "0")
        self.assertIn("core.hooksPath=/dev/null", command.call_args.args[0])

    def test_inherited_git_checkout_cannot_redirect_pinned_source_control_or_remote(self):
        other = self.root / "other"
        self.git("init", "-b", "main", str(other))
        (other / "app.py").write_text("alternate source")
        self.git("-C", str(other), "add", "app.py")
        self.git("-C", str(other), "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                 "commit", "-qm", "alternate")
        alternate = self.git("-C", str(other), "rev-parse", "HEAD")
        pin = self.git("rev-parse", "HEAD:app.py")
        origin = self.git("remote", "get-url", "origin")
        metadata = other / ".git"
        overrides = dict(
            GIT_DIR=str(metadata), GIT_COMMON_DIR=str(metadata), GIT_WORK_TREE=str(other),
            GIT_OBJECT_DIRECTORY=str(metadata / "objects"), GIT_INDEX_FILE=str(metadata / "index"),
            GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="remote.origin.pushurl", GIT_CONFIG_VALUE_0=str(other),
            GIT_GLOB_PATHSPECS="1", GIT_LITERAL_PATHSPECS="1", GIT_ALLOW_PROTOCOL="file",
            GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
        )
        relative = Path("automation/do_again/requests/check.json")
        with patch.dict(os.environ, overrides):
            self.assertEqual(find_repo(self.repo), self.repo.resolve())
            self.assertEqual(origin_address(self.repo, "origin"), origin)
            self.assertEqual(_committed_inputs(self.repo, ("app.py",)), {"app.py": pin})
            head, rows = _read_committed_source(self.repo, ["app.py"])
            self.assertEqual((head, rows), planner._read_source(self.repo, ["app.py"]))
            self.assertEqual(head, self.head)
            self.assertEqual(rows[0]["content"].splitlines(), ["def value():", "    return 1"])
            result = _remote_git(self.repo, "ls-remote", "--heads", "origin", "refs/heads/main")
            self.assertEqual(result.stdout.split()[0].decode(), self.head)
            commit = single_path_commit(self.repo, self.head, relative, b"{}", "test", immutable=True)
        self.assertEqual(self.git("show", f"{commit}:{relative.as_posix()}"), "{}")
        self.assertEqual(self.git("-C", str(other), "rev-parse", "HEAD"), alternate)
        self.assertFalse(self.git("-C", str(other), "status", "--porcelain"))
        self.assertFalse(self.git("status", "--porcelain"))

    def test_enrollment_preserves_a_concurrent_branch_and_resumes_only_at_reserved_commit(self):
        layout = _private_layout(self.repo)
        ref = "refs/heads/" + layout["branch"]
        self.git("commit", "--allow-empty", "-qm", "intended start")
        intended = self.git("rev-parse", "HEAD")

        def race(repo, *args):
            if args[0] == "push":
                self.git("push", "origin", self.head + ":" + ref)
            return _remote_git(repo, *args)

        with patch("do_again.service.isolated_enrollment._remote_git", side_effect=race), self.assertRaises(OperatorError):
            self.enroll()
        self.assertEqual(self.git("ls-remote", "origin", ref), self.head + "\t" + ref)
        with self.assertRaisesRegex(OperatorError, "unexpected history"):
            self.enroll()
        reserved = json.loads(layout["journal_path"].read_bytes())
        self.assertEqual((reserved["state"], reserved["original_head"]), ("reserved", intended))
        self.assertFalse(layout["control_worktree"].exists())
        self.assertFalse(layout["config_path"].exists())
        self.git("push", "origin", intended + ":" + ref)
        with patch("do_again.service.isolated_enrollment._remote_git", wraps=_remote_git) as calls:
            self.assertEqual(self.enroll()["state"], "configured")
        self.assertFalse(any(c.args[1] == "push" for c in calls.call_args_list))
        self.assertEqual(enrolled_config(self.repo)[1]["original_head"], intended)

    def test_control_change_after_fetch_keeps_registration_pending(self):
        layout = _private_layout(self.repo)
        ref = "refs/heads/" + layout["branch"]
        other = self.git("commit-tree", "HEAD^{tree}", "-p", self.head, "-m", "another control change")

        def race(repo, *args):
            result = _remote_git(repo, *args)
            if args[0] == "fetch":
                self.git("push", "origin", other + ":" + ref)
            return result

        with patch("do_again.service.isolated_enrollment._remote_git", side_effect=race), self.assertRaisesRegex(
                OperatorError, "changed during enrollment"):
            self.enroll()
        self.assertEqual(self.git("ls-remote", "origin", ref), other + "\t" + ref)
        self.assertFalse(layout["config_path"].exists())
        self.assertEqual(json.loads(layout["journal_path"].read_bytes())["state"], "reserved")

    def test_competing_enrollment_cannot_replace_the_original_reservation(self):
        layout = _private_layout(self.repo)
        path = layout["journal_path"]

        def interrupted(repo, *args):
            before = path.read_bytes()
            with self.assertRaisesRegex(OperatorError, "in progress"):
                self.enroll(goal="different scope")
            self.assertEqual(path.read_bytes(), before)
            raise OperatorError("simulated interruption")

        with patch("do_again.service.isolated_enrollment._remote_git", side_effect=interrupted):
            with self.assertRaisesRegex(OperatorError, "simulated interruption"):
                self.enroll()
        original = path.read_bytes()
        with self.assertRaisesRegex(OperatorError, "inconsistent"):
            self.enroll(goal="different scope")
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(self.enroll()["state"], "configured")
        restored = json.loads(path.read_bytes())
        self.assertEqual(restored["recorded_at_utc"], json.loads(original)["recorded_at_utc"])

    def test_interruption_between_config_and_confirmation_resumes_without_republication(self):
        layout = _private_layout(self.repo)
        with patch("do_again.service.isolated_enrollment.atomic_json", side_effect=OSError("interrupted")):
            with self.assertRaises(OperatorError):
                self.enroll()
        config = layout["config_path"].read_bytes()
        self.assertEqual(json.loads(layout["journal_path"].read_bytes())["state"], "reserved")
        with self.assertRaises(OperatorError):
            enrolled_config(self.repo)
        with self.assertRaisesRegex(OperatorError, "differs"):
            self.enroll(cycles=2)
        with patch("do_again.service.isolated_enrollment._remote_git", wraps=_remote_git) as calls:
            self.assertEqual(self.enroll()["state"], "configured")
        self.assertFalse(any(c.args[1] == "push" for c in calls.call_args_list))
        self.assertEqual(layout["config_path"].read_bytes(), config)

    def test_changed_push_destination_blocks_before_publication_and_cannot_rebind(self):
        layout = _private_layout(self.repo)
        other = str(self.root / "different.git")

        def move(repo, *args):
            result = _remote_git(repo, *args)
            if args[0] == "ls-remote":
                self.git("config", "remote.origin.pushurl", other)
            return result

        with patch("do_again.service.isolated_enrollment._remote_git", side_effect=move) as calls:
            with self.assertRaises(OperatorError):
                self.enroll()
        self.assertFalse(any(c.args[1] == "push" for c in calls.call_args_list))
        reserved = layout["journal_path"].read_bytes()
        self.assertNotIn(str(self.root / "origin.git").encode(), reserved)
        self.git("remote", "set-url", "origin", other)
        with patch("do_again.service.isolated_enrollment._remote_git") as remote:
            with self.assertRaisesRegex(OperatorError, "inconsistent"):
                self.enroll()
            remote.assert_not_called()
        self.assertEqual(layout["journal_path"].read_bytes(), reserved)

    def test_independent_clone_with_identical_head_cannot_become_the_control_checkout(self):
        layout = _private_layout(self.repo)
        layout["root"].mkdir(mode=0o700, parents=True)
        control = str(layout["control_worktree"])
        self.git("clone", "--no-checkout", str(self.root / "origin.git"), control)
        self.git("-C", control, "checkout", "--detach", self.head)
        with patch("do_again.service.isolated_enrollment._remote_git") as remote:
            with self.assertRaises(OperatorError):
                self.enroll()
            remote.assert_not_called()
        self.assertFalse(layout["config_path"].exists())

    def test_reuse_and_execution_require_a_detached_checkout_and_the_original_remote(self):
        self.enroll()
        layout, _ = enrolled_config(self.repo)
        control = str(layout["control_worktree"])
        self.git("-C", control, "switch", "-c", "other")
        with patch("do_again.service.isolated_enrollment.run_isolated_auto") as execute:
            with self.assertRaises(OperatorError):
                self.enroll()
            with self.assertRaisesRegex(OperatorError, "detached"):
                run_enrolled_isolated(self.repo)
            self.git("-C", control, "switch", "--detach")
            self.git("remote", "set-url", "origin", str(self.root / "other.git"))
            with self.assertRaisesRegex(OperatorError, "origin"):
                run_enrolled_isolated(self.repo)
            execute.assert_not_called()

    def test_legacy_metadata_can_be_inspected_without_rebinding_or_running(self):
        self.enroll()
        layout, config = enrolled_config(self.repo)
        journal = json.loads(layout["journal_path"].read_bytes())
        del journal["origin_sha256"]
        del config["origin_sha256"]
        journal["config_sha256"] = hashlib.sha256(
            json.dumps(config, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        layout["config_path"].write_text(json.dumps(config))
        layout["journal_path"].write_text(json.dumps(journal))
        self.assertEqual(enrolled_config(self.repo)[1], config)
        with self.assertRaises(OperatorError):
            self.enroll()
        with self.assertRaisesRegex(OperatorError, "origin"):
            run_enrolled_isolated(self.repo)
        self.assertEqual(json.loads(layout["journal_path"].read_bytes()), journal)
        self.assertEqual(enrolled_config(self.repo)[1], config)

    def test_disposable_git_branch_enrollment_is_idempotent_and_preserves_main(self):
        result = self.enroll()
        self.assertEqual(result["state"], "configured")
        self.assertTrue(result["ready"])
        self.assertTrue(result["branch"].startswith("do-again-isolated-"))
        layout, config = enrolled_config(self.repo)
        self.assertEqual(config["original_head"], self.head)
        self.assertEqual(config["branch"], result["branch"])
        self.assertEqual(config["image"], self.args["image"])
        self.assertEqual(config["cycles"], 3)
        self.assertEqual(config["files"], ["app.py"])
        self.assertEqual(config["automatic_merge"], False)
        self.assertEqual(self.git("branch", "--show-current"), "main")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.head)
        self.assertEqual(
            (self.repo / "app.py").read_text(), "def value():\n    return 1\n")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.head)
        self.assertEqual(
            self.git("ls-remote", "--heads", "origin", result["branch"]).split()[0],
            self.head)
        self.assertEqual(
            subprocess.run(
                ["git", "-C", str(layout["control_worktree"]), "rev-parse", "HEAD"],
                check=True, capture_output=True, text=True
            ).stdout.strip(), self.head)
        self.assertTrue(layout["state_dir"].is_dir())
        again = self.enroll()
        self.assertEqual(again["state"], "already_configured")
        self.assertEqual(self.git("branch", "--show-current"), "main")

    def test_dirty_source_is_enrolled_from_pinned_HEAD_without_modification(self):
        (self.repo / "app.py").write_text("uncommitted change\n")
        self.git("add", "app.py")
        (self.repo / "untracked.py").write_text("private untracked source\n")
        before = self.git("status", "--porcelain", "--untracked-files=all")
        result = self.enroll()
        self.assertEqual(result["state"], "configured")
        self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all"), before)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.head)
        self.assertEqual((self.repo / "app.py").read_text(), "uncommitted change\n")
        self.assertTrue((self.repo / "untracked.py").is_file())
        self.assertEqual(
            self.git("ls-remote", "--heads", "origin", result["branch"]).split()[0],
            self.head)
        head, sources = _read_committed_source(self.repo, ["app.py"])
        self.assertEqual(head, self.head)
        self.assertEqual(sources[0]["content"].replace("\r\n", "\n"), "def value():\n    return 1\n")
        self.assertNotIn("uncommitted change", sources[0]["content"])

    def test_committed_files_share_one_bounded_batch_and_reject_oversize_before_read(self):
        sizes = [10000, 7000, 6000, 2000, 0]
        paths = [f"source-{i}.py" for i in reversed(range(len(sizes)))]
        for path, size in zip(paths, sizes):
            (self.repo / path).write_bytes(b"x" * size)
        self.git("add", "--", *paths)
        self.git("commit", "-qm", "budget")
        (self.repo / paths[0]).write_bytes(b"unstaged")
        with patch.object(planner, "_git", wraps=planner._git) as calls:
            _, rows = _read_committed_source(self.repo, paths)
        self.assertEqual([(row["path"], len(row["content"])) for row in rows], list(zip(paths, sizes)))
        self.assertEqual(calls.call_count, 4)
        tree, batch = calls.call_args_list[1:3]
        self.assertEqual(tree.args[1:3], ("--literal-pathspecs", "ls-tree"))
        self.assertEqual(batch.args[1:], ("cat-file", "--batch"))
        self.assertEqual(len(batch.kwargs["stdin"].splitlines()), 5)
        self.assertLess(batch.kwargs["limit"], 26000)
        (self.repo / paths[-1]).write_bytes(b"y")
        self.git("add", "--", paths[-1])
        self.git("commit", "-qm", "over budget")
        for files in (paths, ["./app.py"], ["app*.py"], [["app.py"]]):
            with self.subTest(files=files), patch.object(planner, "_git", wraps=planner._git) as calls:
                with self.assertRaises(OperatorError):
                    _read_committed_source(self.repo, files)
                self.assertFalse(any("cat-file" in call.args for call in calls.call_args_list))

    def test_committed_snapshot_rechecks_head_after_batch(self):
        with patch("do_again.service.isolated_enrollment._snapshot_head", side_effect=[self.head, "a" * 40]):
            with self.assertRaisesRegex(OperatorError, "HEAD changed"):
                _read_committed_source(self.repo, ["app.py"])

    def test_untracked_source_file_never_becomes_an_approved_snapshot_file(self):
        (self.repo / "untracked.py").write_text("not committed\n")
        with self.assertRaisesRegex(OperatorError, "committed tree"):
            self.enroll(files=["untracked.py"])
        self.assertFalse((self.home / "isolated-projects").exists())

    def test_absent_project_chat_blocks_before_mutating_repository(self):
        with patch(
            "do_again.service.isolated_enrollment._check_image"
        ), patch(
            "do_again.service.isolated_enrollment.runtime.project_record",
            return_value={}
        ):
            with self.assertRaisesRegex(OperatorError, "bound ChatGPT"):
                enroll_isolated_project(**self.args)
        self.assertFalse((self.home / "isolated-projects").exists())
        self.assertEqual(self.git("branch", "--show-current"), "main")

    def test_reenrollment_with_changed_scope_fails_closed(self):
        self.enroll()
        with self.assertRaisesRegex(OperatorError, "differs"):
            self.enroll(goal="Different source-wide goal")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.head)

    def test_ambiguous_enrollment_metadata_cannot_reuse_a_valid_digest(self):
        self.enroll()
        layout, config = enrolled_config(self.repo)
        for key in ("config_path", "journal_path"):
            path = layout[key]
            original = path.read_bytes()
            with self.subTest(key=key):
                path.write_bytes(original.replace(b"{", b'{"branch":"different",', 1))
                with self.assertRaises(OperatorError):
                    enrolled_config(self.repo)
                path.write_bytes(original)
        self.assertEqual(enrolled_config(self.repo)[1], config)

    def test_modified_enrollment_configuration_cannot_expand_scope(self):
        self.enroll()
        layout, config = enrolled_config(self.repo)
        config_path = layout["config_path"]
        stored = json.loads(config_path.read_text(encoding="utf-8"))
        stored["goal"] = "Unapproved unrelated change"
        config_path.write_text(json.dumps(stored))
        with self.assertRaisesRegex(OperatorError, "incomplete"):
            enrolled_config(self.repo)

    def test_enrolled_runtime_requires_exact_original_conversation(self):
        self.enroll()
        with patch(
            "do_again.service.isolated_enrollment.runtime.project_record",
            return_value={"chat_url": "https://chatgpt.com/c/aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"}
        ), patch(
            "do_again.service.isolated_enrollment.run_isolated_auto"
        ) as execute:
            with self.assertRaisesRegex(OperatorError, "conversation changed"):
                run_enrolled_isolated(self.repo)
        execute.assert_not_called()

    def test_even_a_valid_replacement_enrollment_cannot_inherit_the_active_cycle(self):
        self.enroll()
        layout, config = enrolled_config(self.repo)
        with patch("do_again.service.isolated_enrollment.runtime.project_record",
                   return_value={"chat_url": self.chat}), patch(
                "do_again.service.isolated_enrollment.run_isolated_auto") as execute:
            run_enrolled_isolated(self.repo)
            recheck = execute.call_args.kwargs["_guard"]
            recheck()
            config["goal"] = "Different bounded goal"
            layout["config_path"].write_text(json.dumps(config))
            journal = json.loads(layout["journal_path"].read_text())
            journal["config_sha256"] = _config_digest(config)
            layout["journal_path"].write_text(json.dumps(journal))
            self.assertEqual(enrolled_config(self.repo)[1], config)
            with self.assertRaisesRegex(OperatorError, "enrollment changed"):
                recheck()

    def test_enrolled_runtime_dispatches_bounded_private_cycle_without_legacy(self):
        self.enroll()
        with patch(
            "do_again.service.isolated_enrollment.runtime.project_record",
            return_value={"chat_url": self.chat}
        ), patch(
            "do_again.service.isolated_enrollment.run_isolated_auto",
            return_value={"state": "completed_bounded_cycles", "completed_cycles": 3}
        ) as execute:
            result = run_enrolled_isolated(self.repo)
        self.assertEqual(result["completed_cycles"], 3)
        parameters = execute.call_args.kwargs
        self.assertEqual(parameters["source_repo"], self.repo.resolve())
        self.assertEqual(parameters["cycles"], 3)
        self.assertEqual(parameters["goal"], self.args["goal"])
        self.assertEqual(parameters["files"], ["app.py"])
        self.assertEqual(
            parameters["test_command"],
            ["python", "-m", "unittest", "discover", "-s", "tests"])
        self.assertTrue(str(parameters["state_dir"].resolve()).startswith(str(self.home.resolve())))

    def assert_suite_executes_only_fixed_command(self, suite, command):
        result = self.enroll(test_suite=suite)
        self.assertEqual(result["state"], "configured")
        with patch(
            "do_again.service.isolated_enrollment.runtime.project_record",
            return_value={"chat_url": self.chat}
        ), patch(
            "do_again.service.isolated_enrollment.run_isolated_auto",
            return_value={"state": "model_declared_complete"}
        ) as execute:
            run_enrolled_isolated(self.repo)
        self.assertEqual(execute.call_args.kwargs["test_command"], command)

    def test_sonary_bun_suite_is_predefined(self):
        self.assert_suite_executes_only_fixed_command("bun", ["bun", "test"])

    def test_jobpipe_pytest_suite_is_predefined(self):
        self.assert_suite_executes_only_fixed_command(
            "pytest", ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"])

    def test_enrollment_rejects_invalid_budget_before_mutation(self):
        with self.assertRaisesRegex(OperatorError, "cycle budget"):
            self.enroll(cycles=0)
        self.assertFalse((self.home / "isolated-projects").exists())


if __name__ == "__main__":
    unittest.main()
