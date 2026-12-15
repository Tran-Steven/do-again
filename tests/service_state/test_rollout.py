from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from do_again.service import rollout
from do_again.core.agent import Agent
from do_again.core.schema import request_fingerprint


class ProcessInventoryTests(unittest.TestCase):
    def test_unavailable_empty_or_partial_inventory_raises_instead_of_reporting_idle(self):
        from types import SimpleNamespace
        for system, line in (("nt", "59|10|sample"), ("posix", "59 10 S sample")):
            for status, text in ((1, line), (0, ""), (0, line + "\nmalformed"), (0, line)):
                with self.subTest(system=system, status=status, text=text), \
                        patch.object(rollout, "os", SimpleNamespace(name=system)), \
                        patch.object(rollout.shutil, "which", return_value="stub"), \
                        patch.object(rollout.subprocess, "run",
                                     return_value=subprocess.CompletedProcess([], status, text, "")):
                    if status or text != line:
                        with self.assertRaises(rollout.ServiceError):
                            rollout._process_rows()
                    else:
                        self.assertEqual(rollout._process_rows()[0]["pid"], 59)

class StagedRuntimeRolloutTests(unittest.TestCase):
    def setUp(self):
        inventory = patch.object(rollout, "_process_rows", return_value=[])
        self.inventory = inventory.start()
        self.addCleanup(inventory.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.home = self.root / "home"
        self.enterContext(patch.dict(os.environ, {"DO_AGAIN_HOME": str(self.home)}))
        (self.repo / "do-again.toml").write_text("[do_again]\nbrowser = false\n")
        self.layout = rollout.runtime_layout(self.repo)
        self.layout.control_worktree.mkdir(parents=True)
        (self.layout.control_worktree / "automation/do_again/requests").mkdir(parents=True)
        (self.layout.control_worktree / "automation/do_again/receipts").mkdir(parents=True)
        self.layout.state_dir.mkdir(parents=True)
        live = self.layout.runtime_source / "do_again"
        (live / "service").mkdir(parents=True)
        (live / "service" / "daemon.py").write_text("OLD=1\n")
        self.status = {"installed": True, "running": True, "pid": 100}

    def assess(self, rows=None):
        with patch.object(rollout, "service_status", return_value=self.status):
            return rollout.assess_upgrade(self.repo, process_rows=rows or [])

    def write_agent_ledger(self, request_id="r1", state="started"):
        policy = self.root / "policy.json"
        policy.write_text('{"allowed_operations": []}')
        agent = Agent(repo=self.repo, control_worktree=self.layout.control_worktree,
                      branch="operator-control", policy_path=policy,
                      state_dir=self.layout.state_dir, executor=object())
        agent.write_ledger(request_id, {"state": state})

    def test_legacy_apply_cannot_replace_live_or_partial_packages_even_with_an_open_gate(self):
        partial = self.layout.root / "runtime-staging" / "existing" / "partial"
        partial.parent.mkdir(parents=True)
        partial.write_bytes(b"recovery")
        before = self.assess()["runtime_hash"]
        stop, restart = Mock(), Mock()
        with (patch.object(rollout, "find_repo", return_value=self.repo),
              patch.object(rollout, "service_status", return_value=self.status),
              patch("do_again.service.runtime.reject_legacy_runtime") as gate):
            result = rollout.staged_upgrade(self.repo, apply=True, stop=stop, restart=restart)
        gate.assert_called_once_with(self.repo)
        self.assertTrue(result["deferred"])
        self.assertFalse(result["applied"])
        self.assertEqual(result["effective_blockers"][0]["kind"], "production_admission")
        self.assertEqual(self.assess()["runtime_hash"], before)
        self.assertEqual(partial.read_bytes(), b"recovery")
        self.assertFalse((self.layout.state_dir / "runtime_upgrade.json").exists())
        stop.assert_not_called()
        restart.assert_not_called()

    def test_unexpected_runtime_bytecode_is_not_ignored(self):
        file = self.layout.runtime_source / "do_again" / "unknown.pyc"
        file.write_bytes(b"unverified")
        with self.assertRaises(rollout.ServiceError):
            self.assess()
        self.assertTrue(file.is_file())

    def test_duplicate_or_invalid_ledger_state_blocks_offline_upgrade(self):
        self.write_agent_ledger()
        self.status.update(running=False, stopped=True, pid=None)
        for raw in ('{"state":"started","state":"terminal"}', '{"state":[]}'):
            with self.subTest(raw=raw):
                (self.layout.state_dir / "ledger/r1.json").write_text(raw)
                blockers = rollout._effective_upgrade_blockers(self.assess(), offline=True)
                self.assertIn("invalid_execution_records", {b["kind"] for b in blockers})

    def test_ready_browser_cannot_hide_a_hold_or_an_unreadable_status(self):
        state = self.layout.state_dir
        status = state / "browser_status.json"
        status.write_text('{"state":"ready","pending_receipts":0}')
        self.assertTrue(self.assess()["safe"])
        hold = state / "browser_delivery_holds" / "held.json"
        hold.parent.mkdir()
        hold.write_text("{}")
        self.assertIn("browser_delivery_unsettled", {b["kind"] for b in self.assess()["blockers"]})
        hold.unlink()
        status.write_text("{")
        self.assertIn("browser_delivery_unsettled", {b["kind"] for b in self.assess()["blockers"]})

    def test_only_a_matching_terminal_receipt_clears_a_request(self):
        control = self.layout.control_worktree / "automation/do_again"
        request = {"request_id": "r1", "operation": "status"}
        (control / "requests/r1.json").write_text(json.dumps(request))
        receipt = {"request_id": "r1", "state": "succeeded", "request_fingerprint": "other"}
        result = control / "receipts/r1.json"
        result.write_text(json.dumps(receipt))
        self.assertIn("invalid_execution_records", {b["kind"] for b in self.assess()["blockers"]})
        receipt["request_fingerprint"] = request_fingerprint(request)
        result.write_text(json.dumps(receipt))
        self.assertTrue(self.assess()["safe"])

    def test_offline_preflight_preserves_stopped_unclaimed_work_and_private_state(self):
        self.status = {"installed": True, "running": False, "stopped": True, "pid": None}
        request = self.layout.control_worktree / "automation/do_again/requests/r1.json"
        request.write_text('{"request_id":"r1"}')
        marker = self.layout.state_dir / "keep.json"
        marker.write_text('{"user_state":"preserve"}')
        with (patch.object(rollout, "find_repo", return_value=self.repo),
              patch.object(rollout, "service_status", return_value=self.status),
              patch("do_again.service.runtime.reject_legacy_runtime") as gate):
            report = rollout.staged_upgrade(self.repo, apply=True, offline=True, process_rows=[])
        self.assertFalse(report["applied"])
        self.assertEqual(report["preflight"]["pending_requests"], ["r1"])
        self.assertEqual([b["kind"] for b in report["effective_blockers"]], ["production_admission"])
        gate.assert_called_once()
        self.assertEqual(request.read_text(), '{"request_id":"r1"}')
        self.assertEqual(marker.read_text(), '{"user_state":"preserve"}')

    def test_offline_upgrade_refuses_running_service(self):
        stop, restart=Mock(),Mock()
        with patch.object(rollout,"find_repo",return_value=self.repo),patch.object(
            rollout,"service_status",return_value=self.status
        ):
            report=rollout.staged_upgrade(self.repo,apply=True,offline=True,
                                          process_rows=[],stop=stop,restart=restart)
        self.assertFalse(report["applied"])
        self.assertEqual(report["effective_blockers"][0]["kind"],"offline_requires_stopped_service")
        stop.assert_not_called()
        restart.assert_not_called()

    def test_offline_upgrade_refuses_started_ledger(self):
        self.status={"installed":True,"running":False,"stopped":True,"pid":None}
        q=self.layout.control_worktree/"automation/do_again/requests/r1.json"
        q.write_text('{}')
        self.write_agent_ledger()
        with patch.object(rollout,"find_repo",return_value=self.repo),patch.object(
            rollout,"service_status",return_value=self.status
        ):
            report=rollout.staged_upgrade(self.repo,apply=True,offline=True,process_rows=[])
        self.assertFalse(report["applied"])
        self.assertIn("started_requests",{x["kind"] for x in report["effective_blockers"]})

    def test_offline_upgrade_refuses_outbox_unacknowledged(self):
        self.status={"installed":True,"running":False,"stopped":True,"pid":None}
        outbox=self.layout.state_dir/"browser_outbox"
        outbox.mkdir()
        (outbox/"r1.json").write_text('{}')
        with patch.object(rollout,"find_repo",return_value=self.repo),patch.object(
            rollout,"service_status",return_value=self.status
        ):
            report=rollout.staged_upgrade(self.repo,apply=True,offline=True,process_rows=[])
        self.assertFalse(report["applied"])
        self.assertIn("browser_delivery_pending",{x["kind"] for x in report["effective_blockers"]})

    def test_registered_but_not_running_service_blocks_online_and_offline_cutover(self):
        self.status = {"installed": True, "running": False, "stopped": False, "pid": None}
        before = self.assess()
        self.assertIn("service_stop_unconfirmed", {item["kind"] for item in before["blockers"]})
        self.assertFalse(before["safe"])
        self.assertEqual(rollout._effective_upgrade_blockers(before, offline=True),
                         [{"kind": "offline_requires_stopped_service"}])
        del self.status["stopped"]
        self.assertFalse(self.assess()["safe"])
        self.status.update(stopped=True, pid=999)
        self.assertFalse(self.assess()["safe"])

    def test_unknown_process_state_blocks_preflight_without_disclosing_details(self):
        self.inventory.side_effect = subprocess.TimeoutExpired("synthetic private detail", timeout=15)
        stop, restart = Mock(), Mock()
        with patch.object(rollout, "find_repo", return_value=self.repo), patch.object(
                rollout, "service_status", return_value={"installed": True, "running": False, "stopped": True, "pid": None}):
            report = rollout.staged_upgrade(self.repo, apply=True, offline=True, stop=stop, restart=restart)
        self.inventory.assert_called_once_with()
        self.assertFalse(report["applied"])
        self.assertTrue(report["deferred"])
        self.assertEqual(report["preflight"]["blockers"], [{"kind": "process_inventory_unavailable"}])
        self.assertNotIn("synthetic private detail", json.dumps(report))
        self.assertEqual((self.layout.runtime_source / "do_again/service/daemon.py").read_text(), "OLD=1\n")
        stop.assert_not_called()
        restart.assert_not_called()

    def test_offline_pending_exception_never_covers_a_claim_or_an_ambiguous_receipt(self):
        self.status.update(running=False, stopped=True, pid=None)
        root = self.layout.control_worktree / "automation/do_again"
        (root / "claims").mkdir()
        request = {"request_id": "r1", "operation": "status"}
        claim = dict(request_id="r1", request_fingerprint=request_fingerprint(request))
        (root / "claims/r1.json").write_text(json.dumps(claim))

        def kinds():
            return {b["kind"] for b in rollout._effective_upgrade_blockers(self.assess(), offline=True)}

        self.assertIn("invalid_execution_records", kinds())
        (root / "requests/r1.json").write_text(json.dumps(request))
        self.assertEqual(kinds(), {"unsettled_claims"})
        result = root / "receipts/r1.json"
        result.write_text(json.dumps(dict(claim, state="blocked_ambiguous_replay")))
        self.assertIn("invalid_execution_records", kinds())
        result.write_text(json.dumps(dict(claim, state="succeeded")))
        self.assertEqual(kinds(), set())
        (root / "claims/r1.json").write_text(json.dumps(dict(claim, request_fingerprint="a"*64)))
        self.assertIn("invalid_execution_records", kinds())

    def test_pending_request_blocks_upgrade(self):
        req = self.layout.control_worktree / "automation/do_again/requests/r1.json"
        req.write_text("{}")
        value = self.assess()
        self.assertFalse(value["safe"])
        self.assertIn("pending_requests", {b["kind"] for b in value["blockers"]})

    def test_started_ledger_blocks_upgrade(self):
        req = self.layout.control_worktree / "automation/do_again/requests/r1.json"
        req.write_text("{}")
        self.write_agent_ledger()
        value = self.assess()
        kinds={b["kind"] for b in value["blockers"]}
        self.assertIn("pending_requests", kinds)
        self.assertIn("started_requests", kinds)

    def test_orphan_started_ledger_blocks_without_request_file(self):
        self.write_agent_ledger("orphan")
        self.assertEqual(self.assess()["started_requests"], ["orphan"])

    def test_started_ledger_blocks_even_if_receipt_exists(self):
        self.write_agent_ledger()
        receipt = self.layout.control_worktree / "automation/do_again/receipts/r1.json"
        receipt.write_text('{"state":"succeeded"}')
        self.assertFalse(self.assess()["safe"])

    def test_corrupt_execution_record_blocks_offline_upgrade(self):
        self.write_agent_ledger()
        (self.layout.state_dir / "ledger/r1.json").write_text("{")
        self.status = {"installed": True, "running": False, "stopped": True, "pid": None}
        value = self.assess()
        kinds = {b["kind"] for b in rollout._effective_upgrade_blockers(value, offline=True)}
        self.assertIn("invalid_execution_records", kinds)

    def test_terminal_agent_ledger_does_not_block(self):
        self.write_agent_ledger(state="terminal")
        self.assertTrue(self.assess()["safe"])

    def test_uncertain_intent_blocks_even_with_empty_outbox(self):
        (self.layout.state_dir / "browser_submission_uncertain.json").write_text('{}')
        self.assertIn("browser_submission_uncertain", {b["kind"] for b in self.assess()["blockers"]})

    def test_daemon_child_process_blocks_upgrade(self):
        rows=[
            {"pid":100,"ppid":1,"command":"daemon"},
            {"pid":101,"ppid":100,"command":"python tests.py"},
            {"pid":102,"ppid":101,"command":"node browser.js"},
        ]
        value=self.assess(rows)
        block=next(b for b in value["blockers"] if b["kind"]=="executor_children")
        self.assertEqual([p["pid"] for p in block["processes"]],[101,102])
        self.assertNotIn("python tests.py", json.dumps(block))

    def _managed_browser_fixture(self, *, profile_ok=True, other_lease=True):
        browser=self.home/"browser"
        browser.mkdir(parents=True,exist_ok=True)
        profile=(browser/"profile").resolve()
        (browser/"state.json").write_text(json.dumps({
            "pid":110,"port":9224,
            "profile_dir":str(profile if profile_ok else browser/"user-profile"),
        }))
        leases=browser/"leases"
        leases.mkdir()
        if other_lease:
            (leases/"other.json").write_text(json.dumps({
                "active":True,"repo":str(self.root/"jobpipe"),
                "daemon_pid":999
            }))
        return [
            {"pid":100,"ppid":1,"command":"python -m do_again.service.daemon"},
            {"pid":110,"ppid":100,"command":f"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --remote-debugging-port=9224 --user-data-dir={profile}"},
            {"pid":111,"ppid":110,"command":"Google Chrome Helper (Renderer)"},
            {"pid":112,"ppid":111,"command":"Google Chrome Helper (Renderer)"},
        ]

    def test_shared_managed_browser_does_not_block_restart(self):
        rows=self._managed_browser_fixture()
        with patch.object(rollout,"pid_alive",return_value=True):
            value=self.assess(rows)
        self.assertTrue(value["safe"])
        self.assertEqual(value["ignored_shared_browser_children"],[110,111,112])

    def test_profile_and_port_prefix_matches_do_not_hide_a_foreign_browser(self):
        rows = self._managed_browser_fixture()
        command = rows[1]["command"]
        with patch.object(rollout, "pid_alive", return_value=True):
            for other in (command + "-different", command.replace("9224", "92240"),
                          command + " --remote-debugging-port=9225"):
                rows[1]["command"] = other
                with self.subTest(other=other):
                    self.assertFalse(self.assess(rows)["safe"])

    def test_real_executor_alongside_managed_browser_still_blocks_upgrade(self):
        rows=self._managed_browser_fixture()
        rows.extend([
            {"pid":120,"ppid":100,"command":"python run_proof.py"},
            {"pid":121,"ppid":120,"command":"node playwright"},
        ])
        with patch.object(rollout,"pid_alive",return_value=True):
            value=self.assess(rows)
        self.assertFalse(value["safe"])
        blocked=next(b for b in value["blockers"] if b["kind"]=="executor_children")
        self.assertEqual([x["pid"] for x in blocked["processes"]],[120,121])
        self.assertEqual(value["ignored_shared_browser_children"],[110,111,112])

    def test_user_browser_with_different_profile_still_blocks(self):
        rows=self._managed_browser_fixture(profile_ok=False)
        with patch.object(rollout,"pid_alive",return_value=True):
            value=self.assess(rows)
        self.assertFalse(value["safe"])
        self.assertIn("executor_children",{b["kind"] for b in value["blockers"]})

    def test_browser_without_other_live_lease_remains_blocker(self):
        rows=self._managed_browser_fixture(other_lease=False)
        with patch.object(rollout,"pid_alive",return_value=True):
            value=self.assess(rows)
        self.assertFalse(value["safe"])
        self.assertEqual(value["ignored_shared_browser_children"],[])

    def test_stale_managed_browser_pid_is_not_whitelisted(self):
        rows=self._managed_browser_fixture()
        with patch.object(rollout,"pid_alive",return_value=False):
            value=self.assess(rows)
        self.assertFalse(value["safe"])

    def test_outbox_blocks_upgrade(self):
        outbox=self.layout.state_dir/"browser_outbox"
        outbox.mkdir()
        (outbox/"r1.json").write_text("{}")
        value=self.assess()
        self.assertIn("browser_delivery_pending",{b["kind"] for b in value["blockers"]})

    def test_dry_run_never_contacts_admission_or_creates_locks(self):
        with (patch.object(rollout, "find_repo", return_value=self.repo),
              patch.object(rollout, "service_status", return_value=self.status),
              patch.object(rollout, "_legacy_disabled") as gate):
            result = rollout.staged_upgrade(self.repo)
        self.assertFalse(result["applied"])
        self.assertFalse(result["deferred"])
        self.assertEqual(list(self.layout.state_dir.iterdir()), [])
        gate.assert_not_called()

    def test_zombie_daemon_descendant_does_not_block_upgrade(self):
        rows = [
            {"pid": 100, "ppid": 1, "state": "S", "command": "do-again daemon"},
            {"pid": 101, "ppid": 100, "state": "Z", "command": "(git)"},
        ]
        with patch.object(rollout, "service_status", return_value={
            "installed": True, "running": True, "pid": 100,
        }), patch.object(rollout, "_shared_browser_child_pids", return_value=set()):
            result = rollout.assess_upgrade(self.repo, process_rows=rows)
        self.assertFalse(any(b["kind"] == "executor_children" for b in result["blockers"]))

    def test_live_daemon_descendant_still_blocks_upgrade(self):
        rows = [
            {"pid": 100, "ppid": 1, "state": "S", "command": "do-again daemon"},
            {"pid": 101, "ppid": 100, "state": "S", "command": "git fetch origin operator-control"},
        ]
        with patch.object(rollout, "service_status", return_value={
            "installed": True, "running": True, "pid": 100,
        }), patch.object(rollout, "_shared_browser_child_pids", return_value=set()):
            result = rollout.assess_upgrade(self.repo, process_rows=rows)
        blockers = [b for b in result["blockers"] if b["kind"] == "executor_children"]
        self.assertEqual(len(blockers), 1)
        self.assertEqual(blockers[0]["processes"][0]["pid"], 101)

    def test_child_with_unclassified_state_still_blocks(self):
        result = self.assess([
            {"pid": 100, "ppid": 1, "command": "daemon"},
            {"pid": 101, "ppid": 100, "command": "unknown child"},
        ])
        self.assertTrue(any(b["kind"] == "executor_children" for b in result["blockers"]))

    def test_interrupted_or_unverified_upgrade_is_inspected_without_modifying_recovery_material(self):
        digest = self.assess()["runtime_hash"]
        backup = self.layout.root / "runtime-backups" / "existing" / "do_again" / "private"
        backup.parent.mkdir(parents=True)
        backup.write_bytes(b"keep")
        path = self.layout.state_dir / "runtime_upgrade.json"
        row = dict(schema_version=1, repo=str(self.layout.repo), previous_runtime_hash=digest,
                   expected_runtime_hash=digest, stage_package="synthetic-private-path")
        for state in ("staged", "backed_up", "restoring_previous", "recovery_required", "rollback_failed"):
            path.write_text(json.dumps(dict(row, state=state)))
            before = path.read_bytes()
            with (self.subTest(state=state), patch.object(rollout, "find_repo", return_value=self.repo),
                  patch.object(rollout, "service_status", return_value=self.status)):
                report = rollout.staged_upgrade(self.repo, apply=True)
                self.assertIn("unresolved_runtime_upgrade", {b["kind"] for b in report["effective_blockers"]})
                self.assertNotIn("synthetic-private-path", json.dumps(report))
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(backup.read_bytes(), b"keep")
        for state in ("verified", "rolled_back"):
            path.write_text(json.dumps(dict(row, state=state)))
            self.assertTrue(self.assess()["safe"])
        (self.layout.runtime_source / "do_again/service/daemon.py").write_text("changed")
        self.assertFalse(self.assess()["safe"])
        path.write_bytes(b"{")
        self.assertFalse(self.assess()["safe"])

    def test_contended_unreadable_or_unsupported_monitor_lock_prevents_a_quiet_result(self):
        self.status.update(running=False, stopped=True, pid=None)
        for name in ("browser_monitor", "runtime_upgrade"):
            path = self.layout.state_dir / (name + ".lock")
            with rollout.exclusive_guard(path, 0) as held:
                self.assertTrue(held)
                self.assertIn(name + "_busy_or_unknown", {b["kind"] for b in self.assess()["blockers"]})
            self.assertTrue(self.assess()["safe"])
            for failure in (PermissionError(), NotImplementedError()):
                with patch.object(rollout, "exclusive_guard", side_effect=failure):
                    self.assertFalse(self.assess()["safe"])
            path.write_bytes(b"interrupted")
            self.assertFalse(self.assess()["safe"])
            self.assertEqual(path.read_bytes(), b"interrupted")
            path.unlink()


if __name__=="__main__":
    unittest.main()
