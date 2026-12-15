import json
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from do_again.core.schema import OperatorError
from do_again.service.isolated_launchd import (
    _service_layout, install_isolated_service, isolated_service_status,
    serve_isolated_enrollment, start_isolated_service, stop_isolated_service,
)


class IsolatedLaunchdTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.project = self.root / "Sonary"
        self.project.mkdir()
        self.isolated = self.root / "isolated"
        self.isolated.mkdir(mode=0o700)
        self.plist = self.root / "LaunchAgents" / "isolated-service.plist"
        self.label = "io.github.tran-steven.do-again.isolated.fixture"
        self.layout = {
            "root": self.isolated,
            "source_repo": self.project,
            "key": "fixture",
            "state_dir": self.isolated / "state",
        }
        self.config = {"goal": "synthetic", "cycles": 2}
        layout = patch(
            "do_again.service.isolated_launchd._service_layout",
            return_value=(self.layout, self.config, self.label, self.plist))
        self.layout_call = layout.start()
        self.addCleanup(layout.stop)
        domain = patch(
            "do_again.service.isolated_launchd._domain",
            return_value="gui/501")
        domain.start()
        self.addCleanup(domain.stop)
        binding = patch("do_again.service.isolated_launchd.require_enrollment_binding")
        self.binding = binding.start()
        self.addCleanup(binding.stop)

    def install_fixture(self):
        with patch("do_again.service.isolated_launchd._launchctl",
                   side_effect=[self.absent(), self.running(), self.running()]):
            install_isolated_service(self.project)

    def absent(self):
        return subprocess.CompletedProcess([], 113, "", f'Could not find service "{self.label}" in domain')

    def running(self, pid=456):
        return subprocess.CompletedProcess([], 0, f"state = running\npid = {pid}\n", "")

    def assert_launch_blocked(self, reason):
        with patch("do_again.service.isolated_launchd._launchctl") as ctl:
            for action in (install_isolated_service, start_isolated_service):
                with self.subTest(action=action.__name__), self.assertRaisesRegex(OperatorError, reason):
                    action(self.project)
            ctl.assert_not_called()

    def test_unbound_enrollment_blocks_before_any_copy_or_launch(self):
        self.binding.side_effect = OperatorError("unverified origin")
        self.assert_launch_blocked("unverified origin")
        self.binding.assert_called_with(self.layout, self.config)
        self.assertEqual(list(self.isolated.iterdir()), [])
        self.assertFalse(self.plist.exists())

    def test_install_uses_only_separate_user_label_and_bounded_python_entry(self):
        with patch("do_again.service.isolated_launchd._launchctl",
                   side_effect=[self.absent(), self.running(), self.running()]) as ctl:
            result = install_isolated_service(self.project)
        self.assertTrue(result["installed"])
        self.assertTrue(result["launchd_loaded"])
        self.assertTrue(result["process_running"])
        self.assertEqual(result["pid"], 456)
        plist = plistlib.loads(self.plist.read_bytes())
        self.assertEqual(plist["Label"], self.label)
        self.assertEqual(
            plist["ProgramArguments"][1:4],
            ["-m", "do_again.cli", "isolated-service-run"])
        self.assertEqual(
            plist["ProgramArguments"][-2:], ["--source", str(self.project)])
        self.assertEqual(plist["KeepAlive"], {"SuccessfulExit": False})
        self.assertEqual(plist["EnvironmentVariables"]["PYTHONSAFEPATH"], "1")
        self.assertEqual(plist["EnvironmentVariables"]["PYTHONNOUSERSITE"], "1")
        self.assertEqual(plist["EnvironmentVariables"]["PYTHONPATH"], str(self.isolated / "runtime"))
        self.assertNotIn("operator-control", json.dumps(plist))
        self.assertNotIn("/bin/sh", json.dumps(plist))
        self.assertTrue((self.isolated / "runtime" / "do_again" / "__init__.py").exists())
        self.assertTrue(any(call.args[0] == "bootstrap" for call in ctl.call_args_list))

    def test_start_does_not_interrupt_a_running_browser_send(self):
        self.install_fixture()
        with patch("do_again.service.isolated_launchd._launchctl", return_value=self.running(987)) as ctl:
            current = start_isolated_service(self.project)
        self.assertTrue(current["process_running"])
        self.assertEqual(current["pid"], 987)
        self.assertTrue(all(call.args[0] == "print" for call in ctl.call_args_list))

    def test_failed_launchd_inspection_cannot_claim_stop_or_restart(self):
        self.install_fixture()
        for failure in (subprocess.CompletedProcess([], 1, "", "permission denied"),
                        subprocess.CompletedProcess([], 113, "", 'Could not find service "other"')):
            for action in (start_isolated_service, stop_isolated_service):
                with self.subTest(action=action, failure=failure.returncode), patch(
                        "do_again.service.isolated_launchd._launchctl", return_value=failure) as ctl:
                    with self.assertRaisesRegex(OperatorError, "could not verify"):
                        action(self.project)
                    ctl.assert_called_once()
                    self.assertEqual(ctl.call_args.args[0], "print")
        with patch("do_again.service.isolated_launchd._launchctl", return_value=self.running()):
            with self.assertRaisesRegex(OperatorError, "not confirmed"):
                stop_isolated_service(self.project)

    def test_damaged_enrollment_does_not_hide_the_stop_identity(self):
        with (patch("do_again.service.isolated_launchd._private_layout", return_value=self.layout),
              patch("do_again.service.isolated_launchd.enrolled_config", side_effect=OperatorError("damaged")) as load,
              patch("do_again.service.isolated_launchd.sys.platform", "darwin"),
              patch("do_again.service.isolated_launchd.os.getuid", return_value=501, create=True),
              patch("do_again.service.isolated_launchd.os.geteuid", return_value=501, create=True),
              patch("do_again.service.isolated_launchd.service_definition_path", return_value=self.plist)):
            self.assertEqual(_service_layout(self.project), (self.layout, {}, self.label, self.plist))
            load.assert_not_called()
            with self.assertRaisesRegex(OperatorError, "damaged"):
                _service_layout(self.project, activating=True)

    def test_changed_enrollment_between_preparation_and_launch_stops_activation(self):
        self.install_fixture()
        initial = self.layout_call.return_value
        self.layout_call.side_effect = [initial, (self.layout, self.config | {"cycles": 1}, self.label, self.plist)]
        with patch("do_again.service.isolated_launchd._launchctl", return_value=self.absent()) as ctl:
            with self.assertRaisesRegex(OperatorError, "authorization changed"):
                start_isolated_service(self.project)
            ctl.assert_called_once()
            self.assertEqual(ctl.call_args.args[0], "print")

    def test_tampered_installation_is_not_executed(self):
        self.install_fixture()
        data = plistlib.loads(self.plist.read_bytes())
        data["ProgramArguments"] = ["/bin/sh", "-c", "echo unsafe"]
        self.plist.write_bytes(plistlib.dumps(data))
        self.assert_launch_blocked("no longer matches")

    def test_existing_runtime_must_match_package_without_replacing_prior_files(self):
        self.install_fixture()
        runtime = self.isolated / "runtime"
        module = runtime / "do_again" / "service" / "isolated_enrollment.py"
        original = module.read_bytes()
        module.write_bytes(b"outdated")
        self.assert_launch_blocked("runtime")
        self.assertEqual(module.read_bytes(), b"outdated")
        module.write_bytes(original)
        for extra in (module.with_suffix(".pyc"), runtime / "sitecustomize.py"):
            extra.write_bytes(b"extra")
            self.assert_launch_blocked("runtime")
            extra.unlink()
        module.unlink()
        self.assert_launch_blocked("runtime")
        self.assertFalse(module.exists())
        if sys.platform != "win32":
            alternate = self.root / "alternate"
            alternate.write_bytes(original)
            module.symlink_to(alternate)
            self.assert_launch_blocked("runtime")
            self.assertTrue(module.is_symlink())

    def test_unbound_existing_service_can_be_inspected_and_stopped_with_state_intact(self):
        self.install_fixture()
        legacy = plistlib.loads(self.plist.read_bytes())
        legacy["EnvironmentVariables"].pop("PYTHONSAFEPATH")
        self.plist.write_bytes(plistlib.dumps(legacy))
        self.assert_launch_blocked("no longer matches")
        self.binding.side_effect = OperatorError("unverified origin")
        self.assert_launch_blocked("unverified origin")
        self.binding.reset_mock()
        marker = self.isolated / "state" / "resume.json"
        marker.parent.mkdir()
        marker.write_text('{"state":"uncertain"}')
        with patch("do_again.service.isolated_launchd._launchctl",
                   side_effect=[self.absent(), self.running(), self.running(), self.absent()]) as ctl:
            self.assertTrue(isolated_service_status(self.project)["installed"])
            stopped = stop_isolated_service(self.project)
        self.binding.assert_not_called()
        self.assertFalse(stopped["launchd_loaded"])
        self.assertEqual(json.loads(marker.read_text())["state"], "uncertain")
        self.assertTrue(self.plist.exists())
        self.assertEqual([call.args[0] for call in ctl.call_args_list].count("bootout"), 1)

    def test_missing_enrollment_does_not_restart_background_process(self):
        with patch(
            "do_again.service.isolated_launchd.enrolled_config",
            side_effect=OperatorError("enrollment metadata is damaged")
        ), patch(
            "do_again.service.isolated_launchd._private_layout",
            return_value=self.layout
        ), patch(
            "do_again.service.isolated_launchd.run_enrolled_isolated"
        ) as run:
            result = serve_isolated_enrollment(self.project)
        self.assertEqual(result["state"], "blocked")
        self.assertIn("damaged", result["error"])
        run.assert_not_called()
        self.assertEqual(
            json.loads((self.isolated / "run-status.json").read_text())["state"],
            "blocked")

    def test_delayed_receipt_reconciles_in_same_background_run(self):
        answers = [
            {"state": "awaiting_receipt", "request_id": "isolated-123", "completed_cycles": 0},
            {"state": "awaiting_receipt", "request_id": "isolated-123", "completed_cycles": 0},
            {"state": "completed_bounded_cycles", "completed_cycles": 1},
        ]
        with patch(
            "do_again.service.isolated_launchd.enrolled_config",
            return_value=(self.layout, self.config)
        ), patch(
            "do_again.service.isolated_launchd.run_enrolled_isolated",
            side_effect=answers
        ) as run, patch(
            "do_again.service.isolated_launchd.time.sleep"
        ) as sleep:
            result = serve_isolated_enrollment(
                self.project, poll_seconds=30, max_rechecks=5)
        self.assertEqual(result["state"], "completed_bounded_cycles")
        self.assertEqual(result["completed_cycles"], 1)
        self.assertEqual(result["rechecks"], 2)
        self.assertEqual(run.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        sleep.assert_any_call(30)
        self.assertEqual(
            json.loads((self.isolated / "run-status.json").read_text())["state"],
            "completed_bounded_cycles")

    def test_missing_receipt_stops_after_fixed_budget_with_durable_status(self):
        pending = {"state": "awaiting_receipt", "request_id": "isolated-456",
                   "completed_cycles": 0}
        with patch(
            "do_again.service.isolated_launchd.enrolled_config",
            return_value=(self.layout, self.config)
        ), patch(
            "do_again.service.isolated_launchd.run_enrolled_isolated",
            return_value=pending
        ) as run, patch(
            "do_again.service.isolated_launchd.time.sleep"
        ) as sleep:
            result = serve_isolated_enrollment(
                self.project, poll_seconds=20, max_rechecks=2)
        self.assertEqual(result["state"], "awaiting_receipt")
        self.assertEqual(result["rechecks"], 2)
        self.assertEqual(run.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(
            json.loads((self.isolated / "run-status.json").read_text())["state"],
            "awaiting_receipt")

    def test_uncertain_receipt_delivery_blocks_instead_of_retrying(self):
        pending = {"state": "awaiting_receipt", "request_id": "isolated-789"}
        with patch(
            "do_again.service.isolated_launchd.enrolled_config",
            return_value=(self.layout, self.config)
        ), patch(
            "do_again.service.isolated_launchd.run_enrolled_isolated",
            side_effect=[pending, OperatorError("browser delivery uncertain")]
        ) as run, patch(
            "do_again.service.isolated_launchd.time.sleep"
        ) as sleep:
            result = serve_isolated_enrollment(
                self.project, poll_seconds=20, max_rechecks=3)
        self.assertEqual(result["state"], "blocked")
        self.assertIn("uncertain", result["error"])
        self.assertEqual(run.call_count, 2)
        sleep.assert_called_once_with(20)

    def test_invalid_poll_policy_fails_before_any_service_or_chat_io(self):
        with patch("do_again.service.isolated_launchd.enrolled_config") as load:
            with self.assertRaisesRegex(OperatorError, "poll policy"):
                serve_isolated_enrollment(self.project, max_rechecks=61)
            with self.assertRaisesRegex(OperatorError, "poll policy"):
                serve_isolated_enrollment(self.project, poll_seconds=-1)
        load.assert_not_called()

    def test_service_records_terminal_and_blocked_outcome_without_retry(self):
        with patch(
            "do_again.service.isolated_launchd.enrolled_config",
            return_value=(self.layout, self.config)
        ), patch(
            "do_again.service.isolated_launchd.run_enrolled_isolated",
            return_value={"state": "model_declared_complete", "completed_cycles": 1}
        ) as run:
            completed = serve_isolated_enrollment(self.project)
        self.assertEqual(completed["state"], "model_declared_complete")
        self.assertEqual(completed["completed_cycles"], 1)
        run.assert_called_once()
        with patch(
            "do_again.service.isolated_launchd.enrolled_config",
            return_value=(self.layout, self.config)
        ), patch(
            "do_again.service.isolated_launchd.run_enrolled_isolated",
            side_effect=OperatorError("browser outcome uncertain")
        ) as run:
            blocked = serve_isolated_enrollment(self.project)
        self.assertEqual(blocked["state"], "blocked")
        self.assertIn("uncertain", blocked["error"])
        run.assert_called_once()
        self.assertEqual(
            json.loads((self.isolated / "run-status.json").read_text())["state"],
            "blocked")


if __name__ == "__main__":
    unittest.main()
